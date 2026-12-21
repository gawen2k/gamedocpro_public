"""Version 1 exchange contracts; validation does not grant mutation permission.

Short prefixed IDs are accepted for explicit fixtures. Production creation uses
``new_id``; checking that a supplied ID was issued by the app belongs to M1.
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

Id = Annotated[str, Field(pattern=r"^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Status = Literal["idea", "draft", "review", "approved", "archived"]
Scalar = str | int | bool | None
SafeInteger = Annotated[int, Field(ge=-9007199254740991, le=9007199254740991)]


def new_id(prefix: str) -> str:
    """Issue an app-owned UUID ID; never derive identity from a user label."""
    if prefix not in {
        "project",
        "doc",
        "blk",
        "sheet",
        "col",
        "row",
        "asset",
        "view",
        "req",
        "op",
        "capture",
        "conv",
        "msg",
        "settings",
        "changeset",
    }:
        raise ValueError("unsupported ID prefix")
    return f"{prefix}_{uuid4()}"


def canonical_json(value: JsonValue) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def json_digest(value: JsonValue) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def row_shard(row_id: str) -> str:
    return hashlib.sha256(row_id.encode("utf-8")).hexdigest()[:2]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    @field_validator("format_version", mode="before", check_fields=False)
    @classmethod
    def strict_version(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("format_version requires an integer, excluding booleans")
        return value


class DocumentMetadata(StrictModel):
    format_version: Literal[1]
    id: Id
    title: str
    module: str
    status: Status
    summary: str
    tags: list[str]
    aliases: list[str]
    related_ids: list[Id]
    source_capture_id: Id | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def document_id(self) -> Self:
        require_prefix(self.id, "doc")
        if self.source_capture_id is not None:
            require_prefix(self.source_capture_id, "capture")
        return self


def require_prefix(value: str, prefix: str) -> None:
    if not value.startswith(prefix + "_"):
        raise ValueError(f"expected {prefix} ID")


class FormulaLiteral(StrictModel):
    op: Literal["literal"]
    value: Scalar


class FormulaColumn(StrictModel):
    op: Literal["column"]
    column_id: Id


class FormulaCall(StrictModel):
    op: Literal[
        "add",
        "subtract",
        "multiply",
        "divide",
        "eq",
        "lt",
        "lte",
        "gt",
        "gte",
        "min",
        "max",
        "round",
        "coalesce",
        "lookup",
    ]
    args: list[FormulaNode] = Field(min_length=1, max_length=32)


FormulaNode = Annotated[FormulaLiteral | FormulaColumn | FormulaCall, Field(discriminator="op")]
FormulaCall.model_rebuild()


class ColumnConstraints(StrictModel):
    minimum: SafeInteger | None = None
    maximum: SafeInteger | None = None
    scale: Annotated[int, Field(ge=0, le=28)] | None = None
    rounding: Literal["half_even", "half_up", "down"] | None = None
    enum_values: list[str] | None = None
    unique: bool = False
    ref_kind: Literal["row", "doc", "sheet", "asset"] | None = None

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("minimum exceeds maximum")
        if self.enum_values is not None and len(set(self.enum_values)) != len(self.enum_values):
            raise ValueError("duplicate enum value")
        return self


class Column(StrictModel):
    id: Id
    label: str
    kind: Literal["text", "integer", "decimal", "boolean", "enum", "ref", "asset_ref", "formula"]
    description: str
    nullable: bool
    editable: bool
    unit: str | None = None
    default: Scalar = None
    constraints: ColumnConstraints = Field(default_factory=ColumnConstraints)
    formula: FormulaNode | None = None

    @model_validator(mode="after")
    def column_shape(self) -> Self:
        require_prefix(self.id, "col")
        if self.kind == "formula":
            if self.editable or self.formula is None:
                raise ValueError("formula columns require an AST and must be read-only")
        elif self.formula is not None:
            raise ValueError("only formula columns may define a formula")
        if self.kind == "decimal" and (
            self.constraints.scale is None or self.constraints.rounding is None
        ):
            raise ValueError("decimal requires explicit scale and rounding")
        if self.kind == "enum" and not self.constraints.enum_values:
            raise ValueError("enum requires values")
        if self.kind == "ref" and self.constraints.ref_kind is None:
            raise ValueError("ref requires target kind")
        if self.default is not None:
            validate_cell(self, self.default)
        return self


class SheetSchema(StrictModel):
    format_version: Literal[1]
    id: Id
    title: str
    module: str
    status: Status
    description: str
    tags: list[str]
    aliases: list[str]
    related_ids: list[Id]
    columns: list[Column] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_columns(self) -> Self:
        require_prefix(self.id, "sheet")
        if len({col.id for col in self.columns}) != len(self.columns):
            raise ValueError("duplicate column ID")
        return self


class SheetRow(StrictModel):
    row_id: Id
    status: Status
    values: dict[Id, Scalar]

    @model_validator(mode="after")
    def ids(self) -> Self:
        require_prefix(self.row_id, "row")
        for col_id in self.values:
            require_prefix(col_id, "col")
        return self


def validate_cell(column: Column, value: Scalar) -> None:
    """Validate stored scalar type without coercing strings, floats or null."""
    if column.kind == "formula":
        raise ValueError("formula results are derived, not stored")
    if value is None:
        if not column.nullable:
            raise ValueError(f"{column.id} is not nullable")
        return
    kind = column.kind
    if kind == "integer":
        if type(value) is not int or not -9007199254740991 <= value <= 9007199254740991:
            raise ValueError("integer requires a JavaScript-safe integer, excluding booleans")
        if column.constraints.minimum is not None and value < column.constraints.minimum:
            raise ValueError("integer below minimum")
        if column.constraints.maximum is not None and value > column.constraints.maximum:
            raise ValueError("integer above maximum")
    elif kind == "boolean":
        if type(value) is not bool:
            raise ValueError("boolean requires true or false")
    else:
        if not isinstance(value, str):
            raise ValueError(f"{kind} requires a string")
        if kind == "decimal":
            scale = column.constraints.scale
            assert scale is not None
            pattern = r"-?(?:0|[1-9][0-9]*)" + (rf"\.[0-9]{{{scale}}}" if scale else "")
            if not re.fullmatch(pattern, value) or (
                Decimal(value).is_zero() and value.startswith("-")
            ):
                raise ValueError("decimal must be a canonical fixed-scale string")
        elif kind == "enum" and value not in (column.constraints.enum_values or []):
            raise ValueError("enum value not allowed")
        elif kind in {"ref", "asset_ref"}:
            prefix = "asset" if kind == "asset_ref" else column.constraints.ref_kind
            if prefix is None or not re.fullmatch(rf"{prefix}_[A-Za-z0-9][A-Za-z0-9_-]*", value):
                raise ValueError("reference has wrong ID kind")


def validate_row(schema: SheetSchema, row: SheetRow) -> None:
    columns = {column.id: column for column in schema.columns}
    if set(row.values) - columns.keys():
        raise ValueError("unknown column")
    for column in schema.columns:
        if column.kind == "formula":
            if column.id in row.values:
                raise ValueError("formula output must not be stored")
            continue
        if column.id not in row.values:
            raise ValueError(f"missing column {column.id}")
        validate_cell(column, row.values[column.id])


class AssetBlob(StrictModel):
    sha256: Digest
    extension: Annotated[str, Field(pattern=r"^[a-z0-9]{1,10}$")]
    mime_type: str
    size_bytes: Annotated[int, Field(ge=0)]


class Asset(StrictModel):
    format_version: Literal[1]
    id: Id
    kind: Literal["image", "audio", "video", "file"]
    module: str
    status: Status
    title: str
    description: str
    description_status: Literal["provided", "missing", "needs_review"]
    tags: list[str]
    source_capture_id: Id | None
    blob: AssetBlob
    original_filename: str | None = None

    @model_validator(mode="after")
    def ids(self) -> Self:
        require_prefix(self.id, "asset")
        if self.source_capture_id is not None:
            require_prefix(self.source_capture_id, "capture")
        if self.description_status == "missing" and self.description:
            raise ValueError("missing description must be empty")
        return self


class ReadSetEntry(StrictModel):
    resource_id: Id
    digest: Digest
    block_id: Id | None = None
    row_id: Id | None = None
    column_id: Id | None = None
    kind: Literal["resource", "block", "row", "schema", "query"] = "resource"

    @model_validator(mode="after")
    def target(self) -> Self:
        if self.block_id is not None:
            require_prefix(self.block_id, "blk")
        if self.row_id is not None:
            require_prefix(self.row_id, "row")
        if self.column_id is not None:
            require_prefix(self.column_id, "col")
        if self.block_id is not None and self.row_id is not None:
            raise ValueError("block and row targets are mutually exclusive")
        if self.column_id is not None and self.row_id is None:
            raise ValueError("column requires a row target")
        if self.kind == "block" and self.block_id is None:
            raise ValueError("block digest requires block ID")
        if self.kind == "row" and self.row_id is None:
            raise ValueError("row digest requires row ID")
        return self


class Reference(ReadSetEntry):
    label: str


class BlockInput(StrictModel):
    id: Id
    kind: Literal["gd-block", "gd-media", "gd-sheet"]
    body: str
    attrs: dict[str, str] = Field(default_factory=dict)


class CreateDocument(StrictModel):
    op: Literal["create_document"]
    metadata: DocumentMetadata
    blocks: list[BlockInput]


class ReplaceBlock(StrictModel):
    op: Literal["replace_block"]
    resource_id: Id
    block_id: Id
    expected_digest: Digest
    body: str


class InsertBlock(StrictModel):
    op: Literal["insert_block"]
    resource_id: Id
    after_block_id: Id | None
    block: BlockInput
    expected_digest: Digest


class MoveBlocks(StrictModel):
    op: Literal["move_blocks"]
    source_id: Id
    target_id: Id
    block_ids: list[Id] = Field(min_length=1)
    after_block_id: Id | None


class MetadataPatch(StrictModel):
    title: str | None = None
    summary: str | None = None
    tags: list[str] | None = None
    aliases: list[str] | None = None
    status: Status | None = None
    related_ids: list[Id] | None = None


class PatchMetadata(StrictModel):
    op: Literal["patch_metadata"]
    resource_id: Id
    expected_digest: Digest
    patch: MetadataPatch


class ArchiveResource(StrictModel):
    op: Literal["archive_resource"]
    resource_id: Id
    redirect_id: Id | None
    expected_digest: Digest


class CreateSheet(StrictModel):
    op: Literal["create_sheet"]
    schema_: SheetSchema = Field(alias="schema")


class InsertRows(StrictModel):
    op: Literal["insert_rows"]
    sheet_id: Id
    expected_schema_digest: Digest
    rows: list[SheetRow] = Field(min_length=1)


class CellPatch(StrictModel):
    row_id: Id
    column_id: Id
    value: Scalar
    expected_row_digest: Digest


class PatchCells(StrictModel):
    op: Literal["patch_cells"]
    sheet_id: Id
    expected_schema_digest: Digest
    cells: list[CellPatch] = Field(min_length=1)


class ArchiveRows(StrictModel):
    op: Literal["archive_rows"]
    sheet_id: Id
    row_ids: list[Id] = Field(min_length=1)


class SchemaMigration(StrictModel):
    description: str
    column_mapping: dict[Id, Id | None]
    affected_row_ids: list[Id]


class UpdateSheetSchema(StrictModel):
    op: Literal["update_sheet_schema"]
    sheet_id: Id
    expected_digest: Digest
    schema_: SheetSchema = Field(alias="schema")
    migration: SchemaMigration


# Optional media block layout (ADR 0117): bounded percentages and fixed alignment.
MEDIA_ALIGNS = ("left", "center", "right")
MEDIA_WIDTH_PATTERN = r"^(?:[1-9][0-9]?(?:\.[0-9]{1,2})?|100(?:\.0{1,2})?)%$"
MEDIA_SECTION_TEXT_FIELDS = ("text_above", "text_below")
MEDIA_SECTION_TEXT_LIMIT = 2000
MediaAlign = Literal["left", "center", "right"]
MediaWidth = Annotated[str, Field(pattern=MEDIA_WIDTH_PATTERN)]


class SetMediaLayout(StrictModel):
    """Set (value) or remove (null) a media block's layout; an omitted field stays as is."""

    op: Literal["set_media_layout"]
    resource_id: Id
    block_id: Id
    expected_digest: Digest
    align: MediaAlign | None = None
    width: MediaWidth | None = None
    body: str = Field(default="", max_length=2000)
    text_above: str = Field(default="", max_length=MEDIA_SECTION_TEXT_LIMIT)
    text_below: str = Field(default="", max_length=MEDIA_SECTION_TEXT_LIMIT)

    @model_validator(mode="after")
    def _one_change(self) -> Self:
        if not {"align", "width", "body", *MEDIA_SECTION_TEXT_FIELDS} & self.model_fields_set:
            raise ValueError("바꿀 미디어 속성이나 텍스트가 필요합니다.")
        return self


