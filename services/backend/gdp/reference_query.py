"""Bounded reference queries over the memory graph of one current index.

Read-only: no original, capture, search cache, Git or save queue is written.
Counts separate the full filtered total from the returned page, and a cursor
is bound to the project, the query and the observed source manifest/generation.
"""

from __future__ import annotations

import base64
import binascii
import json

from gdp.contracts import json_digest
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.reference_contracts import (
    REFERENCE_KIND_ORDER,
    ReferenceItem,
    ReferenceQueryInput,
    ReferenceQueryResult,
    ReferenceTarget,
)
from gdp.reference_graph import Edge, ReferenceGraph, edge_in_scope, reference_graph, resolve_target, target_keys
from gdp.resource_index import ResourceIndex
from gdp.search_contracts import SearchReference
from gdp.search_projection import source_manifest

MAX_OFFSET = 1_000_000
EXCERPT_LENGTH = 200


def _missing() -> ProjectError:
    return ProjectError("resource_missing", "현재 프로젝트에서 대상 자료를 찾을 수 없습니다.", 404)


def _status(raw: dict[str, object]) -> str:
    return str(raw.get("status", ""))


def _resolve_query_target(index: ResourceIndex, target: ReferenceTarget) -> tuple[SearchReference, str, str]:
    """Current location, title and archive status; a block follows its current owner."""
    kind = target.target_kind
    if kind == "block":
        assert target.block_id is not None
        owned = index.blocks.get(target.block_id)
        if owned is None:
            raise _missing()
        document_id, block = owned
        metadata = index.documents[document_id].metadata
        return (SearchReference(target_kind="block", resource_id=document_id, block_id=target.block_id,
                                observed_digest=block.digest, digest_scope="block"),
                str(metadata["title"]), _status(metadata))
    if kind in {"row", "cell"}:
        assert target.row_id is not None
        schema = index.schemas.get(target.resource_id)
        if schema is None or index.row_sheets.get(target.row_id) != target.resource_id:
            raise _missing()
        if kind == "cell" and target.column_id not in {column.id for column in schema.schema.columns}:
            raise _missing()
        record = index.rows[target.resource_id][target.row_id]
        status = "archived" if schema.schema.status == "archived" else record.row.status
        return (SearchReference(target_kind=kind, resource_id=target.resource_id, row_id=target.row_id,
                                column_id=target.column_id, observed_digest=record.digest, digest_scope="row"),
                str(schema.raw["title"]), status)
    resource = index.resources.get(target.resource_id)
    if resource is None or resource.kind != kind:
        raise _missing()
    reference = SearchReference.model_validate({
        "target_kind": kind, "resource_id": target.resource_id, "observed_digest": resource.digest,
        "digest_scope": "schema" if kind == "sheet" else "resource"})
    if kind == "view":
        sheet = index.schemas.get(str(resource.raw["sheet_id"]))
        return reference, str(resource.raw["title"]), sheet.schema.status if sheet is not None else ""
    return reference, str(resource.raw["title"]), _status(resource.raw)


def _row_title(index: ResourceIndex, sheet_id: str, row_id: str) -> str:
    """Same label as the search projection's row/cell entries."""
    schema = index.schemas[sheet_id]
    values = index.rows[sheet_id][row_id].row.values
    context = [" ".join(str(values[column.id]).split())[:80] for column in schema.schema.columns
               if column.kind == "text" and values.get(column.id) is not None and str(values[column.id]).strip()][:2]
    return " · ".join([str(schema.raw["title"]), *(context or [row_id])])


def _source_status(index: ResourceIndex, edge: Edge) -> str:
    if edge.source_kind in {"doc", "block"}:
        return _status(index.documents[edge.source_resource_id].metadata)
    if edge.source_kind == "sheet":
        return index.schemas[edge.source_resource_id].schema.status
    if edge.source_kind == "cell":
        schema = index.schemas[edge.source_resource_id]
        assert edge.source_row_id is not None
        return "archived" if schema.schema.status == "archived" else index.rows[schema.schema.id][edge.source_row_id].row.status
    sheet = index.schemas.get(str(index.resources[edge.source_resource_id].raw["sheet_id"]))
    return sheet.schema.status if sheet is not None else ""


