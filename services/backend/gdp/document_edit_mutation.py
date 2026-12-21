"""Direct document creation and editing through the common planner (ADR 0111 C).

External AI edits are ordinary saves, indistinguishable from manual edits: no review
record and no commit. Creation runs the public ``create_document`` handler. Edits run
the public ``replace_block``/``insert_block``/``patch_metadata`` handlers of one common
``_Plan`` in the caller's order, plus a private block deletion, followed by the plan's
own read-set, neutral metadata and final validation and the storage coordinator's
digest-checked save. No operation is added to ``ChangeSet`` or any provider capability.
"""

from __future__ import annotations

import hashlib
import posixpath
from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from gdp.codec import Block, markdown_body_issue, markdown_body_issues, parse_document
from gdp.contracts import MEDIA_SECTION_TEXT_FIELDS, ChangeSet, canonical_json, new_id
from gdp.document_names import NameStyle, aligned_path, document_path
from gdp.project_config import ProjectError
from gdp.reference_graph import link_destinations, parse_link, reference_graph

if TYPE_CHECKING:
    from gdp.mutation import MutationEngine, _Plan
    from gdp.resource_index import ResourceIndex

# A retry's early receipt lookup never shares a public ChangeSet's or the import entry's authority.
_DOMAIN = b"parkd-mcp-document-v1\0"
# Kinds a delete may remove. Unsupported raw source is read-only, as on the web.
_DELETABLE = frozenset({"gd-block", "gd-media", "gd-sheet"})


def _fail(code: str, message: str, status: int = 422, details: dict[str, object] | None = None) -> None:
    raise ProjectError(code, message, status, details=details)


def block_attrs_for_body(body: str, *, strict: bool = True) -> dict[str, str]:
    """Attach ``mode="loose"`` only when ``strict=False`` saves syntax outside strict Markdown."""
    if strict:
        return {}
    if markdown_body_issue(body.encode("utf-8"), allow_tables=True, strict=True) is None:
        return {}
    return {"mode": "loose"}


def body_issues_list(body: str, *, strict: bool = True, limit: int = 50) -> list[dict[str, object]]:
    """All unsupported lines in one text block body, bounded by ``limit``."""
    return [
        {"rule": item.rule, "line": item.line, "snippet": item.snippet}
        for item in markdown_body_issues(body.encode("utf-8"), allow_tables=True, strict=strict, limit=limit)
    ]


def body_issue(body: str, *, where: dict[str, object], strict: bool = True) -> None:
    """Refuse a text block body the editor cannot represent, naming the rule, line and issues."""
    issues = body_issues_list(body, strict=strict, limit=20)
    if issues:
        first = issues[0]
        if strict:
            message = (
                "블록 본문에 지원하지 않는 Markdown이 있습니다. :::·{{gd- 지시문·"
                "HTML·자동 링크·이미지·각주·수식·체크 목록·참조형 링크/단독 대괄호·들여쓰기 코드 블록은 "
                "쓸 수 없습니다(기호·코드 예시는 인라인 백틱이나 펜스 코드 블록 안에 적거나 strict: false를 사용하세요)."
            )
        else:
            message = (
                "블록 본문에 문서 구조를 깨는 지시문(:::·{{gd-) 또는 닫히지 않은 코드 펜스가 있습니다."
            )
        _fail("invalid_block_body", message, 422, {
            **where, "rule": first["rule"], "line": first["line"], "issues": issues,
        })


def _change_set(request_id: str, summary: str, operations: list[dict[str, Any]],
                read_set: list[dict[str, Any]], *, domain: bytes = _DOMAIN) -> ChangeSet:
    digest = hashlib.sha256(domain + request_id.encode()).hexdigest()
    return ChangeSet.model_validate({
        "format_version": 1, "change_set_id": "changeset_" + digest[:32], "request_id": request_id,
        "summary": summary, "reason": None, "read_set": read_set, "operations": operations, "warnings": [],
    })


def _create_plan(index: ResourceIndex, issued: set[str], payload: dict[str, Any]) -> _Plan:
    from gdp.mutation import _Plan

    strict = bool(payload.get("strict", True))
    blocks: list[dict[str, Any]] = []
    for position, block in enumerate(payload["blocks"]):
        body_issue(block["body"], where={"block_index": position}, strict=strict)
        attrs = dict(block.get("attrs", {}))
        if not attrs:
            attrs = block_attrs_for_body(block["body"], strict=strict)
        blocks.append({**block, "attrs": attrs})
    plan = _Plan(index, _change_set(payload["request_id"], payload["summary"], [{
        "op": "create_document", "metadata": payload["metadata"], "blocks": blocks,
    }], []), issued)
    plan.run()
    return plan


def _create_many_plan(index: ResourceIndex, issued: set[str], payload: dict[str, Any]) -> _Plan:
    from gdp.mutation import _Plan

    operations: list[dict[str, Any]] = []
    for doc_index, item in enumerate(payload["documents"]):
        strict = bool(item.get("strict", True))
        blocks: list[dict[str, Any]] = []
        for position, block in enumerate(item["blocks"]):
            body_issue(block["body"], where={"document_index": doc_index, "block_index": position}, strict=strict)
            attrs = dict(block.get("attrs", {}))
            if not attrs:
                attrs = block_attrs_for_body(block["body"], strict=strict)
            blocks.append({**block, "attrs": attrs})
        operations.append({"op": "create_document", "metadata": item["metadata"], "blocks": blocks})
    plan = _Plan(index, _change_set(payload["request_id"], payload["summary"], operations, [],
                                    domain=_CREATE_BATCH_DOMAIN), issued)
    plan.run()
    return plan


