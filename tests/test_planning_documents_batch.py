"""Several documents in one save, dry runs and block moves through ``edit_documents`` (ADR 0115).

One call is one storage save: any failed check saves nothing, stale documents are all named, an
interrupted local save is finished by the next storage operation, a dry run changes nothing, and
moved blocks keep their fixed IDs and bytes. Real local MCP and Git originals.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from gdp.storage import WorkspaceStorage
from test_planning_documents import call, document_path, error, ok, read_document
from test_planning_local import issue, local_api, rpc  # noqa: F401 - local_api is a fixture
from test_planning_write import key as request_key
from test_workspace_api import WorkspaceAPI, change_set, git

pytestmark = pytest.mark.integration


def key(label: str) -> str:
    return request_key("batch-" + label)


def make(api: WorkspaceAPI, documents: dict[str, list[tuple[str, str]]], module: str = "story") -> None:
    """Committed documents with fixed IDs: {document_id: [(block_id, body)]}."""
    operations = [{"op": "create_document", "metadata": {
        "format_version": 1, "id": document_id, "title": f"제목 {document_id}", "module": module, "status": "draft",
        "summary": "", "tags": [], "aliases": [], "related_ids": []},
        "blocks": [{"id": block_id, "kind": "gd-block", "body": body + "\n"} for block_id, body in blocks]}
        for document_id, blocks in documents.items()]
    api.apply(change_set(*operations))
    api.commit_all()


def ids(api: WorkspaceAPI, *kinds: str) -> list[str]:
    return api.ids(*kinds)


def snapshot(api: WorkspaceAPI) -> tuple[list[tuple[str, bytes]], int]:
    files = sorted((str(path.relative_to(api.repo)), path.read_bytes()) for path in api.repo.glob("docs/*/*.md"))
    return files, api.get("git/status")["pending_count"]


def edit(api: WorkspaceAPI, token: str, label: str, documents: list[dict[str, Any]], **extra: Any) -> tuple[dict[str, Any], bool]:
    return call(api, token, "edit_documents", request_key=key(label), documents=documents, **extra)


def test_one_call_saves_several_documents_as_one_operation_or_nothing(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    first, second, a1, a2, b1 = ids(api, "doc", "doc", "blk", "blk", "blk")
    make(api, {first: [(a1, "## 6. NPC 파라미터 전체 설계"), (a2, "### 6-1. 정체성\n\n이름.")],
               second: [(b1, "## 3-1. 말투 적응 시스템\n\n6-1절 참조.")]})
    _, first_digest = read_document(api, token, first)
    _, second_digest = read_document(api, token, second)
    before = snapshot(api)

    # One failing operation in the second document leaves both documents and the queue untouched.
    failed = error(api, token, "edit_documents", request_key=key("fail"), documents=[
        {"document_id": first, "expected_digest": first_digest, "operations": [{"op": "delete_block", "block_id": a1}]},
        {"document_id": second, "expected_digest": second_digest,
         "operations": [{"op": "replace_block", "block_id": "blk_missing", "body": "x"}]}])
    assert (failed["code"], failed["status"]) == ("target_missing", 404)
    assert snapshot(api) == before

    request = [
        {"document_id": first, "expected_digest": first_digest, "operations": [
            {"op": "delete_block", "block_id": a1},
            {"op": "replace_block", "block_id": a2, "body": "## 정체성\n\n이름."}]},
        {"document_id": second, "expected_digest": second_digest, "operations": [
            {"op": "replace_block", "block_id": b1, "body": "## 말투 적응 시스템\n\n정체성 참조."},
            {"op": "insert_blocks", "after_block_id": b1, "blocks": ["새 문단"]},
            {"op": "update_metadata", "tags": ["정리"]}]}]
    saved, failed_flag = edit(api, token, "save", request)
    assert not failed_flag, saved
    assert (saved["saved"], saved["committed"], saved["synced"], saved["dry_run"]) == (True, False, False, False)
    assert saved["operation_id"] and saved["replayed"] is False
    assert sorted(saved["changed_paths"]) == sorted(str(document_path(api, doc).relative_to(api.repo)) for doc in (first, second))
    one, two = saved["documents"]
    assert (one["deleted_block_ids"], one["replaced_block_ids"]) == ([a1], [a2])
    assert len(two["inserted_block_ids"]) == 1 == two["inserted_block_count"] and two["metadata_updated"] is True
    assert [block["block_id"] for block in two["blocks"]] == [b1, *two["inserted_block_ids"]]
    assert one["digest"] == read_document(api, token, first)[1] and one["previous_digest"] == first_digest
    # One save: both files are pending under the same operation and must be committed together.
    changes = ok(api, token, "list_working_changes")
    assert {tuple(item["operation_ids"]) for item in changes["files"]} == {(saved["operation_id"],)}
    assert all(item["linked_paths"] for item in changes["files"])

    again, _ = edit(api, token, "save", request)
    assert again["replayed"] is True and again["operation_id"] == saved["operation_id"]
    assert again["documents"][1]["inserted_block_ids"] == two["inserted_block_ids"]
    conflict = error(api, token, "edit_documents", request_key=key("save"), documents=[{**request[0], "operations": [
        {"op": "delete_block", "block_id": a2}]}])
    assert conflict["code"] == "idempotency_conflict"


def test_stale_documents_are_all_named_and_nothing_is_overwritten(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    first, second, third, a1, b1, c1 = ids(api, "doc", "doc", "doc", "blk", "blk", "blk")
    make(api, {first: [(a1, "첫 문서")], second: [(b1, "둘째 문서")], third: [(c1, "셋째 문서")]})
    digests = {doc: read_document(api, token, doc)[1] for doc in (first, second, third)}
    for doc, block in ((first, a1), (third, c1)):  # someone else edits two of them first
        ok(api, token, "edit_document", request_key=key("other-" + doc), document_id=doc, expected_digest=digests[doc],
           operations=[{"op": "replace_block", "block_id": block, "body": "다른 사람이 고침"}])
    before = snapshot(api)
    request = [{"document_id": doc, "expected_digest": digests[doc],
                "operations": [{"op": "replace_block", "block_id": block, "body": "일괄 정리"}]}
               for doc, block in ((first, a1), (second, b1), (third, c1))]
    stale = error(api, token, "edit_documents", request_key=key("stale"), documents=request)
    assert (stale["code"], stale["status"]) == ("stale_digest", 412)
    assert stale["details"]["stale_document_ids"] == [first, third]
    assert snapshot(api) == before
    text, _ = read_document(api, token, first)
    assert "다른 사람이 고침" in text
    fresh = [{**item, "expected_digest": read_document(api, token, item["document_id"])[1]} for item in request]
    retried, failed = edit(api, token, "stale-retry", fresh)
    assert not failed, retried


def test_a_dry_run_checks_like_a_save_and_changes_nothing(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    first, a1, a2 = ids(api, "doc", "blk", "blk")
    make(api, {first: [(a1, "## 1. 개요"), (a2, "본문")]})
    _, digest = read_document(api, token, first)
    request = [{"document_id": first, "expected_digest": digest, "operations": [
        {"op": "replace_block", "block_id": a1, "body": "## 개요"},
        {"op": "insert_blocks", "after_block_id": a2, "blocks": ["새 문단 하나", "새 문단 둘"]}]}]
    registry = (api.settings.default_parent, sorted(path.name for path in api.repo.parent.rglob("*") if path.is_file()))
    before = snapshot(api), git(api.repo, "rev-parse", "HEAD"), registry
    planned, failed = edit(api, token, "dry", request, dry_run=True, include_diff=True)
    assert not failed, planned
    assert (planned["dry_run"], planned["saved"], planned["operation_id"]) == (True, False, None)
    [entry] = planned["documents"]
    assert entry["inserted_block_ids"] == [] and entry["inserted_block_count"] == 2
    assert entry["changed"] is True and entry["digest"] is None  # new blocks get their IDs only when saved
    [diff] = planned["diffs"]
    assert "-## 1. 개요" in diff["diff"] and "+## 개요" in diff["diff"]
    assert (snapshot(api), git(api.repo, "rev-parse", "HEAD"),
            (api.settings.default_parent, sorted(path.name for path in api.repo.parent.rglob("*") if path.is_file()))) == before
    # A dry run is not a review: the same key then saves, and checks again.
    saved, failed = edit(api, token, "dry", request)
    assert not failed and saved["saved"] is True and saved["documents"][0]["inserted_block_count"] == 2
    _, edited = read_document(api, token, first)
    replace_only = [{"document_id": first, "expected_digest": edited, "operations": [
        {"op": "replace_block", "block_id": a2, "body": "본문 수정"}]}]
    planned_only, _ = edit(api, token, "dry-replace", replace_only, dry_run=True)
    saved_only, _ = edit(api, token, "dry-replace", replace_only)
    assert planned_only["documents"][0]["digest"] == saved_only["documents"][0]["digest"]  # no new IDs: same bytes
    refused = error(api, token, "edit_documents", request_key=key("dry-stale"), documents=replace_only, dry_run=True)
    assert refused["code"] == "stale_digest"


def test_moved_blocks_keep_ids_bytes_and_references(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    overview, story, linker, o1, o2, o3, s1, l1 = ids(api, "doc", "doc", "doc", "blk", "blk", "blk", "blk", "blk")
    make(api, {overview: [(o1, "## 개요"), (o2, "## 주인공\n\n- 나이: 17\n- 무기: 창"), (o3, "| 막 | 내용 |\n|---|---|\n| 1막 | 시작 |")],
               story: [(s1, "## 캐릭터")],
               linker: [(l1, f"[주인공](/p/{api.project_id}/docs/{overview}?block={o2}) [막](gd://doc/{overview}#{o3})")]})
    source_path, target_path = document_path(api, overview), document_path(api, story)
    spans = {block: b":::gd-block" + source_path.read_bytes().split(b"\n:::gd-block")[index]
             for index, block in ((2, o2), (3, o3))}
    digests = {doc: read_document(api, token, doc)[1] for doc in (overview, story)}
    block_digests = {block["block_id"]: block["digest"] for block in ok(api, token, "get_document_outline",
                     document_ids=[overview], include_blocks=True)["documents"][0]["blocks"]}

    moved, failed = edit(api, token, "move", [
        {"document_id": story, "expected_digest": digests[story], "operations": [
            {"op": "move_blocks", "source_document_id": overview, "block_ids": [o3, o2], "after_block_id": s1}]},
        {"document_id": overview, "expected_digest": digests[overview], "operations": []}])
    assert not failed, moved
    target, source = moved["documents"]
    assert target["moved_in_block_ids"] == [o3, o2] and source["moved_out_block_ids"] == [o3, o2]
    outline = ok(api, token, "get_document_outline", document_ids=[overview, story], include_blocks=True)["documents"]
    assert [block["block_id"] for block in outline[0]["blocks"]] == [o1]
    assert [block["block_id"] for block in outline[1]["blocks"]] == [s1, o2, o3]  # the source order
    assert {block["block_id"]: block["digest"] for block in outline[1]["blocks"] if block["block_id"] != s1} == {
        o2: block_digests[o2], o3: block_digests[o3]}
    for span in spans.values():
        assert span in target_path.read_bytes() and span not in source_path.read_bytes()
    assert b"\n\n\n" not in source_path.read_bytes()  # no stray blank line where the blocks were
    # Old-document links still reach the blocks (moved) and are reported, not rewritten.
    assert {(item["resource_id"], item["block_id"], item["target_block_id"], item["written_document_id"])
            for item in moved["stale_block_links"]} == {(linker, l1, o2, overview), (linker, l1, o3, overview)}
    assert moved["references_complete"] is True
    found = ok(api, token, "find_references", target={"target_kind": "block", "resource_id": story, "block_id": o2})
    assert [item["target_state"] for item in found["items"]] == ["moved"]
    assert f"?block={o2}" in read_document(api, token, linker)[0]

    # Reorder within one document; moving a block twice or into itself is refused.
    _, story_digest = read_document(api, token, story)
    reordered, failed = edit(api, token, "reorder", [{"document_id": story, "expected_digest": story_digest, "operations": [
        {"op": "move_blocks", "source_document_id": story, "block_ids": [s1], "after_block_id": o3}]}])
    assert not failed, reordered
    assert [block["block_id"] for block in ok(api, token, "get_document_outline", document_ids=[story],
                                              include_blocks=True)["documents"][0]["blocks"]] == [o2, o3, s1]
    refused = error(api, token, "edit_documents", request_key=key("self"), documents=[{
        "document_id": story, "expected_digest": reordered["documents"][0]["digest"], "operations": [
            {"op": "move_blocks", "source_document_id": story, "block_ids": [o2], "after_block_id": o2}]}])
    assert refused["code"] == "invalid_request"


def test_media_and_unsupported_blocks_move_and_relative_links_block_cross_module_moves(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    source, target, s1, t1 = ids(api, "doc", "doc", "blk", "blk")
    make(api, {source: [(s1, "[상대](../other/doc_x.md)")]}, module="lore")
    make(api, {target: [(t1, "도착")]}, module="story")
    path = document_path(api, source)
    raw = ":::gd-callout{#blk_rawnote}\n알 수 없는 블록\n:::\n"
    path.write_bytes(path.read_bytes() + b"\n" + raw.encode())
    git(api.repo, "add", str(path))
    git(api.repo, "-c", "user.name=Tester", "-c", "user.email=tester@example.test", "commit", "-q", "-m", "외부 원문")
    digests = {doc: read_document(api, token, doc)[1] for doc in (source, target)}

    relative = error(api, token, "edit_documents", request_key=key("relative"), documents=[
        {"document_id": target, "expected_digest": digests[target], "operations": [
            {"op": "move_blocks", "source_document_id": source, "block_ids": [s1], "after_block_id": t1}]},
        {"document_id": source, "expected_digest": digests[source]}])
    assert (relative["code"], relative["details"]["links"]) == ("relative_links", ["../other/doc_x.md"])
    # The outside commit above leaves the store to reconcile before it saves again, so the move is planned only.
    moved, failed = edit(api, token, "raw", [
        {"document_id": target, "expected_digest": digests[target], "operations": [
            {"op": "move_blocks", "source_document_id": source, "block_ids": ["blk_rawnote"], "after_block_id": None}]},
        {"document_id": source, "expected_digest": digests[source]}], dry_run=True, include_diff=True)
    assert not failed, moved
    assert moved["documents"][0]["moved_in_block_ids"] == ["blk_rawnote"]
    diffs = {item["path"]: item["diff"] for item in moved["diffs"]}
    assert "+:::gd-callout{#blk_rawnote}" in diffs[str(document_path(api, target).relative_to(api.repo))]
    assert "-:::gd-callout{#blk_rawnote}" in diffs[str(path.relative_to(api.repo))]


def test_deletes_are_judged_across_the_whole_call(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    first, second, third, a1, b1, c1 = ids(api, "doc", "doc", "doc", "blk", "blk", "blk")
    link = f"[근거](gd://doc/{first}#{a1})"
    make(api, {first: [(a1, "삭제할 문단")], second: [(b1, link)], third: [(c1, link)]})
    digests = {doc: read_document(api, token, doc)[1] for doc in (first, second, third)}
    delete = {"document_id": first, "expected_digest": digests[first], "operations": [{"op": "delete_block", "block_id": a1}]}
    fix_second = {"document_id": second, "expected_digest": digests[second], "operations": [
        {"op": "replace_block", "block_id": b1, "body": "근거 없음"}]}
    refused = error(api, token, "edit_documents", request_key=key("refs"), documents=[delete, fix_second])
    assert refused["code"] == "block_referenced"
    assert [item["resource_id"] for item in refused["details"]["references"]] == [third]
    fix_third = {"document_id": third, "expected_digest": digests[third], "operations": [
        {"op": "replace_block", "block_id": c1, "body": "근거 없음"}]}
    allowed, failed = edit(api, token, "refs-fixed", [delete, fix_second, fix_third])
    assert not failed, allowed
    assert allowed["documents"][0]["deleted_block_ids"] == [a1]


def test_an_interrupted_local_save_is_finished_by_the_next_storage_operation(
    local_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    api = local_api
    token = issue(api, "write")["token"]
    first, second, a1, b1 = ids(api, "doc", "doc", "blk", "blk")
    make(api, {first: [(a1, "첫 문서")], second: [(b1, "둘째 문서")]})
    digests = {doc: read_document(api, token, doc)[1] for doc in (first, second)}
    request = [{"document_id": doc, "expected_digest": digests[doc],
                "operations": [{"op": "replace_block", "block_id": block, "body": "새 내용"}]}
               for doc, block in ((first, a1), (second, b1))]
    original = WorkspaceStorage._replace_file
    written: list[str] = []

    def interrupted(self: WorkspaceStorage, path: str, content: Any) -> None:
        if written:
            raise OSError("interrupted after the first file")
        written.append(path)
        original(self, path, content)

    monkeypatch.setattr(WorkspaceStorage, "_replace_file", interrupted)
    response = rpc(api, token, "tools/call", name="edit_documents", arguments={
        "project_id": api.project_id, "request_key": key("crash"), "documents": request})
    assert response.status_code == 503 and response.json()["detail"]["code"] == "storage_unavailable"
    monkeypatch.setattr(WorkspaceStorage, "_replace_file", original)
    paths = {doc: document_path(api, doc) for doc in (first, second)}
    assert sum(b"\xec\x83\x88 \xeb\x82\xb4\xec\x9a\xa9" in paths[doc].read_bytes() for doc in paths) == 1  # one written

    # The next storage operation finishes the admitted save; the retry replays its receipt.
    status = api.get("git/status")
    assert status["pending_count"] == 1
    assert all("새 내용" in paths[doc].read_text() for doc in paths)
    retried, failed = edit(api, token, "crash", request)
    assert not failed and retried["replayed"] is True
    assert len({tuple(item["operation_ids"]) for item in ok(api, token, "list_working_changes")["files"]}) == 1


def test_batch_limits_and_scope(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    reader = issue(api, "read")["token"]
    writer = issue(api, "write")["token"]
    names = {tool["name"] for tool in rpc(api, reader, "tools/list").json()["result"]["tools"]}
    assert "edit_documents" not in names
    first, a1 = ids(api, "doc", "blk")
    make(api, {first: [(a1, "문단")]})
    _, digest = read_document(api, writer, first)
    entry = {"document_id": first, "expected_digest": digest}
    for documents in ([entry],  # empty operations outside a move source
                      [{**entry, "operations": [{"op": "delete_block", "block_id": a1}]}, {**entry, "operations": []}],
                      [{**entry, "operations": [{"op": "delete_block", "block_id": a1},
                                                {"op": "replace_block", "block_id": a1, "body": "x"}]}],
                      [{**entry, "operations": [{"op": "move_blocks", "source_document_id": "doc_elsewhere",
                                                 "block_ids": [a1], "after_block_id": None}]}]):
        assert error(api, writer, "edit_documents", request_key=key("limits"), documents=documents)["code"] == "invalid_request"
    mismatch = error(api, writer, "edit_documents", request_key=key("env"), expected_server="gamedocpro-other",
                     documents=[{**entry, "operations": [{"op": "delete_block", "block_id": a1}]}])
    assert mismatch["code"] == "environment_mismatch"
    assert Path(document_path(api, first)).read_text().count(a1) == 1


def test_a_link_written_in_the_same_call_to_a_moved_block_is_reported(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    source, target, other, s1, t1, x1 = ids(api, "doc", "doc", "doc", "blk", "blk", "blk")
    make(api, {source: [(s1, "옮길 문단")], target: [(t1, "도착")], other: [(x1, "링크 없음")]})
    digests = {doc: read_document(api, token, doc)[1] for doc in (source, target, other)}
    moved, failed = edit(api, token, "same-call-link", [
        {"document_id": target, "expected_digest": digests[target], "operations": [
            {"op": "move_blocks", "source_document_id": source, "block_ids": [s1], "after_block_id": t1}]},
        {"document_id": source, "expected_digest": digests[source]},
        {"document_id": other, "expected_digest": digests[other], "operations": [
            {"op": "replace_block", "block_id": x1, "body": f"[옛 링크](gd://doc/{source}#{s1}) [새 링크](gd://doc/{target}#{s1})"}]}])
    assert not failed, moved
    assert [(item["resource_id"], item["block_id"], item["written_document_id"]) for item in moved["stale_block_links"]] == [
        (other, x1, source)]
