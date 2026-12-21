"""Exact Git metadata and fixed-block media reference comparison, without I/O."""

from __future__ import annotations

import hashlib
import re
from typing import Any

from gdp.contracts import Asset, canonical_json
from gdp.codec import parse_document
from gdp.document_names import same_folder
from gdp.history_projection import HistorySnapshot, snapshot_from_versions
from gdp.project_config import ProjectError
from gdp.sheet_codec import load_json

MAX_METADATA_BYTES = 1048576
MAX_METADATA_PATHS = 128
MAX_METADATA_INDEX_BYTES = 4194304
MAX_REFERENCES = 10000
MAX_PROJECTED_SOURCE_BYTES = 16777216
MAX_PROJECTED_BLOCKS = 20000
MAX_PUBLIC_BYTES = 33554432
MAX_CONTENT_BYTES = 134217728
_ID = re.compile(r"asset_[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")


def fail(code: str, message: str, status: int = 422) -> None:
    raise ProjectError("asset_history_" + code, message, status)


def metadata_path(path: str) -> None:
    if (not isinstance(path, str) or not path.startswith("assets/meta/") or not path.endswith(".json")
            or len(path.encode("utf-8")) > 4096 or "\\" in path
            or any(part in {"", ".", ".."} or part.startswith(".") for part in path.split("/"))
            or any(ord(char) < 32 or ord(char) == 127 for char in path)):
        raise ValueError("historical asset metadata requires a safe actual JSON path")


def git_blob_oid(source: bytes, length: int) -> str:
    raw = b"blob " + str(len(source)).encode("ascii") + b"\0" + source
    return (hashlib.sha1(raw) if length == 40 else hashlib.sha256(raw)).hexdigest()


def asset_version(path: str, metadata_blob_oid: str, source: bytes,
                  content_blob_oid: str | None, content_git_size: int | None) -> dict[str, Any]:
    if len(source) > MAX_METADATA_BYTES:
        fail("budget", "미디어 메타데이터 원문이 이력 크기 한도를 넘었습니다.", 413)
    try:
        metadata_path(path)
        if not _OID.fullmatch(metadata_blob_oid) or git_blob_oid(source, len(metadata_blob_oid)) != metadata_blob_oid:
            raise ValueError("metadata Git blob differs from its actual source")
        raw = load_json(source)
        asset = Asset.model_validate(raw)
        canonical_json(asset.model_dump(mode="json"))  # Reject escaped, unpaired Unicode surrogate values.
        if asset.blob.size_bytes > MAX_CONTENT_BYTES:
            fail("unsupported_size", "과거 미디어 크기가 이력 원본 열기의 지원 범위를 벗어났습니다.")
        if (content_blob_oid is None) != (content_git_size is None):
            raise ValueError("content tree identity and size must both be present or absent")
        if content_blob_oid is not None and (not _OID.fullmatch(content_blob_oid)
                or type(content_git_size) is not int or not 0 <= content_git_size <= MAX_CONTENT_BYTES):
            raise ValueError("unsupported historical content tree identity or size")
    except ProjectError:
        raise
    except (ValueError, UnicodeError, TypeError, RecursionError) as error:
        raise ProjectError("asset_history_invalid_metadata", "과거 미디어의 고정 ID·경로·원문 계약을 확인할 수 없습니다.", 422) from error
    blob = asset.blob
    return {"asset_id": asset.id, "path": path, "metadata_blob_oid": metadata_blob_oid,
            "digest": hashlib.sha256(source).hexdigest(), "source": source.decode("utf-8"),
            "asset": asset.model_dump(mode="json"),
            "blob_path": f"assets/blobs/{blob.sha256[:2]}/{blob.sha256}.{blob.extension}",
            "content_blob_oid": content_blob_oid, "content_git_size": content_git_size}


def _reference(block: dict[str, Any] | None) -> dict[str, Any] | None:
    if block is None or block["kind"] != "gd-media":
        return None
    identity = block["attrs"].get("asset")
    if not isinstance(identity, str) or not _ID.fullmatch(identity):
        fail("invalid_reference", "과거 미디어 블록의 고정 asset 참조를 확인할 수 없습니다.")
    return {"document_id": block["document_id"], "path": block["path"], "block_id": block["block_id"],
            "asset_id": identity, "block": block}


def media_references(snapshot: HistorySnapshot) -> dict[str, dict[str, Any]]:
    result = {}
    for document in snapshot.documents.values():
        raw = document["source"].encode("utf-8")
        parsed = parse_document(raw, allow_tables=True)
        if any(raw[block.start:block.body_start].lstrip().startswith(b":::gd-media")
               and block.kind != "gd-media" for block in parsed.blocks):
            fail("invalid_reference", "고정 블록 ID가 없는 과거 미디어 참조는 전량 대사할 수 없습니다.")
    for block_id, block in snapshot.blocks.items():
        reference = _reference(block)
        if reference is not None:
            result[block_id] = reference
            if len(result) > MAX_REFERENCES:
                fail("budget", "과거 문서의 미디어 직접 참조 수가 조회 한도를 넘었습니다.", 413)
    return result


def _ranks(before: HistorySnapshot, after: HistorySnapshot) -> tuple[dict[str, int], dict[str, int]]:
    common = {key for key in before.blocks.keys() & after.blocks.keys()
              if before.blocks[key]["document_id"] == after.blocks[key]["document_id"]}
    ranks = []
    for snapshot in (before, after):
        rank = {}
        for document in snapshot.documents.values():
            for position, block in enumerate(block for block in document["blocks"] if block["block_id"] in common):
                rank[block["block_id"]] = position
        ranks.append(rank)
    return ranks[0], ranks[1]


