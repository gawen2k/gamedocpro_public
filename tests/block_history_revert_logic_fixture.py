"""Synthetic immutable body-undo evidence; no provider or production data."""

from __future__ import annotations

import difflib
import hashlib
import json

from gdp.block_history_revert_contracts import BlockHistoryRevertEnvelope, BlockHistoryRevertPrepareInput
from gdp.block_history_revert_logic import changes_for
from gdp.history_contracts import DocumentHistoryDetail, DocumentHistoryVersion
from gdp.history_projection import document_change, document_version, snapshot_from_versions

PATH = "docs/sample/a.md"
PROJECT = "proj_fixture"
HEAD = "a" * 40
COMMIT = "c" * 40
PARENT = "b" * 40


def source(
    body: str, *, document_id: str = "doc_one", title: str = "현재 제목",
    blocks: list[tuple[str, str]] | None = None, extra: str = "", newline: str = "\n", bom: bool = False,
) -> bytes:
    metadata = {"format_version": 1, "id": document_id, "title": title, "module": "sample",
                "status": "draft", "summary": "원문 검증", "tags": [], "aliases": [], "related_ids": []}
    front = "---\n" + "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in metadata.items()) + "\n---\n"
    text = front + "보존할 일반 원문  001\n"
    for block_id, value in blocks if blocks is not None else [("blk_one", body), ("blk_other", "선택 밖 원문 001\n")]:
        text += f":::gd-block{{#{block_id}}}\n{value}:::\n"
    text += extra
    if newline == "\r\n":
        text = text.replace("\r\n", "\n").replace("\n", "\r\n")
    return (b"\xef\xbb\xbf" if bom else b"") + text.encode()


def version(value: bytes, path: str = PATH) -> DocumentHistoryVersion:
    oid = hashlib.sha1(b"blob " + str(len(value)).encode() + b"\0" + value).hexdigest()
    return DocumentHistoryVersion.model_validate(document_version(path, oid, value))


def history(before: bytes, after: bytes, *, path: str = PATH, after_path: str | None = None) -> DocumentHistoryDetail:
    old, new = version(before, path), version(after, after_path or path)
    projection = document_change("doc_one", snapshot_from_versions([old.model_dump(mode="json")]),
                                 snapshot_from_versions([new.model_dump(mode="json")]))
    commit = {"commit_oid": COMMIT, "parent_oids": [PARENT], "author_name": "Fixture", "author_email": "fixture@example.invalid",
              "committer_name": "Fixture", "authored_at": "2026-10-15T00:00:00Z", "committed_at": "2026-10-15T00:00:00Z",
              "message": "원문 본문 변경\n", "subject": "원문 본문 변경"}
    return DocumentHistoryDetail.model_validate({"project_id": PROJECT, "document_id": "doc_one", "head_oid": HEAD,
        "commit": commit, "parent_oid": PARENT, **projection, "raw_diff": "original raw diff", "shallow": False})


def envelope(
    before: bytes | None = None, applied: bytes | None = None, current: bytes | None = None,
    *, current_path: str = PATH, after_path: str | None = None,
) -> BlockHistoryRevertEnvelope:
    before = before if before is not None else source("과거 본문 120  보스 제외\n")
    applied = applied if applied is not None else source("적용 본문 150  보스 제외\n")
    current = current if current is not None else applied
    current_version = version(current, current_path)
    block = next(value for value in current_version.blocks if value.block_id == "blk_one")
    payload = BlockHistoryRevertPrepareInput(request_id="req_revert_fixture", head_oid=HEAD, commit_oid=COMMIT,
        block_id="blk_one", expected_document_digest=current_version.digest)
    return BlockHistoryRevertEnvelope(project_id=PROJECT, document_id="doc_one", input=payload,
        history=history(before, applied, after_path=after_path), current_path=current_path,
        current_source=current.decode(), source_digest=current_version.digest, current_block=block)


def actual(envelope: BlockHistoryRevertEnvelope, after: bytes) -> dict:
    diff = "".join(difflib.unified_diff(envelope.current_source.splitlines(keepends=True), after.decode().splitlines(keepends=True),
                                     fromfile=envelope.current_path, tofile=envelope.current_path))
    return {"change_set": changes_for(envelope).model_dump(mode="json", by_alias=True, exclude_unset=True), "id_map": {},
            "changed_paths": [envelope.current_path], "diffs": [{"path": envelope.current_path, "diff": diff}],
            "resource_ids": [envelope.document_id], "warnings": [], "generation": 1}
