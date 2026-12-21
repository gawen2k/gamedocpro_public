"""Owned temporary Git/LFS originals and independent HTTP project fixtures."""

from __future__ import annotations

import hashlib
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.contracts import new_id
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectSettings
from gdp.projects import ProjectStore
from gdp.sheet_codec import pretty_json
from gdp.storage import WorkspaceStorage
from test_workspace_api import ORIGIN, WorkspaceAPI

ASSET = "asset_history_owned"
PNG = (Path(__file__).resolve().parents[1] / "examples/assets/blobs/00/00dac1bbe2d4f31bd6c031d70a098deba4b628975b4bcf6563e98911d1575e69.png").read_bytes()


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", "--no-pager", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=repo, input=data, capture_output=True, check=True).stdout


def commit_files(repo: Path, files: dict[str, bytes | None], message: str = "historical fixture") -> str:
    # Raw plumbing bypasses clean/smudge and does not need git-lfs installed.
    for path, source in files.items():
        target = repo / path
        if source is None:
            target.unlink(missing_ok=True)
            git(repo, "update-index", "--force-remove", "--", path)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source)
        oid = git(repo, "hash-object", "-w", "--no-filters", "--stdin", data=source).decode().strip()
        git(repo, "update-index", "--add", "--cacheinfo", "100644", oid, path)
    git(repo, "-c", "user.name=History Fixture", "-c", "user.email=history@example.invalid", "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD").decode().strip()


@dataclass
class MediaHistoryCase:
    engine: MutationEngine
    asset_id: str
    head_oid: str
    metadata_path: str
    blob_path: str
    source: bytes
    asset: dict[str, Any]
    mode: str

    @property
    def object_path(self) -> Path:
        sha = self.asset["blob"]["sha256"]
        return self.engine.storage.repo / ".git/lfs/objects" / sha[:2] / sha[2:4] / sha


def seed(repo: Path, state: Path, *, source: bytes = PNG, mode: str = "plain_git", extension: str = "png",
         mime: str = "image/png", kind: str = "image", asset_id: str = ASSET, attributes: bytes | None = None) -> MediaHistoryCase:
    sha = hashlib.sha256(source).hexdigest()
    blob = f"assets/blobs/{sha[:2]}/{sha}.{extension}"
    metadata = f"assets/meta/{asset_id}.json"
    asset = {"format_version": 1, "id": asset_id, "kind": kind, "module": "general", "status": "draft",
        "title": "과거 미디어", "description": "사용자가 남긴 과거 설명", "description_status": "provided", "tags": [],
        "source_capture_id": None, "original_filename": "원문." + extension,
        "blob": {"sha256": sha, "extension": extension, "mime_type": mime, "size_bytes": len(source)}}
    pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{sha}\nsize {len(source)}\n".encode()
    rule = Path(blob).name.encode() + (b" filter=lfs diff=lfs merge=lfs -text\n" if mode == "lfs" else b" -filter -text\n")
    files = {metadata: pretty_json(asset), blob: pointer if mode == "lfs" else source,
        f"assets/blobs/{sha[:2]}/.gitattributes": rule if attributes is None else attributes}
    head = commit_files(repo, files)
    case = MediaHistoryCase(MutationEngine(WorkspaceStorage(repo, state)), asset_id, head, metadata, blob, source, asset, mode)
    if mode == "lfs":
        case.object_path.parent.mkdir(parents=True)
        case.object_path.write_bytes(source)
    return case


def make_case(tmp_path: Path, **kwargs: Any) -> MediaHistoryCase:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "work/media-history", "--template=")
    return seed(repo, tmp_path / "state", **kwargs)


@pytest.fixture
def media_history_case(tmp_path: Path) -> MediaHistoryCase:
    return make_case(tmp_path)


def snapshot(case: MediaHistoryCase) -> dict[str, Any]:
    repo, state = case.engine.storage.repo, case.engine.storage.state
    return {"head": git(repo, "rev-parse", "HEAD"), "index": (repo / ".git/index").read_bytes(),
        "originals": {path.relative_to(repo).as_posix(): path.read_bytes() for path in repo.rglob("*")
                      if path.is_file() and ".git" not in path.relative_to(repo).parts},
        "private": {path.relative_to(state).as_posix(): path.read_bytes() for path in state.rglob("*")
                    if path.is_file()} if state.exists() else {}}


@pytest.fixture
def media_history_http(tmp_path: Path):
    parent = tmp_path / "local"
    parent.mkdir()
    settings = ProjectSettings(state_dir=tmp_path / "registry", default_parent=parent)
    with TestClient(create_app(project_settings=settings), base_url="http://127.0.0.1:8765") as client:
        token = client.get("/api/v1/local-session").json()["token"]
        response = client.post("/api/v1/projects", headers={"Origin": ORIGIN, "X-GDP-Session": token,
            "Idempotency-Key": new_id("req")}, json={"name": "과거 미디어 독립 원문",
                "parent_path": str(parent), "folder_name": "originals"})
        assert response.status_code == 201, response.text
        project = response.json()
        repo, state = ProjectStore(settings).workspace_paths(project["id"])
        case = seed(repo, state)
        api = WorkspaceAPI(client, settings, project["id"], repo, token)
        yield api, case