class ReplaceMediaReference(StrictModel):
    op: Literal["replace_media_reference"]
    target: ReadSetEntry
    asset_id: Id


class UpdateAssetDescription(StrictModel):
    op: Literal["update_asset_description"]
    asset_id: Id
    expected_digest: Digest
    description: str
    tags: list[str]
    source_capture_id: Id | None


class FilterPredicate(StrictModel):
    op: Literal["eq", "ne", "lt", "lte", "gt", "gte", "contains", "is_null"]
    column_id: Id
    value: Scalar


class FilterGroup(StrictModel):
    op: Literal["and", "or"]
    children: list[FilterNode] = Field(min_length=1, max_length=64)


FilterNode = Annotated[FilterPredicate | FilterGroup, Field(discriminator="op")]
FilterGroup.model_rebuild()


class SortSpec(StrictModel):
    column_id: Id
    direction: Literal["asc", "desc"]


class View(StrictModel):
    id: Id
    sheet_id: Id
    title: str
    filter: FilterNode | None
    sort: list[SortSpec]
    visible_columns: list[Id]


class UpsertView(StrictModel):
    op: Literal["upsert_view"]
    view: View
    expected_digest: Digest | None


class SettingPatch(StrictModel):
    path: Annotated[str, Field(pattern=r"^/(?:[A-Za-z0-9_-]+)(?:/[A-Za-z0-9_-]+)*$")]
    value: Scalar