def _excerpt(text: str) -> str:
    return " ".join(text.split())[:EXCERPT_LENGTH]


def _item(index: ResourceIndex, edge: Edge, status: str) -> ReferenceItem:
    resource_id = edge.source_resource_id
    if edge.source_kind in {"doc", "block"}:
        document = index.documents[resource_id]
        metadata = document.metadata
        title, module = str(metadata["title"]), str(metadata["module"])
        if edge.source_kind == "block":
            assert edge.source_block_id is not None
            block = index.blocks[edge.source_block_id][1]
            source = SearchReference(target_kind="block", resource_id=resource_id, block_id=edge.source_block_id,
                                     observed_digest=block.digest, digest_scope="block")
            excerpt = _excerpt(block.body)
        else:
            source = SearchReference(target_kind="doc", resource_id=resource_id, observed_digest=document.digest,
                                     digest_scope="resource")
            excerpt = _excerpt(str(metadata.get("summary", "")))
    elif edge.source_kind in {"sheet", "cell"}:
        schema = index.schemas[resource_id]
        module = str(schema.raw["module"])
        if edge.source_kind == "cell":
            assert edge.source_row_id is not None and edge.source_column_id is not None
            record = index.rows[resource_id][edge.source_row_id]
            source = SearchReference(target_kind="cell", resource_id=resource_id, row_id=edge.source_row_id,
                                     column_id=edge.source_column_id, observed_digest=record.digest,
                                     digest_scope="row")
            title = _row_title(index, resource_id, edge.source_row_id)
            label = next(column.label for column in schema.schema.columns if column.id == edge.source_column_id)
            excerpt = _excerpt(f"{schema.raw['title']} · {label}")
        else:
            source = SearchReference(target_kind="sheet", resource_id=resource_id, observed_digest=schema.digest,
                                     digest_scope="schema")
            title = str(schema.raw["title"])
            excerpt = _excerpt(str(schema.raw.get("description", "")))
    else:
        view = index.resources[resource_id]
        sheet = index.schemas.get(str(view.raw["sheet_id"]))
        source = SearchReference(target_kind="view", resource_id=resource_id, observed_digest=view.digest,
                                 digest_scope="resource")
        title = str(view.raw["title"])
        module = sheet.schema.module if sheet is not None else ""
        excerpt = _excerpt(title)
    target, state = resolve_target(index, edge)
    return ReferenceItem(kind=edge.kind, source=source, source_title=title, source_module=module,
                         source_status=status, source_group="archived" if status == "archived" else "current",
                         target=target, target_id=edge.target_id, target_state=state, excerpt=excerpt,
                         count=edge.count)


