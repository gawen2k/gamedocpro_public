"""Closed reference-graph query contracts derived from current originals.

References are rebuildable facts read from MD/JSON/JSONL originals. A query
result is a fixed-ID location list, never a replacement for the original text.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from gdp.contracts import Digest, Id, StrictModel, require_prefix
from gdp.search_contracts import SearchKind, SearchReference

ReferenceKind = Literal["embed_media", "embed_sheet", "embed_view", "link", "cell_ref", "related", "view_of"]
REFERENCE_KIND_ORDER: tuple[ReferenceKind, ...] = (
    "embed_media", "embed_sheet", "embed_view", "link", "cell_ref", "related", "view_of",
)
ReferenceDirection = Literal["incoming", "outgoing"]
ReferenceScope = Literal["contained", "exact"]
ReferenceArchive = Literal["current_first", "current_only", "archived_only"]
ReferenceTargetState = Literal["current", "archived", "moved", "missing"]

_RESOURCE_PREFIX = {"doc": "doc", "block": "doc", "sheet": "sheet", "row": "sheet",
                    "cell": "sheet", "asset": "asset", "view": "view"}


class ReferenceTarget(StrictModel):
    """A fixed location without an observation digest; same shape rules as search."""

    target_kind: SearchKind
    resource_id: Id
    block_id: Id | None = None
    row_id: Id | None = None
    column_id: Id | None = None

    @model_validator(mode="after")
    def location(self) -> Self:
        require_prefix(self.resource_id, _RESOURCE_PREFIX[self.target_kind])
        if self.block_id is not None:
            require_prefix(self.block_id, "blk")
        if self.row_id is not None:
            require_prefix(self.row_id, "row")
        if self.column_id is not None:
            require_prefix(self.column_id, "col")
        if (self.block_id is not None) != (self.target_kind == "block"):
            raise ValueError("only block targets require a block ID")
        if (self.row_id is not None) != (self.target_kind in {"row", "cell"}):
            raise ValueError("row and cell targets require a row ID")
        if (self.column_id is not None) != (self.target_kind == "cell"):
            raise ValueError("only cell targets require a column ID")
        return self


class ReferenceQueryInput(StrictModel):
    target: ReferenceTarget
    direction: ReferenceDirection = "incoming"
    scope: ReferenceScope = "contained"
    kinds: list[ReferenceKind] | None = Field(default=None, min_length=1, max_length=7)
    archive: ReferenceArchive = "current_first"
    limit: Annotated[int, Field(ge=1, le=100)] = 50
    cursor: Annotated[str, Field(min_length=1, max_length=4096)] | None = None

    @model_validator(mode="after")
    def unique_kinds(self) -> Self:
        if self.kinds is not None and len(set(self.kinds)) != len(self.kinds):
            raise ValueError("duplicate reference kind")
        return self


class ReferenceItem(StrictModel):
    kind: ReferenceKind
    source: SearchReference
    source_title: str
    source_module: str
    source_status: str
    source_group: Literal["current", "archived"]
    target: SearchReference | None
    target_id: Id
    target_state: ReferenceTargetState
    excerpt: Annotated[str, Field(max_length=200)]
    count: Annotated[int, Field(ge=1)]

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.source.observed_digest is None:
            raise ValueError("reference source requires its current digest")
        if (self.target is None) != (self.target_state == "missing"):
            raise ValueError("only missing reference targets have no location")
        if self.target is not None and self.target.observed_digest is None:
            raise ValueError("reference target requires its current digest")
        if (self.source_group == "archived") != (self.source_status == "archived"):
            raise ValueError("reference source group must follow its status")
        return self


class ReferenceQueryResult(StrictModel):
    target: SearchReference
    target_title: str
    target_group: Literal["current", "archived"]
    direction: ReferenceDirection
    scope: ReferenceScope
    items: list[ReferenceItem]
    total_count: Annotated[int, Field(ge=0)]
    returned_count: Annotated[int, Field(ge=0)]
    current_count: Annotated[int, Field(ge=0)]
    archived_count: Annotated[int, Field(ge=0)]
    counts_by_kind: dict[str, Annotated[int, Field(ge=0)]]
    has_more: bool
    next_cursor: Annotated[str, Field(min_length=1, max_length=4096)] | None
    manifest_digest: Digest
    query_digest: Digest
    generation: Annotated[int, Field(ge=0)]

    @model_validator(mode="after")
    def counts(self) -> Self:
        if self.returned_count != len(self.items) or self.returned_count > self.total_count:
            raise ValueError("reference result count does not match returned locations")
        if self.total_count > self.current_count + self.archived_count:
            raise ValueError("reference group counts do not cover total locations")
        if self.has_more != (self.next_cursor is not None):
            raise ValueError("reference continuation must be explicit")
        if not set(self.counts_by_kind) <= set(REFERENCE_KIND_ORDER):
            raise ValueError("reference counts use only the closed reference kinds")
        if self.target.observed_digest is None:
            raise ValueError("reference query target requires its current digest")
        return self


REFERENCE_SCHEMAS = {
    "reference-target": ReferenceTarget,
    "reference-query": ReferenceQueryInput,
    "reference-query-result": ReferenceQueryResult,
}
