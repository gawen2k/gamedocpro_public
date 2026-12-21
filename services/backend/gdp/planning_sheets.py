"""External AI sheet tool of the shared planning catalog (ADR 0111 C, sheet extension).

``edit_sheet`` saves cell and row edits through the Mutation Engine's common planner
(``sheet_edit_mutation``) exactly like the web grid: the result is saved, not committed, and
the user commits it on the changes screen. Column schemas are not changed here.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any, Literal, Self

from pydantic import Field, model_validator

from gdp import sheet_edit_mutation
from gdp.contracts import Digest, Id, Scalar, StrictModel, json_digest, require_prefix
from gdp.mutation import MutationEngine
from gdp.planning_documents import ExpectedServer, RequestKey, _scoped
from gdp.project_config import ProjectError

Json = dict[str, object]
MAX_OPERATIONS = 200
MAX_CELLS = 2000
MAX_NEW_ROWS = 200
MAX_ROW_IDS = 200
RowValues = Annotated[dict[Id, Scalar], Field(max_length=1000)]


class CellValue(StrictModel):
    row_id: Id
    column_id: Id
    value: Scalar = Field(description="열 종류의 값입니다. 정수는 JSON 정수, 소수는 문자열(\"1.5\"는 열 소수 자릿수에 "
                          "맞춰 \"1.50\"으로 저장, 자릿수 초과는 거부), 참/거짓은 true·false, 텍스트·선택 목록·"
                          "참조는 문자열, 빈 값은 null(값 없음을 허용하는 열만)입니다.")


class SetCellsEdit(StrictModel):
    op: Literal["set_cells"]
    cells: list[CellValue] = Field(min_length=1, max_length=MAX_CELLS)


class InsertRowsEdit(StrictModel):
    op: Literal["insert_rows"]
    rows: list[RowValues] = Field(
        min_length=1, max_length=MAX_NEW_ROWS,
        description="새 행마다 {열 ID: 값}입니다. 빠진 열은 열 기본값, 없으면 null입니다(값이 필요한 열은 거부). "
        "행 ID는 서버가 발급합니다. 행에는 저장된 순서가 없고 화면은 정렬·보기 기준으로 보여 줍니다.")


class DeleteRowsEdit(StrictModel):
    op: Literal["delete_rows"]
    row_ids: list[Id] = Field(min_length=1, max_length=MAX_ROW_IDS,
                              description="원본에서 지울 행입니다. 다른 곳이 고정 ID로 참조하면 거부됩니다.")


class ArchiveRowsEdit(StrictModel):
    op: Literal["archive_rows"]
    row_ids: list[Id] = Field(min_length=1, max_length=MAX_ROW_IDS,
                              description="행을 지우지 않고 상태만 보관(archived)으로 바꿉니다. 웹의 행 보관과 같습니다.")


SheetEdit = Annotated[SetCellsEdit | InsertRowsEdit | DeleteRowsEdit | ArchiveRowsEdit, Field(discriminator="op")]


class EditSheetTool(StrictModel):
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    sheet_id: Id
    expected_schema_digest: Digest = Field(description="read_source로 시트를 읽었을 때 reference.digest(schema) 값입니다.")
    expected_row_digests: Annotated[dict[Id, Digest], Field(
        max_length=MAX_ROW_IDS,
        description="고치거나 지우거나 보관할 기존 행마다 {row_id: digest}입니다. read_source의 행 대상이나 "
        "get_context가 준 행의 reference.digest 값입니다. 넣은 행은 모두 현재 원본과 대조합니다.")] = Field(
        default_factory=dict)
    operations: list[SheetEdit] = Field(min_length=1, max_length=MAX_OPERATIONS)

    @model_validator(mode="after")
    def valid(self) -> Self:
        require_prefix(self.sheet_id, "sheet")
        for row_id in self.expected_row_digests:
            require_prefix(row_id, "row")
        cells = [(cell.row_id, cell.column_id) for item in self.operations if isinstance(item, SetCellsEdit)
                 for cell in item.cells]
        if len(set(cells)) != len(cells):
            raise ValueError("one value per cell")
        if len(cells) > MAX_CELLS:
            raise ValueError("too many cells")
        if sum(len(item.rows) for item in self.operations if isinstance(item, InsertRowsEdit)) > MAX_NEW_ROWS:
            raise ValueError("too many new rows")
        removed = [row_id for item in self.operations if isinstance(item, (DeleteRowsEdit, ArchiveRowsEdit))
                   for row_id in item.row_ids]
        if len(set(removed)) != len(removed):
            raise ValueError("one delete or archive per row")
        deleted = {row_id for item in self.operations if isinstance(item, DeleteRowsEdit) for row_id in item.row_ids}
        if deleted & {row_id for row_id, _ in cells}:
            raise ValueError("a deleted row is not also set")
        return self


def _link(origin: str, project_id: str, sheet_id: str) -> str:
    return f"{origin}/p/{project_id}/sheets/{sheet_id}"


def _current(engine: MutationEngine, sheet_id: str) -> tuple[str | None, dict[str, Any]]:
    """The current schema digest and rows by ID, or ``None`` and no rows if the sheet is gone."""
    with engine.storage.locked():
        try:
            index = engine._index()
        except ProjectError:
            return None, {}
        record = index.schemas.get(sheet_id)
        if record is None:
            return None, {}
        return record.digest, {row_id: item.raw for row_id, item in index.rows.get(sheet_id, {}).items()}


def edit(engine: MutationEngine, payload: EditSheetTool, authorize: Callable[[], None], *,
         origin: str, key_scope: str, char_cap: int | None, byte_cap: int,
         size: Callable[[object], tuple[int, int]],
         after_save: Callable[[MutationEngine, bool], None] | None = None) -> Json:
    """Save the edits and return the receipt, bounded like the read tools.

    ``rows`` (new digests of the set, inserted and archived rows) is shortened from the end to
    fit; ``rows_complete`` tells whether it was. ``size`` returns the JSON byte and character size."""
    scoped, request_id = _scoped(key_scope, payload.project_id, "edit_sheet", payload.request_key)
    authorize()
    count = sum(len(item.rows) for item in payload.operations if isinstance(item, InsertRowsEdit))
    # A retry with the same key and row count gets the same row IDs, so the payload repeats exactly.
    issued = iter(engine.issue_ids(["row"] * count, idempotency_key=scoped + ":ids:" + str(count)) if count else [])
    operations: list[dict[str, Any]] = []
    inserted: list[str] = []
    for item in payload.operations:
        if isinstance(item, InsertRowsEdit):
            new_rows: list[dict[str, Any]] = [{"row_id": next(issued), "values": dict(values)} for values in item.rows]
            inserted.extend(row["row_id"] for row in new_rows)
            operations.append({"op": "insert_rows", "rows": new_rows})
        else:
            operations.append(item.model_dump(mode="json"))
    receipt, rows = sheet_edit_mutation.edit_sheet(engine, payload.project_id, {
        "request_id": request_id, "summary": "시트 편집", "sheet_id": payload.sheet_id,
        "expected_schema_digest": payload.expected_schema_digest,
        "expected_row_digests": dict(payload.expected_row_digests), "operations": operations,
    }, idempotency_key=scoped, authorize=authorize)
    if after_save is not None:
        after_save(engine, bool(receipt.get("saved")) and not receipt.get("committed"))
    updated = [cell.row_id for item in payload.operations if isinstance(item, SetCellsEdit) for cell in item.cells]
    archived = [row_id for item in payload.operations if isinstance(item, ArchiveRowsEdit) for row_id in item.row_ids]
    deleted = [row_id for item in payload.operations if isinstance(item, DeleteRowsEdit) for row_id in item.row_ids]
    replayed = rows is None
    schema_digest: str | None = payload.expected_schema_digest
    if rows is None:
        # A replayed request returns the original receipt; digests are read from the current sheet,
        # which another save may have changed since.
        schema_digest, rows = _current(engine, payload.sheet_id)
    listed = [{"row_id": row_id, "digest": json_digest(rows[row_id])}
              for row_id in dict.fromkeys([*updated, *inserted, *archived]) if row_id in rows]
    shown = len(listed)

    def output() -> Json:
        return {
            "project_id": payload.project_id, "sheet_id": payload.sheet_id, "schema_digest": schema_digest,
            "previous_schema_digest": payload.expected_schema_digest,
            "rows": listed[:shown], "rows_complete": shown == len(listed), "rows_omitted": len(listed) - shown,
            "inserted_row_ids": inserted, "deleted_row_ids": deleted,
            "saved": bool(receipt.get("saved")), "committed": bool(receipt.get("committed")), "synced": False,
            "changed": bool(receipt.get("changed_paths")), "changed_paths": receipt.get("changed_paths", []),
            "operation_id": receipt.get("operation_id"), "generation": receipt.get("generation"),
            "replayed": replayed, "link": _link(origin, payload.project_id, payload.sheet_id),
        }

    result = output()
    while shown:
        byte_size, char_size = size(result)
        if byte_size <= byte_cap and (char_cap is None or char_size <= char_cap):
            break
        shown -= 1
        result = output()
    return result
