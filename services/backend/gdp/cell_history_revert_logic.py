"""Pure fixed-cell Git evidence and one-token PatchCells undo projection."""

from __future__ import annotations

import difflib
import hashlib
import os
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from gdp.cell_history_revert_contracts import (
    MAX_CELL_BYTES, MAX_DIFF_BYTES, MAX_PUBLIC_BYTES, MAX_RECORD_BYTES, MAX_SCHEMA_BYTES, MAX_SHARD_BYTES,
    CellHistoryRevertEnvelope, CellHistoryRevertPrepareInput, CellHistoryRevertPreview,
    CellHistoryRevertUnavailableReason, canonical_cell_projection,
)
from gdp.contracts import ChangeSet, Column, canonical_json, json_digest, row_shard
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.sheet_codec import parse_rows, parse_schema, serialize_rows
from gdp.sheet_history_contracts import SheetHistoryCellSide, SheetHistoryDetail
from gdp.sheet_history_projection import _supported_schema_numbers
from gdp.storage import WorkspaceStorage, _regular


class CellHistoryRevertUnavailableError(ProjectError):
    """A closed unsupported result never carries apply or replacement authority."""

    def __init__(
        self, reason: CellHistoryRevertUnavailableReason, message: str, *,
        historical_before: SheetHistoryCellSide | None = None,
        historical_after: SheetHistoryCellSide | None = None,
        current_cell: SheetHistoryCellSide | None = None,
    ) -> None:
        super().__init__("cell_history_revert_" + reason, message, 409)
        self.reason = reason
        self.historical_before = historical_before
        self.historical_after = historical_after
        self.current_cell = current_cell


def _fail(code: str, message: str, status: int = 422) -> None:
    raise ProjectError("cell_history_revert_" + code, message, status)


def _unavailable(reason: CellHistoryRevertUnavailableReason, message: str) -> None:
    raise CellHistoryRevertUnavailableError(reason, message)


def _scalar_budget(*values: SheetHistoryCellSide) -> None:
    if any(len(canonical_json(value.value)) > MAX_CELL_BYTES for value in values):
        _fail("budget", "선택 셀 값이 UTF-8 원문 검토 크기 한도를 넘었습니다.", 413)


def _current_display_support(source: bytes) -> None:
    try:
        _supported_schema_numbers(source)
    except ProjectError as error:
        if error.code != "sheet_history_unsupported_number":
            raise
        raise CellHistoryRevertUnavailableError("unsupported_target",
            "현재 스키마의 정수가 셀 취소 화면의 정확한 JSON 표시 지원 범위를 벗어났습니다. 원본은 보존됩니다.") from error


def _column_semantics(value: dict[str, Any]) -> bytes:
    # A later display label, description or default does not change a stored
    # scalar. Type, units, nullability, constraints and formula authority do.
    parsed = Column.model_validate(value).model_dump(mode="json")
    return canonical_json({key: parsed[key] for key in ("kind", "unit", "nullable", "editable", "constraints", "formula")})


