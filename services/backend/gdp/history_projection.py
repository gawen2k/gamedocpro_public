"""Read-only, fixed-ID projections of exact historical document bytes.

These values are regenerated from Git for each request. They are neither a
version database nor inputs to the mutation engine.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any

from gdp.codec import parse_document
from gdp.document_names import same_folder
from gdp.project_config import ProjectError

MAX_DOCUMENT_BYTES = 256 * 1024
MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_DOCUMENT_PATHS = 2000
MAX_BLOCKS_PER_DOCUMENT = 2000
MAX_SNAPSHOT_BLOCKS = 10000
_BLOCK_ID = re.compile(r"blk_[A-Za-z0-9][A-Za-z0-9_-]*\Z")


@dataclass(frozen=True)
class HistorySnapshot:
    documents: dict[str, dict[str, Any]]
    blocks: dict[str, dict[str, Any]]


def document_version(path: str, blob_oid: str, source: bytes) -> dict[str, Any]:
    """Decode one complete source, without normalizing or inventing IDs."""
    if len(source) > MAX_DOCUMENT_BYTES:
        raise ProjectError("history_budget", "문서 원문이 이력 조회 크기 한도를 넘었습니다.", 413)
    try:
        parsed = parse_document(source, allow_tables=True)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ProjectError("history_invalid_document", "과거 문서 원문의 형식·인코딩을 확인해 주세요.", 422) from error
    document_id = parsed.metadata.get("id")
    if not isinstance(document_id, str) or not document_id.startswith("doc_"):
        raise ProjectError("history_invalid_document", "과거 문서의 고정 ID를 확인할 수 없습니다.", 422)
    fixed = [block for block in parsed.blocks if block.id is not None]
    if len(fixed) > MAX_BLOCKS_PER_DOCUMENT:
        raise ProjectError("history_budget", "과거 문서의 블록 수가 조회 한도를 넘었습니다.", 413)
    blocks: list[dict[str, Any]] = []
    ids: set[str] = set()
    for position, block in enumerate(fixed):
        if block.id is None or not _BLOCK_ID.fullmatch(block.id):
            raise ProjectError("history_invalid_document", "과거 문서의 블록 ID 형식을 확인해 주세요.", 422)
        if block.id in ids:
            raise ProjectError("history_ambiguous_id", "과거 원문에 중복 블록 ID가 있습니다.", 409)
        ids.add(block.id)
        blocks.append({
            "block_id": block.id, "document_id": document_id, "path": path,
            "position": position, "kind": block.kind, "body": block.body,
            "attrs": dict(block.attrs), "digest": block.digest,
            "source": source[block.start:block.end].decode("utf-8"),
            "start": block.start, "end": block.end,
            "body_start": block.body_start, "body_end": block.body_end,
            "editable": block.editable,
        })
    return {
        "document_id": document_id, "path": path, "blob_oid": blob_oid,
        "digest": hashlib.sha256(source).hexdigest(), "source": source.decode("utf-8"),
        "metadata": parsed.metadata, "blocks": blocks,
        "diagnostics": list(parsed.diagnostics),
    }


def snapshot_from_versions(versions: list[dict[str, Any]]) -> HistorySnapshot:
    """Reject ambiguity across the complete observed Git document tree."""
    documents: dict[str, dict[str, Any]] = {}
    blocks: dict[str, dict[str, Any]] = {}
    for version in versions:
        document_id = version["document_id"]
        if document_id in documents:
            raise ProjectError("history_ambiguous_id", "과거 원문에 중복 문서 ID가 있습니다.", 409)
        documents[document_id] = version
        for block in version["blocks"]:
            block_id = block["block_id"]
            if block_id in blocks:
                raise ProjectError("history_ambiguous_id", "과거 문서들에 중복 블록 ID가 있습니다.", 409)
            blocks[block_id] = block
            if len(blocks) > MAX_SNAPSHOT_BLOCKS:
                raise ProjectError("history_budget", "과거 원문의 전체 블록 수가 조회 한도를 넘었습니다.", 413)
    return HistorySnapshot(documents, blocks)


def _relative_ranks(
    before: HistorySnapshot, after: HistorySnapshot,
) -> tuple[dict[str, int], dict[str, int]]:
    """Insertion/removal is not a reorder of otherwise unchanged survivors."""
    old_ranks: dict[str, int] = {}
    new_ranks: dict[str, int] = {}
    same_owner = {
        block_id for block_id in before.blocks.keys() & after.blocks.keys()
        if before.blocks[block_id]["document_id"] == after.blocks[block_id]["document_id"]
    }
    for document_id in before.documents.keys() & after.documents.keys():
        old = [block["block_id"] for block in before.documents[document_id]["blocks"]
               if block["block_id"] in same_owner]
        new = [block["block_id"] for block in after.documents[document_id]["blocks"]
               if block["block_id"] in same_owner]
        old_ranks.update({block_id: rank for rank, block_id in enumerate(old)})
        new_ranks.update({block_id: rank for rank, block_id in enumerate(new)})
    return old_ranks, new_ranks


def document_change(
    document_id: str, before: HistorySnapshot, after: HistorySnapshot,
) -> dict[str, Any]:
    old = before.documents.get(document_id)
    new = after.documents.get(document_id)
    old_metadata = old["metadata"] if old else {}
    new_metadata = new["metadata"] if new else {}
    metadata_changes = [
        {"field": field, "before": old_metadata.get(field), "after": new_metadata.get(field)}
        for field in sorted(old_metadata.keys() | new_metadata.keys())
        if old_metadata.get(field) != new_metadata.get(field)
    ]
    selected = {
        block["block_id"] for version in (old, new) if version is not None
        for block in version["blocks"]
    }
    old_ranks, new_ranks = _relative_ranks(before, after)
    changes: list[dict[str, Any]] = []
    for block_id in sorted(selected):
        previous = before.blocks.get(block_id)
        current = after.blocks.get(block_id)
        flags: list[str] = []
        if previous is None:
            flags.append("added")
        elif current is None:
            flags.append("removed")
        else:
            for field in ("body", "kind", "attrs"):
                if previous[field] != current[field]:
                    flags.append(field)
            if previous["document_id"] != current["document_id"] or not same_folder(previous["path"], current["path"]):
                flags.append("relocated")
            if block_id in old_ranks and block_id in new_ranks and old_ranks[block_id] != new_ranks[block_id]:
                flags.append("reordered")
            if previous["source"] != current["source"] and not any(
                field in flags for field in ("body", "kind", "attrs")
            ):
                flags.append("source")
        if flags:
            changes.append({"block_id": block_id, "changes": flags, "before": previous, "after": current})
    return {
        "before": old, "after": new, "metadata_changes": metadata_changes,
        "block_changes": changes,
        "source_changed": (old["digest"] if old else None) != (new["digest"] if new else None),
        "path_changed": (old["path"] if old else None) != (new["path"] if new else None),
    }
