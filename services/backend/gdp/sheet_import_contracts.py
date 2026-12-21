"""Closed source, explicit mapping, bounded review and opaque decision contracts."""
from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from gdp.contracts import ColumnConstraints, Digest, Id, Scalar, StrictModel, require_prefix
from gdp.decision_contracts import ProposalDecisionInput, ProposalError, ProposalReceipt
from gdp.history_contracts import GitOid
from gdp.sheet_export_contracts import StoredKind

SheetImportSourceId = Annotated[str, Field(pattern=r"^isource_[a-f0-9]{32}$")]
SheetImportId = Annotated[str, Field(pattern=r"^simport_[a-f0-9]{32}$")]
SheetImportSourceKind = Literal["csv", "tsv", "parkd_zip"]
SheetImportMode = Literal["new", "append", "patch", "own_zip"]
Count = Annotated[int, Field(ge=0, le=9007199254740991)]
ImportIssueCode = Literal[
    "invalid_utf8", "invalid_csv", "zip_invalid", "zip_entries", "zip_size", "zip_manifest", "zip_hash", "source_scope",
    "file_limit", "row_limit", "column_limit", "cell_limit", "empty_file", "row_width", "unmapped_column", "duplicate_mapping",
    "target_missing", "unknown_column", "unknown_row", "duplicate_row", "missing_column", "invalid_value", "readonly_column",
    "schema_mismatch", "row_status", "unsupported_mode", "source_changed", "unique_value", "reference_missing", "invalid_original",
    "operation_size",
]
MAX_PUBLIC_BYTES = 1048576
MAX_RECORD_BYTES = 160 * 1024 * 1024
MAX_TOTAL_RECORD_BYTES = 512 * 1024 * 1024


class SheetImportIssue(StrictModel):
    code: ImportIssueCode
    row_number: Count | None = None
    column_position: Annotated[int, Field(ge=0, le=257)] | None = None


class SheetImportSourcePreview(StrictModel):
    row_count: Annotated[int, Field(ge=0, le=10001)]
    column_count: Annotated[int, Field(ge=0, le=258)]
    headers: list[str] = Field(default_factory=list, max_length=256)
    rows: list[list[str]] = Field(max_length=10)
    samples_truncated: bool
    errors: list[SheetImportIssue] = Field(max_length=100)
    error_count: Count
    manifest_project_id: Id | None = None
    manifest_sheet_id: Id | None = None


class SheetImportSourceView(StrictModel):
    format_version: Literal[1] = 1
    id: SheetImportSourceId
    project_id: Id
    storage_mode: Literal["local"]
    request_id: Id
    kind: SheetImportSourceKind
    sha256: Digest
    size_bytes: Annotated[int, Field(ge=0, le=67108864)]
    created_at: str = Field(max_length=32)
    preview: SheetImportSourcePreview | None = None


class SheetImportColumnMap(StrictModel):
    position: Annotated[int, Field(ge=0, le=255)]
    column_id: Id | None = None
    label: str | None = Field(default=None, max_length=1024)
    kind: StoredKind | None = None
    nullable: bool | None = None
    null_token: str | None = Field(default=None, max_length=256)
    constraints: ColumnConstraints | None = None

    @model_validator(mode="after")
    def identity(self) -> Self:
        if self.column_id is not None:
            require_prefix(self.column_id, "col")
        return self


class SheetImportTargetColumn(StrictModel):
    id: Id
    label: str = Field(max_length=512)
    kind: Literal["text", "integer", "decimal", "boolean", "enum", "ref", "asset_ref", "formula"]
    nullable: bool
    editable: bool
    constraints: ColumnConstraints


class SheetImportTarget(StrictModel):
    sheet_id: Id
    title: str = Field(max_length=512)
    columns: list[SheetImportTargetColumn] = Field(max_length=256)


class SheetImportTargets(StrictModel):
    project_id: Id
    storage_mode: Literal["local"]
    targets: list[SheetImportTarget] = Field(max_length=128)
    truncated: bool


