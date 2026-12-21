"""Media verification caches hashes and stamps, never entire blob payloads."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.storage import WorkspaceStorage

pytestmark = pytest.mark.integration


def git(repo: Path, *args: str) -> None:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    result = subprocess.run(["git", *args], cwd=repo, env=environment, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr.decode()


@pytest.fixture
def media_workspace(tmp_path: Path) -> tuple[WorkspaceStorage, str, bytes]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=work/media-index", "--template=")
    git(repo, "config", "user.name", "ParkD Index Test")
    git(repo, "config", "user.email", "index@example.invalid")
    value = b"binary media\0\r\n" * 130000
    sha256 = hashlib.sha256(value).hexdigest()
    path = f"assets/blobs/{sha256[:2]}/{sha256}.bin"
    (repo / path).parent.mkdir(parents=True)
    (repo / path).write_bytes(value)
    (repo / "assets/meta").mkdir()
    asset = {
        "format_version": 1, "id": "asset_index_test", "kind": "file",
        "module": "references", "status": "draft", "title": "Index media",
        "description": "보존할 사용자 설명", "description_status": "provided",
        "tags": [], "source_capture_id": None,
        "blob": {"extension": "bin", "mime_type": "application/octet-stream",
                 "sha256": sha256, "size_bytes": len(value)},
    }
    (repo / "assets/meta/asset_index_test.json").write_text(json.dumps(asset))
    git(repo, "add", path, "assets/meta/asset_index_test.json")
    git(repo, "commit", "-m", "Isolated media index fixture")
    return WorkspaceStorage(repo, tmp_path / "state"), path, value


def test_asset_verification_and_rebuild_never_read_blob_bytes(
    media_workspace: tuple[WorkspaceStorage, str, bytes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, path, value = media_workspace
    original = storage.read_file

    def metadata_only(relative: str) -> bytes | None:
        assert not relative.startswith("assets/blobs/")
        return original(relative)

    monkeypatch.setattr(storage, "read_file", metadata_only)
    index = ResourceIndex(storage)
    index.verify_asset("asset_index_test")
    assert index.blob_digests[path] == hashlib.sha256(value).hexdigest()
    assert path not in index.files
    rebuilt = ResourceIndex(storage, index)
    rebuilt.verify_asset("asset_index_test")
    assert rebuilt.file_digest(path) == index.file_digest(path)
    assert path not in rebuilt.files
    assert rebuilt.is_current()


def test_verified_blob_digest_cache_reuses_stamp_and_rehashes_external_change(
    media_workspace: tuple[WorkspaceStorage, str, bytes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, path, value = media_workspace
    index = ResourceIndex(storage)
    calls: list[str] = []
    original = storage.file_digest

    def counted(relative: str) -> str | None:
        calls.append(relative)
        return original(relative)

    monkeypatch.setattr(storage, "file_digest", counted)
    index.verify_asset("asset_index_test")
    index.verify_asset("asset_index_test")
    rebuilt = ResourceIndex(storage, index)
    rebuilt.verify_asset("asset_index_test")
    assert calls == [path]
    (storage.repo / path).write_bytes(b"X" * len(value))
    assert not rebuilt.is_current()
    with pytest.raises(ProjectError) as problem:
        rebuilt.verify_asset("asset_index_test")
    assert problem.value.code == "asset_incomplete"
    assert calls == [path, path]


def test_missing_blob_and_pointer_only_backup_are_incomplete(
    media_workspace: tuple[WorkspaceStorage, str, bytes],
) -> None:
    storage, path, value = media_workspace
    index = ResourceIndex(storage)
    (storage.repo / path).unlink()
    with pytest.raises(ProjectError) as missing:
        index.verify_asset("asset_index_test")
    assert missing.value.code == "asset_incomplete"
    pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{hashlib.sha256(value).hexdigest()}\nsize {len(value)}\n"
    (storage.repo / path).write_text(pointer)
    with pytest.raises(ProjectError) as incomplete:
        index.verify_asset("asset_index_test")
    assert incomplete.value.code == "asset_incomplete"


def test_linked_blob_is_rejected_before_hashing_outside_project(
    media_workspace: tuple[WorkspaceStorage, str, bytes], tmp_path: Path,
) -> None:
    storage, path, _ = media_workspace
    index = ResourceIndex(storage)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside original")
    (storage.repo / path).unlink()
    (storage.repo / path).symlink_to(outside)
    with pytest.raises(ProjectError) as problem:
        index.verify_asset("asset_index_test")
    assert problem.value.code == "linked_path"
    assert outside.read_bytes() == b"outside original"