class UpdateSettings(StrictModel):
    op: Literal["update_settings"]
    settings_id: Id
    expected_digest: Digest
    patches: list[SettingPatch] = Field(min_length=1)


Operation = Annotated[
    CreateDocument
    | ReplaceBlock
    | InsertBlock
    | MoveBlocks
    | PatchMetadata
    | ArchiveResource
    | CreateSheet
    | InsertRows
    | PatchCells
    | ArchiveRows
    | UpdateSheetSchema
    | ReplaceMediaReference
    | SetMediaLayout
    | UpdateAssetDescription
    | UpsertView
    | UpdateSettings,
    Field(discriminator="op"),
]


class ChangeSet(StrictModel):
    format_version: Literal[1]
    change_set_id: Id
    request_id: Id
    summary: str
    reason: str | None
    read_set: list[ReadSetEntry]
    operations: list[Operation] = Field(min_length=1, max_length=10000)
    warnings: list[str]


SCHEMA_MODELS: dict[str, type[BaseModel]] = {
    "document-metadata": DocumentMetadata,
    "sheet": SheetSchema,
    "row": SheetRow,
    "asset": Asset,
    "read-set-entry": ReadSetEntry,
    "reference": Reference,
    "change-set": ChangeSet,
}


def export_schemas() -> dict[str, dict[str, JsonValue]]:
    return {name: model.model_json_schema() for name, model in SCHEMA_MODELS.items()}
