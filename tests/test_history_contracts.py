"""History is a closed projection of exact Git bytes and fixed identities."""

from __future__ import annotations

import copy

import pytest
from pydantic import ValidationError

from history_api_fixture import history_commit, history_detail, history_list, history_source, history_version
from gdp.history_contracts import (
    DocumentHistoryCommit, DocumentHistoryDetail, DocumentHistoryList, DocumentHistoryVersion,
)


def test_history_closed_views_keep_raw_bytes_fixed_ids_and_explicit_scope() -> None:
    listing = DocumentHistoryList.model_validate(history_list())
    detail = DocumentHistoryDetail.model_validate(history_detail())
    assert listing.scope == "first_parent" and listing.limits.max_page_commits == 100
    assert listing.exclusions == ["unkeyed_markdown", "sheet_cells", "media_versions", "restore", "uncommitted_changes"]
    assert detail.after is not None
    assert detail.after.source.encode("utf-8") == history_source()
    assert detail.after.blocks[0].block_id == "blk_history"
    assert detail.model_dump(mode="json")["commit"]["message"].endswith("이유: 야간 제외 보존\n")


def test_history_version_preserves_bom_crlf_and_unsupported_markdown() -> None:
    raw = b"\xef\xbb\xbf" + history_source().replace(b"\n", b"\r\n") + "\r\n[^old]: 지원 밖 원문\r\n".encode()
    view = DocumentHistoryVersion.model_validate(history_version(raw))
    assert view.source.encode() == raw
    assert view.blocks[0].body == "수치 100, 밤에는 제외.\r\n"


@pytest.mark.parametrize("field", ["operations", "checkout", "restore", "current_source", "raw_path", "permission", "provider"])
def test_history_list_rejects_added_authority_or_uncommitted_content(field: str) -> None:
    value = history_list()
    value[field] = "not a history field"
    with pytest.raises(ValidationError):
        DocumentHistoryList.model_validate(value)


@pytest.mark.parametrize("change", ["project", "document", "short_oid", "duplicate", "cursor", "has_more", "headless", "exclusions", "limits", "no_change"])
def test_history_list_refuses_inconsistent_identity_or_scan_coverage(change: str) -> None:
    value = history_list()
    if change == "project":
        value["project_id"] = "doc_wrong"
    elif change == "document":
        value["document_id"] = "blk_wrong"
    elif change == "short_oid":
        value["head_oid"] = "1234"
    elif change == "duplicate":
        value["items"] *= 2
        value["scanned_commits"] = 2
    elif change == "cursor":
        value.update(has_more=True, next_offset=100)
    elif change == "has_more":
        value["has_more"] = True
    elif change == "headless":
        value["head_oid"] = None
    elif change == "exclusions":
        value["exclusions"] = ["restore"]
    elif change == "limits":
        value["limits"] = {"max_document_bytes": 999999}
    else:
        value["items"][0].update(source_changed=False, path_changed=False)
    with pytest.raises(ValidationError):
        DocumentHistoryList.model_validate(value)


@pytest.mark.parametrize("change", ["digest", "owner", "block_digest", "block_span", "block_body", "duplicate", "escape", "rawbytes", "metadata"])
def test_history_version_rejects_forged_raw_source_or_fixed_block_proof(change: str) -> None:
    value = history_version()
    block = value["blocks"][0]
    if change == "digest":
        value["digest"] = "f" * 64
    elif change == "owner":
        block["document_id"] = "doc_foreign"
    elif change == "block_digest":
        block["digest"] = "f" * 64
    elif change == "block_span":
        block["end"] += 1
    elif change == "block_body":
        block["body"] = "원문이 아님"
    elif change == "duplicate":
        value["blocks"].append(copy.deepcopy(block))
    elif change == "escape":
        value["path"] = "docs/../.git/config.md"
    elif change == "rawbytes":
        value["source"] += "추가 원문"
    else:
        value["metadata"]["id"] = "doc_foreign"
    with pytest.raises(ValidationError):
        DocumentHistoryVersion.model_validate(value)


@pytest.mark.parametrize("change", ["root_parent", "wrong_parent", "version_owner", "unrelated_block", "flags", "duplicate", "addition", "parent_time", "rawdiff_budget"])
def test_history_detail_rejects_expanded_or_inconsistent_comparison(change: str) -> None:
    value = history_detail()
    if change == "root_parent":
        value["parent_oid"] = "3" * 40
    elif change == "wrong_parent":
        value["commit"]["parent_oids"] = ["3" * 40]
        value["parent_oid"] = "4" * 40
    elif change == "version_owner":
        value["document_id"] = "doc_other"
    elif change == "unrelated_block":
        block = history_version(history_source(document_id="doc_other", block_id="blk_other"))["blocks"][0]
        value["block_changes"] = [{"block_id": "blk_other", "changes": ["added"], "before": None, "after": block}]
    elif change == "flags":
        value["source_changed"] = False
    elif change == "duplicate":
        value["block_changes"] *= 2
    elif change == "addition":
        value["block_changes"][0]["changes"] = ["removed"]
    elif change == "parent_time":
        value["commit"]["authored_at"] = "2026-10-15T01:02:03+09:00"
    else:
        value["raw_diff"] = "가" * 400000
    with pytest.raises(ValidationError):
        DocumentHistoryDetail.model_validate(value)


def test_history_unborn_empty_page_and_scanned_empty_continuation_are_distinct() -> None:
    empty = history_list()
    empty.update(head_oid=None, items=[], scanned_commits=0)
    assert DocumentHistoryList.model_validate(empty).head_oid is None
    page = history_list()
    page.update(items=[], scanned_commits=100, has_more=True, next_offset=100)
    assert DocumentHistoryList.model_validate(page).has_more


def test_history_commits_admit_sha256_oids_and_reject_fake_subject() -> None:
    commit = history_commit(commit_oid="a" * 64, parent_oids=["b" * 64])
    assert DocumentHistoryCommit.model_validate(commit).commit_oid == "a" * 64
    commit["subject"] = "다른 메시지"
    with pytest.raises(ValidationError):
        DocumentHistoryCommit.model_validate(commit)


def test_history_recursive_json_remains_explicit_in_validation_and_serialization_schemas() -> None:
    validation = DocumentHistoryDetail.model_json_schema(mode="validation")
    serialization = DocumentHistoryDetail.model_json_schema(mode="serialization")
    json_validation = validation["$defs"]["HistoryJsonValue"]
    json_serialization = serialization["$defs"]["HistoryJsonValue"]
    assert json_validation == json_serialization and json_serialization["anyOf"]
    assert any(item.get("type") == "array" and item["items"] == {"$ref": "#/$defs/HistoryJsonValue"}
               for item in json_serialization["anyOf"])
    assert any(item.get("type") == "object" and item["additionalProperties"] == {"$ref": "#/$defs/HistoryJsonValue"}
               for item in json_serialization["anyOf"])
