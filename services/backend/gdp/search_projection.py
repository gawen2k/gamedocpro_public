"""Streaming, source-owned search projections. No cache or original writes."""
from __future__ import annotations

import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass

from gdp.contracts import json_digest
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex, _canonical_source_digests, _source_digest_cache

INDEX_VERSION = "parkd-search-v2"


def normalize_text(value: str) -> str:
    normalized = unicodedata.normalize("NFC", unicodedata.normalize("NFC", value).casefold())
    return " ".join("".join(char if unicodedata.category(char)[0] in {"L", "N", "M"} else " "
                            for char in normalized).split())


def compact_text(value: str) -> str:
    return normalize_text(value).replace(" ", "")


def grams(value: str) -> set[str]:
    return {value[offset:offset + 2] for offset in range(len(value) - 1)}


@dataclass(frozen=True)
class SearchEntry:
    key: str
    kind: str
    resource_id: str
    title: str
    module: str
    status: str
    digest: str
    digest_scope: str
    fields: dict[str, str]
    block_id: str | None = None
    row_id: str | None = None
    column_id: str | None = None

    @property
    def normalized_fields(self) -> dict[str, str]:
        return {key: compact_text(value) for key, value in self.fields.items()}


@dataclass(frozen=True)
class ProjectionOwner:
    path: str
    digest: str
    dependency: str
    kind: str
    resource_id: str


def validate_search_sources(index: ResourceIndex) -> None:
    if index.diagnostics:
        raise ProjectError("search_source_invalid", "검색 대상 문서 원문을 해석하지 못했습니다. 문서 형식과 UTF-8 인코딩을 확인해 주세요.", 409)


def source_manifest(index: ResourceIndex, *, use_cache: bool = True) -> str:
    items = [(path, source) for path, source in sorted(index.files.items())
             if path.startswith(("docs/", "sheets/", "assets/meta/", "views/"))]
    memo = (_source_digest_cache(index) if use_cache and _canonical_source_digests(index)
            and type(index.files) is dict and all(type(path) is str and type(source) is bytes for path, source in items)
            else None)
    if memo is not None:
        cached = memo.manifest_get(index, INDEX_VERSION, items)
        if cached is not None:
            return cached
    sources = [
        {"path": path, "digest": digest} for path, _source, digest in index.source_digests(
            items, use_cache=use_cache)]
    prepared = memo.manifest_prepare(index, INDEX_VERSION, items, sources) if memo is not None else None
    digest = json_digest({"index_version": INDEX_VERSION, "sources": sources})
    if memo is not None and _canonical_source_digests(index):
        memo.manifest_store(index, INDEX_VERSION, items, digest, prepared=prepared)
    return digest


def owners(index: ResourceIndex, *, use_cache: bool = True) -> Iterator[ProjectionOwner]:
    """Each original owns its projection; sheet semantics invalidate its shards/views."""
    validate_search_sources(index)
    selected = {resource.path: resource for resource in index.resources.values()
                if resource.kind in {"doc", "sheet", "asset", "view"}}
    items = ((path, source) for path, source in sorted(index.files.items())
             if path.startswith(("docs/", "sheets/", "assets/meta/", "views/")))
    for path, _source, digest in index.source_digests(items, use_cache=use_cache):
        resource = selected.get(path)
        if path in index.shards:
            sheet_id = path.split("/")[1]
            yield ProjectionOwner(path, digest, index.schemas[sheet_id].digest, "shard", sheet_id)
        elif resource is not None:
            dependency = ""
            if resource.kind == "view":
                sheet = index.schemas.get(str(resource.raw["sheet_id"]))
                if sheet is None:
                    raise ProjectError("search_source_invalid", "저장된 보기의 대상 시트가 없습니다.", 409)
                dependency = sheet.digest
            yield ProjectionOwner(path, digest, dependency, resource.kind, resource.id)


def _text(value: object) -> str:
    if value is None:
        return ""
    if type(value) is bool:
        return "true" if value else "false"
    if isinstance(value, list):
        return " ".join(str(item) for item in value)
    return str(value)


def _metadata(raw: dict[str, object]) -> dict[str, str]:
    return {field: _text(raw.get(field)) for field in ("title", "summary", "description", "aliases", "tags")
            if raw.get(field) is not None}


def owner_entries(index: ResourceIndex, owner: ProjectionOwner) -> Iterator[SearchEntry]:
    resource_id = owner.resource_id
    if owner.kind == "doc":
        document = index.documents[resource_id]
        raw = document.metadata
        fields = _metadata(raw)
        unaddressed = "\n".join(block.body for block in document.blocks if block.id is None)
        if unaddressed:
            fields["body"] = unaddressed
        yield SearchEntry(f"doc:{resource_id}", "doc", resource_id, str(raw["title"]), str(raw["module"]),
                          str(raw["status"]), document.digest, "resource", fields)
        for block in document.blocks:
            if block.id is not None:
                yield SearchEntry(f"block:{block.id}", "block", resource_id, str(raw["title"]), str(raw["module"]),
                                  str(raw["status"]), block.digest, "block", {"body": block.body}, block_id=block.id)
    elif owner.kind == "sheet":
        schema = index.schemas[resource_id]
        raw = schema.raw
        fields = _metadata(raw)
        for column in schema.schema.columns:
            fields[f"column:{column.id}:label"] = column.label
            fields[f"column:{column.id}:description"] = column.description
        yield SearchEntry(f"sheet:{resource_id}", "sheet", resource_id, str(raw["title"]), str(raw["module"]),
                          str(raw["status"]), schema.digest, "schema", fields)
    elif owner.kind == "shard":
        schema = index.schemas[resource_id]
        for row_id, record in sorted(index.shards[owner.path].items()):
            stored = {column.id: record.row.values[column.id] for column in schema.schema.columns if column.kind != "formula"}
            status = "archived" if schema.schema.status == "archived" else record.row.status
            context = [" ".join(str(stored[column.id]).split())[:80] for column in schema.schema.columns
                       if column.kind == "text" and stored[column.id] is not None and str(stored[column.id]).strip()][:2]
            title = " · ".join([str(schema.raw["title"]), *(context or [row_id])])
            yield SearchEntry(f"row:{row_id}", "row", resource_id, title, str(schema.raw["module"]), status,
                              record.digest, "row", {f"cell:{key}": _text(value) for key, value in stored.items()}, row_id=row_id)
            for column in schema.schema.columns:
                if column.kind != "formula" and stored[column.id] is not None:
                    yield SearchEntry(f"cell:{row_id}:{column.id}", "cell", resource_id, title, str(schema.raw["module"]),
                                      status, record.digest, "row", {"value": _text(stored[column.id])},
                                      row_id=row_id, column_id=column.id)
    else:
        resource = index.resources[resource_id]
        raw = resource.raw
        if owner.kind == "asset":
            yield SearchEntry(f"asset:{resource_id}", "asset", resource_id, str(raw["title"]), str(raw["module"]),
                              str(raw["status"]), resource.digest, "resource", _metadata(raw))
        elif owner.kind == "view":
            schema = index.schemas[str(raw["sheet_id"])]
            yield SearchEntry(f"view:{resource_id}", "view", resource_id, str(raw["title"]), schema.schema.module,
                              schema.schema.status, resource.digest, "resource", {"title": str(raw["title"])})


def projection(index: ResourceIndex) -> Iterator[SearchEntry]:
    """Bounded by one owner/entry, never by total cells in the project."""
    for owner in owners(index):
        yield from owner_entries(index, owner)
