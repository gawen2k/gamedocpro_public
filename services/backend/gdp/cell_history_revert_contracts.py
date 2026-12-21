"""Closed review contracts for one source-proven, typed historical cell undo."""

from __future__ import annotations

import copy
import hashlib
from typing import Annotated, Literal, Self

from pydantic import Field, RootModel, model_validator

from gdp.contracts import Digest, Id, StrictModel, canonical_json, require_prefix, row_shard
from gdp.decision_contracts import ProposalDecisionInput, ProposalError, ProposalReceipt
from gdp.history_contracts import GitOid
from gdp.sheet_codec import parse_rows, parse_schema, serialize_rows
from gdp.sheet_history_contracts import SheetHistoryCellSide, SheetHistoryDetail
from gdp.sheet_history_projection import _supported_schema_numbers, validate_sheet_path

MAX_SCHEMA_BYTES = 262144
MAX_SHARD_BYTES = 1048576
MAX_CELL_BYTES = 65536
MAX_DIFF_BYTES = 262144
MAX_PUBLIC_BYTES = 4194304
MAX_RECORD_BYTES = 33554432
MAX_TOTAL_RECORD_BYTES = 268435456

CellHistoryRevertId = Annotated[str, Field(pattern=r"^crevert_[a-f0-9]{32}$")]
CellHistoryRevertUnavailableReason = Literal[
    "unsupported_commit", "unsupported_change", "target_missing", "changed_cell",
    "unsupported_target", "no_change",
]


def _paths(sheet_id: str, row_id: str, schema_path: str, shard_path: str) -> None:
    validate_sheet_path(schema_path, sheet_id, schema=True)
    validate_sheet_path(shard_path, sheet_id, schema=False)
    if schema_path != f"sheets/{sheet_id}/schema.json" or shard_path != f"sheets/{sheet_id}/rows/{row_shard(row_id)}.jsonl":
        raise ValueError("cell undo requires the exact fixed sheet and row shard paths")


def canonical_cell_projection(
    schema_source: str, shard_source: str, row_id: str, column_id: str, value: SheetHistoryCellSide,
) -> tuple[bytes, int, int]:
    """Prove that existing PatchCells serialization changes only one value token.

    This feature deliberately rejects noncanonical current JSONL. The generic
    codec and Mutation Engine retain their existing import/edit behavior.
    """
    schema_bytes, source = schema_source.encode("utf-8"), shard_source.encode("utf-8")
    if len(schema_bytes) > MAX_SCHEMA_BYTES or len(source) > MAX_SHARD_BYTES:
        raise ValueError("current source exceeds the cell undo byte budget")
    schema = parse_schema(schema_bytes)
    rows = parse_rows(source, schema.schema, row_shard(row_id))
    raw_rows = {key: record.raw for key, record in rows.items()}
    if serialize_rows(raw_rows) != source:
        raise ValueError("cell undo requires canonical current shard bytes")
    if row_id not in rows or column_id not in rows[row_id].row.values or not value.present:
        raise ValueError("a cell undo may not add or remove a stored cell")
    row = rows[row_id].raw
    line = canonical_json(row)
    values = row["values"]
    prefix = b"{" + b",".join(canonical_json(key) + b":" + canonical_json(values[key])
                              for key in sorted(values) if key < column_id)
    if any(key < column_id for key in values):
        prefix += b","
    marker = b'"values":'
    offset = sum(len(canonical_json(raw_rows[key])) + 1 for key in sorted(raw_rows) if key < row_id)
    start = offset + line.index(marker) + len(marker) + len(prefix) + len(canonical_json(column_id)) + 1
    encoded_before, encoded_after = canonical_json(values[column_id]), canonical_json(value.value)
    if max(len(encoded_before), len(encoded_after)) > MAX_CELL_BYTES:
        raise ValueError("cell values exceed the UTF-8 JSON scalar budget")
    end = start + len(encoded_before)
    if source[start:end] != encoded_before:
        raise ValueError("the selected scalar span does not match its exact typed value")
    updated = copy.deepcopy(raw_rows)
    updated[row_id]["values"][column_id] = value.value
    expected = serialize_rows(updated)
    projected = source[:start] + encoded_after + source[end:]
    if expected != projected or len(projected) > MAX_SHARD_BYTES:
        raise ValueError("cell undo changes bytes outside the selected scalar or exceeds its budget")
    # Recheck current constraints and scalar types without resolving references.
    parse_rows(projected, schema.schema, row_shard(row_id))
    return projected, start, end


class CellHistoryRevertPrepareInput(StrictModel):
    request_id: Id = Field(max_length=128)
    head_oid: GitOid
    commit_oid: GitOid
    row_id: Id = Field(max_length=128)
    column_id: Id = Field(max_length=128)
    expected_schema_digest: Digest
    expected_row_digest: Digest

    @model_validator(mode="after")
    def fixed_ids(self) -> Self:
        require_prefix(self.request_id, "req")
        require_prefix(self.row_id, "row")
        require_prefix(self.column_id, "col")
        return self