def _historical(
    history: SheetHistoryDetail, payload: CellHistoryRevertPrepareInput,
) -> tuple[SheetHistoryCellSide, SheetHistoryCellSide, dict[str, Any]]:
    if (history.head_oid != payload.head_oid or history.commit.commit_oid != payload.commit_oid
            or len(history.commit.parent_oids) != 1 or history.parent_oid != history.commit.parent_oids[0]):
        _unavailable("unsupported_commit", "직계 부모가 하나인 일반 커밋의 셀 값 변경만 취소할 수 있습니다.")
    if history.before is None or history.after is None or history.before.path != history.after.path:
        _unavailable("unsupported_change", "시트 추가·삭제·이동은 단일 셀 값 취소의 범위가 아닙니다.")
    old, new = history.before, history.after
    old_row = next((row for row in old.rows if row.row_id == payload.row_id), None)
    new_row = next((row for row in new.rows if row.row_id == payload.row_id), None)
    old_column = next((col for col in old.columns if col.column_id == payload.column_id), None)
    new_column = next((col for col in new.columns if col.column_id == payload.column_id), None)
    if old_row is None or new_row is None or old_column is None or new_column is None:
        _unavailable("unsupported_change", "같은 고정 행과 열이 과거 변경 전후 모두 있어야 합니다.")
    if (old.metadata.get("status") == "archived" or new.metadata.get("status") == "archived"
            or old_row.status == "archived" or new_row.status == "archived" or old_row.status != new_row.status):
        _unavailable("unsupported_change", "행·시트 보관이나 행 상태 변경과 함께 바뀐 셀은 이 취소로 복원하지 않습니다.")
    previous = Column.model_validate(old_column.definition)
    applied = Column.model_validate(new_column.definition)
    if previous.kind == "formula" or applied.kind == "formula" or not previous.editable or not applied.editable:
        _unavailable("unsupported_target", "계산 열과 읽기 전용 열은 셀 값 취소를 지원하지 않습니다.")
    if _column_semantics(old_column.definition) != _column_semantics(new_column.definition):
        _unavailable("unsupported_change", "열 타입·단위·제약·계산식이 함께 바뀐 셀은 값만 취소할 수 없습니다.")
    original = SheetHistoryCellSide(present=payload.column_id in old_row.values,
        value=old_row.values.get(payload.column_id), column_kind=previous.kind, column_label=previous.label)
    updated = SheetHistoryCellSide(present=payload.column_id in new_row.values,
        value=new_row.values.get(payload.column_id), column_kind=applied.kind, column_label=applied.label)
    if not original.present or not updated.present:
        _unavailable("unsupported_change", "저장 셀의 추가·삭제와 null 값은 구분하며 추가·삭제를 복원하지 않습니다.")
    _scalar_budget(original, updated)
    if canonical_json(original.value) == canonical_json(updated.value):
        _unavailable("no_change", "선택한 고정 셀의 과거 저장 값에 취소할 차이가 없습니다.")
    claim = next((cell for cell in history.cell_changes
                  if cell.row_id == payload.row_id and cell.column_id == payload.column_id), None)
    if claim is None or claim.changes != ["value"] or claim.before != original or claim.after != updated:
        _fail("evidence", "과거 전체 원문과 선택 셀의 타입·값 변경 근거가 다릅니다.")
    return original, updated, new_column.definition


def _bounded_file(storage: WorkspaceStorage, relative: str, limit: int) -> bytes:
    """Recheck actual regular files rather than publishing a cached index guess."""
    path = storage._path(relative)
    try:
        with storage._parent(relative) as parent:
            descriptor = os.open(path.name if parent is not None else path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=parent)
            try:
                before = os.fstat(descriptor)
                _regular(before)
                if before.st_size > limit:
                    _fail("budget", "현재 시트 원문이 셀 취소 조회 크기 한도를 넘었습니다.", 413)
                budget = getattr(storage._read_context, "read_budget", None)
                if budget is not None:
                    budget(before.st_size)
                with os.fdopen(descriptor, "rb", closefd=False) as handle:
                    source = handle.read(limit + 1)
                if budget is not None:
                    budget(0)
                after = os.fstat(descriptor)
                current = os.stat(path.name if parent is not None else path, dir_fd=parent, follow_symlinks=False)
                _regular(current)
                identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if identity(before) != identity(after) or identity(after) != identity(current):
                    _fail("stale_source", "현재 시트 파일이 검증 중 바뀌었습니다. 새 검토가 필요합니다.", 412)
                if len(source) > limit or len(source) != after.st_size:
                    _fail("budget", "현재 시트 원문을 크기 한도 안에서 완전히 읽지 못했습니다.", 413)
                return source
            finally:
                os.close(descriptor)
    except FileNotFoundError as error:
        raise ProjectError("cell_history_revert_stale_source", "현재 시트 원문 경로가 바뀌었습니다.", 412) from error
    except OSError as error:
        raise ProjectError("cell_history_revert_invalid_original", "현재 시트 원문을 안전하게 읽을 수 없습니다.", 422) from error


