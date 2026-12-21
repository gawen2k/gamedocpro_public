"""Public media history never grants writes or trusts invented raw projections."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from asset_history_fixture import ASSET, HEAD, PROJECT, detail, document, version
from gdp.asset_history_contracts import AssetHistoryDetail, AssetHistoryLimits, AssetHistoryList, AssetHistoryVersion


def test_detail_binds_exact_metadata_document_and_replacement_pair_sources() -> None:
    old = version()
    replacement = version("asset_two")
    value = AssetHistoryDetail.model_validate(detail(before=old, after=old, after_documents=[document("asset_two")],
                                                    after_assets=[replacement]))
    assert value.reference_changed and not value.source_changed
    assert value.reference_changes[0].before.asset_id == ASSET and value.reference_changes[0].after.asset_id == "asset_two"
    assert value.after_related_assets[0].asset.id == "asset_two"
    assert value.reference_coverage == "complete_gd_media_document_references"


@pytest.mark.parametrize("fault", ["metadata", "metadata_oid", "document_metadata", "document_blocks", "document_oid",
                                   "reference_claim", "counterpart", "flags", "exclusions", "extra"])
def test_detail_rejects_invented_or_incomplete_source_and_reference_evidence(fault: str) -> None:
    raw = detail()
    if fault == "metadata":
        raw["before"]["asset"]["description"] = "invented"
    elif fault == "metadata_oid":
        raw["before"]["metadata_blob_oid"] = "f" * 40
    elif fault == "document_metadata":
        raw["before_documents"][0]["metadata"]["title"] = "invented"
    elif fault == "document_blocks":
        raw["before_documents"][0]["blocks"] = []
    elif fault == "document_oid":
        raw["before_documents"][0]["blob_oid"] = "f" * 40
    elif fault == "reference_claim":
        raw["reference_changes"] = [{"block_id": "blk_media", "changes": ["removed"],
            "before": {"document_id": "doc_one", "block_id": "blk_media", "asset_id": ASSET,
                       "path": "docs/sample/a.md", "block": raw["before_documents"][0]["blocks"][0]}, "after": None}]
    elif fault == "counterpart":
        raw["after_related_assets"] = []
    elif fault == "flags":
        raw["blob_changed"] = True
    elif fault == "exclusions":
        raw["exclusions"] = []
    else:
        raw["change_set"] = {}
    with pytest.raises((ValidationError, ValueError)):
        AssetHistoryDetail.model_validate(raw)


def test_reference_only_history_entry_is_valid_and_scan_offset_is_exact() -> None:
    source = AssetHistoryDetail.model_validate(detail())
    raw = {"project_id": PROJECT, "asset_id": ASSET, "head_oid": HEAD,
        "items": [{"commit": source.commit.model_dump(mode="json"), "before_path": source.before.path,
                   "after_path": source.after.path, "source_changed": False, "blob_changed": False,
                   "path_changed": False, "reference_changed": True}],
        "offset": 5, "limit": 20, "scanned_commits": 10, "next_offset": 15, "has_more": True, "shallow": False}
    assert AssetHistoryList.model_validate(raw).items[0].reference_changed
    with pytest.raises(ValidationError):
        AssetHistoryList.model_validate({**raw, "next_offset": 6})


def test_version_requires_actual_content_tree_pair_but_never_claims_content_verification() -> None:
    missing = version(missing=True)
    assert AssetHistoryVersion.model_validate(missing).content_blob_oid is None
    with pytest.raises(ValidationError):
        AssetHistoryVersion.model_validate({**missing, "content_git_size": 0})


def test_exact_raw_and_semantic_evidence_cannot_be_swapped_for_same_blob_other_asset() -> None:
    value = version()
    forged = copy.deepcopy(value)
    forged["asset_id"] = "asset_other"
    with pytest.raises(ValidationError):
        AssetHistoryVersion.model_validate(forged)


def test_detail_parent_must_be_actual_direct_parent() -> None:
    with pytest.raises(ValidationError):
        AssetHistoryDetail.model_validate({**detail(), "parent_oid": "f" * 40})


def test_public_budget_uses_actual_utf8_json_after_projection(monkeypatch) -> None:
    import gdp.asset_history_contracts as contracts
    monkeypatch.setattr(contracts, "MAX_PUBLIC_BYTES", 1000)
    with pytest.raises(ValidationError):
        AssetHistoryDetail.model_validate(detail())


def test_limits_and_exclusions_remain_closed_and_restore_is_outside_this_view() -> None:
    limits = AssetHistoryLimits()
    assert limits.max_metadata_bytes == 1048576 and limits.max_document_snapshot_bytes == 16777216
    assert limits.max_plain_content_bytes == 8388608 and limits.max_lfs_content_bytes == 134217728
    value = AssetHistoryDetail.model_validate(detail())
    assert "restore" in value.exclusions and "content_verification" in value.exclusions
    with pytest.raises(ValidationError):
        AssetHistoryLimits.model_validate({**limits.model_dump(), "max_page_commits": 101})


def test_reviewed_unborn_example_keeps_exact_default_limits_and_explicit_exclusions() -> None:
    path = Path(__file__).resolve().parents[1] / "examples/asset-history/unborn-list.json"
    raw = json.loads(path.read_text())
    parsed = AssetHistoryList.model_validate(raw)
    assert parsed.model_dump(mode="json") == raw
    assert parsed.head_oid is None and parsed.items == [] and parsed.scanned_commits == 0
