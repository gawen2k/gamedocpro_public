"""Memory-only reference graph derived deterministically from current originals.

Extraction is a pure function of one original owner (document, sheet schema,
row shard or view) and the project ID. Targets are kept as written IDs; their
existence, current owner and archive state are resolved against the current
index at query time, so an unchanged owner's extraction can be reused.

Nothing here writes originals, the search cache, recovery queues or jobs. The
graph is never persisted; a restart rebuilds it on the first query.
"""

from __future__ import annotations

import re
import threading
import weakref
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from gdp.project_config import ProjectError
from gdp.reference_contracts import REFERENCE_KIND_ORDER, ReferenceKind, ReferenceTargetState
from gdp.resource_index import ResourceIndex
from gdp.search_contracts import SearchReference
from gdp.search_projection import ProjectionOwner, owners

MAX_REFERENCES = 1_000_000

SourceKind = Literal["doc", "block", "sheet", "cell", "view"]
HintKind = Literal["doc", "block", "sheet", "row", "asset", "view", "unknown"]

# Same two destination patterns as document_merge_materialize._destinations
# (inline link destination and reference definition). Kept literal so link
# recognition and merge validation agree; a link written inside a code block is
# also recognised, exactly as the merge check does.
_INLINE = re.compile(r"(?<!\\)\]\([ \t]*(?:<([^<>]*)>|([^\s)]+))")
_DEFINITION = re.compile(r"(?m)^[ \t>0-9.*+-]*\[[^\r\n]+\]:[ \t]*(?:\r?\n[ \t]*)?([^\r\n]+)")
_ID = re.compile(r"^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$")
_SECTIONS = {"docs": "doc", "sheets": "sheet", "assets": "asset", "views": "view"}
_LOGICAL = {"doc": "doc", "sheet": "sheet", "asset": "asset", "view": "view"}
_PREFIX_HINT: dict[str, HintKind] = {"doc": "doc", "blk": "block", "sheet": "sheet", "row": "row",
                                     "asset": "asset", "view": "view"}
_KIND_RANK = {kind: rank for rank, kind in enumerate(REFERENCE_KIND_ORDER)}
_UNPARSED_MESSAGE = "참조를 조회할 문서 원문을 해석하지 못했습니다. 문서 형식과 UTF-8 인코딩을 확인해 주세요."


@dataclass(frozen=True, slots=True)
class LinkTarget:
    """A recognised internal destination; the key is its most specific ID."""

    hint: HintKind
    target_id: str
    written_resource_id: str | None = None
    column_id: str | None = None


@dataclass(frozen=True, slots=True)
class Edge:
    kind: ReferenceKind
    source_kind: SourceKind
    source_resource_id: str
    source_block_id: str | None
    source_row_id: str | None
    source_column_id: str | None
    target_id: str
    target_hint: HintKind
    target_written_resource_id: str | None
    target_column_id: str | None
    count: int

    @property
    def order(self) -> tuple[int, str, str, str, str]:
        return (_KIND_RANK[self.kind], self.source_resource_id, self.source_block_id or "",
                self.source_row_id or "", self.source_column_id or "")


@dataclass(frozen=True, slots=True)
class _OwnerExtract:
    key: tuple[str, str, str]
    edges: tuple[Edge, ...]


def _id(value: str, prefix: str) -> bool:
    return bool(_ID.fullmatch(value)) and value.startswith(prefix + "_")


def link_destinations(text: str) -> list[str]:
    destinations = [match.group(1) if match.group(1) is not None else match.group(2)
                    for match in _INLINE.finditer(text)]
    for match in _DEFINITION.finditer(text):
        raw = match.group(1).strip()
        if raw.startswith("<") and ">" in raw:
            destinations.append(raw[1:raw.index(">")])
        elif raw:
            destinations.append(raw.split()[0])
    return destinations


def _single(query: dict[str, list[str]], name: str) -> str | None | Literal[False]:
    values = query.get(name)
    if values is None:
        return None
    return values[0] if len(values) == 1 else False


