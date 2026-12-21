"""A rebuilt ResourceIndex must not keep its predecessor (or the whole chain) alive.

Each save rebuilds the engine's cached view from the previous one. If the new
view retained ``previous``, every older view and its per-row objects stayed
reachable for the life of the process and full GC pauses grew with each save.
Reuse of unchanged parsed originals and verified blob digests must remain.
"""

from __future__ import annotations

import gc
import hashlib
import json
import os
import subprocess
import weakref
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from gdp.mutation import MutationEngine
from gdp.resource_index import ResourceIndex
from gdp.storage import WorkspaceStorage

pytestmark = pytest.mark.integration

DOCUMENT_ID = "doc_retention"
ASSET_ID = "asset_retention"
ASSET_META = f"assets/meta/{ASSET_ID}.json"


def git(repo: Path, *args: str) -> None:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    result = subprocess.run(["git", *args], cwd=repo, env=environment, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr.decode()


def asset(sha256: str, size: int, description: str) -> dict[str, Any]:
    return {
        "format_version": 1, "id": ASSET_ID, "kind": "file",
        "module": "references", "status": "draft", "title": "Retention media",
        "description": description, "description_status": "provided",
        "tags": [], "source_capture_id": None,
        "blob": {"extension": "bin", "mime_type": "application/octet-stream",
                 "sha256": sha256, "size_bytes": size},
    }


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[WorkspaceStorage, str, dict[str, Any]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=work/index-retention", "--template=")
    git(repo, "config", "user.name", "ParkD Index Test")
    git(repo, "config", "user.email", "index@example.invalid")
    (repo / "docs").mkdir()
    (repo / f"docs/{DOCUMENT_ID}.md").write_text(
        "---\nformat_version: 1\n"
        f"id: {DOCUMENT_ID}\n"
        'title: "보존 시험 문서"\nmodule: references\nstatus: draft\n'
        'summary: "검증용 원문"\ntags: []\naliases: []\nrelated_ids: []\n---\n\n'
        "# 변경하지 않는 문서\n\n이 문서는 재구축 사이에 바뀌지 않습니다.\n",
        encoding="utf-8",
    )
    value = b"retained media\0\r\n" * 4096
    sha256 = hashlib.sha256(value).hexdigest()
    blob = f"assets/blobs/{sha256[:2]}/{sha256}.bin"
    (repo / blob).parent.mkdir(parents=True)
    (repo / blob).write_bytes(value)
    (repo / "assets/meta").mkdir()
    raw = asset(sha256, len(value), "첫 설명")
    (repo / ASSET_META).write_text(json.dumps(raw))
    git(repo, "add", f"docs/{DOCUMENT_ID}.md", blob, ASSET_META)
    git(repo, "commit", "-m", "Isolated retention fixture")
    return WorkspaceStorage(repo, tmp_path / "state"), blob, raw


@contextmanager
def no_cycle_collection() -> Iterator[None]:
    """Prove release by reference counting alone, not by a later full GC."""
    enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if enabled:
            gc.enable()


def edit_asset_description(storage: WorkspaceStorage, raw: dict[str, Any], number: int) -> None:
    (storage.repo / ASSET_META).write_text(json.dumps({**raw, "description": f"설명 {number}" + "." * number}))


def test_rebuilt_views_release_every_predecessor_and_keep_reuse(
    workspace: tuple[WorkspaceStorage, str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, blob, raw = workspace
    calls: list[str] = []
    original = storage.file_digest

    def counted(relative: str) -> str | None:
        calls.append(relative)
        return original(relative)

    monkeypatch.setattr(storage, "file_digest", counted)
    released: list[weakref.ReferenceType[ResourceIndex]] = []
    with no_cycle_collection():
        current = ResourceIndex(storage)
        current.verify_asset(ASSET_ID)
        for number in range(4):
            # A changed asset original is re-parsed and not inherited as verified,
            # so verify_asset must go through file_digest's carried blob digest.
            edit_asset_description(storage, raw, number)
            rebuilt = ResourceIndex(storage, current)
            assert rebuilt.previous is None
            assert all(value is None or type(value) is str for value in rebuilt._path_ids.values())
            # The unchanged document's parse is still reused from the predecessor.
            assert rebuilt.documents[DOCUMENT_ID] is current.documents[DOCUMENT_ID]
            assert ASSET_ID not in rebuilt.verified_assets
            rebuilt.verify_asset(ASSET_ID)
            released.append(weakref.ref(current))
            current = rebuilt
        assert [reference() for reference in released] == [None] * len(released)
    assert calls == [blob]
    assert current.is_current()


def test_carried_blob_digest_still_rehashes_an_external_change(
    workspace: tuple[WorkspaceStorage, str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, blob, raw = workspace
    calls: list[str] = []
    original = storage.file_digest

    def counted(relative: str) -> str | None:
        calls.append(relative)
        return original(relative)

    monkeypatch.setattr(storage, "file_digest", counted)
    first = ResourceIndex(storage)
    first.verify_asset(ASSET_ID)
    edit_asset_description(storage, raw, 0)
    rebuilt = ResourceIndex(storage, first)
    size = (storage.repo / blob).stat().st_size
    (storage.repo / blob).write_bytes(b"X" * size)
    # The carried (stamp, digest) pair no longer matches, so the blob is hashed again.
    assert rebuilt.file_digest(blob) == hashlib.sha256(b"X" * size).hexdigest()
    assert calls == [blob, blob]


def test_engine_cache_rebuild_releases_the_replaced_view(
    workspace: tuple[WorkspaceStorage, str, dict[str, Any]],
) -> None:
    storage, _blob, raw = workspace
    engine = MutationEngine(storage)
    with no_cycle_collection():
        replaced = weakref.ref(engine._index())
        edit_asset_description(storage, raw, 0)
        current = engine._index()
        assert replaced() is None
        assert current.previous is None
        assert engine._index() is current
