"""Actual temporary Git/catalog/journal snapshots with no publication effects."""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from gdp.document_export_service import DocumentExportService
from gdp.document_export_snapshot import DocumentExportSnapshot
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.project_diagnostics_observation import readonly_scope
from gdp.storage import WorkspaceStorage

from test_history_git import history_workspace as history_workspace
from test_history_projection import source

pytestmark = pytest.mark.integration


def export(storage: WorkspaceStorage, document_id: str = "doc_one"):
    return DocumentExportService(MutationEngine(storage), "proj_export").export(document_id, authorize=lambda: None)


def files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()} if root.exists() else {}


@pytest.mark.parametrize("ending", ["lf", "bom_crlf", "mixed_no_final_lf"])
def test_exact_original_bytes_keep_unsupported_markdown_media_and_sheet_refs(history_workspace: WorkspaceStorage, ending: str) -> None:
    raw = source(blocks=[], raw=':::future-widget{#blk_future x="unknown"}\nraw <tag> & data\n:::\n'
        ':::gd-media{#blk_media asset="asset_unresolved"}\n:::go\n:::\n'
        ':::gd-sheet{#blk_sheet sheet="sheet_unresolved"}\n:::\n')
    if ending == "bom_crlf":
        raw = b"\xef\xbb\xbf" + raw.replace(b"\n", b"\r\n")
    elif ending == "mixed_no_final_lf":
        raw = raw.replace(b"\n", b"\r\n", 2).rstrip(b"\n")
    (history_workspace.repo / "docs/sample/a.md").write_bytes(raw)
    before = files(history_workspace.repo)
    with patch.object(history_workspace, "locked", side_effect=AssertionError("no lock file")), \
         patch.object(history_workspace, "_recover", side_effect=AssertionError("no recovery")), \
         patch.object(history_workspace, "_load", side_effect=AssertionError("no initialization")), \
         patch("gdp.history_git.subprocess.Popen", side_effect=AssertionError("no process")):
        result = export(history_workspace)
    assert result.body == raw and result.info.sha256 == hashlib.sha256(raw).hexdigest() and result.info.size_bytes == len(raw)
    assert result.info.storage_state == "uninitialized" and not history_workspace.state.exists()
    assert files(history_workspace.repo) == before


def test_normal_eight_mib_document_is_not_reduced_to_history_review_limit(history_workspace: WorkspaceStorage) -> None:
    base = source(blocks=[])
    raw = base + b"x" * (8 * 1024 * 1024 - len(base))
    (history_workspace.repo / "docs/sample/a.md").write_bytes(raw)
    assert export(history_workspace).body == raw


