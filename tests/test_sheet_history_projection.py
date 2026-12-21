"""Pure source/typed-cell comparisons, never current workspace or Git writes."""

from __future__ import annotations

import copy
import json

import pytest

from gdp.contracts import canonical_json, row_shard
from gdp.project_config import ProjectError
from gdp.sheet_codec import parse_schema
from gdp.sheet_history_contracts import SheetHistoryVersion
from gdp.sheet_history_projection import sheet_change, sheet_version
from sheet_history_fixture import blob_oid, originals, row_data, schema_data, version


def test_source_preserves_exact_schema_and_shard_bytes_while_semantic_digests_ignore_formatting() -> None:
    path, _, source, shards = originals()
    reformatted = json.dumps(schema_data(), ensure_ascii=False, indent=4).replace("\n", "\r\n").encode() + b"\r\n"
    old = sheet_version(path, blob_oid(source), source, shards)
    new = sheet_version(path, blob_oid(reformatted), reformatted, shards)
    assert new["schema_file"]["source"].encode() == reformatted
    assert old["schema_digest"] == new["schema_digest"] and old["digest"] != new["digest"]
    result = sheet_change("sheet_history", old, new)
    assert result["source_changed"] and not any(result[key] for key in ("metadata_changes", "column_changes", "row_changes", "cell_changes"))
    assert SheetHistoryVersion.model_validate(new).schema_file.source.encode() == reformatted


def test_shard_crlf_spacing_and_no_final_lf_are_preserved_without_invented_cell_changes() -> None:
    path, oid, source, shards = originals()
    reformatted = {path: (blob_oid(raw := b"\r\n".join(json.dumps(json.loads(line), ensure_ascii=False, indent=None).encode() for line in data.splitlines())), raw)
                   for path, (_, data) in shards.items()}
    old, new = sheet_version(path, oid, source, shards), sheet_version(path, oid, source, reformatted)
    assert old["digest"] != new["digest"] and old["rows"] == new["rows"]
    assert sheet_change("sheet_history", old, new)["cell_changes"] == []
    assert all(not file["source"].endswith("\n") for file in new["shards"])


def test_one_cell_change_is_fixed_row_and_column_despite_other_rows_in_shards() -> None:
    old = version()
    new = version(rows=[row_data(hp=110), row_data("row_two", hp=200, note=None)])
    result = sheet_change("sheet_history", old, new)
    assert result["metadata_changes"] == result["column_changes"] == result["row_changes"] == []
    assert result["cell_changes"] == [{"row_id": "row_one", "column_id": "col_hp", "changes": ["value"],
        "before": {"present": True, "value": 100, "column_kind": "integer", "column_label": "체력"},
        "after": {"present": True, "value": 110, "column_kind": "integer", "column_label": "체력"}}]


def test_row_add_delete_and_archive_are_separate_from_exact_cell_value_changes() -> None:
    archived = row_data("row_one")
    archived["status"] = "archived"
    old = version()
    new = version(rows=[archived, row_data("row_three", hp=300)])
    result = sheet_change("sheet_history", old, new)
    assert [(row["row_id"], row["changes"]) for row in result["row_changes"]] == [
        ("row_one", ["status"]), ("row_three", ["added"]), ("row_two", ["removed"])]
    assert {cell["row_id"] for cell in result["cell_changes"]} == {"row_two", "row_three"}
    assert len(result["cell_changes"]) == 10
    assert all(cell["changes"] == (["added"] if cell["row_id"] == "row_three" else ["removed"]) for cell in result["cell_changes"])


def test_null_empty_leading_zero_and_decimal_scale_strings_are_not_normalized() -> None:
    before = row_data()
    after = row_data(note=None)
    after["values"].update(col_code="0001", col_rate="0.11")
    result = sheet_change("sheet_history", version(rows=[before]), version(rows=[after]))
    pairs = {cell["column_id"]: (cell["before"]["value"], cell["after"]["value"]) for cell in result["cell_changes"]}
    assert pairs == {"col_code": ("001", "0001"), "col_note": ("", None), "col_rate": ("0.10", "0.11")}
    decimal_schema = schema_data()
    decimal_schema["columns"][3]["constraints"]["scale"] = 3
    decimal_row = row_data()
    decimal_row["values"]["col_rate"] = "0.100"
    decimal = sheet_change("sheet_history", version(rows=[row_data()]), version(decimal_schema, [decimal_row]))
    assert decimal["cell_changes"][0]["column_id"] == "col_rate" and decimal["cell_changes"][0]["changes"] == ["value"]
    assert decimal["cell_changes"][0]["after"]["value"] == "0.100"


def test_boolean_and_integer_are_different_even_when_python_equality_says_true_equals_one() -> None:
    old_schema, new_schema = schema_data(), schema_data()
    new_schema["columns"][1]["kind"] = "boolean"
    old_row, new_row = row_data(hp=1), row_data(hp=1)
    new_row["values"]["col_hp"] = True
    result = sheet_change("sheet_history", version(old_schema, [old_row]), version(new_schema, [new_row]))
    assert result["cell_changes"][0]["changes"] == ["value", "type"]
    assert type(result["cell_changes"][0]["before"]["value"]) is int
    assert type(result["cell_changes"][0]["after"]["value"]) is bool
    assert result["column_changes"][0]["changes"] == ["definition", "kind"]