class CellHistoryRevertDecisionInput(ProposalDecisionInput):
    """Only the reviewed digest and idempotent decision request grant authority."""


class CellHistoryRevertUnavailable(StrictModel):
    available: Literal[False] = False
    project_id: Id
    sheet_id: Id
    row_id: Id
    column_id: Id
    reason: CellHistoryRevertUnavailableReason
    historical_before: SheetHistoryCellSide | None = None
    historical_after: SheetHistoryCellSide | None = None
    current_cell: SheetHistoryCellSide | None = None

    @model_validator(mode="after")
    def fixed_ids(self) -> Self:
        for value, prefix in ((self.project_id, "proj"), (self.sheet_id, "sheet"),
                              (self.row_id, "row"), (self.column_id, "col")):
            require_prefix(value, prefix)
        sides = (self.historical_before, self.historical_after, self.current_cell)
        if self.reason == "changed_cell":
            if any(side is None for side in sides):
                raise ValueError("a changed-cell conflict requires all three read-only typed values")
            if any(len(canonical_json(side.value)) > MAX_CELL_BYTES for side in sides if side is not None):
                raise ValueError("conflict values exceed the UTF-8 JSON scalar budget")
            before, applied, current = self.historical_before, self.historical_after, self.current_cell
            assert before is not None and applied is not None and current is not None
            if (not before.present or not applied.present or not current.present
                    or len({before.column_kind, applied.column_kind, current.column_kind}) != 1
                    or canonical_json(before.value) == canonical_json(applied.value)
                    or canonical_json(applied.value) == canonical_json(current.value)):
                raise ValueError("changed-cell evidence requires an actual later typed value conflict")
        elif any(side is not None for side in sides):
            raise ValueError("only a changed-cell conflict may expose typed comparison evidence")
        if len(canonical_json(self.model_dump(mode="json"))) > MAX_PUBLIC_BYTES:
            raise ValueError("cell conflict exceeds its actual UTF-8 JSON public budget")
        return self


class CellHistoryRevertEnvelope(StrictModel):
    format_version: Literal[1] = 1
    project_id: Id
    sheet_id: Id
    input: CellHistoryRevertPrepareInput
    history: SheetHistoryDetail
    schema_path: str = Field(max_length=4096)
    shard_path: str = Field(max_length=4096)
    current_schema_source: str = Field(max_length=MAX_SCHEMA_BYTES)
    current_shard_source: str = Field(max_length=MAX_SHARD_BYTES)
    schema_digest: Digest
    row_digest: Digest
    schema_source_digest: Digest
    shard_source_digest: Digest
    current_cell: SheetHistoryCellSide

    @model_validator(mode="after")
    def source_binding(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.sheet_id, "sheet")
        _paths(self.sheet_id, self.input.row_id, self.schema_path, self.shard_path)
        schema_raw, shard_raw = self.current_schema_source.encode("utf-8"), self.current_shard_source.encode("utf-8")
        if len(schema_raw) > MAX_SCHEMA_BYTES or len(shard_raw) > MAX_SHARD_BYTES:
            raise ValueError("current cell evidence exceeds its source byte budget")
        if (hashlib.sha256(schema_raw).hexdigest() != self.schema_source_digest
                or hashlib.sha256(shard_raw).hexdigest() != self.shard_source_digest):
            raise ValueError("current cell evidence must bind both full original files")
        schema = parse_schema(schema_raw)
        rows = parse_rows(shard_raw, schema.schema, row_shard(self.input.row_id))
        row = rows.get(self.input.row_id)
        column = next((col for col in schema.schema.columns if col.id == self.input.column_id), None)
        if (schema.schema.id != self.sheet_id or schema.digest != self.schema_digest
                or self.schema_digest != self.input.expected_schema_digest or row is None
                or row.digest != self.row_digest or self.row_digest != self.input.expected_row_digest or column is None):
            raise ValueError("current schema and row differ from the fixed selection and expected digests")
        actual = {"present": self.input.column_id in row.row.values, "value": row.row.values.get(self.input.column_id),
                  "column_kind": column.kind, "column_label": column.label}
        if canonical_json(actual) != canonical_json(self.current_cell.model_dump(mode="json")):
            raise ValueError("current typed cell differs from its exact current source")
        if (self.history.project_id != self.project_id or self.history.sheet_id != self.sheet_id
                or self.history.head_oid != self.input.head_oid or self.history.commit.commit_oid != self.input.commit_oid):
            raise ValueError("historical Git evidence differs from the fixed request")
        if len(canonical_json(self.model_dump(mode="json"))) > MAX_RECORD_BYTES:
            raise ValueError("private cell evidence exceeds the UTF-8 JSON record budget")
        return self