def test_saved_pending_uses_current_raw_and_preserves_queue(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    path = "docs/sample/a.md"
    old = storage.read_file(path)
    raw = source(title="Saved pending title")
    storage.save({path: raw}, expected={path: hashlib.sha256(old).hexdigest()}, operation_id="op_export",
        request_id="req_export", idempotency_key="export-key", fingerprint="a" * 64, message="Pending document")
    before, private = files(storage.repo), files(storage.state)
    result = export(storage)
    assert result.body == raw and result.info.storage_state == "saved_pending"
    assert files(storage.repo) == before and files(storage.state) == private
    (storage.repo / path).write_bytes(source(title="External conflict"))
    with pytest.raises(ProjectError) as problem:
        export(storage)
    assert problem.value.code == "document_export_pending_conflict"


@pytest.mark.parametrize("fault", ["corrupt", "unsaved", "recovery_required", "reconciliation_required", "counter"])
def test_interrupted_or_bad_journal_is_not_recovered(history_workspace: WorkspaceStorage, fault: str) -> None:
    storage = history_workspace
    storage.status()
    state = json.loads(storage._journal.read_bytes())
    if fault == "corrupt":
        storage._journal.write_bytes(b"private raw journal error")
    else:
        if fault == "counter":
            state["generation"] = 2 ** 60
        elif fault == "unsaved":
            state["pending"] = [{"operation_id": "op_one", "request_id": "req_one", "key": "key", "fingerprint": "a" * 64,
                "generation": 0, "saved": False, "message": "Pending", "files": {}, "expected": {}}]
        else:
            state["problem"] = fault
        storage._journal.write_text(json.dumps(state))
    before, private = files(storage.repo), files(storage.state)
    with pytest.raises(ProjectError) as problem:
        export(storage)
    assert problem.value.code in {"document_export_storage_unavailable", "document_export_recovery_required"}
    assert "private raw" not in problem.value.message and files(storage.repo) == before and files(storage.state) == private


@pytest.mark.parametrize("invalid", [b"plain Markdown without metadata", b"\xff invalid UTF-8", b"---\nid: doc_one\n---\ninvalid metadata"])
def test_invalid_metadata_is_not_a_resource_owner_and_other_valid_document_stays_available(history_workspace: WorkspaceStorage, invalid: bytes) -> None:
    storage = history_workspace
    (storage.repo / "docs/sample/a.md").write_bytes(invalid)
    assert export(storage, "doc_two").info.document_id == "doc_two"
    with pytest.raises(ProjectError) as problem:
        export(storage)
    assert problem.value.status == 404


def test_duplicate_valid_document_id_is_ambiguous(history_workspace: WorkspaceStorage) -> None:
    (history_workspace.repo / "docs/sample/b.md").write_bytes(source(blocks=[]))
    with pytest.raises(ProjectError) as problem:
        export(history_workspace)
    assert problem.value.code == "document_export_duplicate_id" and problem.value.status == 409


def test_unrelated_duplicate_document_id_does_not_invalidate_selected_owner(history_workspace: WorkspaceStorage) -> None:
    (history_workspace.repo / "docs/sample/c.md").write_bytes(source("doc_two", blocks=[]))
    assert export(history_workspace).info.document_id == "doc_one"


@pytest.mark.parametrize("document_id", ["sheet_wrong", "doc_x/../../private", "doc_x\\private", "doc_x\n"])
def test_snapshot_own_identity_boundary_rejects_caller_paths(history_workspace: WorkspaceStorage, document_id: str) -> None:
    with pytest.raises(ProjectError) as problem:
        DocumentExportSnapshot(history_workspace, document_id)
    assert problem.value.code == "document_export_invalid_source"


@pytest.mark.parametrize("change", ["body", "add", "delete", "rename", "journal"])
def test_final_catalog_and_journal_check_rejects_races(history_workspace: WorkspaceStorage, change: str) -> None:
    storage = history_workspace
    snap = DocumentExportSnapshot(storage, "doc_one")
    with readonly_scope(storage, snap.budget):
        snap.read()
        target = storage.repo / "docs/sample/a.md"
        if change == "body":
            target.write_bytes(snap.body + b" ")
        elif change == "add":
            target.with_name("new.md").write_bytes(source("doc_new", blocks=[]))
        elif change == "delete":
            target.unlink()
        elif change == "rename":
            target.rename(target.with_name("moved.md"))
        else:
            storage.state.mkdir(mode=0o700)
            storage._journal.write_bytes(b"new journal")
            storage._journal.chmod(0o600)
        with pytest.raises(ProjectError) as problem:
            snap.final_check()
    assert problem.value.code == "document_export_source_changed"


@pytest.mark.parametrize("limit", ["MAX_FILE_BYTES", "MAX_CATALOG_BYTES", "MAX_PATHS"])
def test_incomplete_catalog_budget_never_reports_a_complete_lookup(history_workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    monkeypatch.setattr("gdp.document_export_snapshot." + limit, 1)
    with pytest.raises(ProjectError) as problem:
        export(history_workspace)
    assert problem.value.code == "document_export_budget" and problem.value.status == 413


def test_catalog_io_failure_and_expired_deadline_do_not_become_not_found(history_workspace: WorkspaceStorage) -> None:
    with patch("gdp.document_export_snapshot.os.scandir", side_effect=PermissionError("private error")):
        with pytest.raises(ProjectError) as problem:
            export(history_workspace)
    assert problem.value.code == "document_export_invalid_source" and "private error" not in problem.value.message
    snap = DocumentExportSnapshot(history_workspace, "doc_one")
    snap.budget.deadline = time.monotonic() - 1
    with pytest.raises(ProjectError) as problem:
        snap.read()
    assert problem.value.code == "document_export_budget"


def test_journal_change_during_final_catalog_verification_is_detected(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    snap = DocumentExportSnapshot(storage, "doc_one")
    with readonly_scope(storage, snap.budget):
        snap.read()
        inventory = snap._inventory

        def changed_inventory():
            value = inventory()
            storage.state.mkdir(mode=0o700)
            storage._journal.write_bytes(b"late journal")
            storage._journal.chmod(0o600)
            return value

        with patch.object(snap, "_inventory", changed_inventory), pytest.raises(ProjectError) as problem:
            snap.final_check()
    assert problem.value.code == "document_export_source_changed"


def test_expired_budget_with_missing_catalog_is_explicit_before_not_found(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    (storage.repo / "docs").rename(storage.repo / "preserved-docs")
    snap = DocumentExportSnapshot(storage, "doc_one")
    snap.budget.deadline = time.monotonic() - 1
    with pytest.raises(ProjectError) as problem:
        snap.read()
    assert problem.value.code == "document_export_budget" and problem.value.status == 413
