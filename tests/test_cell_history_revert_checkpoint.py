"""Two immutable sheet originals, legacy checkpoint plans and the read-only scope."""

from __future__ import annotations

import pytest

from cell_history_revert_fixture import SCHEMA_PATH, SHEET, cell_case, snapshot
from gdp.cell_history_revert_checkpoint import readonly_batch, source_files, validate_checkpoint_plan
from gdp.project_config import ProjectError
from test_mutation import git

pytestmark = pytest.mark.integration


def legacy_plan(case):
    """The plan shape stored by the earlier checkpoint flow (read compatibility)."""
    storage = case.engine.storage
    state = storage._load()
    head = git(storage.repo, "rev-parse", "HEAD")
    return {"initial_head_oid": head, "sheet_id": SHEET, "files": source_files(SHEET, case.sources),
            "baseline": dict(state["baseline"]), "generation": state["generation"], "pending": []}


def test_legacy_checkpoint_plan_still_binds_both_files_without_any_write(cell_case):
    before = snapshot(cell_case)
    value = legacy_plan(cell_case)
    validate_checkpoint_plan(value, expected_head_oid=value["initial_head_oid"], sheet_id=SHEET, sources=cell_case.sources)
    assert len(value["files"]) == 2
    for path in cell_case.sources:
        changed = {**cell_case.sources, path: cell_case.sources[path] + b" "}
        with pytest.raises(ProjectError):
            validate_checkpoint_plan(value, expected_head_oid=value["initial_head_oid"], sheet_id=SHEET, sources=changed)
    assert snapshot(cell_case) == before


def test_sheet_source_budget_rejects_oversized_schema(cell_case):
    sources = {**cell_case.sources, SCHEMA_PATH: b" " * 262145}
    before = snapshot(cell_case)
    with pytest.raises(ProjectError) as error:
        source_files(SHEET, sources)
    assert error.value.status == 413 and snapshot(cell_case) == before


def test_cell_read_scope_restores_document_ceiling_and_no_recovery_context(cell_case):
    storage = cell_case.engine.storage
    assert not getattr(storage._read_context, "readonly", False)
    with pytest.raises(RuntimeError):
        with readonly_batch(storage):
            assert storage._read_context.document_limit == 16 * 1024 * 1024
            raise RuntimeError("scoped early exit")
    assert not getattr(storage._read_context, "readonly", False)
    assert not hasattr(storage._read_context, "document_limit")
