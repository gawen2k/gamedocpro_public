"""Actual isolated Git repositories; no production data, network or AI."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from asset_history_fixture import ASSET, CONTENT, document, metadata
from gdp.storage import WorkspaceStorage


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    result = subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}", *args], cwd=repo,
        env=WorkspaceStorage._git_environment(), input=data, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    return result.stdout


def commit(repo: Path, paths: list[str], message: str = "미디어 이력 fixture") -> str:
    if paths:
        git(repo, "add", "--", *paths)
    git(repo, "commit", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD").decode().strip()


def head(storage: WorkspaceStorage) -> str:
    return git(storage.repo, "rev-parse", "HEAD").decode().strip()


def write_asset(repo: Path, asset_id: str = ASSET, content: bytes = CONTENT, *,
                path: str | None = None, raw: bytes | None = None, **overrides) -> tuple[str, str]:
    import hashlib
    meta_path = path or f"assets/meta/{asset_id}.json"
    blob = f"assets/blobs/{hashlib.sha256(content).hexdigest()[:2]}/{hashlib.sha256(content).hexdigest()}.bin"
    for relative, source in ((meta_path, raw if raw is not None else metadata(asset_id, content, **overrides)), (blob, content)):
        actual = repo / relative
        actual.parent.mkdir(parents=True, exist_ok=True)
        actual.write_bytes(source)
    return meta_path, blob


def write_document(repo: Path, asset_id: str = ASSET, **kwargs) -> str:
    value = document(asset_id, **kwargs)
    path = repo / value["path"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value["source"].encode())
    return value["path"]


def workspace(tmp_path: Path, *, populated: bool = True, sha256: bool = False) -> WorkspaceStorage:
    repo = tmp_path / "repo"
    repo.mkdir()
    args = ["init", "--initial-branch=work/media-history", "--template="]
    if sha256:
        args.append("--object-format=sha256")
    git(repo, *args)
    git(repo, "config", "user.name", "Media History Fixture")
    git(repo, "config", "user.email", "history@example.invalid")
    for directory in ("docs", "assets/meta", "assets/blobs"):
        path = repo / directory
        path.mkdir(parents=True, exist_ok=True)
        (path / ".gitkeep").write_bytes(b"")
    (repo / ".gitattributes").write_text("* text=auto eol=lf\n")
    if populated:
        write_asset(repo)
        write_document(repo)
        commit(repo, ["assets", "docs", ".gitattributes"], "최초 실제 미디어 원문")
    return WorkspaceStorage(repo, tmp_path / "state")
