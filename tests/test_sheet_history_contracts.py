"""Closed Git-only sheet history contracts and complete raw-source proofs."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from gdp.sheet_history_contracts import (
    SHEET_HISTORY_SCHEMAS, SheetHistoryCellSide, SheetHistoryDetail,
    SheetHistoryList, SheetHistoryVersion,
)
from sheet_history_fixture import detail, listing, version

ROOT = Path(__file__).resolve().parents[1]


def test_complete_detail_proves_exact_raw_files_and_typed_selected_cell() -> None:
    result = SheetHistoryDetail.model_validate(detail())
    assert result.coverage == "complete_selected_sheet"
    assert result.before is not None and result.after is not None
    assert result.after.metadata["title"] == "가상 전투 수치" and len(result.after.rows) == 2
    assert [(cell.row_id, cell.column_id, cell.before.value, cell.after.value) for cell in result.cell_changes] == [("row_one", "col_hp", 100, 110)]
    assert result.after.schema_file.source.encode("utf-8").endswith(b"\n")
    assert result.exclusions == ["formula_results", "media_contents", "restore", "uncommitted_changes", "other_sheet_row_column_validation", "reference_resolution"]
    assert result.limits.max_stored_cells == 20000 and result.limits.max_projected_stored_cells == 40000


def test_root_comparison_and_unborn_list_do_not_invent_before_values_or_commits() -> None:
    root = SheetHistoryDetail.model_validate(detail(root=True))
    assert root.before is None and root.parent_oid is None
    assert len(root.cell_changes) == 10 and all(not cell.before.present for cell in root.cell_changes)
    empty = SheetHistoryList.model_validate(listing(unborn=True))
    assert empty.head_oid is None and not empty.items and not empty.has_more


def test_exported_sheet_history_schemas_and_examples_are_current_closed_contracts() -> None:
    for name, model in SHEET_HISTORY_SCHEMAS.items():
        stored = json.loads((ROOT / "schemas" / f"{name}.schema.json").read_bytes())
        assert stored.pop("$schema") == "https://json-schema.org/draft/2020-12/schema"
        assert stored == model.model_json_schema()
        Draft202012Validator.check_schema(stored)
        assert stored["additionalProperties"] is False
    # The compact public examples deliberately contain no source or secrets.
    sample = ROOT / "examples/sheet-history/unborn-list.json"
    raw = json.loads(sample.read_bytes())
    SheetHistoryList.model_validate(raw)
    Draft202012Validator(SheetHistoryList.model_json_schema()).validate(raw)


@pytest.mark.parametrize("field", ["change_set", "operations", "restore", "checkout", "provider", "current_source", "permission", "raw_path"])
def test_history_detail_does_not_accept_added_write_or_current_original_authority(field: str) -> None:
    value = detail()
    value[field] = "not part of a Git read contract"
    with pytest.raises(ValidationError):
        SheetHistoryDetail.model_validate(value)


@pytest.mark.parametrize("damage", ["raw_schema", "raw_shard", "blob", "source_digest", "schema_digest", "manifest", "metadata", "column", "column_digest", "column_position", "row_digest", "row_value", "duplicate_row", "duplicate_shard", "missing_shard", "wrong_owner", "path", "shard_order"])
def test_version_refuses_forged_or_incomplete_source_projection(damage: str) -> None:
    value = version()
    if damage == "raw_schema":
        value["schema_file"]["source"] += "\n"
    elif damage == "raw_shard":
        value["shards"][0]["source"] += "\n"
    elif damage == "blob":
        value["schema_file"]["blob_oid"] = "f" * 40
    elif damage == "source_digest":
        value["schema_file"]["digest"] = "f" * 64
    elif damage in {"schema_digest", "manifest"}:
        value["schema_digest" if damage == "schema_digest" else "digest"] = "f" * 64
    elif damage == "metadata":
        value["metadata"]["title"] = "forged display"
    elif damage == "column":
        value["columns"][0]["definition"]["label"] = "forged label"
    elif damage == "column_digest":
        value["columns"][0]["digest"] = "f" * 64
    elif damage == "column_position":
        value["columns"][0]["position"] = 3
    elif damage == "row_digest":
        value["rows"][0]["digest"] = "f" * 64
    elif damage == "row_value":
        value["rows"][0]["values"]["col_hp"] = 999
    elif damage == "duplicate_row":
        value["rows"].append(copy.deepcopy(value["rows"][0]))
    elif damage == "duplicate_shard":
        value["shards"].append(copy.deepcopy(value["shards"][0]))
    elif damage == "missing_shard":
        value["shards"].pop()
    elif damage == "wrong_owner":
        value["sheet_id"] = "sheet_other"
    elif damage == "path":
        value["path"] = "sheets/../schema.json"
    else:
        value["shards"] = list(reversed(value["shards"]))
    with pytest.raises(ValidationError):
        SheetHistoryVersion.model_validate(value)


@pytest.mark.parametrize("damage", ["project", "sheet", "parent", "root_before", "coverage", "source_changed", "path_changed", "omit_cell", "extra_cell", "cell_value", "cell_type", "cell_presence", "cell_flags", "row_status", "column", "metadata", "raw_diff", "limits", "exclusions"])
def test_detail_requires_exact_complete_semantic_comparison(damage: str) -> None:
    value = detail()
    if damage == "project":
        value["project_id"] = "doc_wrong"
    elif damage == "sheet":
        value["sheet_id"] = "sheet_other"
    elif damage == "parent":
        value["parent_oid"] = "f" * 40
    elif damage == "root_before":
        value["commit"]["parent_oids"] = []
        value["parent_oid"] = None
    elif damage == "coverage":
        value["coverage"] = "partial_without_warning"
    elif damage in {"source_changed", "path_changed"}:
        value[damage] = not value[damage]
    elif damage == "omit_cell":
        value["cell_changes"] = []
    elif damage == "extra_cell":
        value["cell_changes"].append(copy.deepcopy(value["cell_changes"][0]))
    elif damage == "cell_value":
        value["cell_changes"][0]["before"]["value"] = 99
    elif damage == "cell_type":
        value["cell_changes"][0]["before"]["value"] = True
    elif damage == "cell_presence":
        value["cell_changes"][0]["before"]["present"] = False
    elif damage == "cell_flags":
        value["cell_changes"][0]["changes"] = ["added"]
    elif damage == "row_status":
        row = copy.deepcopy(value["before"]["rows"][0])
        value["row_changes"] = [{"row_id": row["row_id"], "before": row, "after": row, "changes": ["status"]}]
    elif damage == "column":
        column = copy.deepcopy(value["before"]["columns"][0])
        value["column_changes"] = [{"column_id": column["column_id"], "before": column, "after": column, "changes": ["definition"]}]
    elif damage == "metadata":
        value["metadata_changes"] = [{"field": "title", "before_present": True, "after_present": True, "before": "fake", "after": "fake"}]
    elif damage == "raw_diff":
        value["raw_diff"] = "한" * 349526
    elif damage == "limits":
        value["limits"] = {"max_rows": 999999}
    else:
        value["exclusions"] = []
    with pytest.raises(ValidationError):
        SheetHistoryDetail.model_validate(value)


@pytest.mark.parametrize("damage", ["project", "sheet", "pin", "duplicate", "scan", "cursor", "has_more", "foreign_path", "unborn", "limits", "exclusions", "offset"])
def test_list_binds_fixed_owner_scan_continuation_and_explicit_scope(damage: str) -> None:
    value = listing()
    if damage == "project":
        value["project_id"] = "row_wrong"
    elif damage == "sheet":
        value["sheet_id"] = "doc_wrong"
    elif damage == "pin":
        value["head_oid"] = "1234"
    elif damage == "duplicate":
        value["items"] *= 2
        value["scanned_commits"] = 2
    elif damage == "scan":
        value["scanned_commits"] = 0
    elif damage == "cursor":
        value.update(has_more=True, next_offset=100)
    elif damage == "has_more":
        value["has_more"] = True
    elif damage == "foreign_path":
        value["items"][0]["after_path"] = "sheets/sheet_other/schema.json"
    elif damage == "unborn":
        value["head_oid"] = None
    elif damage == "limits":
        value["limits"] = {"request_timeout_seconds": 1000}
    elif damage == "exclusions":
        value["exclusions"] = []
    else:
        value["offset"] = -1
    with pytest.raises(ValidationError):
        SheetHistoryList.model_validate(value)


@pytest.mark.parametrize("side", [
    {"present": False, "value": 1, "column_kind": "integer", "column_label": "정수"},
    {"present": True, "value": 1, "column_kind": "formula", "column_label": "계산"},
    {"present": True, "value": 1, "column_kind": None, "column_label": None},
    {"present": True, "value": True, "column_kind": "integer", "column_label": "정수"},
    {"present": True, "value": 1, "column_kind": "boolean", "column_label": "bool"},
    {"present": True, "value": 0.1, "column_kind": "decimal", "column_label": "소수"},
    {"present": True, "value": 9007199254740992, "column_kind": "integer", "column_label": "정수"},
])
def test_cell_side_never_coerces_absent_formula_float_boolean_or_unsafe_integer(side: dict) -> None:
    with pytest.raises(ValidationError):
        SheetHistoryCellSide.model_validate(side)
