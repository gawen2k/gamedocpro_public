"""Closed current-project search and fixed-reference HTTP contracts."""

from __future__ import annotations

import unicodedata
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from gdp.contracts import Digest, Id, Status, StrictModel, require_prefix

SearchKind = Literal["doc", "block", "sheet", "row", "cell", "asset", "view"]
SearchDigestScope = Literal["resource", "block", "row", "schema"]


def normalized_query(value: str) -> str:
    value = " ".join(unicodedata.normalize("NFC", value).casefold().split())
    if not 1 <= len(value) <= 256 or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("search query must contain 1 to 256 printable characters")
    return value


class SearchInput(StrictModel):
    query: Annotated[str, Field(min_length=1, max_length=256)]
    kinds: list[SearchKind] | None = Field(default=None, min_length=1, max_length=7)
    module: Annotated[str, Field(min_length=1, max_length=100)] | None = None
    status: Status | None = None
    archive: Literal["current_first", "current_only", "archived_only"] = "current_first"
    limit: Annotated[int, Field(ge=1, le=100)] = 20
    cursor: Annotated[str, Field(min_length=1, max_length=4096)] | None = None

    @field_validator("query")
    @classmethod
    def query_text(cls, value: str) -> str:
        return normalized_query(value)

    @model_validator(mode="after")
    def unique_kinds(self) -> Self:
        if self.kinds is not None and len(set(self.kinds)) != len(self.kinds):
            raise ValueError("duplicate search kind")
        return self


class SearchReference(StrictModel):
    """Location and explicit observation scope; no caller-provided URL/path."""

    target_kind: SearchKind
    resource_id: Id
    block_id: Id | None = None
    row_id: Id | None = None
    column_id: Id | None = None
    observed_digest: Digest | None = None
    digest_scope: SearchDigestScope

    @model_validator(mode="after")
    def location(self) -> Self:
        prefix = {"doc": "doc", "block": "doc", "sheet": "sheet", "row": "sheet",
                  "cell": "sheet", "asset": "asset", "view": "view"}[self.target_kind]
        require_prefix(self.resource_id, prefix)
        scope = {"doc": "resource", "block": "block", "sheet": "schema", "row": "row",
                 "cell": "row", "asset": "resource", "view": "resource"}[self.target_kind]
        if self.digest_scope != scope:
            raise ValueError("observation digest scope does not match target kind")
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


class SearchHit(StrictModel):
    kind: SearchKind
    resource_id: Id
    sheet_id: Id | None = None
    block_id: Id | None = None
    row_id: Id | None = None
    column_id: Id | None = None
    title: str
    module: str
    status: Status
    group: Literal["current", "archived"]
    matched_field: Annotated[str, Field(min_length=1, max_length=128)]
    snippet: Annotated[str, Field(max_length=600)]
    observed_digest: Digest
    digest_scope: SearchDigestScope
    reference: SearchReference

    @model_validator(mode="before")
    @classmethod
    def fixed_location(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        reference = value.get("reference")
        if isinstance(reference, SearchReference):
            reference = reference.model_dump(mode="json")
        if not isinstance(reference, dict):
            return value
        result = dict(value)
        expected = {
            "sheet_id": reference.get("resource_id") if reference.get("target_kind") in {"sheet", "row", "cell"} else None,
            "block_id": reference.get("block_id"), "row_id": reference.get("row_id"),
            "column_id": reference.get("column_id"),
        }
        for name, actual in expected.items():
            if name in result and result[name] != actual:
                raise ValueError("search location fields contradict the fixed reference")
            result[name] = actual
        return result

    @model_validator(mode="after")
    def observation(self) -> Self:
        if (self.reference.target_kind != self.kind or self.reference.resource_id != self.resource_id
                or self.reference.observed_digest != self.observed_digest
                or self.reference.digest_scope != self.digest_scope):
            raise ValueError("search observation must match its fixed reference")
        return self


class SearchCacheInfo(StrictModel):
    state: Literal["ready", "rebuilt", "limited"]
    index_version: str
    indexed_count: Annotated[int, Field(ge=0)]
    fts5: bool
    korean_2gram: bool
    reason: str | None = None


class SearchResult(StrictModel):
    query: str
    items: list[SearchHit]
    total_count: Annotated[int, Field(ge=0)]
    returned_count: Annotated[int, Field(ge=0)]
    current_count: Annotated[int, Field(ge=0)]
    archived_count: Annotated[int, Field(ge=0)]
    has_more: bool
    next_cursor: str | None
    manifest_digest: Digest
    query_digest: Digest
    generation: Annotated[int, Field(ge=0)]
    cache: SearchCacheInfo

    @model_validator(mode="after")
    def counts(self) -> Self:
        if self.returned_count != len(self.items) or self.returned_count > self.total_count:
            raise ValueError("search result count does not match returned locations")
        if self.current_count + self.archived_count != self.total_count:
            raise ValueError("search group counts do not match total locations")
        if self.has_more != (self.next_cursor is not None):
            raise ValueError("search continuation must be explicit")
        return self


class SearchRebuildInput(StrictModel):
    pass


class SearchRebuildResult(StrictModel):
    cache: SearchCacheInfo
    manifest_digest: Digest
    generation: Annotated[int, Field(ge=0)]


class ResolveInput(StrictModel):
    reference: SearchReference


class DocumentRedirectHop(StrictModel):
    source_id: Id
    target_id: Id
    source_digest: Digest
    redirect_digest: Digest
    source_status: Literal["archived"]

    @model_validator(mode="after")
    def document_ids(self) -> Self:
        require_prefix(self.source_id, "doc")
        require_prefix(self.target_id, "doc")
        if self.source_id == self.target_id:
            raise ValueError("document redirect cannot point to itself")
        return self


class ResolveResult(StrictModel):
    target: SearchReference
    href: Annotated[str, Field(min_length=1, max_length=2048, pattern=r"^/p/[A-Za-z0-9_-]+/(?:docs|sheets|assets|views)/[A-Za-z0-9_-]+(?:\?[a-z]+=[A-Za-z0-9_-]+(?:&[a-z]+=[A-Za-z0-9_-]+)*)?$")]
    label: str
    current_digest: Digest
    observed_digest: Digest | None
    digest_scope: SearchDigestScope
    status: Literal["current", "stale", "moved"]
    stale: bool
    moved: bool
    archived: bool
    generation: Annotated[int, Field(ge=0)]
    document_redirects: list[DocumentRedirectHop] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def redirect_proof(self) -> Self:
        if not self.document_redirects:
            return self
        if self.target.target_kind != "doc" or not self.moved or self.status != "moved" or self.archived:
            raise ValueError("document redirect proof must resolve a moved current document")
        seen: set[str] = set()
        previous: str | None = None
        for hop in self.document_redirects:
            if hop.source_id in seen or (previous is not None and previous != hop.source_id):
                raise ValueError("document redirect proof is cyclic or disconnected")
            seen.add(hop.source_id)
            previous = hop.target_id
        if previous in seen or previous != self.target.resource_id:
            raise ValueError("document redirect proof does not end at the resolved document")
        return self