def parse_link(destination: str, project_id: str) -> LinkTarget | None:
    """Recognise only the app path, gd:// and doc: logical forms of this project."""
    try:
        parts = urlsplit(destination)
    except ValueError:
        return None
    if parts.scheme == "gd" and parts.netloc == "project":
        # gd://project/<project_id>/<kind>/<id> (ADR 0127): only this project's own links are its references.
        owned = re.fullmatch(r"/([^/]+)/([^/]+)(/[^/]+)", parts.path)
        if owned is None or owned.group(1) != project_id:
            return None
        return _logical(owned.group(2), owned.group(3), parts.query, parts.fragment)
    if parts.scheme == "gd":
        return _logical(parts.netloc, parts.path, parts.query, parts.fragment)
    if parts.scheme == "doc":
        if parts.netloc or parts.query or not _id(parts.path, "doc"):
            return None
        if parts.fragment:
            return LinkTarget("block", parts.fragment, parts.path) if _id(parts.fragment, "blk") else None
        return LinkTarget("doc", parts.path)
    if parts.scheme or parts.netloc:
        return None
    match = re.fullmatch(r"/p/([^/]+)/(docs|sheets|assets|views)/([^/]+)", parts.path)
    if match is None or match.group(1) != project_id:
        return None
    resource_kind = _SECTIONS[match.group(2)]
    resource_id = match.group(3)
    if not _id(resource_id, resource_kind):
        return None
    query = parse_qs(parts.query, keep_blank_values=True)
    if resource_kind == "doc":
        block = _single(query, "block")
        if block is False or (block is not None and not _id(block, "blk")):
            return None
        if block is not None:
            return LinkTarget("block", block, resource_id)
        return LinkTarget("doc", resource_id)
    if resource_kind == "sheet":
        row, column = _single(query, "row"), _single(query, "col")
        if row is False or column is False or (row is not None and not _id(row, "row")):
            return None
        if row is not None:
            if column is not None and not _id(column, "col"):
                return None
            return LinkTarget("row", row, resource_id, column)
        return LinkTarget("sheet", resource_id)
    return LinkTarget(resource_kind, resource_id)


def _logical(section: str, path: str, query_text: str, fragment: str) -> LinkTarget | None:
    resource_kind = _LOGICAL.get(section)
    match = re.fullmatch(r"/([^/]+)", path)
    if resource_kind is None or match is None or not _id(match.group(1), resource_kind):
        return None
    resource_id = match.group(1)
    if resource_kind == "doc":
        if query_text:
            return None
        if fragment:
            return LinkTarget("block", fragment, resource_id) if _id(fragment, "blk") else None
        return LinkTarget("doc", resource_id)
    if fragment:
        return None
    if resource_kind == "sheet":
        query = parse_qs(query_text, keep_blank_values=True)
        if set(query) - {"row", "col"}:
            return None
        row, column = _single(query, "row"), _single(query, "col")
        if row is False or column is False:
            return None
        if row is None:
            return None if column is not None else LinkTarget("sheet", resource_id)
        if not _id(row, "row") or (column is not None and not _id(column, "col")):
            return None
        return LinkTarget("row", row, resource_id, column)
    if query_text:
        return None
    return LinkTarget(resource_kind, resource_id)


def _hint(target_id: str) -> HintKind:
    return _PREFIX_HINT.get(target_id.split("_", 1)[0], "unknown")


class _Collector:
    """Merge the same source/kind/target (column included) and count repeats."""

    def __init__(self) -> None:
        self._edges: dict[tuple[ReferenceKind, SourceKind, str, str | None, str | None, str | None, str, str | None],
                          tuple[LinkTarget, int]] = {}

    def add(self, kind: ReferenceKind, source_kind: SourceKind, source_resource_id: str,
            target: LinkTarget, *, block_id: str | None = None, row_id: str | None = None,
            column_id: str | None = None) -> None:
        key = (kind, source_kind, source_resource_id, block_id, row_id, column_id,
               target.target_id, target.column_id)
        first, count = self._edges.get(key, (target, 0))
        self._edges[key] = first, count + 1

    def edges(self) -> tuple[Edge, ...]:
        return tuple(
            Edge(kind, source_kind, resource_id, block_id, row_id, column_id, target.target_id, target.hint,
                 target.written_resource_id, target.column_id, count)
            for (kind, source_kind, resource_id, block_id, row_id, column_id, _, _), (target, count)
            in self._edges.items())


def _related(collector: _Collector, source_kind: SourceKind, resource_id: str, related: object) -> None:
    for value in related if isinstance(related, list) else []:
        if isinstance(value, str) and _ID.fullmatch(value):
            collector.add("related", source_kind, resource_id, LinkTarget(_hint(value), value))