def _delete_block(plan: _Plan, document_id: str, block_id: str) -> None:
    """Remove one fixed block's whole source span and one adjacent blank separator line."""
    block = plan._block(document_id, block_id, editable=False)
    if block.kind not in _DELETABLE:
        _fail("readonly_block", "지원하지 않는 원문 블록은 읽기 전용입니다. 지울 수 없습니다.", 409,
              {"block_id": block_id})
    _cut(plan, document_id, block)


def _cut(plan: _Plan, document_id: str, block: Any) -> None:
    """Remove a block's span and one adjacent blank separator line, leaving every other byte."""
    source = plan.docs[document_id]
    start, end = block.start, block.end
    if source[end:end + 1] == b"\n":
        end += 1
    elif source[end:end + 2] == b"\r\n":
        end += 2
    elif source[max(0, start - 2):start] == b"\n\n":
        start -= 1
    elif source[max(0, start - 4):start] == b"\r\n\r\n":
        start -= 2
    plan.docs[document_id] = source[:start] + source[end:]
    plan.affected.add(document_id)


MAX_LISTED_REFERENCES = 20


def _links_to(body: str, block_ids: set[str], project_id: str) -> bool:
    """Whether a text body links to one of the blocks, as the reference graph would read it."""
    for destination in link_destinations(body):
        target = parse_link(destination, project_id)
        if target is not None and target.target_id in block_ids:
            return True
    return False


def _require_unreferenced(engine: MutationEngine, index: ResourceIndex, project_id: str, document_id: str,
                          deleted: set[str], bodies: dict[str, str]) -> None:
    """Refuse deleting blocks that fixed-ID references outside this call still point at.

    Uses the same memory reference graph as ``find_references`` over the observed originals.
    References from blocks deleted in this call are ignored. A block this call rewrites or
    inserts (``bodies``) is judged by its new body only. ``ProjectError`` from the graph (an
    unreadable project) refuses the delete as unverified."""
    graph = reference_graph(engine, index, project_id)
    remaining = [edge for edge in sorted(graph.incoming_edges(sorted(deleted)),
                                         key=lambda item: (*item.order, item.target_id))
                 if not (edge.source_resource_id == document_id and edge.source_block_id is not None
                         and (edge.source_block_id in deleted or edge.source_block_id in bodies))]
    title = str(index.documents[document_id].metadata.get("title", ""))
    locations: list[dict[str, object]] = [
        {"resource_id": document_id, "block_id": block_id, "title": title, "kind": "link", "target_block_id": target}
        for block_id, body in bodies.items() if block_id not in deleted
        for target in sorted(deleted) if _links_to(body, {target}, project_id)]
    for edge in remaining:
        resource = index.resources.get(edge.source_resource_id)
        locations.append({key: value for key, value in (
            ("resource_id", edge.source_resource_id), ("block_id", edge.source_block_id),
            ("row_id", edge.source_row_id), ("column_id", edge.source_column_id),
            ("title", str(resource.raw.get("title", "")) if resource is not None else ""),
            ("kind", edge.kind), ("target_block_id", edge.target_id)) if value is not None})
    if locations:
        _fail("block_referenced", "다른 곳에서 고정 ID로 참조하는 블록은 지울 수 없습니다. 참조를 먼저 고치거나 "
              "지운 뒤 다시 시도해 주세요.", 409, {
                  "block_ids": sorted({str(item["target_block_id"]) for item in locations}),
                  "total": len(locations), "references": locations[:MAX_LISTED_REFERENCES],
                  "references_complete": len(locations) <= MAX_LISTED_REFERENCES})


def _edit_plan(engine: MutationEngine, project_id: str, index: ResourceIndex, issued: set[str],
               payload: dict[str, Any]) -> _Plan:
    from gdp.mutation import _check_digest, _Plan

    document_id, expected = payload["document_id"], payload["expected_digest"]
    # The neutral metadata operation repeats the document digest check and re-parses the final
    # bytes, refusing diagnostics, after every caller operation (as the import entry does).
    plan = _Plan(index, _change_set(payload["request_id"], payload["summary"], [{
        "op": "patch_metadata", "resource_id": document_id, "expected_digest": expected, "patch": {},
    }], [{"resource_id": document_id, "digest": expected}]), issued)
    plan._target(document_id, "doc")
    _check_digest(plan._resource_digest(document_id), expected)
    plan._document(document_id)
    deleted: set[str] = set()
    bodies: dict[str, str] = {}
    moved_to: str | None = None
    for position, operation in enumerate(payload["operations"]):
        where: dict[str, object] = {"operation_index": position}
        kind = operation["op"]
        if kind == "update_metadata":
            patch = dict(operation["patch"])
            module = patch.pop("module", None)
            if patch:
                plan._patch_metadata({"resource_id": document_id, "expected_digest": expected, "patch": patch})
            if module is not None:
                moved_to = module
            continue
        if kind == "insert_blocks":
            anchor = operation["after_block_id"]
            strict = bool(operation.get("strict", True))
            for block in operation["blocks"]:
                body_issue(block["body"], where=where, strict=strict)
                attrs = block_attrs_for_body(block["body"], strict=strict)
                plan._insert_block({"resource_id": document_id, "after_block_id": anchor, "expected_digest": expected,
                                    "block": {"id": block["id"], "kind": "gd-block", "body": block["body"], "attrs": attrs}})
                bodies[block["id"]] = block["body"]
                anchor = block["id"]
            continue
        if kind == "insert_media":
            _insert_media(plan, index, document_id, expected, operation, where)
            continue
        block_id = operation["block_id"]
        if block_id in deleted:
            _fail("target_missing", "이 작업에서 이미 지운 블록입니다.", 404, {**where, "block_id": block_id})
        current = plan._block(document_id, block_id, editable=False)
        if operation.get("expected_block_digest") is not None:
            _check_digest(plan._block_digest(document_id, block_id), operation["expected_block_digest"])
        if kind == "delete_block":
            _delete_block(plan, document_id, block_id)
            deleted.add(block_id)
            continue
        if kind == "set_media_layout":
            _set_media_layout(plan, document_id, current, operation, plan._block_digest(document_id, block_id), where)
            continue
        assert kind == "replace_block"
        if current.kind == "gd-media" or current.kind == "gd-sheet":
            _fail("non_text_block", "미디어·시트 삽입 블록은 이 도구로 고칠 수 없습니다. 게임닥 화면에서 고쳐 주세요.", 409,
                  {**where, "block_id": block_id})
        if current.kind != "gd-block" or not current.editable:
            _fail("readonly_block", "지원하지 않는 원문 블록은 읽기 전용입니다.", 409, {**where, "block_id": block_id})
        strict = bool(operation.get("strict", True))
        effective_strict = strict and current.attrs.get("mode") != "loose"
        body_issue(operation["body"], where=where, strict=effective_strict)
        plan._replace_block({"resource_id": document_id, "block_id": block_id,
                             "expected_digest": plan._block_digest(document_id, block_id), "body": operation["body"],
                             "strict": effective_strict})
        bodies[block_id] = operation["body"]
    if deleted:
        _require_unreferenced(engine, index, project_id, document_id, deleted, bodies)
    path = index.get(document_id, "doc").path
    allowed = {path}
    if moved_to is not None:
        allowed.add(_move_module(plan, index, document_id, moved_to))
    plan.run()
    if set(plan.files) - allowed:
        _fail("document_edit_scope", "문서 하나만 고칠 수 있습니다.", 409)
    return plan