class CellHistoryRevertPreview(StrictModel):
    digest: Digest
    sheet_id: Id
    row_id: Id
    column_id: Id
    title: str = Field(max_length=1000)
    schema_path: str = Field(max_length=4096)
    shard_path: str = Field(max_length=4096)
    head_oid: GitOid
    commit_oid: GitOid
    parent_oid: GitOid
    schema_digest: Digest
    row_digest: Digest
    schema_source_digest: Digest
    shard_source_digest: Digest
    projected_shard_digest: Digest
    current_schema_source: str = Field(max_length=MAX_SCHEMA_BYTES)
    current_shard_source: str = Field(max_length=MAX_SHARD_BYTES)
    projected_shard_source: str = Field(max_length=MAX_SHARD_BYTES)
    historical_before: SheetHistoryCellSide
    historical_after: SheetHistoryCellSide
    current_cell: SheetHistoryCellSide
    after: SheetHistoryCellSide
    value_start: int = Field(ge=0, le=MAX_SHARD_BYTES)
    value_end: int = Field(ge=0, le=MAX_SHARD_BYTES)
    diff: str = Field(min_length=1, max_length=MAX_DIFF_BYTES)
    changed_files: Literal[1] = 1
    changed_resources: Literal[1] = 1
    read_count: Literal[2] = 2
    warnings: list[str] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def exact_cell_only(self) -> Self:
        for value, prefix in ((self.sheet_id, "sheet"), (self.row_id, "row"), (self.column_id, "col")):
            require_prefix(value, prefix)
        _paths(self.sheet_id, self.row_id, self.schema_path, self.shard_path)
        source, projected = self.current_shard_source.encode("utf-8"), self.projected_shard_source.encode("utf-8")
        schema_raw = self.current_schema_source.encode("utf-8")
        # The browser independently hashes parsed current schema JSON. Valid
        # original FormulaLiteral integers may exceed that exact display range.
        _supported_schema_numbers(schema_raw)
        schema = parse_schema(schema_raw)
        rows = parse_rows(source, schema.schema, row_shard(self.row_id))
        row = rows.get(self.row_id)
        column = next((item for item in schema.schema.columns if item.id == self.column_id), None)
        if (schema.schema.id != self.sheet_id or schema.digest != self.schema_digest or row is None
                or row.digest != self.row_digest or column is None):
            raise ValueError("review current schema and row digests do not match their complete sources")
        current = {"present": self.column_id in row.row.values, "value": row.row.values.get(self.column_id),
                   "column_kind": column.kind, "column_label": column.label}
        if canonical_json(current) != canonical_json(self.current_cell.model_dump(mode="json")):
            raise ValueError("review current typed value does not match its source")
        sides = (self.historical_before, self.historical_after, self.current_cell, self.after)
        if (not all(side.present for side in sides) or self.after != self.historical_before
                or canonical_json(self.current_cell.value) != canonical_json(self.historical_after.value)
                or self.current_cell.column_kind != self.historical_after.column_kind
                or self.after.column_kind != self.current_cell.column_kind
                or canonical_json(self.current_cell.value) == canonical_json(self.after.value)):
            raise ValueError("review must undo one existing changed typed scalar")
        expected, start, end = canonical_cell_projection(self.current_schema_source, self.current_shard_source,
                                                        self.row_id, self.column_id, self.after)
        if (expected != projected or self.value_start != start or self.value_end != end
                or hashlib.sha256(schema_raw).hexdigest() != self.schema_source_digest
                or hashlib.sha256(source).hexdigest() != self.shard_source_digest
                or hashlib.sha256(projected).hexdigest() != self.projected_shard_digest
                or self.shard_source_digest == self.projected_shard_digest
                or len(self.diff.encode("utf-8")) > MAX_DIFF_BYTES):
            raise ValueError("review must preserve every raw byte outside the selected scalar")
        if len(canonical_json(self.model_dump(mode="json"))) > MAX_PUBLIC_BYTES:
            raise ValueError("cell review exceeds the UTF-8 JSON public budget")
        return self


class CellHistoryRevertCheckpointFile(StrictModel):
    path: str = Field(max_length=4096)
    digest: Digest


class CellHistoryRevertCheckpoint(StrictModel):
    initial_head_oid: GitOid
    commit_oid: GitOid
    sheet_id: Id
    files: list[CellHistoryRevertCheckpointFile] = Field(min_length=2, max_length=2)
    committed: Literal[True] = True
    verified_at: str

    @model_validator(mode="after")
    def complete_current_files(self) -> Self:
        require_prefix(self.sheet_id, "sheet")
        paths = [file.path for file in self.files]
        if paths != sorted(set(paths)) or f"sheets/{self.sheet_id}/schema.json" not in paths:
            raise ValueError("cell checkpoint requires exactly one schema and one selected shard")
        for path in paths:
            validate_sheet_path(path, self.sheet_id, schema=path.endswith("/schema.json"))
        return self


