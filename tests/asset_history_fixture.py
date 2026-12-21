"""Source-first synthetic media and complete document-reference evidence."""

from __future__ import annotations

import hashlib
from typing import Any

from gdp.asset_history_projection import asset_change, asset_version, git_blob_oid, media_references, selected_documents
from gdp.history_projection import document_version, snapshot_from_versions
from gdp.sheet_codec import pretty_json

PROJECT, ASSET = "proj_history", "asset_one"
HEAD, COMMIT, PARENT = "a" * 40, "c" * 40, "b" * 40
CONTENT = b"historical binary\0\r\n001"


def metadata(asset_id: str = ASSET, content: bytes = CONTENT, *, description: str = "사용자 설명", **overrides: Any) -> bytes:
    raw = {"format_version": 1, "id": asset_id, "kind": "file", "module": "sample", "status": "draft",
           "title": "원본 파일 001", "description": description, "description_status": "provided", "tags": ["근거"],
           "source_capture_id": None, "blob": {"sha256": hashlib.sha256(content).hexdigest(), "extension": "bin",
           "mime_type": "application/octet-stream", "size_bytes": len(content)}, "original_filename": "원본 001.bin"}
    raw.update(overrides)
    return pretty_json(raw)


def version(asset_id: str = ASSET, content: bytes = CONTENT, *, path: str | None = None,
            source: bytes | None = None, missing: bool = False, **overrides: Any) -> dict[str, Any]:
    source = source if source is not None else metadata(asset_id, content, **overrides)
    return asset_version(path or f"assets/meta/{asset_id}.json", git_blob_oid(source, 40), source,
                         None if missing else git_blob_oid(content, 40), None if missing else len(content))


def document(asset_id: str = ASSET, *, document_id: str = "doc_one", block_id: str = "blk_media",
             body: str = "미디어 사용 맥락 001\n", path: str = "docs/sample/a.md", extra: str = "", newline: str = "\n") -> dict[str, Any]:
    raw = ("---\nformat_version: 1\nid: " + document_id + "\ntitle: 당시 문서\nmodule: sample\nstatus: draft\n"
           "summary: 실제 원문\ntags: []\naliases: []\nrelated_ids: []\n---\n"
           + f":::gd-media{{#{block_id} asset={asset_id}}}\n{body}:::\n" + extra)
    source = raw.replace("\r\n", "\n").replace("\n", newline).encode()
    return document_version(path, git_blob_oid(source, 40), source)


def comparison(before: dict[str, Any] | None = None, after: dict[str, Any] | None = None, *,
               before_documents: list[dict[str, Any]] | None = None, after_documents: list[dict[str, Any]] | None = None,
               before_assets: list[dict[str, Any]] | None = None, after_assets: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    before = before if before is not None else version(description="과거 설명 001")
    after = after if after is not None else version(description="새 설명 002")
    old = snapshot_from_versions(before_documents if before_documents is not None else [document()])
    new = snapshot_from_versions(after_documents if after_documents is not None else [document()])
    documents = selected_documents(ASSET, old, new)
    refs = [media_references(old), media_references(new)]
    blocks = {key for key in refs[0].keys() | refs[1].keys()
              if any(side.get(key, {}).get("asset_id") == ASSET for side in refs)}
    related = []
    for reference, versions in zip(refs, (before_assets if before_assets is not None else [before],
                                          after_assets if after_assets is not None else [after]), strict=True):
        needed = {reference[key]["asset_id"] for key in blocks if key in reference}
        related.append([value for value in versions if value["asset_id"] in needed])
    return asset_change(ASSET, before, after, documents[0], documents[1], related[0], related[1])


def detail(**kwargs: Any) -> dict[str, Any]:
    commit = {"commit_oid": COMMIT, "parent_oids": [PARENT], "author_name": "Fixture", "author_email": "fixture@example.invalid",
              "committer_name": "Fixture", "authored_at": "2026-10-15T00:00:00Z", "committed_at": "2026-10-15T00:00:00Z",
              "message": "미디어 변경\n", "subject": "미디어 변경"}
    return {"project_id": PROJECT, "asset_id": ASSET, "head_oid": HEAD, "commit": commit, "parent_oid": PARENT,
            **comparison(**kwargs), "raw_diff": "actual Git text diff", "shallow": False}