def _relative_path(destination: str) -> str | None:
    """The path of a link that depends on the containing file's folder, else ``None``.

    Fixed-ID app links (``/p/...``), ``gd://`` links, other schemes and fragments do not move
    with the file. A destination that cannot be parsed is treated as relative (refused)."""
    try:
        parts = urlsplit(destination)
    except ValueError:
        return destination
    if parts.scheme or parts.netloc or destination.startswith(("/", "#")) or not parts.path:
        return None
    return parts.path


def relative_link_sources(index: ResourceIndex) -> dict[str, set[str]]:
    """Each original path that documents link to by a relative path, with the linking document IDs."""
    found: dict[str, set[str]] = {}
    for document_id, document in index.documents.items():
        folder = posixpath.dirname(index.get(document_id, "doc").path)
        for destination in link_destinations(document.source.decode("utf-8")):
            relative = _relative_path(destination)
            if relative is not None:
                target = posixpath.normpath(posixpath.join(folder, unquote(relative)))
                found.setdefault(target, set()).add(document_id)
    return found


def _rename(plan: _Plan, index: ResourceIndex, document_id: str, new_path: str) -> None:
    """Write the planned document at ``new_path`` and remove its current file in the same save."""
    old_path = index.get(document_id, "doc").path
    if new_path in index.files or index.storage.read_file(new_path) is not None:
        _fail("path_exists", "옮길 경로에 기존 원본이 있습니다.", 409, {"path": new_path})
    plan.paths[document_id] = new_path
    plan.files[old_path] = None
    plan.affected.add(document_id)


def _align_name(plan: _Plan, index: ResourceIndex, document_id: str, style: NameStyle,
                linked: dict[str, set[str]]) -> str | None:
    """Rename the file after the document's title (ADR 0126); the content, ID and folder stay.

    Links written with the old file path would break, so they refuse the rename. Returns the new
    path, or ``None`` when the name already matches."""
    old_path = index.get(document_id, "doc").path
    title = str(plan._document(document_id).metadata.get("title", ""))
    new_path = aligned_path(old_path, document_id, title, {*index.files, *plan.paths.values()}, style)
    if new_path == old_path:
        return None
    if old_path in linked:
        _fail("relative_links", "이 문서를 파일 경로로 가리키는 링크가 있어 파일명을 바꿀 수 없습니다. 링크를 고정 ID "
              "링크로 바꾼 뒤 다시 시도해 주세요.", 409,
              {"document_id": document_id, "linking_document_ids": sorted(linked[old_path])[:MAX_LISTED_REFERENCES]})
    _rename(plan, index, document_id, new_path)
    return new_path


def _move_module(plan: _Plan, index: ResourceIndex, document_id: str, module: str) -> str:
    """Change the document's module and move its file to ``docs/<module>/``, named after its title.

    The fixed document and block IDs, and every fixed-ID link to them, stay as they are; history
    readers follow the ID across the path change. Links whose meaning depends on the file's
    folder would silently change, so the move is refused while the document has relative links
    or another document links to its current path relatively. Returns the new path."""
    from gdp.mutation import _metadata_bytes, _module

    _module(module)
    old_path = index.get(document_id, "doc").path
    if plan._document(document_id).metadata.get("module") == module:
        return old_path
    source = plan.docs[document_id]
    outgoing = sorted({destination for destination in link_destinations(source.decode("utf-8"))
                       if _relative_path(destination) is not None})
    incoming = relative_link_sources(index).get(old_path, set()) - {document_id}
    if outgoing or incoming:
        _fail("relative_links", "상대 경로 링크가 있는 문서는 모듈을 옮길 수 없습니다. 링크를 고정 ID 링크로 바꾼 뒤 "
              "다시 시도해 주세요.", 409, {"links": outgoing[:MAX_LISTED_REFERENCES],
                                          "linking_document_ids": sorted(incoming)[:MAX_LISTED_REFERENCES]})
    plan.docs[document_id] = _metadata_bytes(source, {"module": module})
    title = str(plan._document(document_id).metadata.get("title", ""))
    new_path = document_path(module, document_id, title, {*index.files, *plan.paths.values()} - {old_path})
    if new_path != old_path:
        _rename(plan, index, document_id, new_path)
    plan.affected.add(document_id)
    return new_path


