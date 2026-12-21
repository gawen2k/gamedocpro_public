"""Restoring documents and assets deleted before a commit from HEAD (ADR 0120 되살리기).

Undoing a deletion outside the app stops the project for recovery, so the app restores HEAD's
exact bytes as one new uncommitted save shared by the web (``POST /restorations``) and MCP
(``edit_documents`` ``restore_deleted``). The restored files equal HEAD: the changes list marks
them ``same_as_head`` and committing them records no new commit. Real local MCP, web API and Git
originals, plain Git and Git LFS media.
"""

from __future__ import annotations

from typing import Any

import pytest
from document_files import document_file
from gdp.assets import capabilities
from test_asset_api import upload
from test_planning_delete import blob_path, image, in_head, media_document, state
from test_planning_documents import call, error, ok, read_document
from test_planning_local import issue, local_api, rpc  # noqa: F401 - local_api is a fixture
from test_planning_write import key as request_key
from test_workspace_api import WorkspaceAPI, git

pytestmark = pytest.mark.integration


def key(label: str) -> str:
    return request_key("restore-" + label)


def changes_by_path(api: WorkspaceAPI) -> dict[str, dict[str, Any]]:
    return {item["path"]: item for item in api.get("git/changes")["files"]}


def test_a_deleted_document_and_its_media_come_back_and_their_commit_records_nothing(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    asset_id = upload(api, image(21))
    document_id, _, _ = media_document(api, [asset_id], "되살릴 본문")
    document = document_file(api.repo, document_id)
    doc_path, meta = str(document.relative_to(api.repo)), f"assets/meta/{asset_id}.json"
    blob = blob_path(api, asset_id)
    originals = {path: (api.repo / path).read_bytes() for path in (doc_path, meta, blob)}
    head = git(api.repo, "rev-parse", "HEAD")
    digest = read_document(api, token, document_id)[1]
    ok(api, token, "edit_documents", request_key=key("delete"), documents=[
        {"document_id": document_id, "expected_digest": digest, "operations": [{"op": "delete_document"}]}],
       delete_media=[{"asset_id": asset_id}])
    assert not (api.repo / doc_path).exists() and not (api.repo / blob).exists()

    # The changes list names what can come back, with HEAD's title.
    listed = changes_by_path(api)
    assert listed[doc_path]["restorable"] == {"kind": "document", "id": document_id,
                                              "title": f"문서 {document_id[-4:]}"}
    assert listed[meta]["restorable"]["kind"] == "media" and listed[meta]["restorable"]["title"] == "숲 입구"
    assert listed[blob]["restorable"] is None and listed[doc_path]["same_as_head"] is False

    # The document embeds the media deleted with it: restoring it alone is refused and names the media.
    before = state(api)
    refused = error(api, token, "edit_documents", request_key=key("alone"),
                    restore_deleted=[{"kind": "document", "id": document_id}])
    assert (refused["code"], refused["status"]) == ("restore_requires", 409)
    assert refused["details"]["items"] == [{"kind": "media", "id": asset_id}]
    both = [{"kind": "document", "id": document_id}, {"kind": "media", "id": asset_id}]
    checked = ok(api, token, "edit_documents", request_key=key("both"), dry_run=True, restore_deleted=both)
    assert (checked["saved"], checked["dry_run"]) == (False, True)
    assert set(checked["changed_paths"]) == {doc_path, meta, blob}
    assert state(api) == before

    restored = ok(api, token, "edit_documents", request_key=key("both"), restore_deleted=both)
    assert (restored["saved"], restored["committed"], restored["replayed"]) == (True, False, False)
    assert restored["restored_document_ids"] == [document_id] and restored["restored_asset_ids"] == [asset_id]
    assert {path: (api.repo / path).read_bytes() for path in originals} == originals
    again = ok(api, token, "edit_documents", request_key=key("both"), restore_deleted=both)
    assert again["replayed"] is True and again["operation_id"] == restored["operation_id"]
    assert read_document(api, token, document_id)[1] == digest
    assert api.get(f"assets/{asset_id}")["file_status"] == "available"

    listed = changes_by_path(api)
    assert {path: item["same_as_head"] for path, item in listed.items()} == {doc_path: True, meta: True, blob: True}
    assert all(item["restorable"] is None for item in listed.values())
    result = api.commit_all("삭제 후 되살리기")
    assert result is not None and result["commit_oid"] == head  # nothing new to record
    assert git(api.repo, "rev-parse", "HEAD") == head and api.get("git/changes")["files"] == []
    assert api.get("git/status")["pending_count"] == 0


@pytest.mark.parametrize("storage_mode", ["plain_git", "lfs"])
def test_the_web_restores_media_content_from_head_and_lfs(local_api: WorkspaceAPI, storage_mode: str) -> None:  # noqa: F811
    if storage_mode == "lfs" and not capabilities().lfs_available:
        pytest.skip("The project-owned Git LFS executable was not selected for this run")
    api = local_api
    content = image(22 if storage_mode == "lfs" else 23)
    asset_id = upload(api, content, storage_mode=storage_mode)
    api.commit_all()
    head = git(api.repo, "rev-parse", "HEAD")
    blob, meta = blob_path(api, asset_id), f"assets/meta/{asset_id}.json"
    metadata = (api.repo / meta).read_bytes()
    deleted = api.post("deletions", {"request_id": "req_" + "3" * 26, "assets": [{"asset_id": asset_id}]})
    assert deleted.status_code == 200, deleted.text
    assert not (api.repo / blob).exists()

    item = {"kind": "media", "id": asset_id}
    before = state(api)
    checked = api.post("restorations", {"request_id": "req_" + "4" * 26, "dry_run": True, "items": [item]})
    assert checked.status_code == 200, checked.text
    assert checked.json()["saved"] is False and set(checked.json()["restored_paths"]) == {meta, blob}
    assert state(api) == before
    saved = api.post("restorations", {"request_id": "req_" + "5" * 26, "items": [item]})
    assert saved.status_code == 200, saved.text
    assert (saved.json()["saved"], saved.json()["committed"]) == (True, False)
    assert (api.repo / blob).read_bytes() == content and (api.repo / meta).read_bytes() == metadata
    assert all(entry["same_as_head"] for entry in api.get("git/changes")["files"])
    assert api.commit_all()["commit_oid"] == head  # type: ignore[index]
    assert in_head(api, blob) and api.get("git/changes")["files"] == []


def test_a_shared_content_file_is_not_captured_again(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    first, second = upload(api, image(24)), upload(api, image(24))
    api.commit_all()
    blob = blob_path(api, first)
    assert blob == blob_path(api, second)
    ok(api, token, "edit_documents", request_key=key("shared-delete"), delete_media=[{"asset_id": first}])
    assert (api.repo / blob).exists()  # still used by the other asset
    restored = ok(api, token, "edit_documents", request_key=key("shared"),
                  restore_deleted=[{"kind": "media", "id": first}])
    assert restored["changed_paths"] == [f"assets/meta/{first}.json"]
    assert api.get(f"assets/{first}")["file_status"] == "available"


def test_moved_blocks_committed_deletions_and_existing_ids_are_refused(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    source_id, _, [moved] = media_document(api, [upload(api, image(25))], "출발 문서")
    target_id, target_block, _ = media_document(api, [], "도착 문서")
    api.commit_all()
    ok(api, token, "edit_documents", request_key=key("move-delete"), documents=[
        {"document_id": source_id, "expected_digest": read_document(api, token, source_id)[1],
         "operations": [{"op": "delete_document"}]},
        {"document_id": target_id, "expected_digest": read_document(api, token, target_id)[1], "operations": [
            {"op": "move_blocks", "source_document_id": source_id, "block_ids": [moved], "after_block_id": target_block}]}])
    before = state(api)
    # The moved block now lives in the other document: two copies would share its fixed ID.
    conflict = error(api, token, "edit_documents", request_key=key("conflict"),
                     restore_deleted=[{"kind": "document", "id": source_id}])
    assert (conflict["code"], conflict["status"]) == ("block_conflict", 409)
    assert conflict["details"]["block_ids"] == [moved] and conflict["details"]["documents"] == {moved: target_id}
    # A resource that exists now is not a deleted one.
    exists = error(api, token, "edit_documents", request_key=key("exists"),
                   restore_deleted=[{"kind": "document", "id": target_id}])
    assert exists["code"] == "resource_exists"
    assert state(api) == before

    # A document never committed cannot come back from HEAD; neither can a committed deletion.
    created = ok(api, token, "create_document", request_key=key("fresh"), title="새 문서", blocks=["초안"])
    ok(api, token, "edit_documents", request_key=key("fresh-delete"), documents=[
        {"document_id": created["document_id"], "expected_digest": created["digest"],
         "operations": [{"op": "delete_document"}]}])
    fresh = error(api, token, "edit_documents", request_key=key("fresh-restore"),
                  restore_deleted=[{"kind": "document", "id": created["document_id"]}])
    assert fresh["code"] == "restore_not_pending"
    api.commit_all("문서 정리")
    committed = error(api, token, "edit_documents", request_key=key("committed"),
                      restore_deleted=[{"kind": "document", "id": source_id}])
    assert committed["code"] == "restore_not_pending"


def test_restore_is_write_scope_only_and_used_alone(local_api: WorkspaceAPI) -> None:  # noqa: F811
    from gdp.planning import CATALOG

    api = local_api
    asset_id = upload(api, image(26))
    api.commit_all()
    api.post("deletions", {"request_id": "req_" + "6" * 26, "assets": [{"asset_id": asset_id}]})
    before = state(api)
    item = {"kind": "media", "id": asset_id}
    read_token = issue(api, "read")["token"]
    refused = rpc(api, read_token, "tools/call", name="edit_documents",
                  arguments={"project_id": api.project_id, "request_key": key("read"), "restore_deleted": [item]})
    assert refused.status_code == 403
    write_token = issue(api, "write")["token"]
    mixed, failed = call(api, write_token, "edit_documents", request_key=key("mixed"), restore_deleted=[item],
                         delete_media=[{"asset_id": asset_id}])
    assert failed and mixed["error"]["code"] == "invalid_request"
    mismatch = error(api, write_token, "edit_documents", request_key=key("server"), expected_server="gamedocpro-other",
                     restore_deleted=[item])
    assert mismatch["code"] == "environment_mismatch"
    assert state(api) == before
    model, description = CATALOG["edit_documents"]
    assert "되살리기도 사용자가 명시적으로 요청한 경우에만" in description
    assert "명시적으로" in model.model_json_schema()["properties"]["restore_deleted"]["description"]
