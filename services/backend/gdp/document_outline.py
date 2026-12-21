"""Heading outline of current documents for the planning read tool ``get_document_outline``.

Reads the same index generation as ``get_project_structure`` and stores nothing. Headings are
read only from text blocks (``gd-block``), the blocks the web viewer draws as Markdown, with the
codec's heading scanner. Unsupported source regions are counted, not scanned, because the
screen shows them as source text. Pages are cut by result size; the cursor names the last
returned document and the request's filters, not a generation (each document has its digest).
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Sequence
from typing import Literal

from gdp.codec import ParsedDocument
from gdp.contracts import json_digest
from gdp.document_aliases import resolve_document_alias
from gdp.markdown_outline import markdown_headings
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex

Json = dict[str, object]
Archive = Literal["current_first", "current_only", "archived_only"]


def _digest_of_filters(
    document_ids: Sequence[str] | None,
    document_aliases: Sequence[str] | None,
    module: str | None,
    include_blocks: bool,
    archive: Archive,
) -> str:
    return json_digest({
        "document_ids": list(document_ids) if document_ids is not None else None,
        "document_aliases": list(document_aliases) if document_aliases is not None else None,
        "module": module,
        "include_blocks": include_blocks,
        "archive": archive,
    })


def _cursor(filters: str, position: int, document_id: str) -> str:
    raw = json.dumps({"v": 1, "filters": filters, "position": position, "after": document_id},
                     separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _position(cursor: str | None, filters: str) -> tuple[int, str | None]:
    if cursor is None:
        return 0, None
    try:
        value = json.loads(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
    except (ValueError, UnicodeError, binascii.Error, RecursionError) as error:
        raise ProjectError("outline_cursor", "아웃라인 cursor 형식이 올바르지 않습니다.", 422) from error
    if (not isinstance(value, dict) or set(value) != {"v", "filters", "position", "after"} or value["v"] != 1
            or type(value["position"]) is not int or value["position"] < 1 or not isinstance(value["after"], str)):
        raise ProjectError("outline_cursor", "아웃라인 cursor 형식이 올바르지 않습니다.", 422)
    if value["filters"] != filters:
        raise ProjectError("outline_cursor", "이 cursor는 다른 조회 조건에 속합니다. 처음부터 다시 조회해 주세요.", 422)
    return int(value["position"]), str(value["after"])


def _entry(index: ResourceIndex, document_id: str, document: ParsedDocument, include_blocks: bool) -> Json:
    raw = index.get(document_id, "doc").raw
    headings: list[Json] = []
    blocks: list[Json] = []
    raw_regions = 0
    for block in document.blocks:
        found = markdown_headings(block.body.encode("utf-8")) if block.kind == "gd-block" else ()
        if block.kind == "unsupported/raw" and block.body.strip():
            raw_regions += 1
        headings.extend({"level": item.level, "text": item.text, "block_id": block.id, "line": item.line}
                        for item in found)
        if block.id is not None and (include_blocks or found):
            item: Json = {"block_id": block.id, "kind": block.kind, "digest": block.digest, "chars": len(block.body)}
            if block.kind == "gd-media":  # The media and its layout, null when unset (ADR 0117, 0118).
                item.update(asset_id=block.attrs.get("asset"), align=block.attrs.get("align"),
                            width=block.attrs.get("width"))
            blocks.append(item)
    state = "diagnostics" if document.diagnostics else "raw_content" if raw_regions else "complete"
    entry: Json = {
        "document_id": document_id, "title": raw.get("title"), "module": raw.get("module"),
        "status": raw.get("status"), "aliases": list(raw.get("aliases", [])), "digest": document.digest,
        "block_count": sum(block.id is not None for block in document.blocks),
        "headings": headings, "blocks": blocks, "outline_state": state,
    }
    if raw_regions:
        entry["raw_regions"] = raw_regions
    return entry


def _shrunk(entry: Json, fits: Callable[[Json], bool]) -> Json:
    """One document cut to fit alone: blocks from the end first, then headings."""
    blocks, headings = list(entry["blocks"]), list(entry["headings"])  # type: ignore[call-overload]
    total_blocks, total_headings = len(blocks), len(headings)

    def cut() -> Json:
        return {**entry, "headings": headings, "blocks": blocks, "truncated": True,
                "omitted_headings": total_headings - len(headings), "omitted_blocks": total_blocks - len(blocks)}

    value = cut()
    while not fits(value) and (blocks or headings):
        if blocks:
            blocks = blocks[:max(0, len(blocks) * 3 // 4 if len(blocks) > 4 else len(blocks) - 1)]
        else:
            headings = headings[:max(0, len(headings) * 3 // 4 if len(headings) > 4 else len(headings) - 1)]
        value = cut()
    return value


def build_outline(engine: MutationEngine, project_id: str, *, document_ids: Sequence[str] | None,
                  document_aliases: Sequence[str] | None = None,
                  module: str | None, include_blocks: bool, archive: Archive, cursor: str | None,
                  size: Callable[[object], int], cap: int) -> Json:
    """One page of document outlines whose JSON ``size`` is at most ``cap``."""
    filters = _digest_of_filters(document_ids, document_aliases, module, include_blocks, archive)
    start, after = _position(cursor, filters)
    with engine.storage.read_batch():
        index = engine._index()
        generation = engine._generation()
        if document_ids is not None:
            missing = [item for item in document_ids if item not in index.documents]
            if missing:
                raise ProjectError("source_missing", "이 프로젝트에서 찾을 수 없는 문서 ID입니다: " + ", ".join(missing),
                                   404, details={"document_ids": missing})
            selected = list(document_ids)
        elif document_aliases is not None:
            selected = [resolve_document_alias(index, alias) for alias in document_aliases]
        else:
            def group(document_id: str) -> int:
                return int(index.get(document_id, "doc").raw.get("status") == "archived")

            selected = [item for item in index.documents
                        if (module is None or index.get(item, "doc").raw.get("module") == module)
                        and (archive != "current_only" or group(item) == 0)
                        and (archive != "archived_only" or group(item) == 1)]
            selected.sort(key=lambda item: (group(item), str(index.get(item, "doc").raw.get("module", "")), item))
        if after is not None and (start > len(selected) or selected[start - 1] != after):
            raise ProjectError("stale_cursor", "조회한 뒤 문서 목록이 바뀌었습니다. 처음부터 다시 조회해 주세요.", 412)
        documents: list[Json] = []

        def output(next_cursor: str | None) -> Json:
            truncated = sum(bool(item.get("truncated")) for item in documents)
            return {"project_id": project_id, "generation": generation, "documents": documents,
                    "next_cursor": next_cursor,
                    "coverage": {"partial": next_cursor is not None or bool(truncated),
                                 "total_documents": len(selected), "returned_documents": len(documents),
                                 "start": start, "truncated_documents": truncated}}

        reserve = size(output(_cursor(filters, len(selected), selected[-1] if selected else "")))
        used = reserve
        position = start
        for document_id in selected[start:]:
            entry = _entry(index, document_id, index.documents[document_id], include_blocks)
            cost = size(entry) + 1
            if used + cost > cap:
                if documents:
                    break
                entry = _shrunk(entry, lambda value: reserve + size(value) + 1 <= cap)
                cost = size(entry) + 1
            documents.append(entry)
            used += cost
            position += 1
        next_cursor = _cursor(filters, position, selected[position - 1]) if position < len(selected) else None
        result = output(next_cursor)
        if engine._generation() != generation or not index.is_current():
            raise ProjectError("stale_digest", "아웃라인 조회 중 원본 세대가 변경되었습니다. 다시 시도해 주세요.", 412)
    return result