def _save(engine: MutationEngine, payload: dict[str, Any], build: Callable[[ResourceIndex, set[str], dict[str, Any]], _Plan],
          *, idempotency_key: str, authorize: Callable[[], None],
          domain: bytes = _DOMAIN) -> tuple[dict[str, Any], _Plan | None]:
    """Plan under the storage lock and save as one ordinary pending operation (no commit).

    Shared by the document and sheet entries (``domain`` separates their fingerprints).
    Returns the storage receipt and the plan, or ``None`` for a replayed request."""
    fingerprint = hashlib.sha256(domain + canonical_json(payload)).hexdigest()
    request_id = payload["request_id"]
    with engine.storage.locked():
        authorize()
        previous = engine.storage.lookup(idempotency_key, request_id, fingerprint)
        if previous is not None:
            return previous, None
        index = engine._index()
        try:
            plan = build(index, set(engine._registry()["issued"]), payload)
        except ProjectError:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError) as error:
            raise ProjectError("invalid_change_set", "변경이 원본 계약 또는 무결성을 위반합니다.") from error
        expected = {path: plan.index.file_digest(path) for path in plan.required_files}
        for path in plan.files:
            if path not in expected:
                expected[path] = engine.storage.file_digest(path)
                if expected[path] is not None and path not in plan.index.files:
                    _fail("path_exists", "새 원본 경로에 기존 파일이 있습니다.", 409)
        operation_id = new_id("op")
        summary = str(payload["summary"])
        message = (summary + "\n\nOperation-ID: " + operation_id + "\nRequest-ID: " + request_id
                   + "\nActor: user\nResource-IDs: " + ",".join(sorted(plan.affected)))
        result = engine.storage.save(plan.files, expected, operation_id=operation_id, request_id=request_id,
                                     idempotency_key=idempotency_key, fingerprint=fingerprint, message=message,
                                     authorize=authorize)
        return result, plan


def create_document(engine: MutationEngine, payload: dict[str, Any], *, idempotency_key: str,
                    authorize: Callable[[], None]) -> tuple[dict[str, Any], bytes | None]:
    """Save a new document; returns the receipt and its saved bytes (``None`` when replayed)."""
    result, plan = _save(engine, payload, _create_plan, idempotency_key=idempotency_key, authorize=authorize)
    return result, None if plan is None else plan.docs[payload["metadata"]["id"]]


def edit_document(engine: MutationEngine, project_id: str, payload: dict[str, Any], *, idempotency_key: str,
                  authorize: Callable[[], None]) -> tuple[dict[str, Any], bytes | None]:
    """Apply ordered edits to one document atomically; returns the receipt and the saved bytes."""
    result, plan = _save(engine, payload, partial(_edit_plan, engine, project_id),
                         idempotency_key=idempotency_key, authorize=authorize)
    return result, None if plan is None else plan.docs[payload["document_id"]]


def block_listing(source: bytes) -> tuple[str, list[dict[str, str]]]:
    """Document digest and the fixed blocks in order, as ``read_source`` would observe them."""
    document = parse_document(source, allow_tables=True)
    return document.digest, [{"block_id": block.id, "kind": block.kind, "digest": block.digest}
                             for block in document.blocks if block.id]


# --- Several documents in one save (ADR 0115) -------------------------------------------------

_LISTED = MAX_LISTED_REFERENCES


def _move_blocks(plan: _Plan, source_id: str, target_id: str, block_ids: list[str], after_block_id: str | None,
                 where: dict[str, object]) -> list[str]:
    """Move fixed blocks, byte for byte, from ``source_id`` to after ``after_block_id`` in ``target_id``.

    Uses the engine's preservation rule (the moved spans must reappear unchanged) and the blank
    separator handling of ``delete_block``, so neither document keeps a stray blank line. Blocks
    move in their source order. Returns that order."""
    source = plan._document(source_id)
    order = {block.id: block.start for block in source.blocks if block.id}
    missing = [block_id for block_id in block_ids if block_id not in order]
    if missing:
        _fail("target_missing", "출발 문서에서 옮길 블록을 찾을 수 없습니다.", 404,
              {**where, "document_id": source_id, "block_ids": missing})
    ordered = sorted(block_ids, key=order.__getitem__)
    chosen = set(block_ids)
    spans = {block.id: source.source[block.start:block.end] for block in source.blocks if block.id in chosen}
    if plan.paths[source_id].rsplit("/", 1)[0] != plan.paths[target_id].rsplit("/", 1)[0]:
        relative = sorted({destination for block_id in ordered
                           for destination in link_destinations(spans[block_id].decode("utf-8"))
                           if _relative_path(destination) is not None})
        if relative:
            _fail("relative_links", "상대 경로 링크가 있는 블록은 다른 모듈의 문서로 옮길 수 없습니다. 링크를 고정 ID "
                  "링크로 바꾼 뒤 다시 시도해 주세요.", 409, {**where, "links": relative[:_LISTED]})
    for block_id in reversed(ordered):  # any fixed-ID block moves, including unsupported source
        _cut(plan, source_id, plan._block(source_id, block_id, editable=False))
    destination = plan._document(target_id)
    if after_block_id is None:
        position = destination.blocks[0].start if destination.blocks else len(destination.source)
    else:
        position = plan._block(target_id, after_block_id, editable=False).end
    current = plan.docs[target_id]
    newline = b"\r\n" if b"\r\n" in current[:position] else b"\n"
    moved = b"".join(span if span.endswith(b"\n") else span + newline for span in (spans[item] for item in ordered))
    plan.docs[target_id] = current[:position] + moved + current[position:]
    for block_id in ordered:
        landed = plan._block(target_id, block_id, editable=False)
        if plan.docs[target_id][landed.start:landed.end].rstrip(b"\r\n") != spans[block_id].rstrip(b"\r\n"):
            _fail("preservation", "블록 이동이 원문 바이트를 보존하지 못합니다.", 409, {**where, "block_id": block_id})
    plan.affected.update((source_id, target_id))
    return ordered


