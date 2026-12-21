"""Combined reads over owned temporary Git repositories, not corpus performance."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from pydantic import ValidationError

import gdp.document_open_query as query_module
from gdp.codec import parse_document
from gdp.contracts import json_digest, new_id
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.resource_index import ResourceIndex
from gdp.storage import WorkspaceStorage, digest
from gdp.workspace_api import DocumentOpenSnapshot
from test_mutation import engine, git  # noqa: F401
from test_project_api import ProjectAPI, project_api  # noqa: F401
from test_workspace_api import WorkspaceAPI, create_document, workspace_api  # noqa: F401

pytestmark = pytest.mark.integration
DOCUMENT_PATH = "docs/exploration/doc_example.md"
SECONDARY_PATH = "docs/exploration/doc_secondary.md"
WHOLE_ERRORS = (
    "recovery_required", "reconciliation_required", "revision_conflict", "invalid_original",
    "invalid_file", "linked_path", "state_permissions", "storage_uninitialized",
    "restored_project_stopped", "readonly_operation",
)


def source_files(repo: Path) -> dict[str, bytes]:
    return {path.relative_to(repo).as_posix(): path.read_bytes()
            for path in repo.rglob("*") if path.is_file() and ".git" not in path.relative_to(repo).parts}


def disk_state(storage: WorkspaceStorage) -> tuple[Any, ...]:
    return (source_files(storage.repo), git(storage.repo, "rev-parse", "HEAD"),
            git(storage.repo, "symbolic-ref", "HEAD"), (storage.repo / ".git/index").read_bytes(),
            storage._journal.read_bytes())


def save_bytes(storage: WorkspaceStorage, files: dict[str, bytes], label: str) -> dict[str, Any]:
    return storage.save(files, {path: digest((storage.repo / path).read_bytes()) for path in files},
                        operation_id="op_" + label, request_id="req_" + label,
                        idempotency_key="key_" + label, fingerprint="fingerprint_" + label,
                        message="Owned combined-read fixture " + label)


def value(result: dict[str, Any], section: str) -> dict[str, Any]:
    assert result["sections"][section]["status"] == "ok"
    return result["sections"][section]["value"]


@pytest.mark.parametrize("case", ["ordinary", "archived", "catalog_page", "cold", "stale"])
def test_open_snapshot_matches_individual_reads_and_preserves_originals(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    if case == "archived":
        path = engine.storage.repo / DOCUMENT_PATH
        path.write_bytes(path.read_bytes().replace(b"status: draft", b"status: archived", 1))
    elif case == "catalog_page":
        template = (engine.storage.repo / SECONDARY_PATH).read_bytes()
        for number in range(101):
            source = template.replace(b"doc_secondary", f"doc_catalog_{number:03d}".encode())
            source = source.replace(b"blk_secondary", f"blk_catalog_{number:03d}".encode())
            (engine.storage.repo / f"docs/exploration/catalog-{number:03d}.md").write_bytes(source)
    if case == "stale":
        engine._index()
        path = engine.storage.repo / DOCUMENT_PATH
        path.write_bytes(path.read_bytes().replace("검증용".encode(), "변경된".encode(), 1))
    oracle = MutationEngine(engine.storage) if case in {"cold", "stale"} else engine
    expected = {"catalog": oracle.resources(kind="doc", limit=100, offset=0),
                "document": oracle.document("doc_example"), "git_status": engine.storage.status()}
    previous = engine._cached_index
    before = disk_state(engine.storage)
    counts = {"load": 0, "recover": 0}
    constructed: list[ResourceIndex] = []
    checked: list[tuple[ResourceIndex, bool]] = []
    original_init, original_current = ResourceIndex.__init__, ResourceIndex.is_current

    def construct(index: ResourceIndex, *args: Any, **kwargs: Any) -> None:
        original_init(index, *args, **kwargs)
        constructed.append(index)

    def current(index: ResourceIndex) -> bool:
        result = original_current(index)
        checked.append((index, result))
        return result

    monkeypatch.setattr(ResourceIndex, "__init__", construct)
    monkeypatch.setattr(ResourceIndex, "is_current", current)
    for name, label in (("_load", "load"), ("_recover", "recover")):
        original = getattr(engine.storage, name)

        def counted(*args: Any, _original: Any = original, _label: str = label, **kwargs: Any) -> Any:
            counts[_label] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(engine.storage, name, counted)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("combined projections reentered a public individual read")

    monkeypatch.setattr(engine, "resources", forbidden)
    monkeypatch.setattr(engine, "document", forbidden)
    monkeypatch.setattr(engine, "_generation", forbidden)
    monkeypatch.setattr(engine.storage, "status", forbidden)
    result = engine.document_open("doc_example")
    assert result == {"format_version": 1, "document_id": "doc_example", "generation": 0,
                      "sections": {name: {"status": "ok", "value": item} for name, item in expected.items()}}
    assert counts == {"load": 1, "recover": 1}
    selected = engine._cached_index
    assert type(selected) is ResourceIndex
    assert constructed == ([selected] if case in {"cold", "stale"} else [])
    assert checked == ([(previous, False)] if case == "stale" else []) + [(selected, True), (selected, True)]
    assert (previous is None) == (case == "cold")
    if case == "stale":
        assert selected is not previous and value(result, "document")["source"].encode() == before[0][DOCUMENT_PATH]
    # Individual callers retain their original one-check selection boundary.
    checked.clear()
    with monkeypatch.context() as patch:
        patch.setattr(engine, "_document_open_index", forbidden)
        assert engine._index() is selected
    assert checked == [(selected, True)]
    original_bytes = before[0][DOCUMENT_PATH]
    parsed = parse_document(original_bytes)
    document = value(result, "document")
    assert document["source"].encode() == original_bytes
    assert document["metadata"] == parsed.metadata and document["blocks"] == [asdict(block) for block in parsed.blocks]
    assert document["digest"] == hashlib.sha256(original_bytes).hexdigest()
    assert value(result, "catalog")["limit"] == 100 and value(result, "catalog")["offset"] == 0
    if case == "catalog_page":
        assert value(result, "catalog")["total"] == 103 and len(value(result, "catalog")["items"]) == 100
        assert all(item["kind"] == "doc" for item in value(result, "catalog")["items"])
    if case == "archived":
        assert document["metadata"]["status"] == "archived"
    assert disk_state(engine.storage) == before


@pytest.mark.parametrize("case", ["resume", "external_overlap"])
def test_open_snapshot_recovers_before_reusing_index(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    old_index = engine._index()
    files = {DOCUMENT_PATH: (engine.storage.repo / DOCUMENT_PATH).read_bytes().replace(
        "검증용".encode(), "복구된".encode(), 1),
        SECONDARY_PATH: (engine.storage.repo / SECONDARY_PATH).read_bytes().replace(
            b"Secondary original", b"Recovered original", 1)}
    before = disk_state(engine.storage)
    interrupted = OSError("owned fixture stopped before the first original publication")

    def stop(*args: Any, **kwargs: Any) -> None:
        raise interrupted

    with monkeypatch.context() as patch:
        patch.setattr(engine.storage, "_replace_file", stop)
        with pytest.raises(OSError) as failure:
            save_bytes(engine.storage, files, "recovery")
    assert failure.value is interrupted
    journal = json.loads(engine.storage._journal.read_bytes())
    assert len(journal["pending"]) == 1 and journal["pending"][0]["saved"] is False
    assert all((engine.storage.repo / path).read_bytes() == before[0][path] for path in files)
    checked: list[tuple[ResourceIndex, bool]] = []
    original_current = ResourceIndex.is_current

    def recovered_current(index: ResourceIndex) -> bool:
        assert all((engine.storage.repo / path).read_bytes() == content for path, content in files.items())
        result = original_current(index)
        checked.append((index, result))
        return result

    monkeypatch.setattr(ResourceIndex, "is_current", recovered_current)
    if case == "external_overlap":
        target = engine.storage.repo / SECONDARY_PATH
        target.write_bytes(target.read_bytes().replace(b"Secondary original", b"External original", 1))
        preserved = source_files(engine.storage.repo)
        with pytest.raises(ProjectError) as problem:
            engine.document_open("doc_example")
        assert problem.value.code == "recovery_required" and problem.value.status == 409
        assert source_files(engine.storage.repo) == preserved
        assert (engine.storage.repo / DOCUMENT_PATH).read_bytes() == before[0][DOCUMENT_PATH]
        assert checked == [] and engine._cached_index is old_index
    else:
        result = engine.document_open("doc_example")
        assert result["generation"] == 1 and engine._cached_index is not old_index
        assert value(result, "document")["source"].encode() == files[DOCUMENT_PATH]
        catalog = {item["id"]: item for item in value(result, "catalog")["items"]}
        assert catalog["doc_example"]["digest"] == digest(files[DOCUMENT_PATH])
        assert catalog["doc_secondary"]["digest"] == digest(files[SECONDARY_PATH])
        assert {value(result, name)["generation"] for name in result["sections"]} == {1}
        assert value(result, "git_status")["pending_count"] == 1
        assert value(result, "git_status")["saved"] is True and value(result, "git_status")["committed"] is False
        assert all((engine.storage.repo / path).read_bytes() == content for path, content in files.items())
        assert checked == [(old_index, False), (engine._cached_index, True), (engine._cached_index, True)]
    assert git(engine.storage.repo, "rev-parse", "HEAD") == before[1]
    assert (engine.storage.repo / ".git/index").read_bytes() == before[3]


@pytest.mark.parametrize("stage", ["catalog", "document", "git_status", "initial", "final"])
def test_open_snapshot_holds_one_generation_against_other_writer(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    expected = engine.document_open("doc_example")
    before = disk_state(engine.storage)
    entered, release, writer_started, writer_finished = Event(), Event(), Event(), Event()
    owner: Any = (engine._cached_index if stage in {"initial", "final"}
                  else engine.storage if stage == "git_status" else query_module)
    name = "is_current" if stage in {"initial", "final"} else (
        "observation_status" if stage == "git_status" else stage + "_from_index")
    original = getattr(owner, name)
    checks = 0

    def paused(*args: Any, **kwargs: Any) -> Any:
        nonlocal checks
        checks += 1
        if stage not in {"initial", "final"} or checks == (1 if stage == "initial" else 2):
            entered.set()
            assert release.wait(10), "fixture did not release the combined read"
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, paused)
    other = WorkspaceStorage(engine.storage.repo, engine.storage.state)
    changed = before[0][DOCUMENT_PATH].replace("검증용".encode(), "동시성".encode(), 1)

    def write() -> dict[str, Any]:
        writer_started.set()
        result = save_bytes(other, {DOCUMENT_PATH: changed}, "other_writer")
        writer_finished.set()
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        reading = pool.submit(engine.document_open, "doc_example")
        writing = None
        try:
            assert entered.wait(10)
            writing = pool.submit(write)
            assert writer_started.wait(10)
            assert not writer_finished.wait(0.05), "actual storage writer escaped the observation lock"
            assert (engine.storage.repo / DOCUMENT_PATH).read_bytes() == before[0][DOCUMENT_PATH]
        finally:
            release.set()
        assert reading.result(timeout=10) == expected
        assert writing is not None
        saved = writing.result(timeout=10)
    assert saved["saved"] and not saved["committed"] and writer_finished.is_set()
    assert other.status()["generation"] == expected["generation"] + 1
    assert engine.document("doc_example")["source"].encode() == changed
    assert git(engine.storage.repo, "rev-parse", "HEAD") == before[1]
    assert (engine.storage.repo / ".git/index").read_bytes() == before[3]


@pytest.mark.parametrize("change,section", [
    ("same_mtime_source", "ok"), ("added_source", "ok"), ("deleted_source", "ok"),
    ("head", "document404"), ("branch", "ok"), ("index_bytes", "ok"),
    ("index_identity", "catalog_error"), ("journal", "git_error"),
    ("after_initial_source", "ok"), ("constructor_source", "ok"),
    ("same_mtime_source", "catalog_error"),
])
def test_open_snapshot_discards_sections_after_external_change(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, change: str, section: str,
) -> None:
    previous = engine._index()
    if change == "constructor_source":
        target = engine.storage.repo / DOCUMENT_PATH
        target.write_bytes(target.read_bytes() + b"\n")
    before = disk_state(engine.storage)
    injected: list[tuple[Any, ...]] = []
    projected: list[str] = []
    original_catalog = query_module.catalog_from_index

    def catalog(*args: Any) -> Any:
        projected.append("catalog")
        if section == "catalog_error":
            raise ProjectError("catalog_unavailable", "owned catalog warning", 503)
        return original_catalog(*args)

    monkeypatch.setattr(query_module, "catalog_from_index", catalog)

    def change_originals() -> None:
        assert not injected
        repo = engine.storage.repo
        if change in {"same_mtime_source", "after_initial_source", "constructor_source"}:
            target = repo / DOCUMENT_PATH
            info = target.stat()
            replacement = target.read_bytes().replace("검증용".encode(), "동일값".encode(), 1)
            assert len(replacement) == info.st_size and replacement != before[0][DOCUMENT_PATH]
            target.write_bytes(replacement)
            os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns))
            assert target.stat().st_mtime_ns == info.st_mtime_ns
        elif change == "added_source":
            source = (repo / SECONDARY_PATH).read_bytes().replace(b"doc_secondary", b"doc_added").replace(
                b"blk_secondary", b"blk_added")
            (repo / "docs/exploration/added.md").write_bytes(source)
        elif change == "deleted_source":
            (repo / SECONDARY_PATH).unlink()
        elif change == "head":
            git(repo, "commit", "--allow-empty", "-qm", "External owned HEAD advance")
        elif change == "branch":
            git(repo, "branch", "other-observation-branch")
            git(repo, "symbolic-ref", "HEAD", "refs/heads/other-observation-branch")
        elif change == "index_bytes":
            git(repo, "update-index", "--skip-worktree", SECONDARY_PATH)
            assert (repo / ".git/index").read_bytes() != before[3]
        elif change == "index_identity":
            target = repo / ".git/index"
            info = target.stat()
            temporary = target.with_name("index-owned-replacement")
            temporary.write_bytes(target.read_bytes())
            temporary.chmod(info.st_mode & 0o777)
            os.replace(temporary, target)
            assert target.read_bytes() == before[3] and target.stat().st_ino != info.st_ino
        else:
            engine.storage._journal.write_bytes(engine.storage._journal.read_bytes() + b"\n")
        injected.append(disk_state(engine.storage))

    original_status = engine.storage.observation_status

    def change_after_projection(observation: Any) -> dict[str, Any]:
        result = original_status(observation)
        if change not in {"after_initial_source", "constructor_source"}:
            change_originals()
        if section == "git_error":
            raise ProjectError("git_failed", "owned auxiliary warning after an external change", 503)
        return result

    monkeypatch.setattr(engine.storage, "observation_status", change_after_projection)
    checked: list[tuple[ResourceIndex, bool]] = []
    constructed: list[ResourceIndex] = []
    original_current, original_init = ResourceIndex.is_current, ResourceIndex.__init__

    def current(index: ResourceIndex) -> bool:
        result = original_current(index)
        checked.append((index, result))
        if change == "after_initial_source" and not injected:
            assert index is previous and result is True
            change_originals()
        return result

    def construct(index: ResourceIndex, *args: Any, **kwargs: Any) -> None:
        original_init(index, *args, **kwargs)
        constructed.append(index)
        if change == "constructor_source":
            change_originals()

    monkeypatch.setattr(ResourceIndex, "is_current", current)
    monkeypatch.setattr(ResourceIndex, "__init__", construct)
    resource_id = "doc_missing" if section == "document404" else "doc_example"
    with pytest.raises(ProjectError) as failure:
        engine.document_open(resource_id)
    assert failure.value.code == "revision_conflict" and failure.value.status == 412
    assert len(injected) == 1 and disk_state(engine.storage) == injected[0]
    if change == "constructor_source":
        assert len(constructed) == 1 and constructed[0] is not previous
        assert engine._cached_index is constructed[0], "a completed constructor remains published before its I check"
        assert checked == [(previous, False), (constructed[0], False)] and projected == []
    else:
        assert constructed == [] and projected == ["catalog"]
        if change in {"same_mtime_source", "after_initial_source", "added_source", "deleted_source"}:
            assert checked == [(previous, True), (previous, False)]


@pytest.mark.parametrize("stage,code,status,partial", [
    ("catalog", "catalog_unavailable", 503, True),
    ("document", "resource_missing", 404, True),
    ("document", "target_type", 422, False),
    ("document", "resource_missing", 409, False),
    ("git_status", "git_failed", 503, True),
    ("git_status", "git_unavailable", 503, True),
    ("git_status", "git_failed", 409, False),
    ("git_status", "unexpected_git_failure", 503, False),
    ("git_pre", "git_failed", 503, False), ("git_post", "git_unavailable", 503, False),
    ("catalog", "denied", 401, False), ("catalog", "denied", 403, False),
    ("document", "denied", 403, False), ("git_status", "denied", 401, False),
    *(("catalog", code, 409, False) for code in WHOLE_ERRORS),
])
def test_open_snapshot_preserves_partial_section_errors(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
    stage: str, code: str, status: int, partial: bool,
) -> None:
    expected = engine.document_open("doc_example")
    before = disk_state(engine.storage)
    problem = ProjectError(code, "owned section or common observation failure", status)
    calls = {"catalog": 0, "document": 0, "git_status": 0, "git_state": 0}
    for selected, name, owner in (("catalog", "catalog_from_index", query_module),
                                  ("document", "document_from_index", query_module),
                                  ("git_status", "observation_status", engine.storage)):
        original = getattr(owner, name)

        def wrapped(*args: Any, _selected: str = selected, _original: Any = original) -> Any:
            calls[_selected] += 1
            if stage == _selected:
                raise problem
            return _original(*args)

        monkeypatch.setattr(owner, name, wrapped)
    original_git = engine.storage._git_state

    def git_state() -> dict[str, Any]:
        calls["git_state"] += 1
        if (stage == "git_pre" and calls["git_state"] == 1
                or stage == "git_post" and calls["git_state"] == 2):
            raise problem
        return original_git()

    monkeypatch.setattr(engine.storage, "_git_state", git_state)
    if partial:
        result = engine.document_open("doc_example")
        assert result["sections"][stage] == {"status": "error", "problem": {
            "code": code, "message": problem.message, "status": status}}
        for name in ("catalog", "document", "git_status"):
            if name != stage and not (stage == "catalog" and name == "document"):
                assert result["sections"][name] == expected["sections"][name]
        if stage == "catalog":
            assert result["sections"]["document"] == {"status": "not_requested", "reason": "catalog_failed"}
            assert calls["document"] == 0 and calls["git_status"] == 1
        assert calls["git_state"] >= 2, "a partial section skipped the final common Git proof"
    else:
        with pytest.raises(ProjectError) as failure:
            engine.document_open("doc_example")
        assert failure.value is problem
        if stage == "git_pre":
            assert calls["catalog"] == calls["document"] == calls["git_status"] == 0
        if stage == "git_post":
            assert calls["catalog"] == calls["document"] == calls["git_status"] == 1
    assert disk_state(engine.storage) == before


def test_open_snapshot_preserves_catalog_and_git_warnings(engine: MutationEngine) -> None:
    engine._index()
    path = engine.storage.repo / DOCUMENT_PATH
    saved = save_bytes(engine.storage, {DOCUMENT_PATH: path.read_bytes() + b"\n"}, "warning")
    assert saved["saved"] and not saved["committed"]
    invalid = engine.storage.repo / "docs/exploration/invalid.md"
    invalid.write_bytes("사용자 원문은 메타데이터가 없어도 보존합니다.\n".encode())
    git(engine.storage.repo, "commit", "--allow-empty", "-qm", "Preexisting external Git warning")
    expected_catalog = engine.resources(kind="doc", limit=100, offset=0)
    expected_document = engine.document("doc_example")
    expected_status = engine.storage.status()
    before = disk_state(engine.storage)
    result = engine.document_open("doc_example")
    assert value(result, "catalog") == expected_catalog
    assert value(result, "document") == expected_document
    assert value(result, "git_status") == expected_status
    assert {"path": "docs/exploration/invalid.md", "code": "invalid_document"} in value(result, "catalog")["diagnostics"]
    assert value(result, "document")["diagnostics"] == expected_document["diagnostics"]
    assert value(result, "git_status")["reconciliation_required"] is True
    assert value(result, "git_status")["pending_count"] == 1
    assert value(result, "git_status")["saved"] is True and value(result, "git_status")["committed"] is False
    assert result["generation"] == 1 and disk_state(engine.storage) == before


@pytest.mark.parametrize("case", [
    "exception", "base_exception", "expired", "copy", "foreign_storage", "foreign_thread",
    "initial_check", "final_check", "constructor", "constructor_validation",
])
def test_open_snapshot_releases_lock_after_failure(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    previous = engine._index()
    if case in {"constructor", "constructor_validation"}:
        target = engine.storage.repo / DOCUMENT_PATH
        target.write_bytes(target.read_bytes() + b"\n")
    before = disk_state(engine.storage)
    other = WorkspaceStorage(engine.storage.repo, engine.storage.state)
    if case in {"exception", "base_exception", "initial_check", "final_check", "constructor", "constructor_validation"}:
        class Cancelled(BaseException):
            pass
        problem: BaseException
        if case == "base_exception":
            problem = Cancelled("owned cancellation")
        elif case in {"initial_check", "final_check"}:
            problem = ProjectError("owned_observation_failure", "owned original observation exception", 503)
        elif case == "constructor_validation":
            problem = ValidationError.from_exception_data("Owned invalid index", [
                {"type": "missing", "loc": ("format_version",), "input": {}},
            ])
        else:
            problem = RuntimeError("owned projection or constructor failure")
        checked: list[ResourceIndex] = []
        constructed: list[ResourceIndex] = []
        projected: list[str] = []
        original_current = ResourceIndex.is_current
        original_document, original_catalog = query_module.document_from_index, query_module.catalog_from_index

        def current(index: ResourceIndex) -> bool:
            checked.append(index)
            if ((case == "initial_check" and len(checked) == 1)
                    or (case == "final_check" and len(checked) == 2)):
                raise problem
            return original_current(index)

        def catalog(*args: Any) -> Any:
            projected.append("catalog")
            return original_catalog(*args)

        def fail(*args: Any) -> Any:
            projected.append("document")
            if case in {"exception", "base_exception"}:
                raise problem
            return original_document(*args)

        monkeypatch.setattr(ResourceIndex, "is_current", current)
        monkeypatch.setattr(query_module, "catalog_from_index", catalog)
        monkeypatch.setattr(query_module, "document_from_index", fail)
        if case in {"constructor", "constructor_validation"}:
            def construct(index: ResourceIndex, *args: Any, **kwargs: Any) -> None:
                constructed.append(index)
                raise problem
            monkeypatch.setattr(ResourceIndex, "__init__", construct)
        expected_error = ProjectError if case == "constructor_validation" else type(problem)
        with pytest.raises(expected_error) as failure:
            engine.document_open("doc_example")
        if case == "constructor_validation":
            assert isinstance(failure.value, ProjectError)
            assert failure.value.code == "invalid_original" and failure.value.status == 409
            assert failure.value.__cause__ is problem
        else:
            assert failure.value is problem
        assert engine._cached_index is previous
        assert checked == [previous] * (2 if case == "final_check" else 1)
        assert len(constructed) == (1 if case.startswith("constructor") else 0)
        assert projected == ([] if case in {"initial_check", "constructor", "constructor_validation"}
                             else ["catalog", "document"])
    else:
        with ThreadPoolExecutor(max_workers=1) as pool:
            with engine.storage.read_observation() as observation:
                assert engine.storage.observation_status(observation)["generation"] == 0
                if case == "copy":
                    target, token = engine.storage, copy.copy(observation)
                elif case == "foreign_storage":
                    target, token = other, observation
                elif case == "foreign_thread":
                    future = pool.submit(engine.storage.observation_status, observation)
                    with pytest.raises(ProjectError) as failure:
                        future.result(timeout=5)
                    assert failure.value.code == "read_observation_expired" and failure.value.status == 409
                    target, token = None, None
                else:
                    target, token = None, None
                if target is not None:
                    with pytest.raises(ProjectError) as failure:
                        target.observation_status(token)
                    assert failure.value.code == "read_observation_expired" and failure.value.status == 409
            if case == "expired":
                with pytest.raises(ProjectError) as failure:
                    engine.storage.observation_status(observation)
                assert failure.value.code == "read_observation_expired" and failure.value.status == 409
    assert disk_state(engine.storage) == before
    changed = before[0][DOCUMENT_PATH] + b"\n"
    with ThreadPoolExecutor(max_workers=1) as pool:
        saved = pool.submit(save_bytes, other, {DOCUMENT_PATH: changed}, "after_failure").result(timeout=10)
    assert saved["saved"] and not saved["committed"]
    assert (engine.storage.repo / DOCUMENT_PATH).read_bytes() == changed
    assert git(engine.storage.repo, "rev-parse", "HEAD") == before[1]
    assert (engine.storage.repo / ".git/index").read_bytes() == before[3]


@pytest.mark.parametrize("case,status", [
    ("missing_session", 401), ("wrong_session", 401), ("foreign_origin", 403),
    ("cross_site", 403),
])
def test_open_snapshot_http_preserves_common_authorization(
    project_api: ProjectAPI, monkeypatch: pytest.MonkeyPatch, case: str, status: int,
) -> None:
    api = project_api
    created = api.client.post("/api/v1/projects", headers=api.local_headers(), json=api.local_payload())
    assert created.status_code == 201, created.text
    headers = api.local_headers()
    if case == "missing_session":
        headers.pop("X-GDP-Session")
    elif case == "wrong_session":
        headers["X-GDP-Session"] = "not-the-owned-session"
    elif case == "foreign_origin":
        headers["Origin"] = "https://foreign.example.invalid"
    else:
        headers["Sec-Fetch-Site"] = "cross-site"

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unauthorized request reached the combined data read")

    monkeypatch.setattr(MutationEngine, "document_open", forbidden)
    response = api.client.get(f"/api/v1/projects/{created.json()['id']}/documents/doc_missing/open", headers=headers)
    assert response.status_code == status, response.text
    assert "sections" not in response.json() and "detail" in response.json()
    assert "doc_missing" not in response.text


@pytest.mark.parametrize("case", ["missing_project", "missing_document", "block_owner", "archived", "other_project"])
def test_open_snapshot_http_distinguishes_project_and_document_missing(
    workspace_api: WorkspaceAPI, case: str,
) -> None:
    api = workspace_api
    document_id, block_id = create_document(api)
    if case == "archived":
        document = api.get(f"documents/{document_id}")
        patched = api.client.patch(api.path(f"documents/{document_id}/metadata"), headers=api.headers(),
            json={"request_id": new_id("req"), "expected_digest": document["digest"], "patch": {"status": "archived"}})
        assert patched.status_code == 200, patched.text
    api.commit_all()
    prefix, requested = f"/api/v1/projects/{api.project_id}", document_id
    if case == "missing_project":
        prefix = "/api/v1/projects/" + new_id("project")
    elif case in {"missing_document", "block_owner"}:
        requested = block_id if case == "block_owner" else new_id("doc")
    elif case == "other_project":
        created = api.client.post("/api/v1/projects", headers=api.headers(), json={
            "name": "다른 기획", "parent_path": str(api.settings.default_parent),
            "folder_name": "other-open-originals"})
        assert created.status_code == 201, created.text
        prefix = f"/api/v1/projects/{created.json()['id']}"
    before = source_files(api.repo), git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    response = api.client.get(f"{prefix}/documents/{requested}/open", headers=api.headers())
    if case == "missing_project":
        assert response.status_code == 404 and "sections" not in response.json()
    else:
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["document_id"] == requested and value(result, "git_status")["generation"] == result["generation"]
        catalog = value(result, "catalog")
        if case == "archived":
            assert value(result, "document") == api.get(f"documents/{document_id}")
            assert value(result, "document")["metadata"]["status"] == "archived"
        else:
            assert result["sections"]["document"]["status"] == "error"
            assert result["sections"]["document"]["problem"]["code"] == "resource_missing"
            assert result["sections"]["document"]["problem"]["status"] == 404
            assert [item["id"] for item in catalog["items"]] == ([] if case == "other_project" else [document_id])
        if case == "block_owner":
            owner = api.get(f"resources/{block_id}")
            assert owner["resource_id"] == document_id and owner["kind"] == "block"
    assert (source_files(api.repo), git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()) == before


@pytest.mark.parametrize("case", [
    "default", "unknown_query", "invalid_storage", "conditional",
    "dto_generation", "dto_document_id", "dto_document_error", "dto_catalog_gate", "dto_extra",
    "final_authorization", "final_context",
])
def test_open_snapshot_http_preserves_individual_endpoints(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    api = workspace_api
    document_id, _ = create_document(api)
    api.commit_all()
    individual = {}
    for name, suffix in (("catalog", "resources?kind=doc&limit=100&offset=0"),
                         ("document", f"documents/{document_id}"), ("git_status", "git/status")):
        response = api.client.get(api.path(suffix), headers=api.headers())
        assert response.status_code == 200, response.text
        individual[name] = response.json(), response.headers.get("etag")
    before = source_files(api.repo), git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    suffix = f"documents/{document_id}/open"
    first = api.client.get(api.path(suffix), headers=api.headers())
    assert first.status_code == 200, first.text
    envelope = first.json()
    assert {name: value(envelope, name) for name in individual} == {name: item[0] for name, item in individual.items()}
    assert first.headers["etag"] == '"' + json_digest(envelope) + '"'
    assert first.headers["cache-control"] == "no-store"
    assert {part.strip().lower() for part in first.headers["vary"].split(",")} == {"origin", "x-gdp-session", "cookie"}
    if case.startswith("dto_"):
        broken = copy.deepcopy(envelope)
        if case == "dto_generation":
            broken["sections"]["catalog"]["value"]["generation"] += 1
        elif case == "dto_document_id":
            broken["sections"]["document"]["value"]["metadata"]["id"] = new_id("doc")
        elif case == "dto_document_error":
            broken["sections"]["document"] = {"status": "error", "problem": {
                "code": "resource_missing", "message": "wrong partial status", "status": 409}}
        elif case == "dto_catalog_gate":
            broken["sections"]["catalog"] = {"status": "error", "problem": {
                "code": "catalog_unavailable", "message": "must prevent document projection", "status": 503}}
        else:
            broken["unexpected"] = "must remain a closed envelope"
        with pytest.raises(ValidationError):
            DocumentOpenSnapshot.model_validate(broken)
    elif case in {"final_authorization", "final_context"}:
        finished = False
        original = MutationEngine.document_open
        original_paths = ProjectStore.workspace_paths

        def complete(self: MutationEngine, resource_id: str) -> dict[str, Any]:
            nonlocal finished
            result = original(self, resource_id)
            finished = True
            return result

        def changed(self: ProjectStore, *args: Any, **kwargs: Any) -> Any:
            if finished:
                if case == "final_authorization":
                    raise ProjectError("current_access_denied", "owned permission revoked after projection", 403)
                repo, state = original_paths(self, *args, **kwargs)
                return repo, state / "different-owned-location"
            return original_paths(self, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(MutationEngine, "document_open", complete)
            patch.setattr(ProjectStore, "workspace_paths", changed)
            response = api.client.get(api.path(suffix), headers=api.headers())
        assert finished and response.status_code == (403 if case == "final_authorization" else 409), response.text
        assert "sections" not in response.json()
        assert response.json()["detail"]["code"] == ("current_access_denied" if case == "final_authorization" else "document_open_context")
    else:
        extra = {"default": "", "unknown_query": "?limit=1", "invalid_storage": "?storage=foreign",
                 "conditional": ""}[case]
        headers = api.headers()
        if case == "conditional":
            headers["If-None-Match"] = first.headers["etag"]
        response = api.client.get(api.path(suffix + extra), headers=headers)
        if case in {"unknown_query", "invalid_storage"}:
            assert response.status_code == 422 and "sections" not in response.json(), response.text
            assert response.json()["detail"]["code"] == "document_open_query"
        else:
            assert response.status_code == 200 and response.json() == envelope
            assert response.headers["etag"] == first.headers["etag"]
    for name, path in (("catalog", "resources?kind=doc&limit=100&offset=0"),
                       ("document", f"documents/{document_id}"), ("git_status", "git/status")):
        response = api.client.get(api.path(path), headers=api.headers())
        assert response.status_code == 200 and (response.json(), response.headers.get("etag")) == individual[name]
    assert (source_files(api.repo), git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()) == before