def _cursor(identity: str, query: str, manifest: str, generation: int, offset: int) -> str:
    raw = json.dumps({"v": 1, "identity": identity, "query": query, "manifest": manifest,
                      "generation": generation, "offset": offset}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _offset(cursor: str | None, identity: str, query: str, manifest: str, generation: int) -> int:
    if cursor is None:
        return 0
    invalid = ProjectError("reference_cursor", "참조 조회 cursor 형식이 올바르지 않습니다.", 422)
    try:
        from gdp.sheet_codec import load_json

        value = load_json(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
    except (ValueError, UnicodeError, binascii.Error, RecursionError) as error:
        raise invalid from error
    if (not isinstance(value, dict) or set(value) != {"v", "identity", "query", "manifest", "generation", "offset"}
            or type(value["v"]) is not int or value["v"] != 1
            or not isinstance(value["identity"], str) or not isinstance(value["query"], str)
            or not isinstance(value["manifest"], str)
            or type(value["generation"]) is not int or value["generation"] < 0
            or type(value["offset"]) is not int or not 0 <= value["offset"] <= MAX_OFFSET):
        raise invalid
    if value["identity"] != identity or value["query"] != query:
        raise ProjectError("reference_cursor", "이 cursor는 다른 프로젝트 또는 조회 조건에 속합니다.", 422)
    if value["manifest"] != manifest or value["generation"] != generation:
        raise ProjectError("stale_cursor", "조회한 뒤 원본이 변경되었습니다. 처음부터 다시 조회해 주세요.", 412)
    return int(value["offset"])


def query_references(engine: MutationEngine, project_id: str, payload: ReferenceQueryInput) -> ReferenceQueryResult:
    with engine.storage.read_batch():
        index = engine._index()
        generation = engine._generation()
        graph = reference_graph(engine, index, project_id)
        result = _query(engine, index, graph, project_id, payload, generation)
        if engine._generation() != generation or not index.is_current():
            raise ProjectError("stale_digest", "참조 조회 중 원본 세대가 변경되었습니다. 다시 시도해 주세요.", 412)
        return result


def _query(engine: MutationEngine, index: ResourceIndex, graph: ReferenceGraph, project_id: str,
           payload: ReferenceQueryInput, generation: int) -> ReferenceQueryResult:
    target, target_title, target_status = _resolve_query_target(index, payload.target)
    kind = target.target_kind
    if payload.direction == "incoming":
        keys = target_keys(index, kind, target.resource_id, target.block_id, target.row_id, payload.scope)
        candidates = graph.incoming_edges(keys)
    else:
        candidates = graph.outgoing_edges(target.resource_id)
    edges = [edge for edge in candidates if edge_in_scope(edge, kind, target.block_id, target.row_id,
                                                          target.column_id, payload.scope, payload.direction)]
    statuses = {id(edge): _source_status(index, edge) for edge in edges}
    kinds = set(payload.kinds) if payload.kinds is not None else None

    def archived(edge: Edge) -> bool:
        return statuses[id(edge)] == "archived"

    def wanted(edge: Edge) -> bool:
        return {"current_first": True, "current_only": not archived(edge),
                "archived_only": archived(edge)}[payload.archive]

    selected_kinds = [edge for edge in edges if kinds is None or edge.kind in kinds]
    current_count = sum(not archived(edge) for edge in selected_kinds)
    archived_count = len(selected_kinds) - current_count
    counts_by_kind: dict[str, int] = {}
    for edge in edges:
        if wanted(edge):
            counts_by_kind[edge.kind] = counts_by_kind.get(edge.kind, 0) + 1
    selected = sorted(
        (edge for edge in selected_kinds if wanted(edge)),
        key=lambda edge: (int(archived(edge)), *edge.order, edge.target_id, edge.target_column_id or ""))
    identity = json_digest({"project_id": project_id, "repo": str(engine.storage.repo),
                            "state": str(engine.storage.state)})
    query_digest = json_digest({
        "target": payload.target.model_dump(mode="json"), "direction": payload.direction, "scope": payload.scope,
        "kinds": sorted(payload.kinds) if payload.kinds is not None else None, "archive": payload.archive,
        "limit": payload.limit})
    manifest = source_manifest(index)
    offset = _offset(payload.cursor, identity, query_digest, manifest, generation)
    page = selected[offset:offset + payload.limit]
    next_offset = offset + len(page)
    has_more = next_offset < len(selected)
    return ReferenceQueryResult.model_validate({
        "target": target, "target_title": target_title,
        "target_group": "archived" if target_status == "archived" else "current",
        "direction": payload.direction, "scope": payload.scope,
        "items": [_item(index, edge, statuses[id(edge)]) for edge in page],
        "total_count": len(selected), "returned_count": len(page),
        "current_count": current_count, "archived_count": archived_count,
        "counts_by_kind": {kind: counts_by_kind[kind] for kind in REFERENCE_KIND_ORDER if kind in counts_by_kind},
        "has_more": has_more,
        "next_cursor": _cursor(identity, query_digest, manifest, generation, next_offset) if has_more else None,
        "manifest_digest": manifest, "query_digest": query_digest, "generation": generation,
    })