def _batch_references(engine: MutationEngine, index: ResourceIndex, project_id: str, deleted: set[str],
                      bodies: dict[str, tuple[str, str]], moved: dict[str, str], *,
                      removed_documents: dict[str, set[str]] | None = None, removed_assets: set[str] | None = None,
                      inserted_assets: set[str] | None = None,
                      outcome: dict[str, Any] | None = None) -> tuple[list[dict[str, object]], bool]:
    """Refuse deletes still referenced from outside this call; list links naming a moved block's old document.

    ``bodies`` maps each block this call rewrites or inserts to (document, new body); those blocks
    are judged by their new body wherever they are. ``moved`` maps a moved block to its source
    document. ``removed_documents`` maps each document this call deletes to the blocks still in it
    (blocks moved out first survive); ``removed_assets`` are the assets it deletes (ADR 0120).
    References from removed documents' remaining blocks and from deleted blocks do not count.
    ``outcome`` receives ``unused_asset_ids``: assets the removed sources used that nothing else uses
    after this call (reported, never deleted). Returns the old-document links and whether that list is complete."""
    removed_documents = removed_documents or {}
    removed_assets = removed_assets or set()
    inserted_assets = inserted_assets or set()
    removing = bool(deleted or removed_documents or removed_assets)
    if not removing and not moved:
        return [], True
    try:
        graph = reference_graph(engine, index, project_id)
    except ProjectError:
        if removing:
            raise
        return [], False
    replaced = deleted | set(bodies)

    def gone(edge: Any) -> bool:
        """Whether the edge's source disappears or is judged by its new body in this call."""
        if edge.source_block_id is not None and edge.source_block_id in replaced:
            return True
        blocks = removed_documents.get(edge.source_resource_id)
        return blocks is not None and (edge.source_block_id is None or edge.source_block_id in blocks)

    document_keys = {key: document_id for document_id, blocks in removed_documents.items()
                     for key in (document_id, *blocks)}
    remaining = [edge for edge in sorted(graph.incoming_edges(sorted(deleted | set(moved) | set(document_keys)
                                                                     | removed_assets)),
                                         key=lambda item: (*item.order, item.target_id))
                 if not gone(edge)]

    def title(resource_id: str) -> str:
        resource = index.resources.get(resource_id)
        return str(resource.raw.get("title", "")) if resource is not None else ""

    def location(resource_id: str, block_id: str | None, row_id: str | None, column_id: str | None, kind: str,
                 target: str) -> dict[str, object]:
        return {key: value for key, value in (
            ("resource_id", resource_id), ("block_id", block_id), ("row_id", row_id), ("column_id", column_id),
            ("title", title(resource_id)), ("kind", kind), ("target_block_id", target)) if value is not None}

    blocking = [location(edge.source_resource_id, edge.source_block_id, edge.source_row_id, edge.source_column_id,
                         edge.kind, edge.target_id) for edge in remaining if edge.target_id in deleted]
    stale = [{**location(edge.source_resource_id, edge.source_block_id, None, None, edge.kind, edge.target_id),
              "written_document_id": moved[edge.target_id]}
             for edge in remaining if edge.target_id in moved and edge.target_written_resource_id == moved[edge.target_id]]
    for block_id, (document_id, body) in bodies.items():
        if block_id in deleted:
            continue
        for destination in link_destinations(body):
            target = parse_link(destination, project_id)
            if target is None:
                continue
            if target.target_id in deleted:
                blocking.append(location(document_id, block_id, None, None, "link", target.target_id))
            elif target.target_id in moved and target.written_resource_id == moved[target.target_id]:
                stale.append({**location(document_id, block_id, None, None, "link", target.target_id),
                              "written_document_id": moved[target.target_id]})
    documents_blocking: list[dict[str, object]] = []
    assets_blocking: list[dict[str, object]] = []

    def resource_location(resource_id: str, block_id: str | None, row_id: str | None, column_id: str | None,
                          kind: str, target: str) -> dict[str, object]:
        return {key: value for key, value in (
            ("resource_id", resource_id), ("block_id", block_id), ("row_id", row_id), ("column_id", column_id),
            ("title", title(resource_id)), ("kind", kind), ("target_id", target)) if value is not None}

    for edge in remaining:
        if edge.target_id in document_keys:
            documents_blocking.append(resource_location(edge.source_resource_id, edge.source_block_id, edge.source_row_id,
                                                        edge.source_column_id, edge.kind, edge.target_id))
        elif edge.target_id in removed_assets:
            assets_blocking.append(resource_location(edge.source_resource_id, edge.source_block_id, edge.source_row_id,
                                                     edge.source_column_id, edge.kind, edge.target_id))
    for block_id, (document_id, body) in bodies.items():
        if block_id in deleted or document_id in removed_documents:
            continue
        for destination in link_destinations(body):
            target = parse_link(destination, project_id)
            if target is None:
                continue
            if target.target_id in document_keys:
                documents_blocking.append(resource_location(document_id, block_id, None, None, "link", target.target_id))
            elif target.target_id in removed_assets:
                assets_blocking.append(resource_location(document_id, block_id, None, None, "link", target.target_id))
    # A redirect (archived resource -> current one) naming a removed resource would dangle.
    for redirect_id, redirect in sorted(index.redirects.items()):
        target_id = str(redirect.raw.get("redirect_id", ""))
        if redirect_id in removed_documents:
            continue
        if target_id in removed_documents:
            documents_blocking.append({"resource_id": redirect_id, "title": title(redirect_id), "kind": "redirect",
                                       "target_id": target_id})
        elif target_id in removed_assets:
            assets_blocking.append({"resource_id": redirect_id, "title": title(redirect_id), "kind": "redirect",
                                    "target_id": target_id})
    if documents_blocking:
        _fail("document_referenced", "다른 곳에서 고정 ID로 참조하는 문서는 지울 수 없습니다. 참조를 먼저 고치거나 "
              "같은 호출에서 함께 고치거나 지운 뒤 다시 시도해 주세요.", 409, {
                  "document_ids": sorted({document_keys[str(item["target_id"])] for item in documents_blocking}),
                  "total": len(documents_blocking), "references": documents_blocking[:_LISTED],
                  "references_complete": len(documents_blocking) <= _LISTED})
    if assets_blocking:
        _fail("media_in_use", "문서나 시트에서 쓰는 미디어는 지울 수 없습니다. 그 미디어 블록이나 문서를 같은 호출에서 "
              "함께 지우거나 참조를 고친 뒤 다시 시도해 주세요.", 409, {
                  "asset_ids": sorted({str(item["target_id"]) for item in assets_blocking}),
                  "total": len(assets_blocking), "references": assets_blocking[:_LISTED],
                  "references_complete": len(assets_blocking) <= _LISTED})
    if blocking:
        _fail("block_referenced", "다른 곳에서 고정 ID로 참조하는 블록은 지울 수 없습니다. 참조를 먼저 고치거나 "
              "같은 호출에서 함께 고친 뒤 다시 시도해 주세요.", 409, {
                  "block_ids": sorted({str(item["target_block_id"]) for item in blocking}),
                  "total": len(blocking), "references": blocking[:_LISTED],
                  "references_complete": len(blocking) <= _LISTED})
    if outcome is not None and (deleted or removed_documents):
        outcome["unused_asset_ids"] = _unused_assets(graph, index, project_id, gone, bodies, removed_documents,
                                                     removed_assets | inserted_assets)
    return stale[:_LISTED], len(stale) <= _LISTED