def extract_owner(index: ResourceIndex, owner: ProjectionOwner, project_id: str) -> tuple[Edge, ...]:
    """Pure extraction of one original; reads no other file's current state."""
    collector = _Collector()
    if owner.kind == "doc":
        document = index.documents[owner.resource_id]
        _related(collector, "doc", owner.resource_id, document.metadata.get("related_ids"))
        for block in document.blocks:
            source_kind: SourceKind = "block" if block.id is not None else "doc"
            if block.kind == "gd-media" and block.id is not None:
                collector.add("embed_media", "block", owner.resource_id,
                              LinkTarget("asset", block.attrs["asset"]), block_id=block.id)
            elif block.kind == "gd-sheet" and block.id is not None:
                collector.add("embed_sheet", "block", owner.resource_id,
                              LinkTarget("sheet", block.attrs["sheet"]), block_id=block.id)
                if "view" in block.attrs:
                    collector.add("embed_view", "block", owner.resource_id,
                                  LinkTarget("view", block.attrs["view"]), block_id=block.id)
            for destination in link_destinations(block.body):
                target = parse_link(destination, project_id)
                if target is not None:
                    collector.add("link", source_kind, owner.resource_id, target, block_id=block.id)
    elif owner.kind == "sheet":
        _related(collector, "sheet", owner.resource_id, index.schemas[owner.resource_id].raw.get("related_ids"))
    elif owner.kind == "shard":
        schema = index.schemas[owner.resource_id].schema
        columns = [(column.id, "asset" if column.kind == "asset_ref" else column.constraints.ref_kind)
                   for column in schema.columns if column.kind in {"ref", "asset_ref"}]
        if columns:
            for row_id, record in sorted(index.shards[owner.path].items()):
                values = record.row.values
                for column_id, ref_kind in columns:
                    value = values.get(column_id)
                    if isinstance(value, str) and ref_kind is not None:
                        collector.add("cell_ref", "cell", owner.resource_id,
                                      LinkTarget(_PREFIX_HINT[ref_kind], value),
                                      row_id=row_id, column_id=column_id)
    elif owner.kind == "view":
        sheet_id = str(index.resources[owner.resource_id].raw["sheet_id"])
        collector.add("view_of", "view", owner.resource_id, LinkTarget("sheet", sheet_id))
    return collector.edges()


class ReferenceGraph:
    """Reverse (target key ID) and forward (source resource ID) lookups.

    A graph is immutable once built: concurrent queries on an older index keep
    reading it while a newer graph is derived from it. With ``base``, only the
    target keys and source resources of owners whose extract object changed
    are rebuilt; every other key shares the base graph's edge tuple. Edge order
    inside a key is not part of the contract (queries sort with a total key).
    """

    def __init__(self, project_id: str, extracts: dict[str, _OwnerExtract],
                 base: ReferenceGraph | None = None) -> None:
        self.project_id = project_id
        self.extracts = extracts
        self.incoming: dict[str, tuple[Edge, ...]]
        # Source resource -> owner path -> that owner's edges from the resource.
        # A sheet's outgoing edges span its schema and every row shard, so a
        # one-cell save replaces one shard's entry instead of the sheet's list.
        self.outgoing: dict[str, dict[str, tuple[Edge, ...]]]
        if base is not None and base.project_id == project_id and self._derive(base):
            return
        incoming: dict[str, list[Edge]] = {}
        self.outgoing = {}
        total = 0
        for path, extract in extracts.items():
            total += len(extract.edges)
            _check_total(total)
            for edge in extract.edges:
                incoming.setdefault(edge.target_id, []).append(edge)
            for resource_id, edges in _by_source(extract.edges).items():
                self.outgoing.setdefault(resource_id, {})[path] = edges
        self.incoming = {key: tuple(edges) for key, edges in incoming.items()}
        self.total = total

    def _derive(self, base: ReferenceGraph) -> bool:
        """Apply the owners that differ from ``base``; False asks for a full build."""
        extracts, previous = self.extracts, base.extracts
        removed = {path: extract for path, extract in previous.items() if extracts.get(path) is not extract}
        added = {path: extract for path, extract in extracts.items() if previous.get(path) is not extract}
        removed_count = sum(len(extract.edges) for extract in removed.values())
        added_count = sum(len(extract.edges) for extract in added.values())
        total = base.total - removed_count + added_count
        if removed_count + added_count > total // 2:
            return False  # most edges changed; a full build is not slower
        _check_total(total)
        dropped = {id(edge) for extract in removed.values() for edge in extract.edges}
        fresh: dict[str, list[Edge]] = {}
        for extract in removed.values():
            for edge in extract.edges:
                fresh.setdefault(edge.target_id, [])
        for extract in added.values():
            for edge in extract.edges:
                fresh.setdefault(edge.target_id, [])
        for key, edges in fresh.items():
            edges.extend(edge for edge in base.incoming.get(key, ()) if id(edge) not in dropped)
        for extract in added.values():
            for edge in extract.edges:
                fresh[edge.target_id].append(edge)
        incoming = dict(base.incoming)
        for key, edges in fresh.items():
            if edges:
                incoming[key] = tuple(edges)
            else:
                incoming.pop(key, None)
        outgoing = dict(base.outgoing)
        changed: dict[str, dict[str, tuple[Edge, ...]]] = {}
        for path, extract in removed.items():
            for resource_id in {edge.source_resource_id for edge in extract.edges}:
                owners_of = changed.setdefault(resource_id, dict(outgoing.get(resource_id, {})))
                owners_of.pop(path, None)
        for path, extract in added.items():
            for resource_id, edges in _by_source(extract.edges).items():
                changed.setdefault(resource_id, dict(outgoing.get(resource_id, {})))[path] = edges
        for resource_id, owners_of in changed.items():
            if owners_of:
                outgoing[resource_id] = owners_of
            else:
                outgoing.pop(resource_id, None)
        self.incoming, self.outgoing, self.total = incoming, outgoing, total
        return True

    def incoming_edges(self, keys: Iterable[str]) -> list[Edge]:
        return [edge for key in dict.fromkeys(keys) for edge in self.incoming.get(key, ())]

    def outgoing_edges(self, resource_id: str) -> list[Edge]:
        return [edge for edges in self.outgoing.get(resource_id, {}).values() for edge in edges]

    def edges(self) -> Iterator[Edge]:
        for extract in self.extracts.values():
            yield from extract.edges


