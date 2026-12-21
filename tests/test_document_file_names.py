"""파일명 맞추기 and the files named by the rule before ADR 0126, over real temporary Git projects.

Renaming is one ordinary uncommitted save: bytes, fixed IDs, history and recent times stay. Files
named ``<document ID>.md`` keep working everywhere until the user renames them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import test_document_import_service
from document_files import document_file, document_relative
from gdp import document_file_names
from gdp.contracts import new_id
from gdp.project_config import ProjectError
from test_mutation import engine as engine
from test_planning_commit import server
from test_planning_documents import error, ok, read_document
from test_planning_local import issue, rpc
from test_planning_local import local_api as local_api
from test_planning_write import key as request_key
from test_workspace_api import WorkspaceAPI, change_set, git

pytestmark = pytest.mark.integration
imports: Any = test_document_import_service  # its helpers are untyped


def key(label: str) -> str:
    return request_key("file-names-" + label)


def create(api: WorkspaceAPI, title: str, body: str = "본문 100\n", module: str = "combat") -> tuple[str, str]:
    document_id, block_id = api.ids("doc", "blk")
    api.apply(change_set({"op": "create_document", "metadata": {
        "format_version": 1, "id": document_id, "title": title, "module": module, "status": "draft",
        "summary": "", "tags": [], "aliases": [], "related_ids": []},
        "blocks": [{"id": block_id, "kind": "gd-block", "body": body}]}))
    return document_id, block_id


def preview(api: WorkspaceAPI, **body: Any) -> dict[str, Any]:
    response = api.post("file-names/preview", body)
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


def request_of(previewed: dict[str, Any]) -> dict[str, Any]:
    return {"request_id": new_id("req"), "scope": previewed["scope"], "style": previewed["style"],
            "documents": [{"document_id": item["document_id"], "expected_digest": item["expected_digest"]}
                          for item in previewed["items"]]}


def align(api: WorkspaceAPI, **body: Any) -> dict[str, Any]:
    response = api.post("file-names", request_of(preview(api, **body)))
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


def id_named(api: WorkspaceAPI, *titles: str) -> list[tuple[str, str]]:
    """Committed documents in files named the way they were before ADR 0126."""
    created = [create(api, title) for title in titles]
    api.commit_all("문서 만들기")
    align(api, style="id")
    api.commit_all("예전 파일명")
    for document_id, _ in created:
        assert document_relative(api.repo, document_id) == f"docs/combat/{document_id}.md"
    return created


def files(api: WorkspaceAPI) -> dict[str, bytes]:
    return {path.relative_to(api.repo).as_posix(): path.read_bytes() for path in sorted((api.repo / "docs").rglob("*.md"))}


def test_a_whole_project_is_renamed_as_one_reviewable_save_and_back(local_api: WorkspaceAPI) -> None:
    api = local_api
    (first, block), (second, _) = id_named(api, "전투 공식", "보스: 1페이즈?")
    recent = {item["id"]: item["modified_at"] for item in api.get("resources/recent?kind=doc")["items"]}
    assert set(recent) == {first, second} and all(recent.values())
    before, head = files(api), git(api.repo, "rev-parse", "HEAD")
    digests = {value: api.get(f"documents/{value}")["digest"] for value in (first, second)}

    planned = preview(api)
    assert planned["blockers"] == [] and planned["skipped"] == [] and planned["total"] == 2
    targets = {item["document_id"]: item["to_path"] for item in planned["items"]}
    assert targets == {first: f"docs/combat/전투 공식--{first[4:12]}.md", second: f"docs/combat/보스 1페이즈--{second[4:12]}.md"}
    assert files(api) == before and api.get("git/changes")["files"] == []  # previewing writes nothing

    request, replay_key = request_of(planned), new_id("req")
    saved = api.post("file-names", request, key=replay_key)
    assert saved.status_code == 200, saved.text
    assert (saved.json()["saved"], saved.json()["committed"]) == (True, False)
    assert saved.json()["document_ids"] == [item["document_id"] for item in planned["items"]]
    assert api.post("file-names", request, key=replay_key).json() == saved.json()
    assert sorted(files(api).values()) == sorted(before.values()) and set(files(api)) == set(targets.values())
    assert git(api.repo, "rev-parse", "HEAD") == head
    assert {value: api.get(f"documents/{value}")["digest"] for value in (first, second)} == digests

    # Both paths of one document name the same resource, and the diff compares with the old file.
    changes = {item["path"]: item for item in api.get("git/changes")["files"]}
    old = f"docs/combat/{first}.md"
    assert len(changes) == 4
    assert (changes[targets[first]]["change"], changes[targets[first]]["renamed_from"]) == ("added", old)
    assert (changes[old]["change"], changes[old]["renamed_from"], changes[old]["restorable"]) == ("deleted", None, None)
    assert changes[old]["resource"]["id"] == changes[targets[first]]["resource"]["id"] == first
    diff = api.client.get(api.path("git/changes/diff"), params={"path": targets[first]}, headers=api.headers()).json()
    assert diff["renamed_from"] == old and diff["hunks"] == []

    api.commit_all("파일명 정리")
    assert api.get("git/changes")["files"] == [] and preview(api)["items"] == []
    # The rename is not a change of the document: its recent time and block history stay.
    assert {item["id"]: item["modified_at"] for item in api.get("resources/recent?kind=doc")["items"]} == recent
    history = api.get(f"documents/{first}/history")
    latest = history["items"][0]
    assert (latest["path_changed"], latest["source_changed"]) == (True, False)
    detail = api.get(f"documents/{first}/history/{latest['commit']['commit_oid']}?head_oid={history['head_oid']}")
    assert detail["block_changes"] == [] and detail["after"]["blocks"][0]["block_id"] == block
    assert len(history["items"]) == 3  # created, renamed to the ID name, renamed back

    # Undo before a commit: the files equal HEAD's names again.
    align(api, style="id")
    assert files(api) == before


def test_the_project_run_refuses_unfinished_changes_but_one_document_can_go(local_api: WorkspaceAPI) -> None:
    api = local_api
    (first, block), (second, _) = id_named(api, "전투 공식", "보스 규칙")
    planned = preview(api)
    document = api.get(f"documents/{first}")
    edited = api.client.patch(api.path(f"documents/{first}/metadata"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": document["digest"], "patch": {"title": "새 전투 공식"}})
    assert edited.status_code == 200, edited.text
    # Editing the title alone never renames the file.
    assert document_relative(api.repo, first) == f"docs/combat/{first}.md"
    before = files(api)
    assert [item["code"] for item in preview(api)["blockers"]] == ["uncommitted_changes"]
    refused = api.post("file-names", request_of(preview(api)))
    assert refused.status_code == 409 and refused.json()["detail"]["code"] == "file_names_blocked"
    stale = api.post("file-names", {**request_of(planned), "scope": "documents"})
    assert stale.status_code == 412 and files(api) == before

    align(api, document_ids=[first])
    renamed = f"docs/combat/새 전투 공식--{first[4:12]}.md"
    assert document_relative(api.repo, first) == renamed
    # One document with a new title and a new file name is one change whose diff shows the title.
    change = next(item for item in api.get("git/changes")["files"] if item["path"] == renamed)
    assert change["renamed_from"] == f"docs/combat/{first}.md"
    diff = api.client.get(api.path("git/changes/diff"), params={"path": renamed}, headers=api.headers()).json()
    lines = [line["text"] for hunk in diff["hunks"] for line in hunk["lines"] if line["kind"] != "context"]
    assert lines == ["title: 전투 공식", "title: 새 전투 공식"]
    unchanged = api.post("file-names", request_of({**preview(api, document_ids=[first]), "items": [
        {"document_id": first, "expected_digest": api.get(f"documents/{first}")["digest"]}]}))
    assert unchanged.status_code == 409 and unchanged.json()["detail"]["code"] == "no_change"
    del block, second


def test_external_edits_block_and_path_links_keep_their_target(local_api: WorkspaceAPI) -> None:
    api = local_api
    [(target, _), (linker, _)] = id_named(api, "링크 대상", "링크 문서")
    path = document_file(api.repo, linker)
    path.write_text(path.read_text().replace("본문 100", f"[대상]({target}.md)"))
    assert "external_changes" in [item["code"] for item in preview(api)["blockers"]]
    git(api.repo, "add", "--", document_relative(api.repo, linker))
    git(api.repo, "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "링크")
    planned = preview(api)
    assert [item["document_id"] for item in planned["items"]] == [linker]
    [skipped] = planned["skipped"]
    assert (skipped["document_id"], skipped["reason"], skipped["linking_document_ids"]) == (target, "relative_links", [linker])

    token = issue(api, "write")["token"]
    refused = error(api, token, "edit_documents", request_key=key("linked"), documents=[
        {"document_id": target, "expected_digest": read_document(api, token, target)[1],
         "operations": [{"op": "sync_file_name"}]}])
    assert (refused["code"], refused["status"]) == ("relative_links", 409)
    assert refused["details"]["linking_document_ids"] == [linker]
    assert document_relative(api.repo, target) == f"docs/combat/{target}.md"


def test_mcp_renames_with_dry_run_replay_and_the_commit_preview(local_api: WorkspaceAPI) -> None:
    api = local_api
    [(document_id, _)] = id_named(api, "전투 공식")
    token = issue(api, "write")["token"]
    digest = read_document(api, token, document_id)[1]
    new = f"docs/combat/전투 공식--{document_id[4:12]}.md"
    documents = [{"document_id": document_id, "expected_digest": digest, "operations": [{"op": "sync_file_name"}]}]
    before = files(api)
    checked = ok(api, token, "edit_documents", request_key=key("dry"), dry_run=True, documents=documents)
    assert checked["saved"] is False and checked["documents"][0]["renamed_to"] == new and files(api) == before
    saved = ok(api, token, "edit_documents", request_key=key("save"), documents=documents)
    [entry] = saved["documents"]
    assert (entry["renamed_to"], entry["digest"], entry["changed"]) == (new, digest, True)
    assert sorted(saved["changed_paths"]) == sorted([new, f"docs/combat/{document_id}.md"])
    assert ok(api, token, "edit_documents", request_key=key("save"), documents=documents)["replayed"] is True
    again = ok(api, token, "edit_documents", request_key=key("again"), dry_run=True, documents=documents)
    assert again["documents"][0]["renamed_to"] is None and again["documents"][0]["changed"] is False

    commit = ok(api, token, "commit_working_changes", expected_server=server(), message="파일명 정리")
    assert commit["dry_run"] is True
    summaries = [item for item in commit["documents"] if item["id"] == document_id]
    assert len(commit["documents"]) == len(summaries) == 1
    assert summaries[0]["renamed_from"] == f"docs/combat/{document_id}.md"
    assert (summaries[0]["added_lines"], summaries[0]["removed_lines"]) == (0, 0)

    # The rename is the document's only operation, and a read-only connection cannot run it.
    mixed = error(api, token, "edit_documents", request_key=key("mixed"), documents=[
        {"document_id": document_id, "expected_digest": digest,
         "operations": [{"op": "sync_file_name"}, {"op": "update_metadata", "title": "x"}]}])
    assert mixed["code"] == "invalid_request"
    reading = rpc(api, issue(api, "read")["token"], "tools/call", name="edit_documents", arguments={
        "project_id": api.project_id, "request_key": key("read"), "documents": documents})
    assert reading.status_code == 403


def test_files_with_the_old_name_still_edit_delete_restore_and_move(local_api: WorkspaceAPI) -> None:
    api = local_api
    [(document_id, block)] = id_named(api, "전투 공식")
    token = issue(api, "write")["token"]
    old = f"docs/combat/{document_id}.md"
    original = (api.repo / old).read_bytes()
    edited = ok(api, token, "edit_document", request_key=key("edit"), document_id=document_id,
                expected_digest=read_document(api, token, document_id)[1],
                operations=[{"op": "replace_block", "block_id": block, "body": "본문 120"}])
    assert edited["changed_paths"] == [old]
    api.commit_all("본문 수정")
    committed = (api.repo / old).read_bytes()
    assert committed != original
    digest = read_document(api, token, document_id)[1]
    removed = ok(api, token, "edit_documents", request_key=key("delete"), documents=[
        {"document_id": document_id, "expected_digest": digest, "operations": [{"op": "delete_document"}]}])
    assert removed["deleted"][0]["in_head"] is True and not (api.repo / old).exists()
    ok(api, token, "edit_documents", request_key=key("restore"), restore_deleted=[{"kind": "document", "id": document_id}])
    assert (api.repo / old).read_bytes() == committed
    api.commit_all("되살림 정리")
    moved = api.client.patch(api.path(f"documents/{document_id}/module"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": digest, "module": "growth"})
    assert moved.status_code == 200, moved.text
    assert document_relative(api.repo, document_id) == f"docs/growth/전투 공식--{document_id[4:12]}.md"


def test_a_renamed_document_deletes_restores_and_reverts_its_blocks(local_api: WorkspaceAPI) -> None:
    api = local_api
    document_id, block = create(api, "보스 규칙", "체력 100\n")
    api.commit_all("만들기")
    token = issue(api, "write")["token"]
    path = document_relative(api.repo, document_id)
    assert path == f"docs/combat/보스 규칙--{document_id[4:12]}.md"
    kept = (api.repo / path).read_bytes()
    digest = read_document(api, token, document_id)[1]
    removed = ok(api, token, "edit_documents", request_key=key("readable-delete"), documents=[
        {"document_id": document_id, "expected_digest": digest, "operations": [{"op": "delete_document"}]}])
    assert removed["deleted"][0]["in_head"] is True
    [listed] = api.get("git/changes")["files"]
    assert listed["restorable"] == {"kind": "document", "id": document_id, "title": "보스 규칙"}
    ok(api, token, "edit_documents", request_key=key("readable-restore"), restore_deleted=[{"kind": "document", "id": document_id}])
    assert (api.repo / path).read_bytes() == kept
    api.commit_all("정리")
    # A rename and a body edit in one commit: the edit can still be undone (same document and folder).
    renamed = ok(api, token, "edit_document", request_key=key("readable-edit"), document_id=document_id, expected_digest=digest,
                 operations=[{"op": "replace_block", "block_id": block, "body": "체력 120"},
                             {"op": "update_metadata", "title": "보스 체력 규칙"}])
    align(api, document_ids=[document_id])
    api.commit_all("수치와 이름")
    head = git(api.repo, "rev-parse", "HEAD")
    detail = api.get(f"documents/{document_id}/history/{head}?head_oid={head}")
    assert detail["path_changed"] is True and [item["changes"] for item in detail["block_changes"]] == [["body"]]
    prepared = api.post(f"documents/{document_id}/history-reverts", {
        "request_id": new_id("req"), "head_oid": head, "commit_oid": head, "block_id": block,
        "expected_document_digest": renamed["digest"]})
    assert prepared.status_code == 200, prepared.text
    assert prepared.json().get("status") == "ready", prepared.text
    # The review remembers its path, so a rename in between refuses it instead of writing the old path.
    align(api, document_ids=[document_id], style="id")
    review = prepared.json()
    applied = api.post(f"history-reverts/{review['id']}/apply", {
        "request_id": new_id("req"), "expected_preview_digest": review["preview_digest"]})
    assert applied.status_code == 412, applied.text
    assert document_relative(api.repo, document_id) == f"docs/combat/{document_id}.md"
    assert "체력 120" in document_file(api.repo, document_id).read_text()


def test_an_import_prepared_before_the_new_names_still_applies_to_its_reviewed_path(engine: Any) -> None:
    reviews = imports.service(engine)
    with patch("gdp.document_import_logic.document_path", side_effect=lambda module, document_id, title, paths:
               f"docs/{module}/{document_id}.md"):
        view, _ = imports.prepare(reviews)
    assert view.status == "ready"
    applied = reviews.apply(view.id, imports.decision(view), key="apply")
    assert applied.status == "applied" and applied.receipt is not None and applied.receipt.saved
    assert Path(document_relative(engine.storage.repo, applied.document_id)) == Path(f"docs/imported/{applied.document_id}.md")


def test_an_import_whose_target_was_renamed_meanwhile_is_not_applied(engine: Any) -> None:
    reviews = imports.service(engine)
    raw = engine.storage.read_file("docs/exploration/doc_example.md") + b"\n"
    source = reviews.source_store.save(raw, key="source-replace", request_id="req_replace")
    view, _ = imports.prepare(reviews, source, mode="replace", target_document_id="doc_example")
    assert view.status == "ready", view
    document_file_names.apply(engine, "proj_import", scope="documents", style="title", request_id=new_id("req"), documents=[
        {"document_id": "doc_example", "expected_digest": engine.document("doc_example")["digest"]}],
        idempotency_key="rename-during-review", authorize=lambda: None)
    renamed = document_file(engine.storage.repo, "doc_example")
    before = renamed.read_bytes()
    assert renamed.name != "doc_example.md"
    with pytest.raises(ProjectError) as caught:
        reviews.apply(view.id, imports.decision(view), key="apply")
    assert caught.value.status == 409
    assert document_file(engine.storage.repo, "doc_example") == renamed and renamed.read_bytes() == before