def _unused_assets(graph: Any, index: ResourceIndex, project_id: str, gone: Callable[[Any], bool],
                   bodies: dict[str, tuple[str, str]], removed_documents: dict[str, set[str]],
                   excluded: set[str]) -> list[str]:
    """Assets that a removed source used and that nothing else uses after this call (ADR 0120).

    Only reported so the caller can ask the user; this call never deletes them."""
    candidates = sorted({edge.target_id for edge in graph.edges() if gone(edge)
                         and getattr(index.resources.get(edge.target_id), "kind", None) == "asset"} - excluded)
    if not candidates:
        return []
    linked = {target.target_id for block_id, (document_id, body) in bodies.items()
              if document_id not in removed_documents
              for destination in link_destinations(body)
              if (target := parse_link(destination, project_id)) is not None}
    return [asset_id for asset_id in candidates
            if asset_id not in linked and all(gone(edge) for edge in graph.incoming_edges([asset_id]))]


def _batch_plan(engine: MutationEngine, project_id: str, outcome: dict[str, Any], index: ResourceIndex,
                issued: set[str], payload: dict[str, Any]) -> _Plan:
    """Plan every document's operations in one ``_Plan``: one save, all or nothing (ADR 0115 §2·§3).

    Every expected digest is compared before any operation so a stale call names all stale
    documents. ``outcome`` receives the old-document links of moved blocks and the moved order."""
    from gdp.mutation import _Plan

    documents = payload["documents"]
    media = payload.get("delete_media") or []
    for item in documents:
        resource = index.resources.get(item["document_id"])
        if resource is None or resource.kind != "doc":
            _fail("target_missing", f"문서를 찾을 수 없습니다: {item['document_id']}", 404,
                  {"document_id": item["document_id"]})
        if any(operation["op"] == "delete_document" for operation in item["operations"]) and len(item["operations"]) != 1:
            _fail("invalid_request", "문서를 지울 때는 그 문서에 delete_document 연산 하나만 씁니다.", 422,
                  {"document_id": item["document_id"]})
        if any(operation["op"] == "sync_file_name" for operation in item["operations"]) and len(item["operations"]) != 1:
            _fail("invalid_request", "파일명을 맞출 때는 그 문서에 sync_file_name 연산 하나만 씁니다.", 422,
                  {"document_id": item["document_id"]})
    for item in media:
        resource = index.resources.get(item["asset_id"])
        if resource is None or resource.kind != "asset":
            _fail("asset_missing", f"이 프로젝트에 없는 미디어입니다: {item['asset_id']}", 404,
                  {"asset_id": item["asset_id"]})
    stale = [item["document_id"] for item in documents
             if index.get(item["document_id"], "doc").digest != item["expected_digest"]]
    stale_assets = [item["asset_id"] for item in media if item.get("expected_digest") is not None
                    and index.get(item["asset_id"], "asset").digest != item["expected_digest"]]
    if stale or stale_assets:
        _fail("stale_digest", "읽은 뒤 바뀐 자료가 있어 아무것도 저장하지 않았습니다. 다시 읽고 고쳐 주세요.", 412,
              {"stale_document_ids": stale, **({"stale_asset_ids": stale_assets} if stale_assets else {})})
    read_set = [{"resource_id": item["document_id"], "digest": item["expected_digest"]} for item in documents]
    # Each listed asset re-checks its observed digest (the current one when none was given) at run.
    neutral = [{"op": "patch_metadata", "resource_id": item["document_id"], "expected_digest": item["expected_digest"],
                "patch": {}} for item in documents]
    neutral += [{"op": "patch_metadata", "resource_id": item["asset_id"],
                 "expected_digest": item.get("expected_digest") or index.get(item["asset_id"], "asset").digest,
                 "patch": {}} for item in media]
    plan = _Plan(index, _change_set(payload["request_id"], payload["summary"], neutral, read_set), issued)
    for entry in plan.change_set.read_set:
        plan._check_read(entry)
    deleted: set[str] = set()
    bodies: dict[str, tuple[str, str]] = {}
    moved: dict[str, str] = {}
    modules: dict[str, str] = {}
    names: dict[str, NameStyle] = {}
    removed: list[str] = []
    inserted_assets: set[str] = set()
    for document_position, item in enumerate(documents):
        document_id = item["document_id"]
        plan._document(document_id)
        for position, operation in enumerate(item["operations"]):
            where: dict[str, object] = {"document_id": document_id, "document_index": document_position,
                                        "operation_index": position}
            kind = operation["op"]
            if kind == "delete_document":
                removed.append(document_id)  # applied after every other operation (blocks may move out first)
                continue
            if kind == "sync_file_name":
                names[document_id] = operation.get("style", "title")
                continue
            if kind == "move_blocks" and document_id in removed:
                _fail("target_type", "지우는 문서로는 블록을 옮길 수 없습니다.", 409, where)
            if kind == "update_metadata":
                patch = dict(operation["patch"])
                module = patch.pop("module", None)
                if patch:
                    plan._patch_metadata({"resource_id": document_id, "expected_digest": item["expected_digest"],
                                          "patch": patch})
                if module is not None:
                    modules[document_id] = module
                continue
            if kind == "insert_blocks":
                anchor = operation["after_block_id"]
                strict = bool(operation.get("strict", True))
                for block in operation["blocks"]:
                    body_issue(block["body"], where=where, strict=strict)
                    attrs = block_attrs_for_body(block["body"], strict=strict)
                    plan._insert_block({"resource_id": document_id, "after_block_id": anchor,
                                        "expected_digest": item["expected_digest"],
                                        "block": {"id": block["id"], "kind": "gd-block", "body": block["body"], "attrs": attrs}})
                    bodies[block["id"]] = (document_id, block["body"])
                    anchor = block["id"]
                continue
            if kind == "insert_media":
                _insert_media(plan, index, document_id, item["expected_digest"], operation, where)
                inserted_assets.add(str(operation["asset_id"]))
                continue
            if kind == "move_blocks":
                source_id = operation["source_document_id"]
                ordered = _move_blocks(plan, source_id, document_id, operation["block_ids"], operation["after_block_id"],
                                       where)
                outcome.setdefault("moved", {})[(document_position, position)] = ordered
                for block_id in ordered:
                    if source_id != document_id:
                        moved[block_id] = source_id
                continue
            block_id = operation["block_id"]
            current = plan._block(document_id, block_id, editable=False)
            if operation.get("expected_block_digest") is not None:
                _check_block_digest(plan, document_id, block_id, operation["expected_block_digest"])
            if kind == "delete_block":
                _delete_block(plan, document_id, block_id)
                deleted.add(block_id)
                continue
            if kind == "set_media_layout":
                _set_media_layout(plan, document_id, current, operation, current.digest, where)
                continue
            assert kind == "replace_block"
            if current.kind in {"gd-media", "gd-sheet"}:
                _fail("non_text_block", "미디어·시트 삽입 블록은 이 도구로 고칠 수 없습니다. 게임닥 화면에서 고쳐 주세요.", 409,
                      {**where, "block_id": block_id})
            if current.kind != "gd-block" or not current.editable:
                _fail("readonly_block", "지원하지 않는 원문 블록은 읽기 전용입니다.", 409, {**where, "block_id": block_id})
            strict = bool(operation.get("strict", True))
            effective_strict = strict and current.attrs.get("mode") != "loose"
            body_issue(operation["body"], where=where, strict=effective_strict)
            plan._replace_block({"resource_id": document_id, "block_id": block_id,
                                 "expected_digest": plan._block(document_id, block_id, editable=False).digest,
                                 "body": operation["body"], "strict": effective_strict})
            bodies[block_id] = (document_id, operation["body"])
    removed_documents: dict[str, set[str]] = {}
    for document_id in removed:
        removed_documents[document_id] = {block.id for block in plan._document(document_id).blocks if block.id}
        plan.delete_resource(document_id, "doc")
    removed_assets = {str(item["asset_id"]) for item in media}
    for asset_id in sorted(removed_assets):
        plan.delete_resource(asset_id, "asset")
    stale_links, complete = _batch_references(engine, index, project_id, deleted, bodies, moved,
                                              removed_documents=removed_documents, removed_assets=removed_assets,
                                              inserted_assets=inserted_assets, outcome=outcome)
    outcome.update(stale_block_links=stale_links, references_complete=complete,
                   removed_blocks={document_id: sorted(blocks) for document_id, blocks in removed_documents.items()})
    allowed = {index.get(item["document_id"], "doc").path for item in documents}
    allowed |= {index.get(asset_id, "asset").path for asset_id in removed_assets}
    for document_id, module in modules.items():
        allowed.add(_move_module(plan, index, document_id, module))
    renamed: dict[str, str] = {}
    linked = relative_link_sources(index) if names else {}
    for document_id, style in names.items():
        path = _align_name(plan, index, document_id, style, linked)
        if path is not None:
            renamed[document_id] = path
            allowed.add(path)
    outcome["renamed_paths"] = renamed
    plan.run()
    for document_id in removed:
        redirect = index.redirects.get(document_id)
        if redirect is not None:
            # The deleted document's own archive redirect goes with it (after validation: nothing points to it).
            plan.files[redirect.path] = None
            plan.required_files.add(redirect.path)
            allowed.add(redirect.path)
    blobs = {path for path, content in plan.files.items() if content is None and path.startswith("assets/blobs/")}
    if set(plan.files) - allowed - blobs:
        _fail("document_edit_scope", "입력한 문서만 고칠 수 있습니다.", 409)
    if removed or removed_assets:
        paths = sorted(path for path, content in plan.files.items() if content is None)
        committed = engine.storage.head_paths(paths)
        outcome["deleted_paths"] = {path: path in committed for path in paths}
        outcome["removed_paths"] = {document_id: index.get(document_id, "doc").path for document_id in removed}
    return plan


