"""Real filesystem/Git/SQLite onboarding, without user projects or provider calls."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from gdp.project_config import ProjectError, ProjectSettings, safe_path
from gdp.project_contracts import CreateProject, ProjectMetadata
from gdp.projects import ProjectStore, folder_name

pytestmark = pytest.mark.integration


@pytest.fixture
def store(tmp_path: Path) -> ProjectStore:
    (tmp_path / "work").mkdir()
    return ProjectStore(
        ProjectSettings(state_dir=tmp_path / "state", default_parent=tmp_path / "work")
    )


def request(store: ProjectStore, folder: str = "기획 공간") -> CreateProject:
    return CreateProject(
        name="새 게임",
        description="아이디어 그대로\n숫자 120은 미정",
        parent_path=str(store.settings.default_parent),
        folder_name=folder,
    )


def test_empty_project_persists_real_git_and_reopens_after_restart(store: ProjectStore) -> None:
    assert store.list() == []
    assert not store.database.exists()
    result = store.create(request(store), "first-project-key")
    repo = Path(result.local_path or "")
    metadata = ProjectMetadata.model_validate(yaml.safe_load((repo / "project.yaml").read_text()))
    assert metadata.id == result.id
    assert metadata.description == "아이디어 그대로\n숫자 120은 미정"
    assert metadata.created_at.endswith("Z")
    assert result.saved and result.has_git_history and not result.synced
    assert set(path.name for path in repo.parent.iterdir()) == {"repo", "state", "cache"}
    assert list((repo / "docs").glob("*.md")) == []
    assert list((repo / "sheets").glob("*/schema.json")) == []
    assert "doc_example" not in json.dumps(metadata.model_dump())
    snapshot = subprocess.run(
        ["git", "show", "HEAD:project.yaml"], cwd=repo, capture_output=True, check=True
    ).stdout
    assert snapshot == (repo / "project.yaml").read_bytes()
    assert (
        subprocess.run(
            ["git", "status", "--porcelain"], cwd=repo, capture_output=True, check=True
        ).stdout
        == b""
    )
    reopened = ProjectStore(store.settings)
    assert reopened.list()[0].id == result.id
    assert reopened.get(result.id, opened=True).last_opened_at >= result.last_opened_at


def test_idempotent_concurrent_creation_has_one_space_and_initial_commit(
    store: ProjectStore,
) -> None:
    payload = request(store)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(lambda _: store.create(payload, "same-request-key"), range(4))
        )
    assert len({result.id for result in results}) == 1
    assert len(store.list()) == 1
    repo = Path(results[0].local_path or "")
    assert (
        subprocess.run(
            ["git", "rev-list", "--count", "HEAD"], cwd=repo, capture_output=True, check=True
        ).stdout.strip()
        == b"1"
    )
    with pytest.raises(ProjectError, match="내용"):
        store.create(payload.model_copy(update={"name": "다른 이름"}), "same-request-key")


@pytest.mark.parametrize(
    "value",
    [
        "../escape",
        "/tmp/escape",
        "a/b",
        "a\\b",
        ".git",
        "NUL",
        "CON.txt",
        "tail.",
        " leading",
        "name\x00",
    ],
)
def test_invalid_folder_components_are_rejected(value: str) -> None:
    with pytest.raises(ProjectError):
        folder_name(value)


def test_existing_folder_and_files_are_untouched(store: ProjectStore) -> None:
    existing = store.settings.default_parent / "existing"
    existing.mkdir()
    (existing / "my-file.txt").write_bytes(b"user content")
    with pytest.raises(ProjectError, match="이미 있는 폴더"):
        store.create(request(store, "existing"), "existing-request")
    assert list(existing.iterdir()) == [existing / "my-file.txt"]
    assert (existing / "my-file.txt").read_bytes() == b"user content"


def test_symlinks_and_parent_traversal_do_not_escape_selected_root(store: ProjectStore) -> None:
    parent = store.settings.default_parent
    (parent / "shortcut").symlink_to(parent, target_is_directory=True)
    payload = request(store).model_copy(update={"parent_path": str(parent / "shortcut")})
    with pytest.raises(ProjectError, match="연결 폴더"):
        store.create(payload, "symlink-request-key")
    with pytest.raises(ProjectError):
        safe_path(parent / ".." / "escape")
    assert not (parent / "기획 공간").exists()
    assert "shortcut" not in {entry.name for entry in store.directories(None).items}


def test_failed_git_initialization_is_not_listed_and_can_retry(store: ProjectStore) -> None:
    payload = request(store)
    with (
        patch("gdp.projects._git", side_effect=ProjectError("git_failed", "실패", 503)),
        pytest.raises(ProjectError, match="실패"),
    ):
        store.create(payload, "retry-request-key")
    assert store.list() == []
    assert list(store.settings.default_parent.iterdir()) == []
    assert store.create(payload, "retry-request-key").saved


def test_published_project_recovers_after_registry_failure_without_duplicate(
    store: ProjectStore,
) -> None:
    payload = request(store)
    with (
        patch.object(store, "_register", side_effect=OSError("simulated interruption")),
        pytest.raises(OSError),
    ):
        store.create(payload, "publish-retry-key")
    assert store.list() == []
    assert (store.settings.default_parent / "기획 공간/repo/project.yaml").exists()
    reopened = ProjectStore(store.settings)
    restored = reopened.create(payload, "publish-retry-key")
    assert restored.saved and restored.has_git_history
    assert len(reopened.list()) == 1


def test_connect_does_not_rewrite_source_or_user_index_and_detects_missing_folder(
    store: ProjectStore, tmp_path: Path
) -> None:
    created = store.create(request(store), "connect-first-key")
    repo = Path(created.local_path or "")
    before = {
        name: (repo / name).read_bytes() for name in ("project.yaml", ".git/index", ".git/HEAD")
    }
    other = ProjectStore(replace(store.settings, state_dir=tmp_path / "other-state"))
    connected = other.connect(str(repo.parent))
    assert connected.id == created.id
    assert {name: (repo / name).read_bytes() for name in before} == before
    repo.rename(repo.with_name("moved-repo"))
    assert other.list()[0].availability == "unavailable"
    with pytest.raises(ProjectError, match="열 수 없습니다"):
        other.get(created.id, opened=True)


def test_registry_corruption_is_reported_without_reinitializing(store: ProjectStore) -> None:
    store.create(request(store), "registry-test-key")
    with sqlite3.connect(store.database) as db:
        db.execute("PRAGMA user_version=999")
    before = store.database.read_bytes()
    with pytest.raises(ProjectError, match="목록 저장소"):
        store.list()
    assert store.database.read_bytes() == before


def older_registry(store: ProjectStore, version: int, *, storage: str = "local") -> None:
    """Rewrite the current list in the layout that version 1 and 2 used."""
    with closing(sqlite3.connect(store.database)) as db, db:
        projects = db.execute("SELECT id,repo,metadata,opened FROM projects").fetchall()
        creations = db.execute("SELECT key,digest,space,metadata FROM creations").fetchall()
        db.execute("DROP TABLE projects")
        db.execute("DROP TABLE creations")
        db.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, repo TEXT NOT NULL UNIQUE, storage TEXT NOT NULL,"
                   " owner TEXT NOT NULL, metadata TEXT NOT NULL, opened TEXT NOT NULL)")
        db.execute("CREATE TABLE creations (actor TEXT NOT NULL, key TEXT NOT NULL, digest TEXT NOT NULL,"
                   " space TEXT NOT NULL UNIQUE, metadata TEXT NOT NULL, PRIMARY KEY(actor,key))")
        if version == 2:
            db.execute("CREATE TABLE project_authority (project_id TEXT PRIMARY KEY REFERENCES projects(id),"
                       " revision INTEGER NOT NULL)")
        for identifier, repo, metadata, opened in projects:
            db.execute("INSERT INTO projects VALUES (?,?,?,'local',?,?)", (identifier, repo, storage, metadata, opened))
            if version == 2:
                db.execute("INSERT INTO project_authority VALUES (?,1)", (identifier,))
        db.executemany("INSERT INTO creations VALUES ('local',?,?,?,?)", creations)
        db.execute(f"PRAGMA user_version={version}")


@pytest.mark.parametrize("version", [1, 2])
def test_older_project_lists_are_carried_over_once(store: ProjectStore, version: int) -> None:
    payload = request(store)
    created = store.create(payload, "older-registry-key")
    repo = Path(created.local_path)
    source = (repo / "project.yaml").read_bytes()
    older_registry(store, version)
    reopened = ProjectStore(store.settings)
    assert [item.id for item in reopened.list()] == [created.id]
    assert reopened.get(created.id, opened=True).local_path == created.local_path
    # The earlier creation request still answers with the same project.
    assert reopened.create(payload, "older-registry-key").id == created.id
    assert (repo / "project.yaml").read_bytes() == source
    with closing(sqlite3.connect(store.database)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")} == {
            "projects", "creations"}


def test_an_older_list_with_other_projects_is_refused_untouched(store: ProjectStore) -> None:
    store.create(request(store), "older-registry-key")
    older_registry(store, 2, storage="other")
    before = store.database.read_bytes()
    with pytest.raises(ProjectError, match="목록 저장소"):
        ProjectStore(store.settings).list()
    assert store.database.read_bytes() == before
