"""Closed manifest for one saved sheet's reversible delimited-text bundle."""
from __future__ import annotations

from datetime import datetime
import hashlib
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from gdp.contracts import Digest, Id, StrictModel, json_digest, require_prefix

ExportFormat = Literal["csv", "tsv"]
StoredKind = Literal["text", "integer", "decimal", "boolean", "enum", "ref", "asset_ref"]
Count = Annotated[int, Field(ge=0, le=9007199254740991)]


class SheetExportLimits(StrictModel):
    max_file_bytes: Literal[8388608] = 8388608
    max_original_bytes: Literal[33554432] = 33554432
    max_shards: Literal[256] = 256
    max_columns: Literal[256] = 256
    max_rows: Literal[10000] = 10000
    max_stored_cells: Literal[100000] = 100000
    max_data_bytes: Literal[33554432] = 33554432
    max_manifest_bytes: Literal[33554432] = 33554432
    max_zip_bytes: Literal[67108864] = 67108864
    request_timeout_seconds: Literal[20] = 20


class SheetExportStorage(StrictModel):
    journal: Literal["initialized", "uninitialized"]
    generation: Count | None
    pending_count: Count | None
    saved: bool | None
    committed: bool | None

    @model_validator(mode="after")
    def known_state(self) -> Self:
        values = (self.generation, self.pending_count, self.saved, self.committed)
        if self.journal == "uninitialized" and any(value is not None for value in values):
            raise ValueError("uninitialized storage state is unknown")
        if self.journal == "initialized" and (any(value is None for value in values) or self.saved is not True
                or self.committed != (self.pending_count == 0)):
            raise ValueError("exports require completely saved pending work")
        return self


class SheetExportColumn(StrictModel):
    position: Annotated[int, Field(ge=2, le=257)]
    schema_position: Annotated[int, Field(ge=0, le=255)]
    column_id: Id
    label: str = Field(max_length=8388608)
    kind: StoredKind

    @field_validator("column_id")
    @classmethod
    def column_identity(cls, value: str) -> str:
        require_prefix(value, "col")
        return value


class SheetExportSourceFile(StrictModel):
    path: str = Field(min_length=1, max_length=4096)
    sha256: Digest
    size_bytes: Annotated[int, Field(ge=0, le=8388608)]


class SheetExportProfile(StrictModel):
    id: Literal["parkd-delimited-text-v1"] = "parkd-delimited-text-v1"
    encoding: Literal["utf-8"] = "utf-8"
    bom: Literal[True] = True
    line_ending: Literal["CRLF"] = "CRLF"
    quoting: Literal["all"] = "all"
    text_prefix: Literal["'"] = "'"
    null_token: Literal["\\N"] = "\\N"
    boolean_true: Literal["true"] = "true"
    boolean_false: Literal["false"] = "false"
    integer_plain_max_digits: Literal[15] = 15
    fixed_columns: list[Literal["row_id", "status"]] = Field(default_factory=lambda: ["row_id", "status"], min_length=2, max_length=2)


class SheetExportManifest(StrictModel):
    format_version: Literal[1] = 1
    project_id: Id
    sheet_id: Id
    observed_at: str = Field(max_length=32)
    storage_mode: Literal["local"]
    storage: SheetExportStorage
    format: ExportFormat
    data_file: Literal["data.csv", "data.tsv"]
    delimiter: Literal[",", "\t"]
    data_sha256: Digest
    schema_source: str = Field(max_length=8388608)
    schema_sha256: Digest
    source_files: list[SheetExportSourceFile] = Field(min_length=1, max_length=257)
    source_digest: Digest
    columns: list[SheetExportColumn] = Field(max_length=256)
    row_count: Annotated[int, Field(ge=0, le=10000)]
    column_count: Annotated[int, Field(ge=0, le=256)]
    formula_columns_excluded: Annotated[int, Field(ge=0, le=256)]
    row_order: Literal["row_id"] = "row_id"
    include_archived: Literal[True] = True
    profile: SheetExportProfile = Field(default_factory=SheetExportProfile)
    limits: SheetExportLimits = Field(default_factory=SheetExportLimits)

    @field_validator("project_id", "sheet_id")
    @classmethod
    def identity(cls, value: str, info) -> str:
        require_prefix(value, "proj" if info.field_name == "project_id" else "sheet")
        return value

    @field_validator("observed_at")
    @classmethod
    def utc_time(cls, value: str) -> str:
        if not value.endswith("Z") or datetime.fromisoformat(value).utcoffset().total_seconds() != 0:
            raise ValueError("UTC ISO 8601 required")
        return value

    @model_validator(mode="after")
    def bundle_identity(self) -> Self:
        if self.data_file != "data." + self.format or self.column_count != len(self.columns):
            raise ValueError("manifest format or column count differs")
        if self.delimiter != ("," if self.format == "csv" else "\t"):
            raise ValueError("manifest delimiter differs")
        if [column.position for column in self.columns] != list(range(2, len(self.columns) + 2)):
            raise ValueError("CSV positions must match the manifest order")
        if len({column.column_id for column in self.columns}) != len(self.columns):
            raise ValueError("duplicate exported column")
        if [column.schema_position for column in self.columns] != sorted({column.schema_position for column in self.columns}):
            raise ValueError("columns require the original schema order")
        if self.profile.fixed_columns != ["row_id", "status"]:
            raise ValueError("fixed columns must keep their order")
        from gdp.sheet_history_projection import validate_sheet_path

        for item in self.source_files:
            validate_sheet_path(item.path, self.sheet_id)
        paths = [item.path for item in self.source_files]
        if len(set(paths)) != len(paths) or f"sheets/{self.sheet_id}/schema.json" not in paths:
            raise ValueError("manifest source inventory differs")
        raw = self.schema_source.encode("utf-8")
        actual = hashlib.sha256(raw).hexdigest()
        schema_file = next(item for item in self.source_files if item.path == f"sheets/{self.sheet_id}/schema.json")
        if (actual != self.schema_sha256 or schema_file.sha256 != actual or schema_file.size_bytes != len(raw)
                or sum(item.size_bytes for item in self.source_files) > self.limits.max_original_bytes):
            raise ValueError("schema source or original inventory digest differs")
        proof = {"sheet_id": self.sheet_id, "source_files": [item.model_dump(mode="json")
                 for item in sorted(self.source_files, key=lambda item: item.path)]}
        if self.source_digest != json_digest(proof):
            raise ValueError("selected source snapshot digest differs")
        return self


SHEET_EXPORT_SCHEMAS = {"sheet-export-manifest": SheetExportManifest}