class SheetImportPrepareInput(StrictModel):
    request_id: Id
    source_id: SheetImportSourceId
    expected_source_sha256: Digest
    mode: SheetImportMode
    target_sheet_id: Id | None = None
    has_header: bool = True
    columns: list[SheetImportColumnMap] = Field(default_factory=list, max_length=256)
    row_id_position: Annotated[int, Field(ge=0, le=255)] | None = None
    title: str = Field(default="", max_length=200)
    module: str = Field(default="imported", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")

    @model_validator(mode="after")
    def identity(self) -> Self:
        require_prefix(self.request_id, "req")
        if self.target_sheet_id is not None:
            require_prefix(self.target_sheet_id, "sheet")
        return self


class SheetImportDecisionInput(ProposalDecisionInput):
    pass


class SheetImportCellSample(StrictModel):
    row_number: Count
    row_id: Id | None
    column_id: Id
    before_present: bool
    before: Scalar
    after: Scalar
    truncated: bool


class SheetImportCounts(StrictModel):
    source_rows: Count
    source_columns: Count
    inserted_rows: Count
    changed_rows: Count
    changed_cells: Count
    unchanged_rows: Count
    error_count: Count


class SheetImportPreview(StrictModel):
    digest: Digest
    counts: SheetImportCounts
    errors: list[SheetImportIssue] = Field(max_length=100)
    errors_truncated: bool
    cells: list[SheetImportCellSample] = Field(max_length=50)
    cells_truncated: bool
    mapped_column_ids: list[Id] = Field(max_length=256)
    read_digest: Digest
    head_oid: GitOid | None


class SheetImportCheckpointFile(StrictModel):
    path: str = Field(min_length=1, max_length=4096)
    digest: Digest | None


class SheetImportCheckpoint(StrictModel):
    initial_head_oid: GitOid
    commit_oid: GitOid
    sheet_id: Id
    files: list[SheetImportCheckpointFile] = Field(max_length=257)
    committed: Literal[True] = True
    verified_at: str = Field(max_length=32)


class SheetImportView(StrictModel):
    format_version: Literal[1] = 1
    id: SheetImportId
    project_id: Id
    request_id: Id
    source_id: SheetImportSourceId
    source_sha256: Digest
    source_kind: SheetImportSourceKind
    mode: SheetImportMode
    sheet_id: Id | None
    target_title: str = Field(max_length=512)
    status: Literal["invalid", "ready", "no_changes", "applied", "discarded", "conflicted"]
    preview_digest: Digest
    preview: SheetImportPreview
    created_at: str = Field(max_length=32)
    finished_at: str | None = Field(default=None, max_length=32)
    revision: Annotated[int, Field(ge=1, le=9007199254740991)] = 1
    # Legacy: imports applied before ADR 0111 recorded a Git checkpoint commit.
    # New imports never commit and keep "not_started"/None.
    checkpoint_status: Literal["not_started", "pending", "recorded"] = "not_started"
    checkpoint: SheetImportCheckpoint | None = None
    receipt: ProposalReceipt | None = None
    error: ProposalError | None = None

    @model_validator(mode="after")
    def consistency(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.request_id, "req")
        if self.sheet_id is not None:
            require_prefix(self.sheet_id, "sheet")
        if self.preview.digest != self.preview_digest:
            raise ValueError("review digest differs")
        if self.status == "invalid" and not self.preview.counts.error_count:
            raise ValueError("invalid review requires reported errors")
        if self.status in {"ready", "no_changes", "applied"} and self.preview.counts.error_count:
            raise ValueError("cell errors prohibit application")
        if self.status == "applied" and self.receipt is None:
            raise ValueError("applied imports require an actual receipt")
        if (self.checkpoint_status == "recorded") != (self.checkpoint is not None):
            raise ValueError("checkpoint state differs")
        return self


SHEET_IMPORT_SCHEMAS = {
    "sheet-import-source": SheetImportSourceView,
    "sheet-import-prepare": SheetImportPrepareInput,
    "sheet-import-decision": SheetImportDecisionInput,
    "sheet-import-view": SheetImportView,
    "sheet-import-targets": SheetImportTargets,
}
