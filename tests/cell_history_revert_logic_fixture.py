"""Small source-first typed cell evidence; no storage, provider or network."""

from __future__ import annotations

import copy
import difflib
import hashlib
from typing import Any

from gdp.cell_history_revert_contracts import CellHistoryRevertEnvelope, CellHistoryRevertPrepareInput
from gdp.cell_history_revert_logic import changes_for, materialized
from gdp.contracts import canonical_json, row_shard
from gdp.sheet_codec import parse_rows, parse_schema, pretty_json, serialize_rows
from gdp.sheet_history_contracts import SheetHistoryDetail
from gdp.sheet_history_projection import sheet_change, sheet_version

PROJECT, SHEET, ROW, COLUMN = "proj_cell_history", "sheet_cell_history", "row_one", "col_value"
HEAD, COMMIT, PARENT = "a" * 40, "c" * 40, "b" * 40
SCHEMA_PATH = f"sheets/{SHEET}/schema.json"
SHARD_PATH = f"sheets/{SHEET}/rows/{row_shard(ROW)}.jsonl"
ABSENT = object()


def schema(*, kind: str = "text", column: dict[str, Any] | None = None, **overrides: Any) -> bytes:
    selected = {"id": COLUMN, "label": "원문 값", "kind": kind, "description": "고정 선택 열",
                "nullable": True, "editable": kind != "formula"}
    if kind == "decimal":
        selected["constraints"] = {"scale": 2, "rounding": "half_even"}
    elif kind == "enum":
        selected["constraints"] = {"enum_values": ["old", "new", "current"]}
    elif kind == "ref":
        selected["constraints"] = {"ref_kind": "doc"}
    elif kind == "formula":
        selected["formula"] = {"op": "literal", "value": 1}
    selected.update(column or {})
    raw = {"format_version": 1, "id": SHEET, "title": "현재 시트 001", "module": "sample", "status": "draft",
           "description": "조건과 예외 미정 보존", "tags": [], "aliases": [], "related_ids": [],
           "columns": [selected, {"id": "col_other", "label": "다른 셀", "kind": "text",
                                  "description": "최신 값 보존", "nullable": True, "editable": True}]}
    raw.update(overrides)
    return pretty_json(raw)


def shard(value: Any = "new", other: str = "선택 밖 001", *, status: str = "draft", rows: dict[str, dict[str, Any]] | None = None) -> bytes:
    values = {"col_other": other}
    if value is not ABSENT:
        values[COLUMN] = value
    all_rows = copy.deepcopy(rows or {})
    all_rows[ROW] = {"row_id": ROW, "status": status, "values": values}
    result = serialize_rows(all_rows)
    assert result is not None
    return result


def schema_with_formula_integer(number: int) -> bytes:
    columns = parse_schema(schema()).raw["columns"]
    columns.append({"id": "col_unrelated_formula", "label": "별도 계산 열", "kind": "formula",
                    "description": "원본에서는 정밀한 정수 허용", "nullable": True, "editable": False,
                    "formula": {"op": "literal", "value": number}})
    return schema(columns=columns)


def blob(source: bytes, *, length: int = 40) -> str:
    raw = b"blob " + str(len(source)).encode() + b"\0" + source
    return (hashlib.sha1(raw) if length == 40 else hashlib.sha256(raw)).hexdigest()


def history(
    before: bytes | None = None, applied: bytes | None = None, *, before_schema: bytes | None = None,
    after_schema: bytes | None = None, parents: list[str] | None = None,
) -> SheetHistoryDetail:
    old_source, new_source = before if before is not None else shard("old"), applied if applied is not None else shard("new")
    old_schema, new_schema = before_schema or schema(), after_schema or before_schema or schema()
    old = sheet_version(SCHEMA_PATH, blob(old_schema), old_schema, {SHARD_PATH: (blob(old_source), old_source)})
    new = sheet_version(SCHEMA_PATH, blob(new_schema), new_schema, {SHARD_PATH: (blob(new_source), new_source)})
    parent_ids = parents if parents is not None else [PARENT]
    commit = {"commit_oid": COMMIT, "parent_oids": parent_ids, "author_name": "Fixture", "author_email": "fixture@example.invalid",
              "committer_name": "Fixture", "authored_at": "2026-10-15T00:00:00Z", "committed_at": "2026-10-15T00:00:00Z",
              "message": "고정 셀 값 변경\n", "subject": "고정 셀 값 변경"}
    return SheetHistoryDetail.model_validate({"project_id": PROJECT, "sheet_id": SHEET, "head_oid": HEAD,
        "commit": commit, "parent_oid": parent_ids[0] if parent_ids else None,
        **sheet_change(SHEET, old if parent_ids else None, new), "raw_diff": "raw Git fixture diff", "shallow": False})


def envelope(
    before: bytes | None = None, applied: bytes | None = None, current: bytes | None = None, *,
    current_schema: bytes | None = None, before_schema: bytes | None = None, after_schema: bytes | None = None,
    history_value: SheetHistoryDetail | None = None,
) -> CellHistoryRevertEnvelope:
    current_raw = current if current is not None else applied if applied is not None else shard("new")
    schema_raw = current_schema or after_schema or before_schema or schema()
    parsed = parse_schema(schema_raw)
    rows = parse_rows(current_raw, parsed.schema, row_shard(ROW))
    row = rows[ROW]
    selected = next(col for col in parsed.schema.columns if col.id == COLUMN)
    payload = CellHistoryRevertPrepareInput(request_id="req_cell_history", head_oid=HEAD, commit_oid=COMMIT,
        row_id=ROW, column_id=COLUMN, expected_schema_digest=parsed.digest, expected_row_digest=row.digest)
    return CellHistoryRevertEnvelope(project_id=PROJECT, sheet_id=SHEET, input=payload,
        history=history_value or history(before, applied, before_schema=before_schema, after_schema=after_schema),
        schema_path=SCHEMA_PATH, shard_path=SHARD_PATH, current_schema_source=schema_raw.decode("utf-8"),
        current_shard_source=current_raw.decode("utf-8"), schema_digest=parsed.digest, row_digest=row.digest,
        schema_source_digest=hashlib.sha256(schema_raw).hexdigest(), shard_source_digest=hashlib.sha256(current_raw).hexdigest(),
        current_cell={"present": COLUMN in row.row.values, "value": row.row.values.get(COLUMN),
                      "column_kind": selected.kind, "column_label": selected.label})


def actual(value: CellHistoryRevertEnvelope, projected: bytes | None = None) -> dict[str, Any]:
    projected = projected if projected is not None else materialized(value)[value.shard_path]
    diff = "".join(difflib.unified_diff(value.current_shard_source.splitlines(keepends=True), projected.decode().splitlines(keepends=True),
                                     fromfile=value.shard_path, tofile=value.shard_path))
    return {"change_set": changes_for(value).model_dump(mode="json", by_alias=True, exclude_unset=True), "id_map": {},
            "changed_paths": [value.shard_path], "diffs": [{"path": value.shard_path, "diff": diff}],
            "resource_ids": [value.sheet_id], "warnings": [], "generation": 1}