def _check_total(total: int) -> None:
    if total > MAX_REFERENCES:
        raise ProjectError("reference_project_size", "프로젝트의 자료 참조 수가 조회 한도를 넘었습니다.", 422)


def _by_source(edges: tuple[Edge, ...]) -> dict[str, tuple[Edge, ...]]:
    grouped: dict[str, list[Edge]] = {}
    for edge in edges:
        grouped.setdefault(edge.source_resource_id, []).append(edge)
    return {resource_id: tuple(items) for resource_id, items in grouped.items()}


def build_graph(index: ResourceIndex, project_id: str, previous: ReferenceGraph | None = None) -> ReferenceGraph:
    """Re-extract only owners whose (path, digest, dependency) changed.

    The edge index is then derived from ``previous`` for the changed owners only.
    """
    if previous is not None and previous.project_id != project_id:
        previous = None
    reusable = previous.extracts if previous is not None else {}
    extracts: dict[str, _OwnerExtract] = {}
    with index.storage.read_batch():
        try:
            listed = list(owners(index))
        except ProjectError as error:
            if error.code == "search_source_invalid":
                # owners() raises this code for unparsed documents (index diagnostics)
                # and for a saved view whose sheet is gone; tell the user which one.
                message = (_UNPARSED_MESSAGE if index.diagnostics else
                           "참조를 조회할 저장된 보기의 대상 시트가 없습니다. 보기의 대상 시트를 확인해 주세요.")
                raise ProjectError("reference_source_invalid", message, 409) from error
            raise
        for owner in listed:
            key = (owner.path, owner.digest, owner.dependency)
            prior = reusable.get(owner.path)
            if prior is not None and prior.key == key:
                extracts[owner.path] = prior
            else:
                extracts[owner.path] = _OwnerExtract(key, extract_owner(index, owner, project_id))
    return ReferenceGraph(project_id, extracts, previous)


_GRAPHS: weakref.WeakKeyDictionary[ResourceIndex, ReferenceGraph] = weakref.WeakKeyDictionary()
_LAST: weakref.WeakKeyDictionary[object, ReferenceGraph] = weakref.WeakKeyDictionary()
# One build lock per engine (project), so a long first build of one project does
# not hold another project's read batch. _LOCKS_GUARD only guards lock creation.
_LOCKS: weakref.WeakKeyDictionary[object, threading.Lock] = weakref.WeakKeyDictionary()
_LOCKS_GUARD = threading.Lock()


