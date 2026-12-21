"""Whole documents and assets deleted through ``edit_documents`` and the web (ADR 0120).

A delete is one ordinary save (not committed): the document file, the asset metadata and an
asset's content file (unless another asset shares it) are removed; references refuse it
(``document_referenced``·``media_in_use``) unless the same call fixes or removes them. Real local
MCP, web API and Git originals, plain Git and Git LFS media.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from document_files import document_files
from gdp.assets import capabilities
from test_asset_api import PNG, upload
from test_planning_documents import call, document_path, error, ok, read_document
from test_planning_local import issue, local_api, rpc  # noqa: F401 - local_api is a fixture
from test_planning_write import key as request_key
from test_workspace_api import WorkspaceAPI, change_set, git

pytestmark = pytest.mark.integration


def key(label: str) -> str:
    return request_key("delete-" + label)


def image(number: int) -> bytes:
    """A distinct valid PNG: bytes after IEND do not change the detected type."""
    return PNG + bytes([number]) * 4


def media_document(api: WorkspaceAPI, assets: list[str], text: str = "본문") -> tuple[str, str, list[str]]:
    """A committed document with one text block and one media block per asset."""
    document_id, text_block, *media = api.ids("doc", "blk", *["blk"] * len(assets))
    api.apply(change_set({"op": "create_document", "metadata": {
        "format_version": 1, "id": document_id, "title": f"문서 {document_id[-4:]}", "module": "story",
        "status": "draft", "summary": "", "tags": [], "aliases": [], "related_ids": []},
        "blocks": [{"id": text_block, "kind": "gd-block", "body": text + "\n"},
                   *({"id": block, "kind": "gd-media", "body": "", "attrs": {"asset": asset}}
                     for block, asset in zip(media, assets, strict=True))]}))
    api.commit_all()
    return document_id, text_block, media


def blob_path(api: WorkspaceAPI, asset_id: str) -> str:
    blob = api.get(f"assets/{asset_id}")["asset"]["blob"]
    return f"assets/blobs/{blob['sha256'][:2]}/{blob['sha256']}.{blob['extension']}"


def asset_digest(api: WorkspaceAPI, asset_id: str) -> str:
    return str(api.get(f"assets/{asset_id}")["digest"])


def state(api: WorkspaceAPI) -> tuple[list[tuple[str, bytes]], int, str]:
    files = sorted((str(path.relative_to(api.repo)), path.read_bytes()) for path in api.repo.rglob("*")
                   if path.is_file() and ".git" not in path.relative_to(api.repo).parts)
    return files, api.get("git/status")["pending_count"], git(api.repo, "rev-parse", "HEAD")


def in_head(api: WorkspaceAPI, path: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"HEAD:{path}"], cwd=api.repo, capture_output=True).returncode == 0


def test_a_document_and_the_media_only_it_used_are_deleted_in_one_uncommitted_save(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    only, also, shared = upload(api, image(1)), upload(api, image(2)), upload(api, image(3))
    document_id, _, _ = media_document(api, [only, also, shared])
    other_id, _, _ = media_document(api, [shared], "다른 문서")
    doc_path = str(document_path(api, document_id).relative_to(api.repo))
    paths = [doc_path, f"assets/meta/{only}.json", f"assets/meta/{also}.json", blob_path(api, only), blob_path(api, also)]
    _, digest = read_document(api, token, document_id)
    before = state(api)

    # A dry run names the media only this document used, and changes nothing.
    planned = ok(api, token, "edit_documents", request_key=key("dry"), dry_run=True,
                 documents=[{"document_id": document_id, "expected_digest": digest,
                             "operations": [{"op": "delete_document"}]}])
    assert (planned["dry_run"], planned["saved"], planned["operation_id"]) == (True, False, None)
    assert planned["deleted_document_ids"] == [document_id] and planned["unused_asset_ids"] == sorted([only, also])
    assert planned["documents"][0]["deleted"] is True and planned["deleted"][0]["in_head"] is True
    assert state(api) == before

    request = {"documents": [{"document_id": document_id, "expected_digest": digest,
                              "operations": [{"op": "delete_document"}]}],
               "delete_media": [{"asset_id": only, "expected_digest": asset_digest(api, only)}, {"asset_id": also}]}
    saved = ok(api, token, "edit_documents", request_key=key("save"), **request)
    assert (saved["saved"], saved["committed"], saved["synced"], saved["replayed"]) == (True, False, False, False)
    assert saved["deleted_document_ids"] == [document_id] and saved["deleted_asset_ids"] == [only, also]
    assert sorted(saved["changed_paths"]) == sorted(paths)
    assert [item["in_head"] for item in saved["deleted"]] == [True, True, True]
    assert saved["deleted"][0]["removed_block_count"] == 4 and saved["unused_asset_ids"] == []
    assert saved["remaining_references"] == []
    for path in paths:
        assert not (api.repo / path).exists() and in_head(api, path)  # the work tree only; HEAD keeps them
    assert git(api.repo, "rev-parse", "HEAD") == before[2]  # saving is not committing
    # The shared asset, the other document and its blob stay complete.
    assert api.get(f"assets/{shared}")["file_status"] == "available"
    assert read_document(api, token, other_id)[0]
    gone = error(api, token, "read_source", targets=[{"resource_id": document_id}])
    assert gone["status"] == 404

    # One save: every removed file is one operation and must be committed together.
    changes = ok(api, token, "list_working_changes")
    listed = {item["path"]: item for item in changes["files"]}
    assert set(listed) == set(paths) and {item["change"] for item in listed.values()} == {"deleted"}
    assert {tuple(item["operation_ids"]) for item in listed.values()} == {(saved["operation_id"],)}
    assert all(set(item["linked_paths"]) == set(paths) - {path} for path, item in listed.items())

    again = ok(api, token, "edit_documents", request_key=key("save"), **request)
    assert again["replayed"] is True and again["operation_id"] == saved["operation_id"]
    assert again["deleted_document_ids"] == [document_id] and again["deleted"][0]["in_head"] is None

    api.commit_all("문서와 미디어 삭제")
    assert not any(in_head(api, path) for path in paths)
    assert api.get("git/changes")["files"] == []


def test_media_in_use_is_refused_until_the_same_call_removes_its_block(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    used = upload(api, image(4))
    document_id, text_block, [media_block] = media_document(api, [used])
    _, digest = read_document(api, token, document_id)
    before = state(api)

    refused = error(api, token, "edit_documents", request_key=key("in-use"), delete_media=[{"asset_id": used}])
    assert (refused["code"], refused["status"]) == ("media_in_use", 409)
    assert refused["details"]["asset_ids"] == [used] and refused["details"]["references_complete"] is True
    [where] = refused["details"]["references"]
    assert (where["resource_id"], where["block_id"], where["target_id"]) == (document_id, media_block, used)
    assert state(api) == before

    # A stale asset digest refuses everything and names the asset.
    stale = error(api, token, "edit_documents", request_key=key("stale-asset"),
                  delete_media=[{"asset_id": used, "expected_digest": "0" * 64}])
    assert (stale["code"], stale["status"]) == ("stale_digest", 412)
    assert stale["details"]["stale_asset_ids"] == [used]
    missing = error(api, token, "edit_documents", request_key=key("missing"),
                    delete_media=[{"asset_id": "asset_" + "0" * 26}])
    assert (missing["code"], missing["status"]) == ("asset_missing", 404)
    # Inserting the asset being deleted in the same call is a new use.
    inserted = error(api, token, "edit_documents", request_key=key("insert-deleted"), documents=[
        {"document_id": document_id, "expected_digest": digest, "operations": [
            {"op": "delete_block", "block_id": media_block},
            {"op": "insert_media", "after_block_id": text_block, "asset_id": used}]}],
        delete_media=[{"asset_id": used}])
    assert inserted["code"] == "media_in_use"
    assert state(api) == before

    removed = ok(api, token, "edit_documents", request_key=key("with-block"), documents=[
        {"document_id": document_id, "expected_digest": digest,
         "operations": [{"op": "delete_block", "block_id": media_block}]}], delete_media=[{"asset_id": used}])
    assert removed["deleted_asset_ids"] == [used] and removed["documents"][0]["deleted"] is False
    assert removed["unused_asset_ids"] == []  # the deleted asset is not reported as unused
    assert not (api.repo / f"assets/meta/{used}.json").exists()
    assert ":::gd-media" not in document_path(api, document_id).read_text()


def test_a_content_file_shared_by_another_asset_stays(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    first, second = upload(api, image(5)), upload(api, image(5))
    api.commit_all()
    path = blob_path(api, first)
    assert path == blob_path(api, second)
    saved = ok(api, token, "edit_documents", request_key=key("shared"), delete_media=[{"asset_id": first}])
    assert saved["changed_paths"] == [f"assets/meta/{first}.json"]
    assert (api.repo / path).read_bytes() == image(5)
    assert api.get(f"assets/{second}")["file_status"] == "available"


def test_a_referenced_document_is_refused_until_the_same_call_fixes_the_reference(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    target_id, target_block, _ = media_document(api, [])
    link = f"[대상](gd://doc/{target_id}#{target_block})"
    linker_id, linker_block, _ = media_document(api, [], "앞 " + link)
    target_digest = read_document(api, token, target_id)[1]
    linker_digest = read_document(api, token, linker_id)[1]
    before = state(api)
    deleting = {"document_id": target_id, "expected_digest": target_digest, "operations": [{"op": "delete_document"}]}

    refused = error(api, token, "edit_documents", request_key=key("referenced"), documents=[deleting])
    assert (refused["code"], refused["status"]) == ("document_referenced", 409)
    assert refused["details"]["document_ids"] == [target_id]
    [where] = refused["details"]["references"]
    assert (where["resource_id"], where["block_id"], where["target_id"]) == (linker_id, linker_block, target_block)
    assert state(api) == before
    # A stale document refuses everything with the document named.
    ok(api, token, "edit_document", request_key=key("other-edit"), document_id=linker_id, expected_digest=linker_digest,
       operations=[{"op": "insert_blocks", "after_block_id": linker_block, "blocks": ["다른 사람이 더함"]}])
    stale = error(api, token, "edit_documents", request_key=key("stale-doc"), documents=[
        deleting, {"document_id": linker_id, "expected_digest": linker_digest,
                   "operations": [{"op": "replace_block", "block_id": linker_block, "body": "링크 없음"}]}])
    assert (stale["code"], stale["status"], stale["details"]["stale_document_ids"]) == ("stale_digest", 412, [linker_id])

    linker_digest = read_document(api, token, linker_id)[1]
    fixed = ok(api, token, "edit_documents", request_key=key("fixed"), documents=[
        deleting, {"document_id": linker_id, "expected_digest": linker_digest,
                   "operations": [{"op": "replace_block", "block_id": linker_block, "body": "링크 없음"}]}])
    assert fixed["deleted_document_ids"] == [target_id] and fixed["remaining_references"] == []
    assert not document_files(api.repo, target_id)


def test_blocks_moved_out_first_survive_the_document_delete(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    kept = upload(api, image(6))
    source_id, source_block, [media_block] = media_document(api, [kept], "옮길 문단")
    target_id, target_block, _ = media_document(api, [], "도착 문서")
    source_digest = read_document(api, token, source_id)[1]
    target_digest = read_document(api, token, target_id)[1]
    saved = ok(api, token, "edit_documents", request_key=key("move-then-delete"), documents=[
        {"document_id": source_id, "expected_digest": source_digest, "operations": [{"op": "delete_document"}]},
        {"document_id": target_id, "expected_digest": target_digest, "operations": [
            {"op": "move_blocks", "source_document_id": source_id, "block_ids": [media_block],
             "after_block_id": target_block}]}])
    assert saved["deleted"][0]["removed_block_count"] == 1  # only the text block went with the document
    assert saved["documents"][0]["moved_out_block_ids"] == [media_block]
    assert saved["unused_asset_ids"] == []  # the moved media block still uses the asset
    text = document_path(api, target_id).read_text()
    assert f"#{media_block}" in text and f'asset="{kept}"' in text and "옮길 문단" not in text
    assert not document_files(api.repo, source_id)
    # A moved media block keeps using its asset, so deleting it is refused.
    refused = error(api, token, "edit_documents", request_key=key("moved-in-use"), delete_media=[{"asset_id": kept}])
    assert refused["code"] == "media_in_use"
    assert source_block not in text


def test_uncommitted_new_media_and_documents_delete_and_commit_cleanly(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    head = git(api.repo, "rev-parse", "HEAD")
    fresh = upload(api, image(7))  # saved, never committed
    created = ok(api, token, "create_document", request_key=key("fresh-doc"), title="새 문서", blocks=["초안"])
    meta = f"assets/meta/{fresh}.json"
    blob = blob_path(api, fresh)
    saved = ok(api, token, "edit_documents", request_key=key("fresh"), documents=[
        {"document_id": created["document_id"], "expected_digest": created["digest"],
         "operations": [{"op": "delete_document"}]}], delete_media=[{"asset_id": fresh}])
    assert [item["in_head"] for item in saved["deleted"]] == [False, False]  # Git cannot bring them back
    assert not (api.repo / meta).exists() and not (api.repo / blob).exists()
    # The added-then-deleted files are still one closed commit selection with the upload's .gitattributes.
    api.commit_all("새 미디어 추가 후 삭제")
    assert api.get("git/changes")["files"] == []
    assert git(api.repo, "rev-parse", "HEAD") != head
    assert not in_head(api, meta) and not in_head(api, blob)
    assert api.get("git/status")["pending_count"] == 0


@pytest.mark.parametrize("storage_mode", ["plain_git", "lfs"])
def test_deleted_media_stays_in_head_and_the_local_lfs_store_until_committed(
        local_api: WorkspaceAPI, storage_mode: str) -> None:  # noqa: F811
    if storage_mode == "lfs" and not capabilities().lfs_available:
        pytest.skip("The project-owned Git LFS executable was not selected for this run")
    api = local_api
    token = issue(api, "write")["token"]
    content = image(8 if storage_mode == "lfs" else 9)
    asset_id = upload(api, content, storage_mode=storage_mode)
    api.commit_all()
    blob = blob_path(api, asset_id)
    head = git(api.repo, "rev-parse", "HEAD")
    sha = blob.rsplit("/", 1)[1].split(".")[0]
    lfs_object = api.repo / ".git/lfs/objects" / sha[:2] / sha[2:4] / sha
    if storage_mode == "lfs":
        assert lfs_object.read_bytes() == content
    ok(api, token, "edit_documents", request_key=key("restore-" + storage_mode), delete_media=[{"asset_id": asset_id}])
    assert not (api.repo / blob).exists()
    # Before a commit the deletion touched only the work tree: HEAD and the local LFS object keep the bytes.
    from gdp.storage import WorkspaceStorage
    storage = WorkspaceStorage(api.repo, api.repo.parent / "state/workspace")
    assert storage.read_at_commit(head, blob) == content
    assert json.loads(git(api.repo, "show", f"HEAD:assets/meta/{asset_id}.json"))["id"] == asset_id
    if storage_mode == "lfs":
        assert lfs_object.read_bytes() == content
    # After the commit the LFS object is still kept: the app never prunes it.
    api.commit_all("미디어 삭제")
    assert not in_head(api, blob)
    if storage_mode == "lfs":
        assert lfs_object.read_bytes() == content
    assert storage.read_at_commit(head, blob) == content


def test_read_scope_and_wrong_server_write_nothing(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    write_token = issue(api, "write")["token"]
    asset_id = upload(api, image(10))
    document_id, _, _ = media_document(api, [])
    digest = read_document(api, write_token, document_id)[1]
    before = state(api)
    request: dict[str, Any] = {"documents": [{"document_id": document_id, "expected_digest": digest,
                                              "operations": [{"op": "delete_document"}]}],
                               "delete_media": [{"asset_id": asset_id}]}
    read_token = issue(api, "read")["token"]
    refused = rpc(api, read_token, "tools/call", name="edit_documents",
                  arguments={"project_id": api.project_id, "request_key": key("read-scope"), **request})
    assert refused.status_code == 403 and "read scope" in refused.json()["error"]["message"]
    mismatch = error(api, write_token, "edit_documents", request_key=key("server"), expected_server="gamedocpro-other",
                     **request)
    assert (mismatch["code"], mismatch["status"]) == ("environment_mismatch", 409)
    invalid, failed = call(api, write_token, "edit_documents", request_key=key("mixed"), documents=[
        {"document_id": document_id, "expected_digest": digest,
         "operations": [{"op": "delete_document"}, {"op": "update_metadata", "title": "x"}]}])
    assert failed and invalid["error"]["code"] == "invalid_request"
    assert state(api) == before


def test_the_web_deletes_through_the_same_service(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    asset_id = upload(api, image(11))
    document_id, _, _ = media_document(api, [asset_id])
    digest = api.get(f"documents/{document_id}")["digest"]
    before = state(api)
    checked = api.post("deletions", {"request_id": api.ids("doc")[0].replace("doc_", "req_"), "dry_run": True,
                                     "documents": [{"document_id": document_id, "expected_digest": digest}]})
    assert checked.status_code == 200, checked.text
    assert checked.json()["unused_asset_ids"] == [asset_id] and checked.json()["saved"] is False
    assert state(api) == before
    refused = api.post("deletions", {"request_id": "req_" + "1" * 26, "assets": [{"asset_id": asset_id}]})
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "media_in_use"
    saved = api.post("deletions", {"request_id": "req_" + "2" * 26,
                                   "documents": [{"document_id": document_id, "expected_digest": digest}],
                                   "assets": [{"asset_id": asset_id}]})
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert (body["saved"], body["committed"]) == (True, False)
    assert {item["path"] for item in body["deleted_paths"]} == set(body["changed_paths"])
    assert all(item["in_head"] for item in body["deleted_paths"])
    assert not document_files(api.repo, document_id)


def test_the_tool_and_the_connection_say_delete_only_on_an_explicit_request() -> None:
    from gdp.agent_guidance import mcp_instructions
    from gdp.planning import CATALOG, DESTRUCTIVE_TOOLS, tool_annotations

    model, description = CATALOG["edit_documents"]
    assert "사용자가 그 대상의 삭제를 명시적으로 요청한 경우에만" in description and "정리·추측으로 지우지 않습니다" in description
    schema = model.model_json_schema()
    assert "delete_media" in schema["properties"] and "delete_media" not in schema.get("required", [])
    assert "명시적으로 요청한 경우에만" in schema["$defs"]["DeleteDocumentEdit"]["properties"]["op"]["description"]
    assert "edit_documents" in DESTRUCTIVE_TOOLS and tool_annotations("edit_documents")["destructiveHint"] is True
    text = mcp_instructions("http://127.0.0.1:8765")
    assert "삭제를 명시적으로 요청한 경우에만" in text and "explicitly asks to delete" in text
