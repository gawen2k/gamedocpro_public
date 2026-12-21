"""Direct sheet cell and row edits through the common planner (ADR 0111 C, sheet extension).

External AI sheet edits are ordinary saves, like the web grid's: no review record and no
commit. The public ``patch_cells``/``insert_rows``/``archive_rows`` handlers of one common
``_Plan`` run in the caller's order, plus a private row deletion, followed by the plan's own
read-set check, final row/unique/reference validation and the storage coordinator's
digest-checked save. Column schemas are never changed here and no operation is added to
``ChangeSet`` or any provider capability.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from gdp.contracts import Column, Scalar, validate_cell
from gdp.document_edit_mutation import MAX_LISTED_REFERENCES, _change_set, _fail, _save
from gdp.reference_graph import reference_graph

if TYPE_CHECKING:
    from gdp.mutation import MutationEngine, _Plan
    from gdp.resource_index import ResourceIndex

# A retry's early receipt lookup never shares a public ChangeSet's, a document edit's or the import entry's authority.
_DOMAIN = b"parkd-mcp-sheet-v1\0"
_DECIMAL_INPUT = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")


def decimal_input(text: str, scale: int) -> str:
    """The web grid's decimal input rule: pad to the column scale, never round.

    Leading zeros are dropped and negative zero becomes zero. More fractional digits than the
    scale are refused rather than rounded, as on the web."""
    if not _DECIMAL_INPUT.fullmatch(text):
        raise ValueError("소수 값을 숫자로 입력해 주세요.")
    negative = text.startswith("-")
    whole, _, fraction = text.removeprefix("-").partition(".")
    if len(fraction) > scale:
        raise ValueError(f"소수점 아래 {scale}자리까지 입력해 주세요.")
    whole = whole.lstrip("0") or "0"
    tail = fraction.ljust(scale, "0")
    zero = not (whole + tail).strip("0")
    return ("-" if negative and not zero else "") + whole + ("." + tail if scale else "")


def _cell_value(column: Column, value: Scalar, where: dict[str, object]) -> Scalar:
    """Normalize like the web's cell input, then validate with the engine's stored-type rule."""
    if column.kind == "formula" or not column.editable:
        _fail("readonly_column", "계산 열 또는 읽기 전용 열은 직접 수정할 수 없습니다.", 409,
              {**where, "column_id": column.id})
    try:
        if column.kind == "decimal" and value is not None and type(value) in {str, int}:
            assert column.constraints.scale is not None
            value = decimal_input(str(value), column.constraints.scale)
        validate_cell(column, value)
    except ValueError as error:
        _fail("invalid_cell", "열 종류나 제약에 맞지 않는 셀 값입니다.", 422,
              {**where, "column_id": column.id, "column_kind": column.kind, "reason": str(error)})
    return value


def _column(columns: dict[str, Column], column_id: str, where: dict[str, object]) -> Column:
    column = columns.get(column_id)
    if column is None:
        _fail("column_missing", "시트에 없는 열입니다.", 404, {**where, "column_id": column_id})
    assert column is not None
    return column


def _new_row(columns: dict[str, Column], values: dict[str, Scalar], where: dict[str, object]) -> dict[str, Scalar]:
    """All stored columns of a new row: given values, else the column default, else null."""
    for column_id in values:
        _column(columns, column_id, where)
    row: dict[str, Scalar] = {}
    for column in columns.values():
        if column.kind == "formula":
            if column.id in values:
                _cell_value(column, values[column.id], where)
            continue
        if column.id in values:
            row[column.id] = _cell_value(column, values[column.id], where)
            continue
        value = column.default
        if value is None and not column.nullable:
            _fail("invalid_cell", "값이 필요한 열에 값을 넣어 주세요.", 422,
                  {**where, "column_id": column.id, "column_kind": column.kind, "reason": "required"})
        row[column.id] = value
    return row


def _delete_rows(plan: _Plan, sheet_id: str, row_ids: list[str]) -> None:
    """Remove whole rows from their shards. Their IDs stay issued and are never reused."""
    for row_id in row_ids:
        plan._once("row_status", sheet_id, row_id)
        plan._require_read(sheet_id, "row", row_id)
        plan._row(sheet_id, row_id)
        del plan.rows[sheet_id][row_id]
        # A cell written in this call that still points at the row then fails the final check.
        plan.kinds.pop(row_id, None)
    plan.affected.add(sheet_id)


def _require_unreferenced(engine: MutationEngine, index: ResourceIndex, project_id: str, sheet_id: str,
                          deleted: set[str], written: dict[tuple[str, str], Scalar]) -> None:
    """Refuse deleting rows that fixed-ID references outside this call still point at.

    Uses the same memory reference graph as ``find_references`` over the observed originals.
    References from rows deleted in this call are ignored, and a cell this call writes
    (``written``, keyed by row and column) is judged by its new value only."""
    graph = reference_graph(engine, index, project_id)
    locations: list[dict[str, object]] = []
    title = str(index.schemas[sheet_id].raw.get("title", ""))
    for (row_id, column_id), value in written.items():
        if row_id not in deleted and isinstance(value, str) and value in deleted:
            locations.append({"resource_id": sheet_id, "row_id": row_id, "column_id": column_id, "title": title,
                              "kind": "cell_ref", "target_row_id": value})
    for edge in sorted(graph.incoming_edges(sorted(deleted)), key=lambda item: (*item.order, item.target_id)):
        if edge.source_resource_id == sheet_id and edge.source_row_id is not None and (
                edge.source_row_id in deleted or (edge.source_row_id, edge.source_column_id or "") in written):
            continue
        resource = index.resources.get(edge.source_resource_id)
        locations.append({key: value for key, value in (
            ("resource_id", edge.source_resource_id), ("block_id", edge.source_block_id),
            ("row_id", edge.source_row_id), ("column_id", edge.source_column_id),
            ("title", str(resource.raw.get("title", "")) if resource is not None else ""),
            ("kind", edge.kind), ("target_row_id", edge.target_id)) if value is not None})
    if locations:
        _fail("row_referenced", "다른 곳에서 고정 ID로 참조하는 행은 지울 수 없습니다. 참조를 먼저 고치거나 "
              "지운 뒤 다시 시도하거나, 지우는 대신 archive_rows로 보관해 주세요.", 409, {
                  "row_ids": sorted({str(item["target_row_id"]) for item in locations}),
                  "total": len(locations), "references": locations[:MAX_LISTED_REFERENCES],
                  "references_complete": len(locations) <= MAX_LISTED_REFERENCES})


def _edit_plan(engine: MutationEngine, project_id: str, index: ResourceIndex, issued: set[str],
               payload: dict[str, Any]) -> _Plan:
    from gdp.mutation import _Plan

    sheet_id, expected = payload["sheet_id"], payload["expected_schema_digest"]
    read_set: list[dict[str, Any]] = [{"resource_id": sheet_id, "kind": "schema", "digest": expected}] + [
        {"resource_id": sheet_id, "kind": "row", "row_id": row_id, "digest": digest}
        for row_id, digest in sorted(payload["expected_row_digests"].items())]
    # The neutral metadata operation repeats the schema digest check after every caller operation,
    # then the plan validates every changed row, unique column and new reference (as the web's save).
    plan = _Plan(index, _change_set(payload["request_id"], payload["summary"], [{
        "op": "patch_metadata", "resource_id": sheet_id, "expected_digest": expected, "patch": {},
    }], read_set, domain=_DOMAIN), issued)
    plan._schema(sheet_id, expected)
    for entry in plan.change_set.read_set:
        plan._check_read(entry)
    columns = {column.id: column for column in plan._schema(sheet_id).columns}
    digests: dict[str, str] = payload["expected_row_digests"]
    deleted: set[str] = set()
    written: dict[tuple[str, str], Scalar] = {}
    for position, operation in enumerate(payload["operations"]):
        where: dict[str, object] = {"operation_index": position}
        kind = operation["op"]
        if kind == "insert_rows":
            rows = [{"row_id": row["row_id"], "status": "draft",
                     "values": _new_row(columns, row["values"], {**where, "row_index": row_index})}
                    for row_index, row in enumerate(operation["rows"])]
            plan._insert_rows({"sheet_id": sheet_id, "expected_schema_digest": expected, "rows": rows})
            for row in rows:
                for column_id, value in row["values"].items():
                    if columns[column_id].kind == "ref":
                        written[(row["row_id"], column_id)] = value
            continue
        row_ids = operation["row_ids"] if kind != "set_cells" else [cell["row_id"] for cell in operation["cells"]]
        for row_id in row_ids:
            if row_id in deleted:
                _fail("target_missing", "이 작업에서 이미 지운 행입니다.", 404, {**where, "row_id": row_id})
            if row_id not in digests:
                _fail("row_digest_required", "기존 행을 고치거나 지우려면 그 행의 digest를 expected_row_digests에 "
                      "넣어 주세요.", 422, {**where, "row_id": row_id})
        if kind == "set_cells":
            cells = []
            for cell in operation["cells"]:
                at = {**where, "row_id": cell["row_id"]}
                value = _cell_value(_column(columns, cell["column_id"], at), cell["value"], at)
                cells.append({"row_id": cell["row_id"], "column_id": cell["column_id"], "value": value,
                              "expected_row_digest": digests[cell["row_id"]]})
                if columns[cell["column_id"]].kind == "ref":
                    written[(cell["row_id"], cell["column_id"])] = value
            plan._patch_cells({"sheet_id": sheet_id, "expected_schema_digest": expected, "cells": cells})
        elif kind == "archive_rows":
            plan._archive_rows({"sheet_id": sheet_id, "row_ids": row_ids})
        else:
            assert kind == "delete_rows"
            _delete_rows(plan, sheet_id, row_ids)
            deleted.update(row_ids)
    if deleted:
        _require_unreferenced(engine, index, project_id, sheet_id, deleted, written)
    plan.run()
    if any(not path.startswith(f"sheets/{sheet_id}/rows/") for path in plan.files):
        _fail("sheet_edit_scope", "시트 하나의 행만 고칠 수 있습니다.", 409)
    return plan


def edit_sheet(engine: MutationEngine, project_id: str, payload: dict[str, Any], *, idempotency_key: str,
               authorize: Callable[[], None]) -> tuple[dict[str, Any], dict[str, dict[str, Any]] | None]:
    """Apply ordered cell and row edits to one sheet atomically.

    Returns the receipt and the sheet's saved rows by ID (``None`` when replayed)."""
    result, plan = _save(engine, payload, partial(_edit_plan, engine, project_id),
                         idempotency_key=idempotency_key, authorize=authorize, domain=_DOMAIN)
    return result, None if plan is None else plan.rows[payload["sheet_id"]]