def test_label_title_and_column_order_changes_do_not_create_value_changes() -> None:
    changed = schema_data()
    changed["title"] = "새 표시 제목"
    changed["columns"][1]["label"] = "생명력"
    changed["columns"] = list(reversed(changed["columns"]))
    result = sheet_change("sheet_history", version(), version(changed))
    assert [item["field"] for item in result["metadata_changes"]] == ["title"]
    assert result["row_changes"] == result["cell_changes"] == []
    changes = {item["column_id"]: item["changes"] for item in result["column_changes"]}
    assert changes["col_hp"] == ["definition", "reordered"]
    assert "col_note" not in changes  # Center rank remains unchanged.


def test_inserting_a_column_does_not_falsely_reorder_common_columns_and_missing_is_not_null() -> None:
    changed = schema_data()
    changed["columns"].insert(0, {"id": "col_extra", "label": "새 값", "kind": "text", "description": "추가", "nullable": True, "editable": True})
    rows = [row_data(), row_data("row_two", hp=200, note=None)]
    for row in rows:
        row["values"]["col_extra"] = None
    result = sheet_change("sheet_history", version(), version(changed, rows))
    assert [(column["column_id"], column["changes"]) for column in result["column_changes"]] == [("col_extra", ["added"])]
    assert len(result["cell_changes"]) == 2
    for cell in result["cell_changes"]:
        assert cell["before"] == {"present": False, "value": None, "column_kind": None, "column_label": None}
        assert cell["after"]["present"] and cell["after"]["value"] is None and cell["changes"] == ["added"]


def test_formula_ast_change_is_only_a_column_definition_without_evaluation_or_stored_output() -> None:
    schema = schema_data()
    schema["columns"].append({"id": "col_formula", "label": "계산", "kind": "formula", "description": "원문 AST", "nullable": True,
        "editable": False, "formula": {"op": "literal", "value": 10}})
    changed = copy.deepcopy(schema)
    changed["columns"][-1]["formula"]["value"] = 20
    result = sheet_change("sheet_history", version(schema), version(changed))
    assert result["cell_changes"] == result["row_changes"] == []
    assert [(column["column_id"], column["changes"]) for column in result["column_changes"]] == [("col_formula", ["definition"])]


@pytest.mark.parametrize("value", [9007199254740992, -9007199254740992, 123456789012345678901234567890])
@pytest.mark.parametrize("nested", [False, True])
def test_valid_original_large_formula_integer_is_explicit_unsupported_history_without_modification(value: int, nested: bool) -> None:
    schema = schema_data()
    formula = {"op": "literal", "value": value}
    if nested:
        formula = {"op": "add", "args": [{"op": "literal", "value": 1}, formula]}
    schema["columns"].append({"id": "col_large_formula", "label": "정밀 AST", "kind": "formula", "description": "원본은 유효함",
        "nullable": True, "editable": False, "formula": formula})
    arguments = originals(schema)
    before = copy.deepcopy(arguments)
    # Do not weaken or mislabel the existing source codec: only this history
    # display surface imposes the exact JSON number support boundary.
    assert parse_schema(arguments[2]).schema.columns[-1].kind == "formula"
    with pytest.raises(ProjectError) as error:
        sheet_version(*arguments)
    assert error.value.code == "sheet_history_unsupported_number" and error.value.status == 422
    assert "지원 범위" in error.value.message and arguments == before


@pytest.mark.parametrize("value", [9007199254740991, -9007199254740991, 0])
def test_safe_formula_integer_boundary_is_preserved_exactly(value: int) -> None:
    schema = schema_data()
    schema["columns"].append({"id": "col_safe_formula", "label": "정확 AST", "kind": "formula", "description": "표시 가능 경계",
        "nullable": True, "editable": False, "formula": {"op": "literal", "value": value}})
    result = version(schema)
    assert result["columns"][-1]["definition"]["formula"]["value"] == value


def test_history_number_support_guard_also_covers_raw_constraints_without_changing_the_codec() -> None:
    schema = schema_data()
    schema["columns"][1]["constraints"] = {"maximum": 9007199254740992}
    with pytest.raises(ProjectError) as error:
        version(schema)
    assert error.value.code == "sheet_history_unsupported_number" and error.value.status == 422


def test_stored_column_to_formula_is_removed_cell_with_type_change_not_a_derived_value() -> None:
    schema = schema_data()
    schema["columns"][1].update(kind="formula", editable=False, formula={"op": "literal", "value": 110})
    row = row_data()
    del row["values"]["col_hp"]
    result = sheet_change("sheet_history", version(rows=[row_data()]), version(schema, [row]))
    assert result["cell_changes"][0]["changes"] == ["removed", "type"]
    assert result["cell_changes"][0]["after"] == {"present": False, "value": None, "column_kind": "formula", "column_label": "체력"}


