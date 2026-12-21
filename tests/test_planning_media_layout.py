"""Media block layout through the planning tools (ADR 0117).

MCP write connections change ``align``/``width`` with the ``set_media_layout`` operation of
``edit_document`` and ``edit_documents``. Real local app, Git originals.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from test_asset_api import upload
from test_planning_documents import document_path, error, key, ok, read_document
from test_planning_local import issue, local_api  # noqa: F401 - local_api is a fixture
from planning_fixture import planning_env
from test_planning_outline import write
from test_planning_read import call
from test_workspace_api import WorkspaceAPI, change_set, git

pytestmark = pytest.mark.integration


def media_document(api: WorkspaceAPI) -> tuple[str, str, str]:
    asset = upload(api)
    document_id, media, text = api.ids("doc", "blk", "blk")
    api.apply(change_set({"op": "create_document", "metadata": {
        "format_version": 1, "id": document_id, "title": "배치", "module": "combat", "status": "draft",
        "summary": "", "tags": [], "aliases": [], "related_ids": []}, "blocks": [
        {"id": media, "kind": "gd-media", "body": "지도 맥락\n", "attrs": {"asset": asset}},
        {"id": text, "kind": "gd-block", "body": "옆 문단\n"}]}))
    api.commit_all()
    return document_id, media, text


def opener(api: WorkspaceAPI, document_id: str) -> str:
    return next(line for line in document_path(api, document_id).read_text().splitlines() if line.startswith(":::gd-media"))


def test_edit_document_sets_and_removes_media_layout_without_touching_other_bytes(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    document_id, media, _ = media_document(api)
    head = git(api.repo, "rev-parse", "HEAD")
    before, digest = read_document(api, token, document_id)
    edited = ok(api, token, "edit_document", request_key=key("layout-set"), document_id=document_id,
                expected_digest=digest, operations=[{"op": "set_media_layout", "block_id": media,
                                                     "align": "right", "width": "42.37%"}])
    assert edited["media_layout_block_ids"] == [media] and edited["replaced_block_ids"] == []
    assert (edited["saved"], edited["committed"]) == (True, False)
    assert git(api.repo, "rev-parse", "HEAD") == head
    after, digest = read_document(api, token, document_id)
    assert after == before.replace('"}\n지도 맥락', '" align="right" width="42.37%"}\n지도 맥락')
    # An omitted field stays; null removes the attribute.
    ok(api, token, "edit_document", request_key=key("layout-unset"), document_id=document_id,
       expected_digest=digest, operations=[{"op": "set_media_layout", "block_id": media, "width": None}])
    assert opener(api, document_id).endswith(' align="right"}')


def test_edit_document_saves_media_section_and_preserves_text_when_centered(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    document_id, media, _ = media_document(api)
    before, digest = read_document(api, token, document_id)
    ok(api, token, "edit_document", request_key=key("section-side"), document_id=document_id,
       expected_digest=digest, operations=[{"op": "set_media_layout", "block_id": media,
                                            "align": "left", "body": "새 지도 설명"}])
    after, digest = read_document(api, token, document_id)
    assert after == before.replace('"}\n지도 맥락', '" align="left"}\n새 지도 설명')

    ok(api, token, "edit_document", request_key=key("section-center"), document_id=document_id,
       expected_digest=digest, operations=[{"op": "set_media_layout", "block_id": media, "align": "center"}])
    centered, digest = read_document(api, token, document_id)
    assert centered == after.replace('align="left"', 'align="center"')
    ok(api, token, "edit_document", request_key=key("section-center-body"), document_id=document_id,
       expected_digest=digest, operations=[{"op": "set_media_layout", "block_id": media,
                                            "body": "가운데 이미지 설명"}])
    assert read_document(api, token, document_id)[0] == centered.replace("새 지도 설명", "가운데 이미지 설명")


def test_centered_image_text_round_trips_and_can_be_removed_independently(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    document_id, media, _ = media_document(api)
    original, digest = read_document(api, token, document_id)
    above = '지도 "초안" asset="asset_other" align="right" }\n둘째 줄 \\n'
    below = "지도 설명"
    ok(api, token, "edit_document", request_key=key("section-add-notes"), document_id=document_id,
       expected_digest=digest, operations=[{"op": "set_media_layout", "block_id": media,
                                            "align": "center", "text_above": above, "text_below": below}])
    document = api.get(f"documents/{document_id}")
    block = next(item for item in document["blocks"] if item["id"] == media)
    assert block["attrs"]["text_above"] == above
    assert block["attrs"]["text_below"] == below
    assert block["body"] == "지도 맥락\n"

    _, digest = read_document(api, token, document_id)
    ok(api, token, "edit_document", request_key=key("section-delete-note"), document_id=document_id,
       expected_digest=digest, operations=[{"op": "set_media_layout", "block_id": media,
                                            "align": "left", "text_above": ""}])
    document = api.get(f"documents/{document_id}")
    block = next(item for item in document["blocks"] if item["id"] == media)
    assert "text_above" not in block["attrs"]
    assert block["attrs"]["text_below"] == below
    assert block["attrs"]["align"] == "left"
    assert block["body"] == "지도 맥락\n"
    assert "옆 문단" in original and "옆 문단" in document["source"]


def test_media_layout_refuses_other_blocks_bad_values_and_duplicate_targets(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    document_id, media, text = media_document(api)
    original = document_path(api, document_id).read_bytes()
    _, digest = read_document(api, token, document_id)
    refused = error(api, token, "edit_document", request_key=key("layout-text"), document_id=document_id,
                    expected_digest=digest, operations=[{"op": "set_media_layout", "block_id": text, "align": "left"}])
    assert (refused["code"], refused["status"], refused["details"]["block_id"]) == ("target_type", 409, text)
    for operations in (
        [{"op": "set_media_layout", "block_id": media, "width": "101%"}],
        [{"op": "set_media_layout", "block_id": media}],
        [{"op": "set_media_layout", "block_id": media, "align": "left"}, {"op": "delete_block", "block_id": media}],
    ):
        invalid = error(api, token, "edit_document", request_key=key("layout-bad"), document_id=document_id,
                        expected_digest=digest, operations=operations)
        assert invalid["status"] == 422, invalid
    assert document_path(api, document_id).read_bytes() == original


def test_edit_documents_dry_run_and_save_with_media_layout(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    document_id, media, text = media_document(api)
    original = document_path(api, document_id).read_bytes()
    _, digest = read_document(api, token, document_id)
    request = {"request_key": key("layout-batch"), "documents": [{
        "document_id": document_id, "expected_digest": digest,
        "operations": [{"op": "set_media_layout", "block_id": media, "align": "left", "width": "50%"},
                       {"op": "replace_block", "block_id": text, "body": "이미지 옆 설명\n"}]}]}
    planned = ok(api, token, "edit_documents", dry_run=True, **request)
    assert planned["saved"] is False and document_path(api, document_id).read_bytes() == original
    [entry] = planned["documents"]
    assert entry["media_layout_block_ids"] == [media] and entry["changed"] is True
    saved = ok(api, token, "edit_documents", **request)
    [entry] = saved["documents"]
    assert saved["saved"] is True and entry["digest"] == planned["documents"][0]["digest"]
    assert opener(api, document_id).endswith(' align="left" width="50%"}')
    assert {block["block_id"] for block in entry["blocks"]} == {media, text}


def test_outline_reports_media_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        tail = ('\n:::gd-media{#blk_map asset="asset_map" align="right" width="42.37%"}\n지도\n:::\n'
                '\n:::gd-media{#blk_plain asset="asset_map"}\n맥락\n:::\n')
        write(env, "doc_layout", [("blk_intro", "## 소개\n\n문단")], tail=tail)
        request = {"project_id": env.project, "document_ids": ["doc_layout"], "include_blocks": True}
        outline, _ = call(env, "get_document_outline", request)
        blocks = {item["block_id"]: item for item in outline["documents"][0]["blocks"]}  # type: ignore[index]
        assert (blocks["blk_map"]["align"], blocks["blk_map"]["width"]) == ("right", "42.37%")
        assert (blocks["blk_plain"]["align"], blocks["blk_plain"]["width"]) == (None, None)
        assert "align" not in blocks["blk_intro"]
        source_request = {"project_id": env.project, "targets": [{"resource_id": "doc_layout", "block_id": "blk_plain"}]}
        source, _ = call(env, "read_source", source_request)
        assert "맥락" in source["sources"][0]["text"]  # type: ignore[index]
