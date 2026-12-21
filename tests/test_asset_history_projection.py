"""Pure metadata/blob and actual fixed media reference comparison."""

from __future__ import annotations

import hashlib

import gdp.asset_history_projection as projection
import pytest
from asset_history_fixture import ASSET, CONTENT, comparison, document, metadata, version
from gdp.asset_history_projection import asset_change, asset_version, git_blob_oid
from gdp.history_projection import document_version, snapshot_from_versions
from gdp.project_config import ProjectError


def test_reference_only_replacement_keeps_distinct_assets_and_actual_document_source() -> None:
    selected = version()
    replacement = version("asset_two")  # Identical content is still a different asset.
    result = comparison(selected, selected, after_documents=[document("asset_two")], after_assets=[selected, replacement])
    assert not result["source_changed"] and not result["blob_changed"] and result["reference_changed"]
    change = result["reference_changes"][0]
    assert change["changes"] == ["replaced"] and change["block_id"] == "blk_media"
    assert change["before"]["asset_id"] == ASSET and change["after"]["asset_id"] == "asset_two"
    assert result["before_related_assets"] == [selected] and result["after_related_assets"] == [replacement]
    assert "asset=asset_two" in result["after_documents"][0]["source"]


def test_description_blob_path_and_formatting_changes_are_separate() -> None:
    old = version()
    assert comparison(old, version(description="새 설명"))["metadata_changes"][0]["field"] == "description"
    replaced = comparison(old, version(content=b"different media\0"))
    assert replaced["blob_changed"] and not replaced["reference_changed"]
    renamed = comparison(old, version(path="assets/meta/renamed.json"))
    assert renamed["path_changed"] and not renamed["source_changed"]
    raw = metadata().replace(b"\n", b"\r\n")
    formatting = comparison(old, version(source=raw))
    assert formatting["source_changed"] and formatting["metadata_changes"] == [] and not formatting["blob_changed"]


def test_relocation_uses_fixed_block_and_both_actual_historical_owners() -> None:
    result = comparison(after_documents=[document(document_id="doc_new", path="docs/new/owner.md")])
    change = result["reference_changes"][0]
    assert change["changes"] == ["relocated"]
    assert change["before"]["document_id"] == "doc_one" and change["after"]["document_id"] == "doc_new"
    assert [value["document_id"] for value in result["before_documents"]] == ["doc_one"]
    assert [value["document_id"] for value in result["after_documents"]] == ["doc_new"]


@pytest.mark.parametrize("direction", ["added", "removed"])
def test_reference_addition_and_removal_are_not_asset_identity_changes(direction: str) -> None:
    selected = version()
    kwargs = {"before_documents": []} if direction == "added" else {"after_documents": []}
    result = comparison(selected, selected, **kwargs)
    assert result["reference_changes"][0]["changes"] == [direction]
    assert result["before"] == result["after"] and not result["source_changed"]


def test_user_media_context_change_preserves_full_crlf_raw_sources() -> None:
    old = document(body="원래 설명 001\n", newline="\r\n")
    new = document(body="바뀐 사용 맥락 002\n", newline="\r\n")
    result = comparison(before_documents=[old], after_documents=[new])
    assert result["reference_changes"][0]["changes"] == ["context"]
    assert result["before_documents"][0]["source"] == old["source"]
    assert "\r\n" in result["after_documents"][0]["source"]


def test_block_reorder_is_relative_to_surviving_fixed_blocks() -> None:
    old = document(extra=":::gd-media{#blk_second asset=asset_one}\n다른 맥락\n:::\n")
    raw = old["source"].replace(":::gd-media{#blk_media asset=asset_one}\n미디어 사용 맥락 001\n:::\n", "")
    raw += ":::gd-media{#blk_media asset=asset_one}\n미디어 사용 맥락 001\n:::\n"
    source = raw.encode()
    new = document_version(old["path"], git_blob_oid(source, 40), source)
    result = comparison(before_documents=[old], after_documents=[new])
    assert len(result["reference_changes"]) == 2
    assert all(value["changes"] == ["reordered"] for value in result["reference_changes"])


def test_unrelated_block_insertion_does_not_fake_media_reorder() -> None:
    old = document()
    source = old["source"].replace(":::gd-media", ":::gd-block{#blk_inserted}\n현재 추가 내용\n:::\n:::gd-media").encode()
    new = document_version(old["path"], git_blob_oid(source, 40), source)
    result = comparison(version(), version(), before_documents=[old], after_documents=[new])
    assert result["reference_changes"] == [] and not result["reference_changed"]


