"""Actual temporary Git source and pending-state snapshot preservation."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.project_diagnostics_observation import readonly_scope
from gdp.sheet_export_service import SheetExportService
from gdp.sheet_export_snapshot import SheetExportSnapshot
from gdp.storage import WorkspaceStorage

from sheet_history_fixture import originals, row_data, schema_data
from test_history_git import git

pytestmark = pytest.mark.integration


@pytest.fixture
def export_storage(tmp_path: Path) -> WorkspaceStorage:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=export-fixture", "--template=")
    git(repo, "config", "user.name", "Export Fixture")
    git(repo, "config", "user.email", "export@example.invalid")
    path, _, raw, shards = originals()
    for relative, data in {path: raw, **{p: source for p, (_, source) in shards.items()}}.items():
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    git(repo, "add", "--", "sheets")
    git(repo, "commit", "-m", "Sheet fixture")
    return WorkspaceStorage(repo, tmp_path / "state")


def export(storage: WorkspaceStorage):
    return SheetExportService(MutationEngine(storage), "proj_export").export("sheet_history", format="csv", authorize=lambda: None)


def files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()} if root.exists() else {}


def test_cold_export_preserves_all_files_and_never_enters_writable_or_git_paths(export_storage: WorkspaceStorage) -> None:
    storage = export_storage
    before = files(storage.repo)
    with patch.object(storage, "locked", side_effect=AssertionError("no lock file")), \
         patch.object(storage, "_recover", side_effect=AssertionError("no recovery")), \
         patch.object(storage, "_load", side_effect=AssertionError("no initialization")), \
         patch("gdp.history_git.subprocess.Popen", side_effect=AssertionError("no process")):
        result = export(storage)
    assert result.manifest.storage.journal == "uninitialized" and not storage.state.exists()
    assert files(storage.repo) == before


def test_saved_pending_exports_current_bytes_and_retains_queue(export_storage: WorkspaceStorage) -> None:
    storage = export_storage
    path = "sheets/sheet_history/schema.json"
    raw = storage.read_file(path)
    data = json.loads(raw)
    data["title"] = "saved pending"
    storage.save({path: json.dumps(data).encode()}, expected={path: hashlib.sha256(raw).hexdigest()},
        operation_id="op_export", request_id="req_export", idempotency_key="export-key", fingerprint="a" * 64, message="Pending sheet")
    before, private = files(storage.repo), files(storage.state)
    result = export(storage)
    assert result.manifest.storage.saved and result.manifest.storage.committed is False and result.manifest.storage.pending_count == 1
    assert "saved pending" in result.manifest.schema_source and files(storage.repo) == before and files(storage.state) == private


@pytest.mark.parametrize("fault", ["unsaved", "recovery_required", "reconciliation_required", "corrupt", "generation"])
def test_unfinished_or_corrupt_journal_is_rejected_without_recovery(export_storage: WorkspaceStorage, fault: str) -> None:
    storage = export_storage
    storage.status()
    state = json.loads(storage._journal.read_bytes())
    if fault == "corrupt":
        storage._journal.write_bytes(b"private journal error raw")
    else:
        if fault == "generation":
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
    assert problem.value.code in {"sheet_export_recovery_required", "sheet_export_storage_unavailable"}
    assert "private journal error raw" not in problem.value.message and files(storage.repo) == before and files(storage.state) == private


@pytest.mark.parametrize("fault", ["schema", "shard", "wrong_shard", "formula_stored", "unique"])
def test_invalid_selected_sheet_is_not_partially_exported(export_storage: WorkspaceStorage, fault: str) -> None:
    storage = export_storage
    schema_path = storage.repo / "sheets/sheet_history/schema.json"
    shard = next((storage.repo / "sheets/sheet_history/rows").glob("*.jsonl"))
    if fault == "schema":
        schema_path.write_bytes(b"private malformed schema")
    elif fault == "shard":
        shard.write_bytes(b"private malformed shard")
    elif fault == "wrong_shard":
        shard.rename(shard.with_name("xx.jsonl"))
    elif fault == "formula_stored":
        row = json.loads(shard.read_bytes().splitlines()[0])
        row["values"]["col_unknown_formula"] = 10
        shard.write_text(json.dumps(row) + "\n")
    else:
        data = json.loads(schema_path.read_bytes())
        data["columns"][0]["constraints"] = {"unique": True}
        schema_path.write_text(json.dumps(data))
    before = files(storage.repo)
    with pytest.raises(ProjectError, match="시트"):
        export(storage)
    assert files(storage.repo) == before


def test_broken_other_resources_do_not_block_selected_export(export_storage: WorkspaceStorage) -> None:
    storage = export_storage
    (storage.repo / "docs").mkdir()
    (storage.repo / "docs/broken.md").write_bytes(b"private malformed other document")
    assert export(storage).manifest.row_count == 2


@pytest.mark.parametrize("sheet_id", ["doc_wrong", "sheet_x/../../else", "sheet_x\\escape", "sheet_x\n"])
def test_snapshot_own_identity_boundary_rejects_paths(export_storage: WorkspaceStorage, sheet_id: str) -> None:
    with pytest.raises(ProjectError) as problem:
        SheetExportSnapshot(export_storage, sheet_id)
    assert problem.value.code == "sheet_export_invalid_source"


@pytest.mark.parametrize("change", ["schema", "add", "delete", "journal"])
def test_final_snapshot_detects_source_inventory_and_journal_races(export_storage: WorkspaceStorage, change: str) -> None:
    storage = export_storage
    snap = SheetExportSnapshot(storage, "sheet_history")
    with readonly_scope(storage, snap.budget):
        snap.read()
        if change == "schema":
            (storage.repo / "sheets/sheet_history/schema.json").write_bytes(snap.schema.source + b" ")
        elif change == "add":
            rows = storage.repo / "sheets/sheet_history/rows"
            name = next(f"{number:02x}.jsonl" for number in range(256) if not (rows / f"{number:02x}.jsonl").exists())
            (rows / name).write_bytes(b"")
        elif change == "delete":
            (storage.repo / snap.inventory[0]).unlink()
        else:
            storage.state.mkdir(mode=0o700)
            storage._journal.write_bytes(b"new journal")
            storage._journal.chmod(0o600)
        with pytest.raises(ProjectError) as problem:
            snap.final_check()
    assert problem.value.code == "sheet_export_source_changed"


@pytest.mark.parametrize("limit", ["max_file_bytes", "max_original_bytes", "max_shards", "max_columns", "max_rows", "max_stored_cells"])
def test_snapshot_limits_fail_before_any_bundle_is_published(export_storage: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    from gdp.sheet_export_snapshot import LIMITS

    value = 64 if limit.endswith("bytes") else 1
    monkeypatch.setattr("gdp.sheet_export_snapshot.LIMITS", LIMITS.model_copy(update={limit: value}))
    with pytest.raises(ProjectError) as problem:
        export(export_storage)
    assert problem.value.code == "sheet_export_budget" and problem.value.status == 413


def test_saved_pending_target_conflict_is_rejected(export_storage: WorkspaceStorage) -> None:
    storage = export_storage
    path = "sheets/sheet_history/schema.json"
    raw = storage.read_file(path)
    data = json.loads(raw)
    data["title"] = "Saved title"
    storage.save({path: json.dumps(data).encode()}, expected={path: hashlib.sha256(raw).hexdigest()},
        operation_id="op_export", request_id="req_export", idempotency_key="export-key", fingerprint="a" * 64, message="Pending sheet")
    data["title"] = "Conflicting external title"
    (storage.repo / path).write_text(json.dumps(data))
    before, private = files(storage.repo), files(storage.state)
    with pytest.raises(ProjectError) as problem:
        export(storage)
    assert problem.value.code == "sheet_export_pending_conflict"
    assert files(storage.repo) == before and files(storage.state) == private


def test_shared_journal_late_change_during_final_inventory_is_detected(export_storage: WorkspaceStorage) -> None:
    storage = export_storage
    snap = SheetExportSnapshot(storage, "sheet_history")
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
    assert problem.value.code == "sheet_export_source_changed"
