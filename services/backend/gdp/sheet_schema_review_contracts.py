"""Explicit column definitions and complete, fixed schema-migration reviews."""
from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from gdp.contracts import Column, Digest, Id, SheetSchema, StrictModel, require_prefix
from gdp.decision_contracts import ProposalError, ProposalReceipt, ProposalStatus
from gdp.sheet_import_contracts import SheetImportCheckpoint

SchemaReviewId = Annotated[str, Field(pattern=r"^sreview_[a-f0-9]{32}$")]


class SheetSchemaReviewPrepareInput(StrictModel):
    request_id: Id
    sheet_id: Id
    expected_schema_digest: Digest
    columns: list[Column] = Field(min_length=1, max_length=256)
    column_mapping: dict[Id, Id | None] = Field(default_factory=dict, max_length=256)
    description: str = Field(min_length=1, max_length=2000)
    allow_value_loss: bool = False

    @model_validator(mode="after")
    def identity(self) -> Self:
        require_prefix(self.request_id, "req")
        require_prefix(self.sheet_id, "sheet")
        for old, new in self.column_mapping.items():
            require_prefix(old, "col")
            if new is not None:
                require_prefix(new, "col")
        if len({column.id for column in self.columns}) != len(self.columns) or not self.description.strip():
            raise ValueError("unique fixed columns and a migration description are required")
        return self


class SheetSchemaReviewDecisionInput(StrictModel):
    request_id: Id
    expected_preview_digest: Digest

    @model_validator(mode="after")
    def identity(self) -> Self:
        require_prefix(self.request_id, "req")
        return self


class SheetSchemaReviewPreview(StrictModel):
    digest: Digest
    before_schema: SheetSchema
    after_schema: SheetSchema
    total_rows: int = Field(ge=0)
    affected_row_ids: list[Id] = Field(max_length=10000)
    added_column_ids: list[Id] = Field(max_length=256)
    removed_column_ids: list[Id] = Field(max_length=256)
    discarded_values: int = Field(ge=0)
    changed_files: list[str] = Field(max_length=257)
    diff: str = Field(max_length=262144)
    warnings: list[str] = Field(max_length=32)
    head_oid: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
    read_digest: Digest

    @model_validator(mode="after")
    def scope(self) -> Self:
        if self.before_schema.id != self.after_schema.id:
            raise ValueError("a migration retains its sheet identity")
        for value in self.affected_row_ids:
            require_prefix(value, "row")
        old = {column.id for column in self.before_schema.columns}
        new = {column.id for column in self.after_schema.columns}
        if (self.added_column_ids != sorted(new - old) or self.removed_column_ids != sorted(old - new)
                or len(set(self.affected_row_ids)) != len(self.affected_row_ids)
                or len(self.affected_row_ids) > self.total_rows
                or len(set(self.changed_files)) != len(self.changed_files)
                or bool(self.changed_files) != bool(self.diff)):
            raise ValueError("migration impact must describe the complete actual projection")
        return self


class SheetSchemaReviewSummary(StrictModel):
    id: SchemaReviewId
    project_id: Id
    storage: Literal["local"]
    sheet_id: Id
    request_id: Id
    expected_schema_digest: Digest
    preview_digest: Digest
    revision: int = Field(ge=1)
    status: ProposalStatus
    freshness: Literal["current", "historical", "conflicted"]
    created_at: str
    finished_at: str | None = None
    error: ProposalError | None = None


class SheetSchemaReviewView(SheetSchemaReviewSummary):
    preview: SheetSchemaReviewPreview | None
    # Legacy: reviews applied before ADR 0111 recorded a Git checkpoint commit.
    checkpoint: SheetImportCheckpoint | None = None
    receipt: ProposalReceipt | None = None

    @model_validator(mode="after")
    def lifecycle(self) -> Self:
        if (self.status == "ready") != (self.finished_at is None):
            raise ValueError("terminal reviews require their completion time")
        expected = "conflicted" if self.status == "conflicted" else "historical" if self.status in {"applied", "discarded"} else "current"
        if self.freshness != expected:
            raise ValueError("review freshness must distinguish original decisions")
        if self.status == "conflicted":
            if self.preview is not None or self.receipt is not None or self.error is None:
                raise ValueError("conflicted reviews do not expose a current preview")
        elif (self.preview is None or self.preview.digest != self.preview_digest
                or self.preview.before_schema.id != self.sheet_id or self.error is not None):
            raise ValueError("review preview must retain the fixed sheet and digest")
        if (self.status == "applied") != (self.receipt is not None):
            raise ValueError("only actual applied reviews have a mutation receipt")
        if self.preview is not None and (self.status == "no_change" and self.preview.changed_files
                or self.status in {"ready", "applied"} and not self.preview.changed_files):
            raise ValueError("review lifecycle must match the actual mutation impact")
        return self


class SheetSchemaReviewList(StrictModel):
    project_id: Id
    storage: Literal["local"]
    sheet_id: Id
    items: list[SheetSchemaReviewSummary]
    total: int = Field(ge=0)
    limit: int = Field(ge=1, le=50)
    offset: int = Field(ge=0, le=1000)
    digest: Digest


SHEET_SCHEMA_REVIEW_SCHEMAS = {
    "sheet-schema-review-prepare": SheetSchemaReviewPrepareInput,
    "sheet-schema-review-decision": SheetSchemaReviewDecisionInput,
    "sheet-schema-review-preview": SheetSchemaReviewPreview,
    "sheet-schema-review-view": SheetSchemaReviewView,
    "sheet-schema-review-list": SheetSchemaReviewList,
}