def reference_changes(asset_id: str, before: HistorySnapshot, after: HistorySnapshot) -> list[dict[str, Any]]:
    old, new = media_references(before), media_references(after)
    old_rank, new_rank = _ranks(before, after)
    result = []
    for block_id in sorted(old.keys() | new.keys()):
        previous, current = old.get(block_id), new.get(block_id)
        if not any(item is not None and item["asset_id"] == asset_id for item in (previous, current)):
            continue
        flags = []
        if previous is None:
            flags.append("added")
        elif current is None:
            flags.append("removed")
        else:
            if previous["asset_id"] != current["asset_id"]:
                flags.append("replaced")
            if previous["document_id"] != current["document_id"] or not same_folder(previous["path"], current["path"]):
                flags.append("relocated")
            if previous["block"]["body"] != current["block"]["body"]:
                flags.append("context")
            if {key: value for key, value in previous["block"]["attrs"].items() if key != "asset"} != {
                    key: value for key, value in current["block"]["attrs"].items() if key != "asset"}:
                flags.append("attributes")
            if block_id in old_rank and block_id in new_rank and old_rank[block_id] != new_rank[block_id]:
                flags.append("reordered")
            if previous["block"]["source"] != current["block"]["source"] and not any(
                    flag in flags for flag in ("replaced", "context", "attributes")):
                flags.append("source")
        if flags:
            result.append({"block_id": block_id, "changes": flags, "before": previous, "after": current})
    return result


def selected_documents(asset_id: str, before: HistorySnapshot, after: HistorySnapshot) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    old, new = media_references(before), media_references(after)
    blocks = {block_id for block_id in old.keys() | new.keys()
              if any(item is not None and item["asset_id"] == asset_id for item in (old.get(block_id), new.get(block_id)))}
    owners = {item["document_id"] for block_id in blocks for item in (old.get(block_id), new.get(block_id)) if item is not None}
    # Both actual versions of each relevant owner are needed to prove removal
    # and replacement. Current paths never stand in for historical ownership.
    return ([before.documents[key] for key in sorted(owners) if key in before.documents],
            [after.documents[key] for key in sorted(owners) if key in after.documents])


def asset_change(asset_id: str, before: dict[str, Any] | None, after: dict[str, Any] | None,
                 before_documents: list[dict[str, Any]], after_documents: list[dict[str, Any]],
                 before_related_assets: list[dict[str, Any]], after_related_assets: list[dict[str, Any]]) -> dict[str, Any]:
    if not _ID.fullmatch(asset_id) or any(value["asset_id"] != asset_id for value in (before, after) if value is not None):
        fail("invalid_metadata", "선택한 고정 asset ID와 과거 원문이 다릅니다.")
    old_snapshot, new_snapshot = snapshot_from_versions(before_documents), snapshot_from_versions(after_documents)
    old_refs, new_refs = media_references(old_snapshot), media_references(new_snapshot)
    selected_blocks = {key for key in old_refs.keys() | new_refs.keys()
                       if any(value is not None and value["asset_id"] == asset_id for value in (old_refs.get(key), new_refs.get(key)))}
    for refs, versions in ((old_refs, before_related_assets), (new_refs, after_related_assets)):
        assets = {version["asset_id"]: version for version in versions}
        if len(assets) != len(versions):
            fail("ambiguous_id", "교체쌍 미디어의 고정 ID가 중복되어 있습니다.", 409)
        needed = {refs[key]["asset_id"] for key in selected_blocks if key in refs}
        if set(assets) != needed:
            fail("invalid_reference", "당시 문서 참조와 교체쌍의 실제 미디어 메타데이터가 다릅니다.")
        for identity in needed:
            selected = before if refs is old_refs else after
            if identity == asset_id and selected is not None and canonical_json(assets[identity]) != canonical_json(selected):
                fail("invalid_reference", "선택 미디어와 문서 참조의 당시 원문 증거가 다릅니다.")
    previous = load_json(before["source"].encode()) if before else {}
    current = load_json(after["source"].encode()) if after else {}
    metadata_changes = [{"field": field, "before_present": field in previous, "after_present": field in current,
                         "before": previous.get(field), "after": current.get(field)}
                        for field in sorted(previous.keys() | current.keys())
                        if field not in previous or field not in current or canonical_json(previous[field]) != canonical_json(current[field])]
    references = reference_changes(asset_id, old_snapshot, new_snapshot)
    blob_fields = lambda value: ({"blob": value["asset"]["blob"], "content_blob_oid": value["content_blob_oid"],
                                  "content_git_size": value["content_git_size"]} if value else None)
    return {"before": before, "after": after, "metadata_changes": metadata_changes,
            "before_documents": before_documents, "after_documents": after_documents,
            "before_related_assets": before_related_assets, "after_related_assets": after_related_assets,
            "reference_changes": references,
            "source_changed": (before["digest"] if before else None) != (after["digest"] if after else None),
            "blob_changed": canonical_json(blob_fields(before)) != canonical_json(blob_fields(after)),
            "path_changed": (before["path"] if before else None) != (after["path"] if after else None),
            "reference_changed": bool(references)}
