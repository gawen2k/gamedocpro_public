"""Explicit positional conversions and server-owned common mutations.

Ordinary text never acquires the GameDocPro transport escape rules. All rows are
validated before any mutation can be published; samples are presentation only.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from gdp.contracts import Column, ColumnConstraints, SheetSchema, canonical_json, json_digest, validate_cell
from gdp.project_config import ProjectError
from gdp.sheet_codec import parse_schema
from gdp.sheet_export_bundle import encode_scalar
from gdp.sheet_import_codec import ParsedImport
from gdp.sheet_import_contracts import SheetImportColumnMap, SheetImportIssue, SheetImportPrepareInput, SheetImportPreview

_INTEGER = re.compile(r"(?:0|-[1-9][0-9]*|[1-9][0-9]*)\Z")


def prepare_fingerprint(project_id: str, payload: SheetImportPrepareInput) -> str:
    return json_digest({"action": "sheet_import", "project_id": project_id, "storage_mode": "local",
                        "input": payload.model_dump(mode="json")})


def scalar(raw: str, column: Column, mapping: SheetImportColumnMap, *, own: bool = False) -> Any:
    if own:
        if raw == "\\N":
            value = None
        elif column.kind == "boolean":
            if raw not in {"true", "false"}:
                raise ValueError("boolean")
            value = raw == "true"
        elif column.kind == "integer":
            text = raw[1:] if raw.startswith("'") else raw
            if not _INTEGER.fullmatch(text):
                raise ValueError("integer")
            value = int(text)
        else:
            if not raw.startswith("'"):
                raise ValueError("text transport")
            value = raw[1:]
        if encode_scalar(value, column.kind) != raw:
            raise ValueError("noncanonical transport")
    elif mapping.null_token is not None and raw == mapping.null_token:
        value = None
    elif column.kind == "integer":
        if len(raw) > 17 or not _INTEGER.fullmatch(raw):
            raise ValueError("integer")
        value = int(raw)
    elif column.kind == "boolean":
        if raw not in {"true", "false"}:
            raise ValueError("boolean")
        value = raw == "true"
    else:
        value = raw
    validate_cell(column, value)
    return value


def _sample(value: Any) -> tuple[Any, bool]:
    if isinstance(value, str) and len(value) > 256:
        return value[:256], True
    return value, False


@dataclass
class ImportPlan:
    sheet_id: str | None
    title: str = ""
    changes: dict[str, Any] | None = None
    errors: list[SheetImportIssue] = field(default_factory=list)
    error_count: int = 0
    cells: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=lambda: {"source_rows": 0, "source_columns": 0,
        "inserted_rows": 0, "changed_rows": 0, "changed_cells": 0, "unchanged_rows": 0, "error_count": 0})
    mapped: list[str] = field(default_factory=list)

    def issue(self, code: Any, row: int | None = None, column: int | None = None) -> None:
        self.error_count += 1
        if len(self.errors) < 100:
            self.errors.append(SheetImportIssue(code=code, row_number=row, column_position=column))

    def sample(self, line: int, row_id: str, column_id: str, before: Any, after: Any, present: bool) -> None:
        if len(self.cells) < 50:
            old, a = _sample(before)
            new, b = _sample(after)
            self.cells.append({"row_number": line, "row_id": row_id, "column_id": column_id,
                "before_present": present, "before": old, "after": new, "truncated": a or b})

    def preview(self, binding: dict[str, Any], read_digest: str, head_oid: str | None) -> SheetImportPreview:
        self.counts["error_count"] = self.error_count
        raw = {"counts": self.counts, "errors": [e.model_dump(mode="json") for e in self.errors],
            "errors_truncated": self.error_count > len(self.errors), "cells": self.cells,
            "cells_truncated": self.counts["changed_cells"] > len(self.cells),
            "mapped_column_ids": self.mapped, "read_digest": read_digest, "head_oid": head_oid}
        return SheetImportPreview.model_validate({**raw, "digest": json_digest({"binding": binding, "review": raw})})


def build_plan(payload: SheetImportPrepareInput, parsed: ParsedImport, index: Any,
               issued: dict[str, Any], *, request_id: str, validate_references: bool = True) -> ImportPlan:
    result = ImportPlan(payload.target_sheet_id)
    result.errors = list(parsed.errors)
    result.error_count = parsed.error_count
    result.counts.update(source_rows=len(parsed.rows), source_columns=len(parsed.headers))
    deadline = time.monotonic() + 20
    own = parsed.manifest is not None
    if (own != (payload.mode == "own_zip") or payload.mode == "new" and payload.target_sheet_id is not None
            or payload.mode not in {"new", "own_zip"} and payload.target_sheet_id is None):
        result.issue("unsupported_mode")
    schema_record = index.schemas.get(payload.target_sheet_id) if payload.target_sheet_id else None
    if payload.mode != "new" and schema_record is None:
        result.issue("target_missing")
    if result.error_count or not parsed.complete:
        return result
    maps = payload.columns
    schema: SheetSchema
    if payload.mode == "new":
        result.sheet_id = issued["sheet_id"]
        columns = []
        for entry, column_id in zip(maps, issued["column_ids"], strict=True):
            if entry.column_id is not None:
                result.issue("unknown_column", column=entry.position)
            try:
                columns.append(Column(id=column_id, label=entry.label if entry.label is not None else
                    parsed.headers[entry.position] if entry.position < len(parsed.headers) else "",
                    kind=entry.kind or "text", description="", nullable=entry.nullable or False, editable=True,
                    constraints=entry.constraints or ColumnConstraints()))
            except (ValueError, TypeError):
                result.issue("schema_mismatch", column=entry.position)
        if result.error_count:
            return result
        if not columns:
            result.issue("missing_column")
            return result
        schema = SheetSchema(format_version=1, id=result.sheet_id, title=payload.title, module=payload.module,
            status="draft", description="", tags=[], aliases=[], related_ids=[], columns=columns)
        mapped_columns = dict(zip((m.position for m in maps), columns, strict=True))
    else:
        assert schema_record is not None
        schema = schema_record.schema
        if len(schema.columns) > 256:
            result.issue("column_limit")
            return result
        known = {column.id: column for column in schema.columns}
        mapped_columns = {}
        if own:
            assert parsed.manifest is not None
            if (parsed.manifest.sheet_id != schema.id or not payload.has_header or maps or payload.row_id_position is not None
                    or parse_schema(parsed.manifest.schema_source.encode()).raw != schema_record.raw):
                result.issue("schema_mismatch")
            maps = [SheetImportColumnMap(position=item.position - 2, column_id=item.column_id) for item in parsed.manifest.columns]
            # Own transport positions include row_id/status; public mapping positions are stored columns.
            mapped_columns = {item.position: known[item.column_id] for item in parsed.manifest.columns if item.column_id in known}
        else:
            for entry in maps:
                column = known.get(entry.column_id)
                if column is None or column.kind == "formula":
                    result.issue("unknown_column", column=entry.position)
                    continue
                if (entry.kind is not None and entry.kind != column.kind
                        or entry.nullable is not None and entry.nullable != column.nullable
                        or entry.constraints is not None and entry.constraints != column.constraints):
                    result.issue("schema_mismatch", column=entry.position)
                mapped_columns[entry.position] = column
    result.title = schema.title[:512]
    result.mapped = [column.id for _, column in sorted(mapped_columns.items())]
    if len(set(result.mapped)) != len(result.mapped) or len({entry.position for entry in maps}) != len(maps):
        result.issue("duplicate_mapping")
    positions = set(mapped_columns)
    if own:
        expected = set(range(2, len(parsed.headers)))
    else:
        expected = set(range(len(parsed.headers)))
        if payload.mode == "patch":
            if payload.row_id_position is None:
                result.issue("unknown_row")
            else:
                expected.discard(payload.row_id_position)
        elif payload.row_id_position is not None:
            result.issue("unsupported_mode")
    if positions != expected:
        result.issue("unmapped_column")
    if payload.mode in {"new", "append"} and set(result.mapped) != {c.id for c in schema.columns if c.kind != "formula"}:
        result.issue("missing_column")
    if result.error_count:
        return result
    rows = index.rows.get(schema.id, {})
    seen: set[str] = set()
    inserted = []
    patched = []
    touched = []
    proposed = {row_id: dict(row.row.values) for row_id, row in rows.items()}
    mappings = {entry.position + (2 if own else 0): entry for entry in maps}
    for ordinal, raw in enumerate(parsed.rows):
        if time.monotonic() >= deadline:
            result.issue("operation_size")
            break
        line = parsed.row_lines[ordinal]
        if len(raw) != len(parsed.headers):
            continue  # Codec already reported the exact malformed record.
        creating = payload.mode in {"new", "append"}
        row_id = issued["row_ids"][ordinal] if creating else (raw[0][1:] if own and raw[0].startswith("'")
            else raw[payload.row_id_position] if not own and payload.row_id_position is not None else "")
        if row_id in seen:
            result.issue("duplicate_row", line)
        seen.add(row_id)
        before = None if creating else rows.get(row_id)
        if not creating and before is None:
            result.issue("unknown_row", line)
        if own and before is not None and raw[1] != "'" + before.row.status:
            result.issue("row_status", line)
        values = {} if creating else dict(before.row.values) if before is not None else {}
        changed = False
        for position, column in sorted(mapped_columns.items()):
            try:
                value = scalar(raw[position], column, mappings[position], own=own)
            except (ValueError, TypeError, OverflowError):
                result.issue("invalid_value", line, position)
                continue
            old = before.row.values[column.id] if before is not None else None
            if creating or before is not None and (type(old) is not type(value) or old != value):
                if not column.editable:
                    result.issue("readonly_column", line, position)
                    continue
                changed = True
                values[column.id] = value
                result.counts["changed_cells"] += 1
                result.sample(line, row_id, column.id, old, value, not creating)
                if not creating and before is not None:
                    patched.append({"row_id": row_id, "column_id": column.id, "value": value, "expected_row_digest": before.digest})
            if validate_references and value is not None and column.kind in {"ref", "asset_ref"}:
                target_kind = "asset" if column.kind == "asset_ref" else column.constraints.ref_kind
                target = index.resources.get(value)
                if target is None or target.kind != target_kind:
                    result.issue("reference_missing", line, position)
        if creating:
            inserted.append({"row_id": row_id, "status": "draft", "values": values})
            result.counts["inserted_rows"] += 1
        elif changed:
            result.counts["changed_rows"] += 1
            touched.append(row_id)
        else:
            result.counts["unchanged_rows"] += 1
        proposed[row_id] = values
    if len(proposed) > 10000:
        result.issue("row_limit")
    if sum(len(values) for values in proposed.values()) > 100000:
        result.issue("cell_limit")
    for column in schema.columns:
        if column.kind == "formula" or not column.constraints.unique:
            continue
        unique: set[bytes] = set()
        for values in proposed.values():
            value = values.get(column.id)
            if value is not None:
                key = canonical_json(value)
                if key in unique:
                    result.issue("unique_value")
                unique.add(key)
    if result.error_count:
        return result
    operations = []
    reads = []
    schema_raw = schema.model_dump(mode="json") if payload.mode == "new" else schema_record.raw
    schema_digest = json_digest(schema_raw)
    if payload.mode == "new":
        operations.append({"op": "create_sheet", "schema": schema_raw})
    else:
        reads.append({"resource_id": schema.id, "kind": "schema", "digest": schema_digest})
    if inserted:
        operations.append({"op": "insert_rows", "sheet_id": schema.id, "expected_schema_digest": schema_digest, "rows": inserted})
    if patched:
        reads.extend({"resource_id": schema.id, "kind": "row", "row_id": row_id, "digest": rows[row_id].digest} for row_id in touched)
        operations.append({"op": "patch_cells", "sheet_id": schema.id, "expected_schema_digest": schema_digest, "cells": patched})
    if operations:
        result.changes = {"format_version": 1, "change_set_id": "changeset_" + json_digest({"request": request_id})[:32],
            "request_id": request_id, "summary": "검토한 CSV/TSV 가져오기", "reason": "사용자가 고정 원본·열 위치·타입·ID를 검토했습니다.",  # i18n-ignore: change-set summary/reason stored as data
            "read_set": reads, "operations": operations, "warnings": []}
    return result
