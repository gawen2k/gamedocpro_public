"""Stored project and module summaries: read-only views and their dependency sidecar.

Summary generation and reviewed summary jobs were removed by ADR 0111."""
from __future__ import annotations

import re
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from gdp.contracts import Digest, Id, ReadSetEntry, StrictModel

Module = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")]


class SummaryScope(StrictModel):
    scope: Literal["project", "module"] = "project"
    module: Module | None = None

    @model_validator(mode="after")
    def ownership(self) -> Self:
        if (self.scope == "module") != (self.module is not None):
            raise ValueError("module summary requires exactly one module")
        return self


class SummarySource(StrictModel):
    dependency: ReadSetEntry
    title: str
    text: str

    @model_validator(mode="after")
    def utf8(self) -> Self:
        self.title.encode("utf-8")
        self.text.encode("utf-8")
        return self


class SummaryView(SummaryScope):
    project_id: Id
    state: Literal["missing", "unverified", "fresh", "stale", "partial", "empty"]
    markdown: str
    summary_digest: Digest | None
    metadata_digest: Digest | None
    manifest_digest: Digest
    inventory_digest: Digest
    coverage: Literal["complete", "partial", "empty"]
    source_count: int = Field(ge=0)
    omitted_count: int = Field(ge=0)
    dependencies: list[ReadSetEntry] = Field(max_length=512)
    modules: list[Module] = Field(max_length=512)


class SummaryMetadata(StrictModel):
    """Adjacent *.meta.json describes the dependencies of an unchanged MD file."""
    format_version: Literal[1] = 1
    scope: Literal["project", "module"]
    module: str | None = None
    dependencies: list[ReadSetEntry] = Field(max_length=512)
    coverage: Literal["complete", "partial"]
    inventory_digest: Digest | None = None
    markdown_digest: Digest | None = None

    @model_validator(mode="after")
    def scope_and_dependencies(self) -> Self:
        if (self.scope == "module") != (self.module is not None):
            raise ValueError("module summary requires a module")
        if self.module is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", self.module):
            raise ValueError("module must be a safe single path component")
        if not self.dependencies and self.inventory_digest is None:
            raise ValueError("empty dependencies require an observed scope inventory")
        keys = [(item.resource_id, item.kind, item.block_id, item.row_id, item.column_id)
                for item in self.dependencies]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate summary dependency")
        if any(item.kind == "query" for item in self.dependencies):
            raise ValueError("query dependencies need an independently reconstructible query contract")
        for item in self.dependencies:
            if item.kind in {"resource", "schema"} and any((item.block_id, item.row_id, item.column_id)):
                raise ValueError("whole resource/schema dependencies cannot claim target IDs")
            if item.kind == "block" and (item.row_id is not None or item.column_id is not None):
                raise ValueError("block dependencies cannot claim a row or column")
            if item.kind == "row" and item.block_id is not None:
                raise ValueError("row dependencies cannot claim a block")
        return self


SUMMARY_SCHEMAS = {
    "summary-scope": SummaryScope,
    "summary-view": SummaryView,
    "summary-metadata": SummaryMetadata,
}
