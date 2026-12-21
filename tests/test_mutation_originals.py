"""Trusted bounded read views cannot bypass Mutation ownership or raw-byte checks."""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.source_reader import SourceReader
from gdp.storage import WorkspaceStorage
from test_mutation import changes, engine, git  # noqa: F401

PROJECT = "proj_" + "1" * 32


def originals(current: MutationEngine) -> dict[str, bytes]:
    return {path.relative_to(current.storage.repo).as_posix(): path.read_bytes()
            for directory in ("docs", "sheets", "assets", "views", "summaries", "catalog")
            if (current.storage.repo / directory).exists()
            for path in (current.storage.repo / directory).rglob("*") if path.is_file()}

pytestmark = pytest.mark.integration


def tagged(index: ResourceIndex) -> dict[str, Any]:
    document = index.get("doc_example", "doc")
    return changes({"op": "patch_metadata", "resource_id": document.id,
                    "expected_digest": document.digest, "patch": {"tags": [*document.raw["tags"], "새 태그"]}},
                   read_set=[{"kind": "resource", "resource_id": document.id, "digest": document.digest}])


@pytest.mark.parametrize("action", ["preview", "apply"])
def test_bounded_originals_from_another_storage_are_rejected_without_original_or_git_changes(
    engine: MutationEngine, tmp_path: Path, action: str,
) -> None:
    repo = tmp_path / "foreign-repo"
    shutil.copytree(engine.storage.repo, repo)
    foreign = ResourceIndex(WorkspaceStorage(repo, tmp_path / "foreign-state"))
    before = originals(engine)
    head = git(engine.storage.repo, "rev-parse", "HEAD")
    index_bytes = (engine.storage.repo / ".git/index").read_bytes()
    with pytest.raises(ProjectError) as error:
        if action == "preview":
            engine.preview(tagged(foreign), originals=foreign)
        else:
            engine.apply(tagged(foreign), originals=foreign, idempotency_key="foreign-originals")
    assert error.value.code == "foreign_context" and error.value.status == 409
    assert originals(engine) == before
    assert git(engine.storage.repo, "rev-parse", "HEAD") == head
    assert (engine.storage.repo / ".git/index").read_bytes() == index_bytes
    assert engine.storage.status()["pending_count"] == 0


def test_an_external_same_stamp_write_after_bounded_read_is_never_overwritten_by_apply(engine: MutationEngine) -> None:
    bounded = SourceReader(engine, PROJECT).index()
    payload = tagged(bounded)
    engine.preview(payload, originals=bounded)
    path = engine.storage.repo / bounded.get("doc_example").path
    stamp = path.stat()
    initial = path.read_bytes()
    replacement = initial.replace(b"status: draft", b"status: idea ", 1)
    # Keep the byte length and mtime unchanged; content checks remain required.
    assert replacement != initial and len(replacement) == len(initial)
    path.write_bytes(replacement)
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    before = originals(engine)
    head = git(engine.storage.repo, "rev-parse", "HEAD")
    index_bytes = (engine.storage.repo / ".git/index").read_bytes()
    with pytest.raises(ProjectError) as error:
        engine.apply(payload, originals=bounded, idempotency_key="stale-bounded-originals")
    assert error.value.status == 412
    assert originals(engine) == before and path.read_bytes() == replacement
    assert git(engine.storage.repo, "rev-parse", "HEAD") == head
    assert (engine.storage.repo / ".git/index").read_bytes() == index_bytes
    assert engine.storage.status()["pending_count"] == 0


@pytest.mark.parametrize("action", ["preview", "apply"])
def test_question_mode_cannot_use_a_bounded_view_to_write(engine: MutationEngine, action: str) -> None:
    bounded = SourceReader(engine, PROJECT).index()
    before = originals(engine)
    with pytest.raises(ProjectError) as error:
        if action == "preview":
            engine.preview(tagged(bounded), mode="question", originals=bounded)
        else:
            engine.apply(tagged(bounded), mode="question", originals=bounded, idempotency_key="question-bounded-originals")
    assert error.value.code == "question_readonly" and error.value.status == 403
    assert originals(engine) == before
    assert engine.storage.status()["pending_count"] == 0