def _insert_media(plan: _Plan, index: ResourceIndex, document_id: str, expected: str, operation: dict[str, Any],
                  where: dict[str, object]) -> None:
    """One existing asset as a new media block (ADR 0118), through the engine's block insertion.

    The engine re-checks on save that the asset and its file are complete; this names the
    usual cases first. Attributes are written in name order like every new block."""
    asset_id = str(operation["asset_id"])
    resource = index.resources.get(asset_id)
    if resource is None or resource.kind != "asset":
        _fail("asset_missing", "이 프로젝트에 없는 미디어입니다. search_project나 get_project_structure로 찾은 미디어 ID를 "
              "쓰세요.", 404, {**where, "asset_id": asset_id})
    elif resource.raw.get("status") == "archived":
        _fail("asset_archived", "보관된 미디어는 넣을 수 없습니다. 사용자가 게임닥 화면에서 보관을 풀어야 합니다.", 409,
              {**where, "asset_id": asset_id})
    context = str(operation.get("context") or "")
    for line_number, line in enumerate(context.splitlines(), start=1):
        if line.lstrip().startswith(":::"):
            _fail("invalid_media_context", "미디어 사용 맥락에는 ':::'로 시작하는 줄을 쓸 수 없습니다.", 422,
                  {**where, "line": line_number})
    attrs = {"asset": asset_id}
    attrs.update({key: str(operation[key]) for key in ("align", "width") if operation.get(key) is not None})
    plan._insert_block({"resource_id": document_id, "after_block_id": operation["after_block_id"],
                        "expected_digest": expected,
                        "block": {"id": operation["block_id"], "kind": "gd-media", "body": context, "attrs": attrs}})


