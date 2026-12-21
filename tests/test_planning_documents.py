"""External AI direct document edits and the uncommitted changes read (ADR 0111 C).

``create_document``/``edit_document`` save through the common Mutation Engine planner as ordinary
uncommitted work; ``list_working_changes`` reads the same facts as ``GET /git/changes`` through
the external MCP. Real local app, Git originals.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from document_files import document_file, document_files
from gdp.codec import parse_document
from gdp.planning import CATALOG, TOOL_INFO, WRITE_TOOLS
from test_planning_local import issue, local_api, rpc  # noqa: F401 - local_api is a fixture
from test_planning_write import key as request_key
from test_workspace_api import WorkspaceAPI, change_set, create_sheet, git

pytestmark = pytest.mark.integration


def key(label: str) -> str:
    return request_key("doc-" + label)


def call(api: WorkspaceAPI, token: str, name: str, **arguments: Any) -> tuple[dict[str, Any], bool]:
    response = rpc(api, token, "tools/call", name=name, arguments={"project_id": api.project_id, **arguments})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result["structuredContent"], bool(result["isError"])


def ok(api: WorkspaceAPI, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    value, failed = call(api, token, name, **arguments)
    assert not failed, value
    return value


def error(api: WorkspaceAPI, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    value, failed = call(api, token, name, **arguments)
    assert failed, value
    detail: dict[str, Any] = value["error"]
    return detail


def head(api: WorkspaceAPI) -> str:
    return git(api.repo, "rev-parse", "HEAD")


def document_path(api: WorkspaceAPI, document_id: str) -> Path:
    return document_file(api.repo, document_id)


def read_document(api: WorkspaceAPI, token: str, document_id: str) -> tuple[str, str]:
    read = ok(api, token, "read_source", targets=[{"resource_id": document_id}])
    [source] = read["sources"]
    return source["text"], source["reference"]["digest"]


def test_create_document_saves_an_uncommitted_document_readable_through_read_source(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    before = head(api)
    created = ok(api, token, "create_document", request_key=key("create"), title="숲 입구 규칙",
                 module="exploration", summary="외부 AI가 만든 문서", tags=["숲", "입구"],
                 blocks=["숲 입구는 달빛이 비친다.\n", "예외: 비 오는 날은 닫힌다."])
    document_id = created["document_id"]
    assert document_id.startswith("doc_") and len(created["blocks"]) == 2
    assert (created["saved"], created["committed"], created["synced"], created["replayed"]) == (True, False, False, False)
    assert created["link"].endswith(f"/p/{api.project_id}/docs/{document_id}")
    path = document_path(api, document_id)
    assert path.parent.name == "exploration" and created["changed_paths"] == [
        f"docs/exploration/숲 입구 규칙--{document_id[4:12]}.md"]
    parsed = parse_document(path.read_bytes())
    assert parsed.metadata["status"] == "draft" and parsed.metadata["tags"] == ["숲", "입구"]
    assert [block.id for block in parsed.blocks if block.id] == [item["block_id"] for item in created["blocks"]]
    assert created["digest"] == parsed.digest

    text, digest = read_document(api, token, document_id)
    assert digest == created["digest"] and "예외: 비 오는 날은 닫힌다." in text
    # Saved, not committed: no new commit, pending in the web's status and the shared read.
    assert head(api) == before
    status = api.get("git/status")
    assert status["pending_count"] == 1 and status["committed"] is False
    listed = ok(api, token, "list_working_changes", include_diff_for=created["changed_paths"])
    [changed] = listed["files"]
    assert changed["path"] == created["changed_paths"][0] and changed["change"] == "added"
    assert changed["resource"] == {"id": document_id, "kind": "doc", "title": "숲 입구 규칙"}
    assert listed["head"] == before and listed["coverage"]["partial"] is False
    [diff] = listed["diffs"]
    assert any(line["text"] == "숲 입구는 달빛이 비친다." for hunk in diff["hunks"] for line in hunk["lines"])
    web = api.get("git/changes")
    assert {key: value for key, value in listed.items() if key not in {"project_id", "diffs", "coverage"}} == web

    # A retry with the same key returns the same document without a second save.
    again = ok(api, token, "create_document", request_key=key("create"), title="숲 입구 규칙",
               module="exploration", summary="외부 AI가 만든 문서", tags=["숲", "입구"],
               blocks=["숲 입구는 달빛이 비친다.\n", "예외: 비 오는 날은 닫힌다."])
    assert again["replayed"] is True
    assert {k: v for k, v in again.items() if k != "replayed"} == {k: v for k, v in created.items() if k != "replayed"}
    assert len(document_files(api.repo)) == 1 and api.get("git/status")["pending_count"] == 1
    conflict = error(api, token, "create_document", request_key=key("create"), title="다른 제목",
                     module="exploration", blocks=["다른 본문"])
    assert conflict["code"] == "idempotency_conflict" and conflict["status"] == 409

    # Invalid bodies and inputs are refused before any save.
    bad = error(api, token, "create_document", request_key=key("bad-body"), title="잘못된 본문",
                blocks=["정상 문단", ":::gd-block{#blk_forged}\n주입\n:::"])
    assert bad["code"] == "invalid_block_body" and bad["details"]["block_index"] == 1
    assert bad["details"]["rule"] == "directive"
    invalid_inputs: list[dict[str, Any]] = [{"title": ""}, {"title": "줄\n바꿈"}, {"blocks": []}, {"status": "approved"},
                                            {"tags": ["a", "a"]}, {"module": "../up"}]
    for invalid in invalid_inputs:
        arguments: dict[str, Any] = {"request_key": key("invalid"), "title": "제목", "blocks": ["본문"], **invalid}
        assert error(api, token, "create_document", **arguments)["code"] == "invalid_request", invalid
    assert api.get("git/status")["pending_count"] == 1

    # The user commits the file on the changes screen; nothing else did.
    committed = api.post("git/commit", {"paths": created["changed_paths"], "message": "AI 문서 확인",
                                        "expected_generation": listed["generation"]})
    assert committed.status_code == 200, committed.text
    assert git(api.repo, "log", "-1", "--format=%s") == "AI 문서 확인"
    assert ok(api, token, "list_working_changes")["files"] == []


def test_edit_document_applies_ordered_operations_atomically_and_keeps_fixed_ids(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    sheet_id = create_sheet(api)[0]
    document_id, first, second, embed = api.ids("doc", "blk", "blk", "blk")
    api.apply(change_set({"op": "create_document", "metadata": {
        "format_version": 1, "id": document_id, "title": "전투 규칙", "module": "combat", "status": "draft",
        "summary": "편집 시험", "tags": ["전투"], "aliases": [], "related_ids": []}, "blocks": [
        {"id": first, "kind": "gd-block", "body": "체력 100, 보스 제외.\n"},
        {"id": embed, "kind": "gd-sheet", "body": "", "attrs": {"sheet": sheet_id}},
        {"id": second, "kind": "gd-block", "body": "예외: 보스 체력은 유지한다.\n"},
    ]}))
    api.commit_all()
    before = head(api)
    path = document_path(api, document_id)
    original = parse_document(path.read_bytes())
    embed_bytes = original.source[original.blocks[[b.id for b in original.blocks].index(embed)].start:
                                  original.blocks[[b.id for b in original.blocks].index(embed)].end]
    _, digest = read_document(api, token, document_id)

    edited = ok(api, token, "edit_document", request_key=key("edit"), document_id=document_id, expected_digest=digest,
                operations=[
                    {"op": "replace_block", "block_id": first, "body": "체력 120, 보스 제외.\n"},
                    {"op": "insert_blocks", "after_block_id": first, "blocks": ["새 규칙 하나", "새 규칙 둘"]},
                    {"op": "insert_blocks", "after_block_id": None, "blocks": ["맨 앞 요약"]},
                    {"op": "delete_block", "block_id": second},
                    {"op": "update_metadata", "title": "전투 규칙 개정", "tags": ["전투", "개정"], "status": "review"},
                ])
    assert (edited["saved"], edited["committed"], edited["replayed"]) == (True, False, False)
    assert edited["previous_digest"] == digest and edited["digest"] != digest
    assert edited["replaced_block_ids"] == [first] and edited["deleted_block_ids"] == [second]
    assert len(edited["inserted_block_ids"]) == 3 and edited["metadata_updated"] is True
    after = parse_document(path.read_bytes())
    assert after.digest == edited["digest"] and not after.diagnostics
    order = [block.id for block in after.blocks if block.id]
    top, one, two = edited["inserted_block_ids"][2], edited["inserted_block_ids"][0], edited["inserted_block_ids"][1]
    assert order == [top, first, one, two, embed] == [item["block_id"] for item in edited["blocks"]]
    bodies = {block.id: block.body for block in after.blocks if block.id}
    assert bodies[first] == "체력 120, 보스 제외.\n" and bodies[one] == "새 규칙 하나\n" and bodies[top] == "맨 앞 요약\n"
    assert embed_bytes in after.source  # the sheet embed keeps its exact bytes
    assert after.metadata["title"] == "전투 규칙 개정" and after.metadata["status"] == "review"
    assert after.metadata["tags"] == ["전투", "개정"] and after.metadata["summary"] == "편집 시험"
    assert head(api) == before and api.get("git/status")["pending_count"] == 1
    [changed] = ok(api, token, "list_working_changes")["files"]
    assert changed["change"] == "modified" and changed["resource"]["id"] == document_id

    # The same key and input is a retry: the same result, applied once.
    retried = ok(api, token, "edit_document", request_key=key("edit"), document_id=document_id, expected_digest=digest,
                 operations=[
                     {"op": "replace_block", "block_id": first, "body": "체력 120, 보스 제외.\n"},
                     {"op": "insert_blocks", "after_block_id": first, "blocks": ["새 규칙 하나", "새 규칙 둘"]},
                     {"op": "insert_blocks", "after_block_id": None, "blocks": ["맨 앞 요약"]},
                     {"op": "delete_block", "block_id": second},
                     {"op": "update_metadata", "title": "전투 규칙 개정", "tags": ["전투", "개정"], "status": "review"},
                 ])
    assert retried["replayed"] is True
    assert {k: v for k, v in retried.items() if k != "replayed"} == {k: v for k, v in edited.items() if k != "replayed"}
    assert path.read_bytes() == after.source and api.get("git/status")["pending_count"] == 1

    # The old digest is stale now: the AI must read again. Nothing is written.
    stale = error(api, token, "edit_document", request_key=key("stale"), document_id=document_id,
                  expected_digest=digest, operations=[{"op": "replace_block", "block_id": first, "body": "x"}])
    assert (stale["code"], stale["status"]) == ("stale_digest", 412)
    current = edited["digest"]
    # Embeds and unknown blocks are not text: refused, nothing saved.
    embedded = error(api, token, "edit_document", request_key=key("embed"), document_id=document_id,
                     expected_digest=current, operations=[
                         {"op": "replace_block", "block_id": first, "body": "바뀌면 안 됨"},
                         {"op": "replace_block", "block_id": embed, "body": "시트 본문"}])
    assert (embedded["code"], embedded["status"], embedded["details"]["block_id"]) == ("non_text_block", 409, embed)
    missing = error(api, token, "edit_document", request_key=key("missing"), document_id=document_id,
                    expected_digest=current, operations=[{"op": "delete_block", "block_id": "blk_not_here"}])
    assert (missing["code"], missing["status"]) == ("target_missing", 404)
    wrong_block = error(api, token, "edit_document", request_key=key("block-digest"), document_id=document_id,
                        expected_digest=current, operations=[
                            {"op": "replace_block", "block_id": first, "body": "x", "expected_block_digest": "0" * 64}])
    assert wrong_block["code"] == "stale_digest"
    injected = error(api, token, "edit_document", request_key=key("inject"), document_id=document_id,
                     expected_digest=current, operations=[{"op": "insert_blocks", "after_block_id": first,
                                                           "blocks": [":::\n탈출"]}])
    assert injected["code"] == "invalid_block_body" and injected["details"]["operation_index"] == 0
    transition = error(api, token, "edit_document", request_key=key("status"), document_id=document_id,
                       expected_digest=current, operations=[{"op": "update_metadata", "status": "idea"}])
    assert (transition["code"], transition["status"]) == ("status_transition", 409)
    for invalid in ([], [{"op": "replace_block", "block_id": first, "body": "a"},
                         {"op": "delete_block", "block_id": first}],
                    [{"op": "update_metadata"}], [{"op": "rename", "block_id": first}]):
        assert error(api, token, "edit_document", request_key=key("invalid"), document_id=document_id,
                     expected_digest=current, operations=invalid)["code"] == "invalid_request"
    assert path.read_bytes() == after.source and api.get("git/status")["pending_count"] == 1

    # Deleting an embed is an explicit operation; its sheet stays.
    removed = ok(api, token, "edit_document", request_key=key("delete-embed"), document_id=document_id,
                 expected_digest=current, operations=[{"op": "delete_block", "block_id": embed}])
    assert embed not in [item["block_id"] for item in removed["blocks"]]
    assert embed_bytes not in path.read_bytes() and next(api.repo.glob(f"sheets/{sheet_id}/schema.json")).exists()
    assert head(api) == before


def test_delete_block_refuses_fixed_id_references_left_outside_the_call(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    first, linking, target, plain, other, other_block = api.ids("doc", "blk", "blk", "blk", "doc", "blk")

    def link(block_id: str) -> str:
        return f"[규칙](/p/{api.project_id}/docs/{first}?block={block_id})"

    def document(document_id: str, title: str, blocks: list[dict[str, Any]]) -> dict[str, Any]:
        return {"op": "create_document", "metadata": {
            "format_version": 1, "id": document_id, "title": title, "module": "combat", "status": "draft",
            "summary": "", "tags": [], "aliases": [], "related_ids": []}, "blocks": blocks}

    api.apply(change_set(
        document(first, "전투 규칙", [
            {"id": linking, "kind": "gd-block", "body": f"위 규칙은 {link(target)} 참고.\n"},
            {"id": target, "kind": "gd-block", "body": f"보스 체력 규칙. 자기 참조 {link(target)}\n"},
            {"id": plain, "kind": "gd-block", "body": "평범한 문단.\n"}]),
        document(other, "보스 목록", [{"id": other_block, "kind": "gd-block", "body": f"근거: {link(target)}\n"}])))
    api.commit_all()
    path = document_path(api, first)
    before = path.read_bytes()
    _, digest = read_document(api, token, first)

    def delete(label: str, operations: list[dict[str, Any]], document_id: str = first,
               expected: str | None = None) -> tuple[dict[str, Any], bool]:
        return call(api, token, "edit_document", request_key=key(label), document_id=document_id,
                    expected_digest=expected or digest, operations=operations)

    # Another block of the same document and another document still point at the block; its self link does not count.
    refused, failed = delete("ref-refused", [{"op": "delete_block", "block_id": target}])
    detail = refused["error"]
    assert failed and (detail["code"], detail["status"]) == ("block_referenced", 409)
    assert detail["details"]["block_ids"] == [target] and detail["details"]["total"] == 2
    assert detail["details"]["references_complete"] is True
    assert {(item["resource_id"], item["block_id"], item["title"], item["target_block_id"])
            for item in detail["details"]["references"]} == {
        (first, linking, "전투 규칙", target), (other, other_block, "보스 목록", target)}
    # Rewriting the same-document link away leaves the other document's link: still refused, nothing saved.
    rewritten, failed = delete("ref-rewrite", [{"op": "replace_block", "block_id": linking, "body": "링크 없음"},
                                               {"op": "delete_block", "block_id": target}])
    assert failed and [item["resource_id"] for item in rewritten["error"]["details"]["references"]] == [other]
    # A block inserted or rewritten in the same call that links to the deleted block also refuses it.
    inserted, failed = delete("ref-insert", [{"op": "insert_blocks", "after_block_id": None, "blocks": [link(plain)]},
                                             {"op": "delete_block", "block_id": plain}])
    assert failed and inserted["error"]["code"] == "block_referenced"
    [location] = inserted["error"]["details"]["references"]
    assert location["resource_id"] == first and location["target_block_id"] == plain
    assert location["block_id"] not in {linking, target, plain}
    assert path.read_bytes() == before and api.get("git/status")["pending_count"] == 0

    # Once the other document no longer links, deleting the block with its same-call linker is allowed.
    _, other_digest = read_document(api, token, other)
    fixed, failed = delete("ref-fix-other", [{"op": "replace_block", "block_id": other_block, "body": "근거 없음"}],
                           document_id=other, expected=other_digest)
    assert not failed, fixed
    allowed, failed = delete("ref-allowed", [{"op": "delete_block", "block_id": linking},
                                             {"op": "delete_block", "block_id": target}])
    assert not failed, allowed
    assert allowed["deleted_block_ids"] == [linking, target]
    assert [item["block_id"] for item in allowed["blocks"]] == [plain]
    assert path.read_bytes() != before and api.get("git/status")["pending_count"] == 2


def test_unsupported_raw_blocks_are_read_only(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    document_id, block_id = api.ids("doc", "blk")
    api.apply(change_set({"op": "create_document", "metadata": {
        "format_version": 1, "id": document_id, "title": "원문 보존", "module": "combat", "status": "draft",
        "summary": "", "tags": [], "aliases": [], "related_ids": []}, "blocks": [
        {"id": block_id, "kind": "gd-block", "body": "앞 문단\n"}]}))
    api.commit_all()
    path = document_path(api, document_id)
    raw = ":::gd-callout{#blk_rawnote}\n알 수 없는 블록\n:::\n"
    path.write_bytes(path.read_bytes() + b"\n" + raw.encode())
    git(api.repo, "add", str(path))
    git(api.repo, "-c", "user.name=Tester", "-c", "user.email=tester@example.test", "commit", "-q", "-m", "외부 원문")
    _, digest = read_document(api, token, document_id)
    for operation in ({"op": "replace_block", "block_id": "blk_rawnote", "body": "덮어쓰기"},
                      {"op": "delete_block", "block_id": "blk_rawnote"}):
        refused = error(api, token, "edit_document", request_key=key("raw-" + operation["op"]),
                        document_id=document_id, expected_digest=digest, operations=[operation])
        assert (refused["code"], refused["status"]) == ("readonly_block", 409)
    assert raw.encode() in path.read_bytes()


def test_write_tools_need_the_write_scope(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    reader = issue(api, "read")["token"]
    names = {tool["name"] for tool in rpc(api, reader, "tools/list").json()["result"]["tools"]}
    assert "list_working_changes" in names and not {"create_document", "edit_document"} & names
    assert rpc(api, reader, "tools/call", name="create_document", arguments={
        "project_id": api.project_id, "request_key": key("reader"), "title": "읽기", "blocks": ["x"]}).status_code == 403
    assert document_files(api.repo) == []
    writer = issue(api, "write")["token"]
    tools = {tool["name"]: tool for tool in rpc(api, writer, "tools/list").json()["result"]["tools"]}
    assert tools["create_document"]["annotations"] == {"title": "문서 만들기", "readOnlyHint": False,
                                                       "destructiveHint": False, "openWorldHint": False,
                                                       "idempotentHint": True}
    assert tools["edit_document"]["annotations"] == {"title": "문서 고치기", "readOnlyHint": False,
                                                     "destructiveHint": True, "openWorldHint": False,
                                                     "idempotentHint": True}
    assert tools["list_working_changes"]["annotations"]["readOnlyHint"] is True
    for name in ("create_document", "edit_document"):
        assert "커밋 전 변경" in tools[name]["description"] and "변경 사항 화면" in tools[name]["description"]
    assert "read_source" in tools["edit_document"]["description"]
    assert {"create_document", "edit_document"} <= WRITE_TOOLS and "list_working_changes" not in WRITE_TOOLS
    assert TOOL_INFO["list_working_changes"][1] is True and "list_working_changes" in CATALOG



def test_mcp_create_and_edit_preserve_mixed_markdown_blocks_as_editable(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    mixed = (
        "## 말투 적응 시스템\n"
        "**말투 적응 시스템** 설명과 *기울임*, ~~취소선~~, `<HP>` 코드, HP<MaxHP 조건.\n"
        "- 상위 항목\n"
        "    - 4칸 중첩 항목\n\n"
        "| 구분 | 수치 | 비고 |\n"
        "| --- | ---: | :--- |\n"
        "| **보스** | 120 | 공격\\|방어 |\n\n"
        "```markdown\n## 코드 안 제목\n<script>alert(1)</script>\n```\n"
    )
    created = ok(api, token, "create_document", request_key=key("md-create"), title="핵심 게임 시스템",
                 module="systems", blocks=[mixed])
    document_id = created["document_id"]
    block_id = created["blocks"][0]["block_id"]
    path = document_path(api, document_id)
    parsed = parse_document(path.read_bytes(), allow_tables=True)
    [saved_block] = [block for block in parsed.blocks if block.id == block_id]
    assert saved_block.kind == "gd-block" and saved_block.editable and saved_block.body == mixed
    text, digest = read_document(api, token, document_id)
    assert "## 말투 적응 시스템" in text and "**말투 적응 시스템**" in text and "`<HP>`" in text

    updated = mixed.replace("120", "150")
    edited = ok(api, token, "edit_document", request_key=key("md-edit"), document_id=document_id,
                expected_digest=digest, operations=[{"op": "replace_block", "block_id": block_id, "body": updated}])
    reparsed = parse_document(path.read_bytes(), allow_tables=True)
    [after_block] = [block for block in reparsed.blocks if block.id == block_id]
    assert after_block.kind == "gd-block" and after_block.editable and after_block.body == updated
    assert edited["digest"] == reparsed.digest

    # Raw HTML outside inline/fenced code is still rejected.
    rejected = error(api, token, "edit_document", request_key=key("md-html"), document_id=document_id,
                     expected_digest=edited["digest"],
                     operations=[{"op": "replace_block", "block_id": block_id, "body": "<script>alert(1)</script>"}])
    assert rejected["code"] == "invalid_block_body" and rejected["details"]["rule"] == "html"
