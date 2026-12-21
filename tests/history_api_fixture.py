"""Small raw-source fixtures independent of the history projection implementation."""

from __future__ import annotations

import hashlib
from typing import Any

from gdp.codec import parse_document


def history_source(body: str = "수치 100, 밤에는 제외.\n", *, document_id: str = "doc_history", block_id: str = "blk_history") -> bytes:
    return (
        "---\nformat_version: 1\nid: " + document_id + "\ntitle: 과거 규칙\nmodule: combat\n"
        "status: draft\nsummary: 실제 원문\ntags: []\naliases: []\nrelated_ids: []\n---\n\n"
        ":::gd-block{#" + block_id + "}\n" + body + ":::\n"
    ).encode("utf-8")


def history_commit(*, commit_oid: str = "1" * 40, parent_oids: list[str] | None = None) -> dict[str, Any]:
    return {
        "commit_oid": commit_oid, "parent_oids": parent_oids or [],
        "author_name": "실제 기획자", "author_email": "planner@example.test",
        "authored_at": "2026-10-15T01:02:03Z", "committer_name": "ParkD",
        "committed_at": "2026-10-15T01:02:04Z", "message": "규칙 기록\n\n이유: 야간 제외 보존\n",
        "subject": "규칙 기록",
    }


def history_version(source: bytes | None = None) -> dict[str, Any]:
    raw = source if source is not None else history_source()
    parsed = parse_document(raw, allow_tables=True)
    document_id = str(parsed.metadata["id"])
    path = f"docs/combat/{document_id}.md"
    blocks = [{
        "block_id": block.id, "document_id": document_id, "path": path, "position": position,
        "kind": block.kind, "body": block.body, "attrs": block.attrs, "digest": block.digest,
        "source": raw[block.start:block.end].decode("utf-8"),
        "start": block.start, "end": block.end, "body_start": block.body_start,
        "body_end": block.body_end, "editable": block.editable,
    } for position, block in enumerate(parsed.blocks) if block.id is not None]
    return {
        "document_id": document_id, "path": path, "blob_oid": "2" * 40,
        "digest": hashlib.sha256(raw).hexdigest(), "source": raw.decode("utf-8"),
        "metadata": parsed.metadata, "blocks": blocks, "diagnostics": list(parsed.diagnostics),
    }


def history_list() -> dict[str, Any]:
    return {
        "project_id": "proj_history", "document_id": "doc_history", "head_oid": "1" * 40,
        "items": [{"commit": history_commit(), "before_path": None,
                   "after_path": "docs/combat/doc_history.md", "source_changed": True, "path_changed": True}],
        "offset": 0, "limit": 20, "scanned_commits": 1, "next_offset": None,
        "has_more": False, "shallow": False,
    }


def history_detail() -> dict[str, Any]:
    version = history_version()
    return {
        "project_id": "proj_history", "document_id": "doc_history", "head_oid": "1" * 40,
        "commit": history_commit(), "parent_oid": None, "before": None, "after": version,
        "metadata_changes": [{"field": key, "before": None, "after": value}
                             for key, value in sorted(version["metadata"].items())],
        "block_changes": [{"block_id": "blk_history", "changes": ["added"], "before": None, "after": version["blocks"][0]}],
        "raw_diff": "diff --git a/docs/combat/doc_history.md b/docs/combat/doc_history.md\n",
        "source_changed": True, "path_changed": True, "shallow": False,
    }
