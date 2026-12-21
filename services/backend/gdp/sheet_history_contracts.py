"""Closed, source-proven sheet Git history views; no mutation authority."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator

from gdp.contracts import Column, Digest, Id, SafeInteger, Status, canonical_json, json_digest, require_prefix, row_shard
from gdp.history_contracts import DocumentHistoryCommit, GitOid, HistoryJsonValue, HistoryModel, HistoryPath
from gdp.project_config import ProjectError
from gdp.sheet_history_projection import (
    MAX_CELL_CHANGES, MAX_CELLS, MAX_COLUMNS, MAX_ROWS, MAX_SCHEMA_BYTES,
    MAX_SHARD_BYTES, MAX_SHARDS, MAX_VERSION_BYTES, sheet_change, sheet_version,
    source_file, validate_sheet_path,
)

SheetHistoryScalar = str | SafeInteger | bool | None
SheetHistoryColumnKind = Literal["text", "integer", "decimal", "boolean", "enum", "ref", "asset_ref", "formula"]
SheetHistoryExclusion = Literal[
    "formula_results", "media_contents", "restore", "uncommitted_changes",
    "other_sheet_row_column_validation", "reference_resolution",
]
SHEET_HISTORY_EXCLUSIONS: list[SheetHistoryExclusion] = [
    "formula_results", "media_contents", "restore", "uncommitted_changes",
    "other_sheet_row_column_validation", "reference_resolution",
]


class SheetHistoryLimits(HistoryModel):
    max_page_commits: Literal[100] = 100
    max_tree_bytes: Literal[1048576] = 1048576
    max_tree_paths: Literal[8192] = 8192
    max_schema_paths: Literal[128] = 128
    max_schema_index_bytes: Literal[4194304] = 4194304
    max_schema_bytes: Literal[262144] = 262144
    max_shard_bytes: Literal[1048576] = 1048576
    max_version_bytes: Literal[4194304] = 4194304
    max_projected_source_bytes: Literal[8388608] = 8388608
    max_projected_rows: Literal[4000] = 4000
    max_projected_stored_cells: Literal[40000] = 40000
    max_shards: Literal[256] = 256
    max_rows: Literal[2000] = 2000
    max_columns: Literal[256] = 256
    max_stored_cells: Literal[20000] = 20000
    max_cell_changes: Literal[20000] = 20000
    max_request_object_bytes: Literal[33554432] = 33554432
    max_raw_diff_bytes: Literal[1048576] = 1048576
    max_public_bytes: Literal[16777216] = 16777216
    max_commit_message_bytes: Literal[65536] = 65536
    request_timeout_seconds: Literal[20] = 20


class SheetHistoryFile(HistoryModel):
    path: HistoryPath
    blob_oid: GitOid
    digest: Digest
    source: str = Field(max_length=MAX_SHARD_BYTES)

    @model_validator(mode="after")
    def exact_file(self) -> Self:
        try:
            expected = source_file(self.path, self.blob_oid, self.source.encode("utf-8"))
        except ProjectError as error:
            raise ValueError("historical sheet file proof is invalid") from error
        if self.digest != expected["digest"]:
            raise ValueError("historical file digest differs from its raw source")
        return self


class SheetHistoryColumn(HistoryModel):
    column_id: Id
    position: int = Field(ge=0, lt=MAX_COLUMNS)
    definition: dict[str, HistoryJsonValue]
    digest: Digest

    @model_validator(mode="after")
    def exact_column(self) -> Self:
        require_prefix(self.column_id, "col")
        parsed = Column.model_validate(self.definition)
        if parsed.id != self.column_id or json_digest(self.definition) != self.digest:
            raise ValueError("historical column identity or digest differs from its raw definition")
        return self


class SheetHistoryRow(HistoryModel):
    row_id: Id
    shard: str = Field(pattern=r"^[0-9a-f]{2}$")
    status: Status
    values: dict[Id, SheetHistoryScalar]
    digest: Digest

    @model_validator(mode="after")
    def exact_row(self) -> Self:
        require_prefix(self.row_id, "row")
        for column_id in self.values:
            require_prefix(column_id, "col")
        if row_shard(self.row_id) != self.shard:
            raise ValueError("historical row belongs to a different fixed shard")
        raw = {"row_id": self.row_id, "status": self.status, "values": self.values}
        if json_digest(raw) != self.digest:
            raise ValueError("historical row digest differs from its exact typed scalar values")
        return self


class SheetHistoryVersion(HistoryModel):
    sheet_id: Id
    path: HistoryPath
    digest: Digest
    schema_digest: Digest
    schema_file: SheetHistoryFile
    shards: list[SheetHistoryFile] = Field(max_length=MAX_SHARDS)
    metadata: dict[str, HistoryJsonValue]
    columns: list[SheetHistoryColumn] = Field(min_length=1, max_length=MAX_COLUMNS)
    rows: list[SheetHistoryRow] = Field(max_length=MAX_ROWS)

    @model_validator(mode="after")
    def source_projection(self) -> Self:
        require_prefix(self.sheet_id, "sheet")
        validate_sheet_path(self.path, self.sheet_id, schema=True)
        if self.schema_file.path != self.path:
            raise ValueError("historical schema source path differs from its owner")
        if len({file.path for file in self.shards}) != len(self.shards):
            raise ValueError("duplicate historical shard path")
        if len(self.schema_file.source.encode("utf-8")) > MAX_SCHEMA_BYTES:
            raise ValueError("historical schema source exceeds the byte budget")
        if sum(len(row.values) for row in self.rows) > MAX_CELLS:
            raise ValueError("historical stored cell count exceeds the budget")
        if sum(len(file.source.encode("utf-8")) for file in [self.schema_file, *self.shards]) > MAX_VERSION_BYTES:
            raise ValueError("historical selected sheet source exceeds the byte budget")
        try:
            expected = sheet_version(self.path, self.schema_file.blob_oid, self.schema_file.source.encode("utf-8"),
                {file.path: (file.blob_oid, file.source.encode("utf-8")) for file in self.shards})
        except ProjectError as error:
            raise ValueError("historical source cannot prove the complete selected sheet") from error
        if canonical_json(expected) != canonical_json(self.model_dump(mode="json")):
            raise ValueError("historical sheet projection differs from its own exact original schema and shards")
        return self


class SheetHistoryMetadataChange(HistoryModel):
    field: str = Field(min_length=1, max_length=4096)
    before_present: bool
    after_present: bool
    before: HistoryJsonValue
    after: HistoryJsonValue

    @model_validator(mode="after")
    def presence(self) -> Self:
        if not self.before_present and self.before is not None or not self.after_present and self.after is not None:
            raise ValueError("an absent historical metadata value cannot contain data")
        return self


class SheetHistoryColumnChange(HistoryModel):
    column_id: Id
    changes: list[Literal["added", "removed", "definition", "kind", "reordered"]] = Field(min_length=1, max_length=5)
    before: SheetHistoryColumn | None
    after: SheetHistoryColumn | None

    @model_validator(mode="after")
    def fixed_identity(self) -> Self:
        require_prefix(self.column_id, "col")
        if (not self.before and not self.after or len(set(self.changes)) != len(self.changes)
                or any(column.column_id != self.column_id for column in (self.before, self.after) if column is not None)):
            raise ValueError("historical column change requires unique flags and matching fixed identities")
        return self


class SheetHistoryRowChange(HistoryModel):
    row_id: Id
    changes: list[Literal["added", "removed", "status"]] = Field(min_length=1, max_length=3)
    before: SheetHistoryRow | None
    after: SheetHistoryRow | None

    @model_validator(mode="after")
    def fixed_identity(self) -> Self:
        require_prefix(self.row_id, "row")
        if (not self.before and not self.after or len(set(self.changes)) != len(self.changes)
                or any(row.row_id != self.row_id for row in (self.before, self.after) if row is not None)):
            raise ValueError("historical row change requires unique flags and matching fixed identities")
        return self


class SheetHistoryCellSide(HistoryModel):
    present: bool
    value: SheetHistoryScalar
    column_kind: SheetHistoryColumnKind | None
    column_label: str | None

    @model_validator(mode="after")
    def typed_presence(self) -> Self:
        if (self.column_kind is None) != (self.column_label is None):
            raise ValueError("a historical cell requires both its column kind and label")
        if not self.present and self.value is not None:
            raise ValueError("an absent historical cell cannot contain a value")
        if self.present and self.column_kind in {None, "formula"}:
            raise ValueError("a stored historical cell requires a non-formula column")
        if self.present and self.value is not None:
            if self.column_kind == "integer" and type(self.value) is not int:
                raise ValueError("integer history cells require exact integers")
            if self.column_kind == "boolean" and type(self.value) is not bool:
                raise ValueError("boolean history cells require exact booleans")
            if self.column_kind not in {"integer", "boolean"} and not isinstance(self.value, str):
                raise ValueError("text, reference and decimal history cells require exact strings")
        return self


class SheetHistoryCellChange(HistoryModel):
    row_id: Id
    column_id: Id
    changes: list[Literal["added", "removed", "value", "type"]] = Field(min_length=1, max_length=4)
    before: SheetHistoryCellSide
    after: SheetHistoryCellSide

    @model_validator(mode="after")
    def fixed_identity(self) -> Self:
        require_prefix(self.row_id, "row")
        require_prefix(self.column_id, "col")
        if len(set(self.changes)) != len(self.changes) or not (self.before.present or self.after.present):
            raise ValueError("historical cell change requires unique flags and at least one stored value")
        return self


class SheetHistoryEntry(HistoryModel):
    commit: DocumentHistoryCommit
    before_path: HistoryPath | None
    after_path: HistoryPath | None
    source_changed: bool
    path_changed: bool

    @model_validator(mode="after")
    def actual_paths(self) -> Self:
        for path in (self.before_path, self.after_path):
            if path is not None:
                validate_sheet_path(path, schema=True)
        if self.before_path is None and self.after_path is None or not self.source_changed and not self.path_changed:
            raise ValueError("a sheet history entry requires actual selected source changes")
        if self.path_changed != (self.before_path != self.after_path):
            raise ValueError("sheet history path change differs from its actual versions")
        return self


class SheetHistoryList(HistoryModel):
    format_version: Literal[1] = 1
    project_id: Id
    sheet_id: Id
    head_oid: GitOid | None
    scope: Literal["first_parent"] = "first_parent"
    items: list[SheetHistoryEntry] = Field(max_length=100)
    offset: int = Field(ge=0, le=1000000)
    limit: int = Field(ge=1, le=100)
    scanned_commits: int = Field(ge=0, le=100)
    next_offset: int | None = Field(ge=0, le=1000100)
    has_more: bool
    shallow: bool
    limits: SheetHistoryLimits = Field(default_factory=SheetHistoryLimits)
    exclusions: list[SheetHistoryExclusion] = Field(default_factory=lambda: list(SHEET_HISTORY_EXCLUSIONS))

    @model_validator(mode="after")
    def complete_page(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.sheet_id, "sheet")
        if self.exclusions != SHEET_HISTORY_EXCLUSIONS:
            raise ValueError("sheet history must state the exact implemented read scope")
        if len(self.items) > min(self.limit, self.scanned_commits):
            raise ValueError("sheet history entries exceed the observed scan coverage")
        if self.has_more != (self.next_offset is not None) or self.next_offset is not None and self.next_offset != self.offset + self.scanned_commits:
            raise ValueError("sheet history continuation must use the scanned commit offset")
        if self.head_oid is None and (self.items or self.scanned_commits or self.has_more):
            raise ValueError("unborn sheet history cannot contain committed entries")
        oids = [entry.commit.commit_oid for entry in self.items]
        if len(set(oids)) != len(oids):
            raise ValueError("duplicate sheet history commit entry")
        for entry in self.items:
            for path in (entry.before_path, entry.after_path):
                if path is not None:
                    validate_sheet_path(path, self.sheet_id, schema=True)
        return self


class SheetHistoryDetail(HistoryModel):
    format_version: Literal[1] = 1
    project_id: Id
    sheet_id: Id
    head_oid: GitOid
    commit: DocumentHistoryCommit
    parent_oid: GitOid | None
    coverage: Literal["complete_selected_sheet"] = "complete_selected_sheet"
    before: SheetHistoryVersion | None
    after: SheetHistoryVersion | None
    metadata_changes: list[SheetHistoryMetadataChange] = Field(max_length=100)
    column_changes: list[SheetHistoryColumnChange] = Field(max_length=512)
    row_changes: list[SheetHistoryRowChange] = Field(max_length=4000)
    cell_changes: list[SheetHistoryCellChange] = Field(max_length=MAX_CELL_CHANGES)
    raw_diff: str = Field(max_length=1048576)
    source_changed: bool
    path_changed: bool
    shallow: bool
    limits: SheetHistoryLimits = Field(default_factory=SheetHistoryLimits)
    exclusions: list[SheetHistoryExclusion] = Field(default_factory=lambda: list(SHEET_HISTORY_EXCLUSIONS))

    @model_validator(mode="after")
    def exact_comparison(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.sheet_id, "sheet")
        if self.exclusions != SHEET_HISTORY_EXCLUSIONS or len(self.raw_diff.encode("utf-8")) > 1048576:
            raise ValueError("historical raw diff or read scope exceeds its exact contract")
        if self.commit.parent_oids:
            if self.parent_oid not in self.commit.parent_oids:
                raise ValueError("sheet history must compare an actual direct parent")
        elif self.parent_oid is not None or self.before is not None:
            raise ValueError("root sheet history compares against absence")
        if self.before is None and self.after is None:
            raise ValueError("selected sheet must exist in at least one historical version")
        try:
            expected = sheet_change(self.sheet_id, self.before.model_dump(mode="json") if self.before else None,
                self.after.model_dump(mode="json") if self.after else None)
        except ProjectError as error:
            raise ValueError("selected sheet comparison cannot be proven") from error
        actual = self.model_dump(mode="json", include=set(expected))
        if canonical_json(actual) != canonical_json(expected):
            raise ValueError("sheet semantic history differs from the complete original fixed-ID comparison")
        return self


SHEET_HISTORY_SCHEMAS = {
    "sheet-history-list": SheetHistoryList,
    "sheet-history-detail": SheetHistoryDetail,
}
