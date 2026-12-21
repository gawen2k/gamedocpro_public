"""Actual local Git closures, historical LFS, and source immutability."""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

from gdp.project_backup_archive import BackupBudget
from gdp.project_backup_git import capture_git, final_check_git, verify_git
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage

pytestmark = pytest.mark.integration
PROJECT_ID = "proj_" + "a" * 32


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}
    return subprocess.run(["git", *args], cwd=repo, input=data, env=env, check=True, capture_output=True).stdout.strip()


@pytest.fixture
def project(tmp_path: Path) -> WorkspaceStorage:
    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    (repo / "project.yaml").write_text(f"format_version: 1\nid: {PROJECT_ID}\nname: Fixture\ndescription: ''\ncreated_at: '2026-10-15T00:00:00Z'\n")
    (repo / "original.txt").write_bytes(b"original\r\n")
    git(repo, "add", "--", "project.yaml", "original.txt")
    git(repo, "commit", "--quiet", "-m", "initial")
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    return WorkspaceStorage(repo, state)


def snapshot(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def historical_lfs(storage: WorkspaceStorage) -> tuple[str, bytes]:
    raw = b"historical movie bytes\0\xff"
    sha = hashlib.sha256(raw).hexdigest()
    obj = storage.repo / ".git/lfs/objects" / sha[:2] / sha[2:4] / sha
    obj.parent.mkdir(parents=True)
    obj.write_bytes(raw)
    (storage.repo / ".gitattributes").write_text("*.bin filter=lfs\n")
    path = storage.repo / "past.bin"
    path.write_bytes(f"version https://git-lfs.github.com/spec/v1\noid sha256:{sha}\nsize {len(raw)}\n".encode())
    git(storage.repo, "add", "--", ".gitattributes", "past.bin")
    git(storage.repo, "commit", "--quiet", "-m", "historical lfs")
    git(storage.repo, "rm", "--quiet", "--", "past.bin")
    git(storage.repo, "commit", "--quiet", "-m", "remove current media")
    return sha, raw


def test_all_refs_loose_unreachable_and_raw_index_survive(project, tmp_path):
    git(project.repo, "branch", "other")
    git(project.repo, "tag", "-a", "v1", "-m", "annotated")
    unreachable = git(project.repo, "hash-object", "-w", "--stdin", data=b"unreachable evidence").decode()
    (project.repo / "staged.txt").write_bytes(b"staged")
    git(project.repo, "add", "--", "staged.txt")
    before = snapshot(project.repo / ".git")
    result = capture_git(project.repo, tmp_path / "captured", budget=BackupBudget())
    assert {r.name for r in result.manifest.refs} == {"refs/heads/main", "refs/heads/other", "refs/tags/v1"}
    assert (tmp_path / "captured/index").read_bytes() == before["index"]
    restored = tmp_path / "restored"
    restored.mkdir()
    (tmp_path / "captured").rename(restored / ".git")
    assert git(restored, "cat-file", "blob", unreachable) == b"unreachable evidence"
    assert verify_git(restored, BackupBudget()) == result.manifest
    assert snapshot(project.repo / ".git") == before


def test_packed_objects_and_refs_are_preserved(project, tmp_path):
    git(project.repo, "tag", "v1")
    git(project.repo, "pack-refs", "--all")
    git(project.repo, "gc", "--quiet")
    result = capture_git(project.repo, tmp_path / "captured", budget=BackupBudget())
    assert (tmp_path / "captured/packed-refs").exists()
    assert list((tmp_path / "captured/objects/pack").glob("*.pack"))
    assert result.manifest.object_count > 0


def test_historical_lfs_survives_current_deletion(project, tmp_path):
    sha, raw = historical_lfs(project)
    result = capture_git(project.repo, tmp_path / "captured", budget=BackupBudget())
    assert [(x.oid, x.size_bytes) for x in result.manifest.lfs_objects] == [(sha, len(raw))]
    assert (tmp_path / "captured/lfs/objects" / sha[:2] / sha[2:4] / sha).read_bytes() == raw


@pytest.mark.parametrize("corrupt", [False, True])
def test_missing_or_corrupt_past_lfs_refuses_complete_archive(project, tmp_path, corrupt):
    sha, _ = historical_lfs(project)
    obj = project.repo / ".git/lfs/objects" / sha[:2] / sha[2:4] / sha
    if corrupt:
        obj.write_bytes(b"corrupt")
    else:
        obj.unlink()
    with pytest.raises(ProjectError, match="전체 프로젝트"):
        capture_git(project.repo, tmp_path / "captured", budget=BackupBudget())


def test_plain_pointer_text_does_not_require_lfs(project, tmp_path):
    (project.repo / "literal.txt").write_bytes(b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 10\n")
    git(project.repo, "add", "--", "literal.txt")
    git(project.repo, "commit", "--quiet", "-m", "ordinary text")
    assert capture_git(project.repo, tmp_path / "captured", budget=BackupBudget()).manifest.lfs_objects == []


def test_uncommitted_index_lfs_also_requires_its_local_object(project, tmp_path):
    (project.repo / ".gitattributes").write_text("*.bin filter=lfs\n")
    (project.repo / "staged.bin").write_bytes(b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 10\n")
    git(project.repo, "add", "--", ".gitattributes", "staged.bin")
    with pytest.raises(ProjectError) as error:
        capture_git(project.repo, tmp_path / "captured", budget=BackupBudget())
    assert error.value.code == "project_backup_lfs_incomplete"


@pytest.mark.parametrize("key,value", [
    ("remote.origin.promisor", "true"), ("extensions.partialclone", "origin"),
    ("lfs.storage", "/outside"), ("include.path", "/outside/config"),
    ("alias.fsck", "!touch marker"), ("core.sshCommand", "touch marker"),
    ("remote.origin.url", "https://secret@example.invalid/project"),
    ("http.extraHeader", "Authorization: secret"),
])
def test_external_partial_and_execution_config_are_rejected(project, tmp_path, key, value):
    git(project.repo, "config", key, value)
    with pytest.raises(ProjectError):
        capture_git(project.repo, tmp_path / "captured", budget=BackupBudget())
    assert not (project.repo / "marker").exists()


@pytest.mark.parametrize("name,content", [("shallow", b"0" * 40), ("objects/info/alternates", b"/outside\n"),
    ("MERGE_HEAD", b"0" * 40), ("index.lock", b"busy")])
def test_incomplete_git_layout_is_explicitly_rejected(project, tmp_path, name, content):
    path = project.repo / ".git" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    with pytest.raises(ProjectError):
        capture_git(project.repo, tmp_path / "captured", budget=BackupBudget())


def test_final_git_inventory_detects_same_head_branch_change(project, tmp_path):
    git(project.repo, "branch", "same-head")
    captured = capture_git(project.repo, tmp_path / "captured", budget=BackupBudget())
    git(project.repo, "symbolic-ref", "HEAD", "refs/heads/same-head")
    with pytest.raises(ProjectError) as error:
        final_check_git(project.repo, captured, budget=BackupBudget())
    assert error.value.code == "project_backup_source_changed"