def _engine_lock(engine: object) -> threading.Lock:
    with _LOCKS_GUARD:
        lock = _LOCKS.get(engine)
        if lock is None:
            lock = _LOCKS[engine] = threading.Lock()
        return lock


def reference_graph(engine: object, index: ResourceIndex, project_id: str) -> ReferenceGraph:
    """One graph per index instance; the engine's last graph seeds reuse."""
    # Always take the project read batch before the engine lock (no lock cycle).
    with index.storage.read_batch(), _engine_lock(engine):
        graph = _GRAPHS.get(index)
        if graph is not None and graph.project_id == project_id:
            return graph
        graph = build_graph(index, project_id, _LAST.get(engine))
        _GRAPHS[index] = graph
        _LAST[engine] = graph
        return graph


# --- Query-time resolution against the CURRENT index -------------------------

def _archived(raw: dict[str, object]) -> bool:
    return raw.get("status") == "archived"


def target_keys(index: ResourceIndex, kind: str, resource_id: str, block_id: str | None,
                row_id: str | None, scope: str) -> list[str]:
    """Target keys of a location (exact) or of it and the locations inside it (contained)."""
    if kind == "block" and block_id is not None:
        return [block_id]
    if kind in {"row", "cell"} and row_id is not None:
        return [row_id]
    if scope == "exact":
        return [resource_id]
    if kind == "doc":
        document = index.documents.get(resource_id)
        blocks = [block.id for block in document.blocks if block.id is not None] if document else []
        return [resource_id, *blocks]
    if kind == "sheet":
        return [resource_id, *sorted(index.rows.get(resource_id, {}))]
    return [resource_id]


def edge_in_scope(edge: Edge, kind: str, block_id: str | None, row_id: str | None,
                  column_id: str | None, scope: str, direction: str) -> bool:
    """Exact/contained filter of an edge already selected by target key or source resource."""
    if direction == "incoming":
        if kind == "cell":
            return edge.target_column_id == column_id
        if kind == "row" and scope == "exact":
            return edge.target_column_id is None
        return True
    if kind == "block":
        return edge.source_block_id == block_id
    if kind == "row":
        # A row is never itself a source; its cells are contained in it.
        return scope == "contained" and edge.source_row_id == row_id
    if kind == "cell":
        return edge.source_row_id == row_id and edge.source_column_id == column_id
    return scope == "contained" or edge.source_kind in {"doc", "sheet", "view"}


def resolve_target(index: ResourceIndex, edge: Edge) -> tuple[SearchReference | None, ReferenceTargetState]:
    """Current location of a written target: missing > moved > archived > current."""
    target_id = edge.target_id
    hint = edge.target_hint
    if hint == "block":
        owned = index.blocks.get(target_id)
        if owned is None:
            return None, "missing"
        document_id, block = owned
        reference = SearchReference(target_kind="block", resource_id=document_id, block_id=target_id,
                                    observed_digest=block.digest, digest_scope="block")
        archived = _archived(index.documents[document_id].metadata)
        moved = edge.target_written_resource_id not in {None, document_id}
    elif hint == "row":
        sheet_id = index.row_sheets.get(target_id)
        if sheet_id is None:
            return None, "missing"
        schema = index.schemas[sheet_id]
        record = index.rows[sheet_id][target_id]
        column = edge.target_column_id
        if column is not None and column not in {item.id for item in schema.schema.columns}:
            return None, "missing"
        reference = SearchReference(target_kind="cell" if column else "row", resource_id=sheet_id,
                                    row_id=target_id, column_id=column, observed_digest=record.digest,
                                    digest_scope="row")
        archived = schema.schema.status == "archived" or record.row.status == "archived"
        moved = edge.target_written_resource_id not in {None, sheet_id}
    elif hint in {"doc", "sheet", "asset", "view"}:
        resource = index.resources.get(target_id)
        if resource is None or resource.kind != hint:
            return None, "missing"
        reference = SearchReference.model_validate({
            "target_kind": hint, "resource_id": target_id, "observed_digest": resource.digest,
            "digest_scope": "schema" if hint == "sheet" else "resource"})
        if hint == "view":
            sheet = index.schemas.get(str(resource.raw["sheet_id"]))
            archived = sheet is not None and sheet.schema.status == "archived"
        else:
            archived = _archived(resource.raw)
        moved = False
    else:
        return None, "missing"
    if moved:
        return reference, "moved"
    return reference, "archived" if archived else "current"