def test_complete_sheet_addition_and_removal_include_originals_and_all_stored_cells() -> None:
    existing = version()
    for old, new, flag in ((None, existing, "added"), (existing, None, "removed")):
        result = sheet_change("sheet_history", old, new)
        assert result["source_changed"] and result["path_changed"]
        assert len(result["cell_changes"]) == 10 and len(result["row_changes"]) == 2 and len(result["column_changes"]) == 5
        assert all(cell["changes"] == [flag] for cell in result["cell_changes"])


@pytest.mark.parametrize("sha256", [False, True])
def test_real_blob_proof_supports_sha1_and_sha256_repositories(sha256: bool) -> None:
    path, _, source, shards = originals()
    rewritten = {path: (blob_oid(raw, sha256=sha256), raw) for path, (_, raw) in shards.items()}
    result = sheet_version(path, blob_oid(source, sha256=sha256), source, rewritten)
    assert len(result["schema_file"]["blob_oid"]) == (64 if sha256 else 40)


@pytest.mark.parametrize("fault", ["folder", "path_escape", "duplicate_key", "invalid_utf8", "blob", "wrong_shard", "missing_cell", "float", "unsafe_integer", "blank_line", "duplicate_row", "unknown_column", "formula_output"])
def test_invalid_historical_source_is_rejected_without_repair_or_coercion(fault: str) -> None:
    path, _, source, shards = originals(rows=[row_data()])
    shard_path = next(iter(shards))
    raw = shards[shard_path][1]
    if fault == "folder":
        path = "sheets/sheet_renamed/schema.json"
    elif fault == "path_escape":
        path = "sheets/../schema.json"
    elif fault == "duplicate_key":
        source = source.replace(b'"format_version": 1', b'"format_version": 1, "format_version": 1')
    elif fault == "invalid_utf8":
        source += b"\xff"
    elif fault == "blob":
        with pytest.raises(ProjectError) as error:
            sheet_version(path, "f" * 40, source, shards)
        assert error.value.status == 422
        return
    elif fault == "wrong_shard":
        wrong = "00" if row_shard("row_one") != "00" else "01"
        shards = {f"sheets/sheet_history/rows/{wrong}.jsonl": (blob_oid(raw), raw)}
    elif fault in {"missing_cell", "float", "unsafe_integer", "unknown_column", "formula_output"}:
        row = row_data()
        if fault == "missing_cell":
            del row["values"]["col_note"]
        elif fault == "unknown_column":
            row["values"]["col_unknown"] = "injected"
        elif fault == "formula_output":
            schema = schema_data()
            schema["columns"][1].update(kind="formula", editable=False, formula={"op": "literal", "value": 2})
            source = canonical_json(schema)
        else:
            row["values"]["col_hp"] = 1.5 if fault == "float" else 9007199254740992
        raw = canonical_json(row) + b"\n"
        shards[shard_path] = (blob_oid(raw), raw)
    else:
        raw = raw + (b"\n" if fault == "blank_line" else raw)
        shards[shard_path] = (blob_oid(raw), raw)
    with pytest.raises(ProjectError) as error:
        sheet_version(path, blob_oid(source), source, shards)
    assert error.value.status in {409, 422}


def test_unique_column_rejects_duplicates_across_shards_but_allows_nullable_nulls() -> None:
    schema = schema_data()
    schema["columns"][0]["constraints"] = {"unique": True}
    with pytest.raises(ProjectError) as error:
        version(schema)
    assert error.value.code == "sheet_history_invalid_sheet"
    schema["columns"][0]["nullable"] = True
    rows = [row_data(), row_data("row_two")]
    for row in rows:
        row["values"]["col_code"] = None
    assert len(version(schema, rows)["rows"]) == 2


@pytest.mark.parametrize("budget", ["schema", "shard", "version", "shards", "columns", "rows", "cells", "cell_changes"])
def test_projection_budgets_fail_explicitly_instead_of_returning_partial_history(monkeypatch: pytest.MonkeyPatch, budget: str) -> None:
    import gdp.sheet_history_projection as projection
    names = {"schema": "MAX_SCHEMA_BYTES", "shard": "MAX_SHARD_BYTES", "version": "MAX_VERSION_BYTES", "shards": "MAX_SHARDS",
             "columns": "MAX_COLUMNS", "rows": "MAX_ROWS", "cells": "MAX_CELLS", "cell_changes": "MAX_CELL_CHANGES"}
    if budget == "cell_changes":
        old, new = version(), version(rows=[row_data(hp=110), row_data("row_two", hp=210, note=None)])
        monkeypatch.setattr(projection, names[budget], 1)
        with pytest.raises(ProjectError) as error:
            sheet_change("sheet_history", old, new)
    else:
        monkeypatch.setattr(projection, names[budget], 1)
        with pytest.raises(ProjectError) as error:
            version()
    assert error.value.status == 413 and error.value.code == "sheet_history_budget"