@pytest.mark.parametrize("broken", ["unkeyed", "unknown_attribute", "invalid_asset"])
def test_unsupported_media_container_never_disappears_from_complete_reference_scope(broken: str) -> None:
    old = document()
    source = old["source"]
    if broken == "unkeyed":
        source = source.replace("#blk_media ", "")
    elif broken == "unknown_attribute":
        source = source.replace("asset=asset_one", "asset=asset_one unsafe=ignored")
    else:
        source = source.replace("asset=asset_one", "asset=doc_wrong")
    raw = source.encode()
    invalid = document_version(old["path"], git_blob_oid(raw, 40), raw)
    with pytest.raises(ProjectError) as error:
        comparison(before_documents=[invalid])
    assert error.value.code == "asset_history_invalid_reference"


def test_unknown_unrelated_directives_remain_raw_in_owner_evidence() -> None:
    raw = ":::future-note{#blk_unknown mode=keep}\n사용자 예외 0001\n:::\n"
    result = comparison(before_documents=[document(extra=raw)], after_documents=[document(extra=raw, body="새 맥락\n")])
    assert raw in result["before_documents"][0]["source"] and raw in result["after_documents"][0]["source"]


def test_duplicate_document_or_block_ids_are_explicit_ambiguity() -> None:
    for documents in ([document(), document(path="docs/duplicate.md")],
                      [document(), document(document_id="doc_two", path="docs/two.md")]):
        with pytest.raises(ProjectError) as error:
            snapshot_from_versions(documents)
        assert error.value.status == 409


def test_replacement_requires_the_actual_counterpart_metadata_and_no_extra_asset_claims() -> None:
    selected = version()
    with pytest.raises(ProjectError) as error:
        comparison(selected, selected, after_documents=[document("asset_two")], after_assets=[])
    assert error.value.code == "asset_history_invalid_reference"
    with pytest.raises(ProjectError):
        asset_change(ASSET, selected, selected, [document()], [document()], [selected, selected], [selected])


@pytest.mark.parametrize("fault", ["duplicate_key", "wrong_oid", "bad_path", "content_pair", "unsafe_size", "surrogate"])
def test_metadata_source_proof_rejects_ambiguous_or_unsupported_originals(fault: str) -> None:
    raw, path = metadata(), "assets/meta/asset_one.json"
    oid = git_blob_oid(raw, 40)
    content_oid, size = git_blob_oid(CONTENT, 40), len(CONTENT)
    if fault == "duplicate_key":
        raw = raw.replace(b'"id": "asset_one"', b'"id": "asset_one", "id": "asset_other"')
        oid = git_blob_oid(raw, 40)
    elif fault == "wrong_oid":
        oid = "f" * 40
    elif fault == "bad_path":
        path = "assets/meta/../outside.json"
    elif fault == "content_pair":
        content_oid = None
    elif fault == "unsafe_size":
        import json
        value = json.loads(raw)
        value["blob"]["size_bytes"] = 9007199254740993
        from gdp.sheet_codec import pretty_json
        raw = pretty_json(value)
        oid = git_blob_oid(raw, 40)
    else:
        raw = raw.replace('"사용자 설명"'.encode(), b'"\\ud800"')
        oid = git_blob_oid(raw, 40)
    with pytest.raises(ProjectError) as error:
        asset_version(path, oid, raw, content_oid, size)
    assert error.value.status == 422


def test_missing_content_is_explicit_and_never_claimed_verified() -> None:
    value = version(missing=True)
    assert value["content_blob_oid"] is None and value["content_git_size"] is None
    assert "available" not in value and "verified" not in value


def test_metadata_budget_counts_multibyte_original_bytes(monkeypatch) -> None:
    monkeypatch.setattr(projection, "MAX_METADATA_BYTES", 1000)
    with pytest.raises(ProjectError) as error:
        version(description="한" * 400)
    assert error.value.status == 413


def test_metadata_git_sha256_proof_is_not_plain_source_hash() -> None:
    source = metadata()
    oid = git_blob_oid(source, 64)
    value = asset_version("assets/meta/asset_one.json", oid, source, git_blob_oid(CONTENT, 64), len(CONTENT))
    assert value["metadata_blob_oid"] == oid and value["digest"] == hashlib.sha256(source).hexdigest() and oid != value["digest"]


def test_layout_only_change_is_an_attribute_change_not_a_replacement() -> None:
    # ADR 0117: align/width are block attributes, never a new media identity.
    result = comparison(after_documents=[document(f"{ASSET} align=right width=33%")])
    change = result["reference_changes"][0]
    assert change["changes"] == ["attributes"]
    assert change["after"]["block"]["attrs"] == {"asset": ASSET, "align": "right", "width": "33%"}