def _set_media_layout(plan: _Plan, document_id: str, current: Block, operation: dict[str, Any], digest: str,
                      where: dict[str, object]) -> None:
    """Edit one media block through the common mutation engine."""
    block_id = str(operation["block_id"])
    if current.kind != "gd-media":
        if current.kind in {"gd-block", "gd-sheet"}:
            _fail("target_type", "미디어 삽입 블록의 배치·크기만 바꿀 수 있습니다.", 409, {**where, "block_id": block_id})
        _fail("readonly_block", "지원하지 않는 원문 블록은 읽기 전용입니다.", 409, {**where, "block_id": block_id})
    layout: dict[str, object] = {key: operation[key] for key in ("align", "width", "body", *MEDIA_SECTION_TEXT_FIELDS) if key in operation}
    plan._set_media_layout({"resource_id": document_id, "block_id": block_id, "expected_digest": digest, **layout})


def _check_block_digest(plan: _Plan, document_id: str, block_id: str, expected: str) -> None:
    """A block digest observed before this call: the original block, wherever it now is."""
    from gdp.mutation import _check_digest

    original = plan.index.blocks.get(block_id)
    actual = original[1].digest if original is not None else plan._block(document_id, block_id, editable=False).digest
    _check_digest(actual, expected)


def edit_documents(engine: MutationEngine, project_id: str, payload: dict[str, Any], *, idempotency_key: str,
                   authorize: Callable[[], None], dry_run: bool,
                   temporary_ids: set[str]) -> tuple[dict[str, Any] | None, _Plan | None, dict[str, Any]]:
    """Apply several documents' edits as one save, or only plan them (``dry_run``).

    Returns the storage receipt (``None`` for a dry run), the plan (``None`` when replayed) and
    the outcome (old-document links of moved blocks). A dry run takes the project lock, checks
    authorization, digests, operations and references exactly like a save and stops before it:
    no receipt lookup, no ID issue (``temporary_ids`` are memory-only), no original or queue write."""
    outcome: dict[str, Any] = {}
    build = partial(_batch_plan, engine, project_id, outcome)
    if not dry_run:
        result, plan = _save(engine, payload, build, idempotency_key=idempotency_key, authorize=authorize,
                             domain=_BATCH_DOMAIN)
        return result, plan, outcome
    with engine.storage.locked():
        authorize()
        index = engine._index()
        try:
            plan = build(index, set(engine._registry()["issued"]) | temporary_ids, payload)
        except ProjectError:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError) as error:
            raise ProjectError("invalid_change_set", "변경이 원본 계약 또는 무결성을 위반합니다.") from error
        for path, content in plan.files.items():
            if content is not None and path not in plan.index.files and engine.storage.file_digest(path) is not None:
                _fail("path_exists", "새 원본 경로에 기존 파일이 있습니다.", 409)
    return None, plan, outcome


def create_documents(
    engine: MutationEngine,
    payload: dict[str, Any],
    *,
    idempotency_key: str,
    authorize: Callable[[], None],
    dry_run: bool = False,
    temporary_ids: set[str] | None = None,
) -> tuple[dict[str, Any] | None, _Plan | None]:
    """Create several documents in one atomic save, or validate them only (``dry_run``)."""
    if not dry_run:
        return _save(engine, payload, _create_many_plan, idempotency_key=idempotency_key,
                     authorize=authorize, domain=_CREATE_BATCH_DOMAIN)
    with engine.storage.locked():
        authorize()
        index = engine._index()
        try:
            plan = _create_many_plan(index, set(engine._registry()["issued"]) | (temporary_ids or set()), payload)
        except ProjectError:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError) as error:
            raise ProjectError("invalid_change_set", "변경이 원본 계약 또는 무결성을 위반합니다.") from error
        for path, content in plan.files.items():
            if content is not None and path not in plan.index.files and engine.storage.file_digest(path) is not None:
                _fail("path_exists", "새 원본 경로에 기존 파일이 있습니다.", 409)
    return None, plan


_BATCH_DOMAIN = b"parkd-mcp-documents-v1\0"
_CREATE_BATCH_DOMAIN = b"parkd-mcp-create-documents-v1\0"