class CellHistoryRevertExecution(StrictModel):
    kind: Literal["deterministic_cell_history_revert"] = "deterministic_cell_history_revert"
    provider: Literal["none"] = "none"
    model_invoked: Literal[False] = False
    real_cli_blocked: Literal[True] = True


class CellHistoryRevertLimits(StrictModel):
    max_jobs: Literal[32] = 32
    max_actions: Literal[32] = 32
    max_record_bytes: Literal[33554432] = MAX_RECORD_BYTES
    max_total_record_bytes: Literal[268435456] = MAX_TOTAL_RECORD_BYTES
    max_public_bytes: Literal[4194304] = MAX_PUBLIC_BYTES
    max_schema_bytes: Literal[262144] = MAX_SCHEMA_BYTES
    max_shard_bytes: Literal[1048576] = MAX_SHARD_BYTES
    max_cell_bytes: Literal[65536] = MAX_CELL_BYTES
    max_diff_bytes: Literal[262144] = MAX_DIFF_BYTES


class CellHistoryRevertView(StrictModel):
    available: Literal[True] = True
    id: CellHistoryRevertId
    project_id: Id
    sheet_id: Id
    row_id: Id
    column_id: Id
    request_id: Id
    preview_digest: Digest
    revision: int = Field(ge=1, le=1000000)
    status: Literal["ready", "applied", "discarded", "conflicted"]
    freshness: Literal["current", "historical", "conflicted"]
    created_at: str
    finished_at: str | None = None
    preview: CellHistoryRevertPreview
    checkpoint_status: Literal["not_started", "pending", "recorded"] = "not_started"
    checkpoint: CellHistoryRevertCheckpoint | None = None
    receipt: ProposalReceipt | None = None
    error: ProposalError | None = None
    execution: CellHistoryRevertExecution = Field(default_factory=CellHistoryRevertExecution)
    limits: CellHistoryRevertLimits = Field(default_factory=CellHistoryRevertLimits)

    @model_validator(mode="after")
    def closed_lifecycle(self) -> Self:
        for value, prefix in ((self.project_id, "proj"), (self.sheet_id, "sheet"),
                              (self.row_id, "row"), (self.column_id, "col"), (self.request_id, "req")):
            require_prefix(value, prefix)
        if (self.preview.sheet_id != self.sheet_id or self.preview.row_id != self.row_id
                or self.preview.column_id != self.column_id or self.preview.digest != self.preview_digest):
            raise ValueError("cell undo identity differs from its immutable preview")
        if (self.checkpoint_status == "recorded") != (self.checkpoint is not None):
            raise ValueError("a recorded cell checkpoint requires actual Git evidence")
        if self.checkpoint is not None:
            expected = sorted([(self.preview.schema_path, self.preview.schema_source_digest),
                               (self.preview.shard_path, self.preview.shard_source_digest)])
            if (self.checkpoint.sheet_id != self.sheet_id or self.checkpoint.initial_head_oid != self.preview.head_oid
                    or [(file.path, file.digest) for file in self.checkpoint.files] != expected):
                raise ValueError("cell checkpoint differs from the reviewed schema and selected shard")
        # ``checkpoint`` is legacy evidence of the earlier flow that committed
        # before applying. New applies save without committing (ADR 0111).
        if (self.status == "applied") != (self.receipt is not None):
            raise ValueError("cell undo publication requires an actual mutation receipt")
        if self.status in {"applied", "discarded", "conflicted"} and self.finished_at is None:
            raise ValueError("a terminal cell undo requires a finish time")
        if len(canonical_json(self.model_dump(mode="json"))) > MAX_PUBLIC_BYTES:
            raise ValueError("cell undo view exceeds its actual UTF-8 JSON public budget")
        return self


CellHistoryRevertPrepareResult = Annotated[
    CellHistoryRevertView | CellHistoryRevertUnavailable, Field(discriminator="available"),
]


class CellHistoryRevertPrepareResponse(RootModel[CellHistoryRevertPrepareResult]):
    """Unsupported targets never become a successful mutation review."""


CELL_HISTORY_REVERT_SCHEMAS = {
    "cell-history-revert-prepare": CellHistoryRevertPrepareInput,
    "cell-history-revert-decision": CellHistoryRevertDecisionInput,
    "cell-history-revert-preview": CellHistoryRevertPreview,
    "cell-history-revert-view": CellHistoryRevertView,
    "cell-history-revert-prepare-result": CellHistoryRevertPrepareResponse,
}