def _current(sheet_id: str, payload: CellHistoryRevertPrepareInput, index: ResourceIndex) -> dict[str, Any]:
    schema = index.schemas.get(sheet_id)
    row = index.rows.get(sheet_id, {}).get(payload.row_id)
    if schema is None or row is None:
        _unavailable("target_missing", "현재 시트에서 선택한 고정 행·셀을 찾을 수 없습니다.")
    column = next((value for value in schema.schema.columns if value.id == payload.column_id), None)
    if column is None:
        _unavailable("target_missing", "현재 시트에서 선택한 고정 열을 찾을 수 없습니다.")
    schema_path, shard_path = f"sheets/{sheet_id}/schema.json", f"sheets/{sheet_id}/rows/{row_shard(payload.row_id)}.jsonl"
    sheet_resource, row_resource = index.resources.get(sheet_id), index.resources.get(payload.row_id)
    column_resource = index.resources.get(payload.column_id)
    if (sheet_resource is None or row_resource is None or column_resource is None
            or sheet_resource.kind != "sheet" or sheet_resource.path != schema_path
            or row_resource.kind != "row" or row_resource.path != shard_path
            or column_resource.kind != "col" or column_resource.path != schema_path
            or column_resource.raw.get("sheet_id") != sheet_id or index.row_sheets.get(payload.row_id) != sheet_id):
        _fail("evidence", "현재 고정 행·열의 실제 소유자와 원문 경로를 확인할 수 없습니다.")
    if schema.digest != payload.expected_schema_digest or row.digest != payload.expected_row_digest:
        _fail("stale_source", "현재 스키마·행이 선택할 때의 버전과 다릅니다. 새 검토가 필요합니다.", 412)
    schema_raw = _bounded_file(index.storage, schema_path, MAX_SCHEMA_BYTES)
    shard_raw = _bounded_file(index.storage, shard_path, MAX_SHARD_BYTES)
    if (index.files.get(schema_path) != schema_raw or index.files.get(shard_path) != shard_raw
            or schema.source != schema_raw):
        _fail("stale_source", "현재 시트 원문이 읽기 인덱스 이후 바뀌었습니다.", 412)
    _current_display_support(schema_raw)
    current_cell = SheetHistoryCellSide(present=payload.column_id in row.row.values,
        value=row.row.values.get(payload.column_id), column_kind=column.kind, column_label=column.label)
    return {"schema_path": schema_path, "shard_path": shard_path,
            "current_schema_source": schema_raw.decode("utf-8"), "current_shard_source": shard_raw.decode("utf-8"),
            "schema_digest": schema.digest, "row_digest": row.digest,
            "schema_source_digest": hashlib.sha256(schema_raw).hexdigest(),
            "shard_source_digest": hashlib.sha256(shard_raw).hexdigest(), "current_cell": current_cell}


@dataclass(frozen=True)
class _Evidence:
    original: SheetHistoryCellSide
    applied: SheetHistoryCellSide
    projected: bytes
    value_start: int
    value_end: int
    title: str


