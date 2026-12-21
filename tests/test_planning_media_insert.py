"""Existing media inserted into documents through the planning tools (ADR 0118 stage 1).

MCP write connections add a media block for an asset already in the project with the
``insert_media`` operation of ``edit_document`` and ``edit_documents``. The outline reports each
media block's ``asset_id``.
Real local app, Git originals.
"""

from __future__ import annotations

import re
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


def text_document(api: WorkspaceAPI) -> tuple[str, str, str]:
    document_id, first, second = api.ids("doc", "blk", "blk")
    api.apply(change_set({"op": "create_document", "metadata": {
        "format_version": 1, "id": document_id, "title": "지도 설명", "module": "combat", "status": "draft",
        "summary": "", "tags": [], "aliases": [], "related_ids": []}, "blocks": [
        {"id": first, "kind": "gd-block", "body": "## 지역\n\n북쪽 숲\n"},
        {"id": second, "kind": "gd-block", "body": "마지막 문단\n"}]}))
    api.commit_all()
    return document_id, first, second


def media_lines(api: WorkspaceAPI, document_id: str) -> list[str]:
    return [line for line in document_path(api, document_id).read_text().splitlines() if line.startswith(":::gd-media")]


def test_insert_media_places_an_existing_asset_after_a_block_as_an_uncommitted_save(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    asset = upload(api)
    api.commit_all()
    document_id, first, second = text_document(api)
    head = git(api.repo, "rev-parse", "HEAD")
    before, digest = read_document(api, token, document_id)
    edited = ok(api, token, "edit_document", request_key=key("media-insert"), document_id=document_id,
                expected_digest=digest, operations=[
                    {"op": "insert_media", "after_block_id": first, "asset_id": asset,
                     "context": "북쪽 숲 지도\n", "align": "right", "width": "33%"},
                    {"op": "insert_blocks", "after_block_id": None, "blocks": ["맨 앞 문단"]}])
    [media] = edited["media_block_ids"]
    assert len(edited["inserted_block_ids"]) == 2 and edited["inserted_block_ids"][0] == media
    assert (edited["saved"], edited["committed"]) == (True, False)
    assert git(api.repo, "rev-parse", "HEAD") == head  # saving is not committing
    after, _ = read_document(api, token, document_id)
    # Only the new blocks are added; every existing byte stays, and the asset is unchanged.
    block = f':::gd-media{{#{media} align="right" asset="{asset}" width="33%"}}\n북쪽 숲 지도\n:::\n'
    assert block in after
    for original in re.findall(r":::gd-block\{#blk_[^}]+\}\n.*?\n:::\n", before, flags=re.S):
        assert original in after
    assert after.split(":::gd-")[0].rstrip("\n") == before.split(":::gd-")[0].rstrip("\n")  # metadata unchanged
    order = [match for match in re.findall(r"#(blk_[A-Za-z0-9_-]+)", after)]
    assert order.index(first) < order.index(media) < order.index(second)
    assert api.get(f"assets/{asset}")["references"][0]["block_id"] == media
    # The outline names the media of each media block.
    outline = ok(api, token, "get_document_outline", document_ids=[document_id], include_blocks=True)
    entry = next(item for item in outline["documents"][0]["blocks"] if item["block_id"] == media)
    assert (entry["kind"], entry["asset_id"], entry["align"], entry["width"]) == ("gd-media", asset, "right", "33%")


def test_insert_media_refuses_missing_archived_assets_and_directive_context(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    asset = upload(api)
    archived = upload(api)
    view = api.get(f"assets/{archived}")
    api.apply(change_set({"op": "patch_metadata", "resource_id": archived, "expected_digest": view["digest"],
                          "patch": {"status": "archived"}}))
    api.commit_all()
    document_id, first, _ = text_document(api)
    original = document_path(api, document_id).read_bytes()
    _, digest = read_document(api, token, document_id)
    cases = [
        ({"asset_id": "asset_" + "0" * 26}, "asset_missing", 404),
        ({"asset_id": archived}, "asset_archived", 409),
        ({"asset_id": asset, "context": "설명\n:::gd-block{#blk_x}\n"}, "invalid_media_context", 422),
    ]
    for extra, code, status in cases:
        refused = error(api, token, "edit_document", request_key=key("media-bad"), document_id=document_id,
                        expected_digest=digest, operations=[{"op": "insert_media", "after_block_id": first, **extra}])
        assert (refused["code"], refused["status"]) == (code, status), refused
    for operation in ({"op": "insert_media", "after_block_id": first, "asset_id": document_id},
                      {"op": "insert_media", "after_block_id": first, "asset_id": asset, "width": "101%"}):
        invalid = error(api, token, "edit_document", request_key=key("media-invalid"), document_id=document_id,
                        expected_digest=digest, operations=[operation])
        assert invalid["status"] == 422, invalid
    assert document_path(api, document_id).read_bytes() == original
    # A stale digest saves nothing either.
    stale = error(api, token, "edit_document", request_key=key("media-stale"), document_id=document_id,
                  expected_digest="0" * 64, operations=[{"op": "insert_media", "after_block_id": first, "asset_id": asset}])
    assert stale["status"] == 412 and document_path(api, document_id).read_bytes() == original


def test_edit_documents_dry_run_then_save_inserts_media_in_several_documents(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    asset = upload(api)
    api.commit_all()
    one, one_first, _ = text_document(api)
    two, _, two_last = text_document(api)
    originals = {one: document_path(api, one).read_bytes(), two: document_path(api, two).read_bytes()}
    _, one_digest = read_document(api, token, one)
    _, two_digest = read_document(api, token, two)
    request = {"request_key": key("media-batch"), "documents": [
        {"document_id": one, "expected_digest": one_digest,
         "operations": [{"op": "insert_media", "after_block_id": one_first, "asset_id": asset}]},
        {"document_id": two, "expected_digest": two_digest,
         "operations": [{"op": "insert_media", "after_block_id": two_last, "asset_id": asset, "context": "같은 지도"}]}]}
    planned = ok(api, token, "edit_documents", dry_run=True, **request)
    assert planned["saved"] is False
    assert all(entry["media_block_ids"] == [] and entry["inserted_block_count"] == 1 for entry in planned["documents"])
    assert {key_: document_path(api, key_).read_bytes() for key_ in originals} == originals
    saved = ok(api, token, "edit_documents", **request)
    assert saved["saved"] is True
    for entry in saved["documents"]:
        [media] = entry["media_block_ids"]
        assert entry["inserted_block_ids"] == [media]
        [line] = media_lines(api, entry["document_id"])
        assert line == f':::gd-media{{#{media} asset="{asset}"}}'
    assert len(api.get(f"assets/{asset}")["references"]) == 2


def test_outline_names_the_asset_of_a_media_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        tail = '\n:::gd-media{#blk_map asset="asset_map" align="left"}\n지도\n:::\n'
        write(env, "doc_media", [("blk_intro", "## 소개\n\n문단")], tail=tail)
        request = {"project_id": env.project, "document_ids": ["doc_media"], "include_blocks": True}
        outline, _ = call(env, "get_document_outline", request)
        blocks = {item["block_id"]: item for item in outline["documents"][0]["blocks"]}  # type: ignore[index]
        assert (blocks["blk_map"]["asset_id"], blocks["blk_map"]["align"]) == ("asset_map", "left")
        assert "asset_id" not in blocks["blk_intro"]