def _evidence(envelope: CellHistoryRevertEnvelope) -> _Evidence:
    if (len(envelope.current_schema_source.encode("utf-8")) > MAX_SCHEMA_BYTES
            or len(envelope.current_shard_source.encode("utf-8")) > MAX_SHARD_BYTES):
        _fail("budget", "현재 시트 원문이 셀 취소 검토 크기 한도를 넘었습니다.", 413)
    _current_display_support(envelope.current_schema_source.encode("utf-8"))
    raw = envelope.model_dump(mode="json")
    if len(canonical_json(raw)) > MAX_RECORD_BYTES:
        _fail("budget", "비공개 셀 취소 근거가 UTF-8 JSON 크기 한도를 넘었습니다.", 413)
    # Signed storage must not trust a model_copy or an invented semantic view.
    try:
        proof = CellHistoryRevertEnvelope.model_validate(raw)
    except (ValidationError, ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise ProjectError("cell_history_revert_evidence", "저장된 과거·현재 전체 원문과 셀 증거가 다릅니다.", 422) from error
    original, applied, historical_column = _historical(proof.history, proof.input)
    schema = parse_schema(proof.current_schema_source.encode("utf-8"))
    rows = parse_rows(proof.current_shard_source.encode("utf-8"), schema.schema, row_shard(proof.input.row_id))
    row = rows[proof.input.row_id]
    column = next(item for item in schema.schema.columns if item.id == proof.input.column_id)
    if (schema.schema.status == "archived" or row.row.status == "archived"
            or column.kind == "formula" or not column.editable):
        _unavailable("unsupported_target", "현재 보관된 행·시트나 계산·읽기 전용 열은 셀 취소를 지원하지 않습니다.")
    if _column_semantics(column.model_dump(mode="json")) != _column_semantics(historical_column):
        _unavailable("unsupported_target", "현재 열의 타입·단위·제약이 과거 변경 후와 달라 값만 취소할 수 없습니다.")
    _scalar_budget(proof.current_cell)
    if not proof.current_cell.present:
        _unavailable("target_missing", "현재 저장 셀이 없으므로 과거 null이나 값을 주입하지 않습니다.")
    if canonical_json(proof.current_cell.value) != canonical_json(applied.value):
        raise CellHistoryRevertUnavailableError("changed_cell", "대상 셀은 과거 변경 이후 다시 수정되었습니다. 전후와 현재 값을 확인해 주세요.",
            historical_before=original, historical_after=applied, current_cell=proof.current_cell)
    current = proof.current_shard_source.encode("utf-8")
    if serialize_rows({identity: record.raw for identity, record in rows.items()}) != current:
        _unavailable("unsupported_target", "현재 JSONL 형식은 단일 셀 밖 원문 바이트 보존을 증명할 수 없습니다. 원문은 바꾸지 않습니다.")
    if len(current) - len(canonical_json(proof.current_cell.value)) + len(canonical_json(original.value)) > MAX_SHARD_BYTES:
        _fail("budget", "셀 취소 후 shard 원문이 저장 크기 한도를 넘었습니다.", 413)
    try:
        projected, start, end = canonical_cell_projection(proof.current_schema_source, proof.current_shard_source,
                                                         proof.input.row_id, proof.input.column_id, original)
    except (ValueError, TypeError, UnicodeError) as error:
        raise ProjectError("cell_history_revert_preservation", "선택 셀 밖 바이트 보존과 현재 제약을 확인할 수 없습니다.", 422) from error
    return _Evidence(original, applied, projected, start, end, schema.schema.title)


def envelope_for(
    project_id: str, sheet_id: str, payload: CellHistoryRevertPrepareInput,
    history: SheetHistoryDetail, index: ResourceIndex,
) -> CellHistoryRevertEnvelope:
    if history.project_id != project_id or history.sheet_id != sheet_id:
        _fail("scope", "다른 프로젝트·시트의 과거 근거를 사용할 수 없습니다.")
    _historical(history, payload)
    envelope = CellHistoryRevertEnvelope(project_id=project_id, sheet_id=sheet_id, input=payload,
        history=history, **_current(sheet_id, payload, index))
    _evidence(envelope)
    return envelope


def prepare_fingerprint(project_id: str, sheet_id: str, payload: CellHistoryRevertPrepareInput) -> str:
    return json_digest({"purpose": "cell_history_revert", "project_id": project_id, "sheet_id": sheet_id,
                        "input": payload.model_dump(mode="json")})


def changes_for(envelope: CellHistoryRevertEnvelope) -> ChangeSet:
    evidence = _evidence(envelope)
    return ChangeSet.model_validate({"format_version": 1,
        "change_set_id": "changeset_" + prepare_fingerprint(envelope.project_id, envelope.sheet_id, envelope.input)[:32],
        "request_id": envelope.input.request_id,
        "summary": f"고정 셀의 과거 값 변경 취소: {envelope.input.commit_oid} 부모 {envelope.history.parent_oid} {envelope.input.row_id}/{envelope.input.column_id}",  # i18n-ignore: change-set summary/reason stored as data
        "reason": "Git 원문에서 확인한 단일 셀 값만 되돌리고 현재 같은 행의 다른 최신 값과 선택 밖 바이트를 보존합니다.",  # i18n-ignore: change-set summary/reason stored as data
        "read_set": [{"resource_id": envelope.sheet_id, "kind": "schema", "digest": envelope.schema_digest},
                     {"resource_id": envelope.sheet_id, "kind": "row", "row_id": envelope.input.row_id,
                      "column_id": envelope.input.column_id, "digest": envelope.row_digest}],
        "operations": [{"op": "patch_cells", "sheet_id": envelope.sheet_id, "expected_schema_digest": envelope.schema_digest,
                        "cells": [{"row_id": envelope.input.row_id, "column_id": envelope.input.column_id,
                                   "expected_row_digest": envelope.row_digest, "value": evidence.original.value}]}],
        "warnings": []})


def materialized(envelope: CellHistoryRevertEnvelope) -> dict[str, bytes]:
    return {envelope.shard_path: _evidence(envelope).projected}


def _diff(before: str, after: bytes, path: str) -> str:
    parts: list[str] = []
    size = 0
    for part in difflib.unified_diff(before.splitlines(keepends=True), after.decode("utf-8").splitlines(keepends=True),
                                     fromfile=path, tofile=path):
        size += len(part.encode("utf-8"))
        if size > MAX_DIFF_BYTES:
            _fail("budget", "셀 취소 diff가 UTF-8 검토 크기 한도를 넘었습니다.", 413)
        parts.append(part)
    return "".join(parts)


def preview_for(envelope: CellHistoryRevertEnvelope, actual: dict[str, Any]) -> CellHistoryRevertPreview:
    evidence = _evidence(envelope)
    expected = changes_for(envelope)
    diff = _diff(envelope.current_shard_source, evidence.projected, envelope.shard_path)
    try:
        actual_changes = ChangeSet.model_validate(actual["change_set"])
    except (KeyError, ValueError) as error:
        raise ProjectError("cell_history_revert_preview", "실제 Mutation Engine 변경안을 확인할 수 없습니다.", 422) from error
    if (canonical_json(actual_changes.model_dump(mode="json", by_alias=True)) != canonical_json(expected.model_dump(mode="json", by_alias=True))
            or actual.get("id_map") != {} or actual.get("changed_paths") != [envelope.shard_path]
            or actual.get("resource_ids") != [envelope.sheet_id]
            or actual.get("diffs") != [{"path": envelope.shard_path, "diff": diff}]
            or actual.get("warnings") != [] or type(actual.get("generation")) is not int):
        _fail("preview", "실제 변경안·diff가 고정 셀 하나의 결정적 값 취소와 다릅니다.")
    projected_digest = hashlib.sha256(evidence.projected).hexdigest()
    # Whole-project saves outside these two bound files do not change this
    # review. The actual generation remains a checked integer and is retained
    # in private engine evidence, without granting unrelated files authority.
    scoped_actual = {key: value for key, value in actual.items() if key != "generation"}
    payload = {"digest": json_digest({"envelope": envelope.model_dump(mode="json"), "actual": scoped_actual,
                                     "projected_shard_digest": projected_digest}),
        "sheet_id": envelope.sheet_id, "row_id": envelope.input.row_id, "column_id": envelope.input.column_id,
        "title": evidence.title, "schema_path": envelope.schema_path, "shard_path": envelope.shard_path,
        "head_oid": envelope.input.head_oid, "commit_oid": envelope.input.commit_oid, "parent_oid": envelope.history.parent_oid,
        "schema_digest": envelope.schema_digest, "row_digest": envelope.row_digest,
        "schema_source_digest": envelope.schema_source_digest, "shard_source_digest": envelope.shard_source_digest,
        "projected_shard_digest": projected_digest, "current_schema_source": envelope.current_schema_source,
        "current_shard_source": envelope.current_shard_source, "projected_shard_source": evidence.projected.decode("utf-8"),
        "historical_before": evidence.original.model_dump(mode="json"), "historical_after": evidence.applied.model_dump(mode="json"),
        "current_cell": envelope.current_cell.model_dump(mode="json"), "after": evidence.original.model_dump(mode="json"),
        "value_start": evidence.value_start, "value_end": evidence.value_end, "diff": diff,
        "warnings": ["Git의 과거 저장 값 한 개를 취소합니다. 같은 행의 다른 최신 값과 선택 밖 원문은 유지합니다."]}
    if len(canonical_json(payload)) > MAX_PUBLIC_BYTES:
        _fail("budget", "셀 취소 검토가 실제 UTF-8 JSON 공개 크기 한도를 넘었습니다.", 413)
    return CellHistoryRevertPreview.model_validate(payload)


def verify_current(envelope: CellHistoryRevertEnvelope, index: ResourceIndex) -> None:
    _evidence(envelope)
    actual = _current(envelope.sheet_id, envelope.input, index)
    for name, current in actual.items():
        expected = getattr(envelope, name)
        if isinstance(current, SheetHistoryCellSide):
            current, expected = current.model_dump(mode="json"), expected.model_dump(mode="json")
        if canonical_json(current) != canonical_json(expected):
            _fail("stale_source", "검토 이후 현재 스키마·행·선택 shard 원문이 바뀌었습니다. 새 검토가 필요합니다.", 412)
