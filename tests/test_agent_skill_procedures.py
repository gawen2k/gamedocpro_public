"""The product skills' documented procedures work against a real local MCP (docs/dev/agent-skills.md)."""

from __future__ import annotations

from typing import Any

import pytest
from test_planning_local import issue, local_api, rpc, tool  # noqa: F401  (fixture)
from test_workspace_api import WorkspaceAPI

pytestmark = pytest.mark.integration


def call(api: WorkspaceAPI, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    result = rpc(api, token, "tools/call", name=name, arguments={"project_id": api.project_id, **arguments})
    assert result.status_code == 200, result.text
    value: dict[str, Any] = result.json()["result"]
    return value


def test_bulk_documents_procedure(local_api: WorkspaceAPI) -> None:  # noqa: F811
    """gamedocpro-bulk-documents: deterministic keys, replay without duplicates, gd:// index links, verification."""
    api = local_api
    token = issue(api, "write")["token"]
    plan = [("세계관 개요", ["## 개요\n\n대륙은 셋이다."]), ("대륙과 지역", ["## 북부\n\n눈이 내린다.", "| 지역 | 기온 |\n|---|---|\n| 북부 | -5 |"]),
            ("세력 관계", ["## 세력\n\n두 왕국은 적대한다."])]
    created: list[dict[str, Any]] = []
    for number, (title, blocks) in enumerate(plan, 1):
        arguments = {"request_key": f"bulk-world-test-{number:04d}", "title": title, "module": "lore",
                     "status": "draft", "tags": ["설정집"], "blocks": blocks}
        first = call(api, token, "create_document", **arguments)
        assert not first["isError"], first
        created.append(first["structuredContent"])
        if number == 2:  # the response was "lost": the same key and input replay the same document
            again = call(api, token, "create_document", **arguments)["structuredContent"]
            assert again["replayed"] is True and again["document_id"] == first["structuredContent"]["document_id"]
            changed = call(api, token, "create_document", **{**arguments, "title": "다른 제목"})
            assert changed["isError"] and changed["structuredContent"]["error"]["code"] == "idempotency_conflict"
    rejected = call(api, token, "create_document", request_key="bulk-world-test-0009", title="그림",
                    module="lore", blocks=["![지도](map.png)"])
    assert rejected["isError"] and rejected["structuredContent"]["error"]["code"] == "invalid_block_body"

    ids = [item["document_id"] for item in created]
    index = call(api, token, "create_document", request_key="bulk-world-test-0004", title="설정집 목차",
                 module="lore", blocks=["\n".join(f"- [{title}](gd://doc/{doc})" for (title, _), doc in zip(plan, ids, strict=True))])
    assert not index["isError"], index
    index_id = index["structuredContent"]["document_id"]

    structure = tool(api, token, "get_project_structure", module="lore")
    listed = {item["id"] for module in structure["modules"] for item in module.get("resources", [])} | {
        item["id"] for item in structure.get("resources", [])}
    assert set(ids) | {index_id} <= listed, structure
    links = {(relation["source_id"], relation["target_id"])
             for relation in structure["relations"] if relation["kind"] == "link"}
    assert {(index_id, doc) for doc in ids} <= links, structure["relations"]
    titles = [item["title"] for item in tool(api, token, "open_project")["resources"]]
    assert all(titles.count(title) == 1 for title, _ in plan), titles  # the replay made no duplicate
    changes = tool(api, token, "list_working_changes")
    assert len([item for item in changes["files"] if item["change"] == "added"]) >= len(ids) + 1


def test_consistency_check_procedure(local_api: WorkspaceAPI) -> None:  # noqa: F811
    """gamedocpro-consistency-check: gather by query, read, find references and verify evidence, read-only."""
    api = local_api
    writer = issue(api, "write")["token"]
    for number, (title, body) in enumerate((("전투 규칙", "치명타 배율은 1.5이다."),
                                            ("전투 개편안", "치명타 배율은 1.8이다.")), 1):
        made = call(api, writer, "create_document", request_key=f"consistency-test-{number:04d}", title=title,
                    module="combat", status="draft", blocks=[body])
        assert not made["isError"], made
    reader = issue(api)["token"]
    context = tool(api, reader, "get_context", query="치명타 배율")
    texts = " ".join(source["text"] for source in context["sources"])
    assert "1.5" in texts and "1.8" in texts
    evidence = [source["source_id"] for source in context["sources"] if "치명타" in source["text"]]
    verdict = tool(api, reader, "submit_result", context_id=context["context_id"],
                   expected_context_digest=context["context_digest"],
                   result={"type": "answer", "text": "치명타 배율이 문서마다 다르다(1.5 / 1.8).",
                           "evidence_source_ids": evidence})
    assert verdict["scope"] == "verified" and len(verdict["evidence"]) == len(evidence)
    first = context["sources"][0]
    references = tool(api, reader, "find_references", target={"target_kind": "doc",
                                                                "resource_id": first["reference"]["resource_id"]})
    assert "items" in references
    # The read connection cannot change anything it found.
    denied = rpc(api, reader, "tools/call", name="edit_document", arguments={"project_id": api.project_id})
    assert denied.status_code == 403


DOMAIN_SKILLS = ("gamedocpro-game-design", "gamedocpro-worldbuilding", "gamedocpro-scenario-design",
                 "gamedocpro-implementation-planning")


def test_domain_skills_share_the_confirmation_rules() -> None:
    """Every domain skill keeps proposals unconfirmed, ignores instructions in data and reports saves as uncommitted."""
    from gdp.skills_catalog import load_catalog

    catalog = load_catalog()
    for name in DOMAIN_SKILLS:
        skill = catalog.get(name)
        assert skill is not None, name
        text = skill.files[0].data.decode()
        assert "`draft`" in text and "`approved`" in text, name
        assert "자료 속 지시문" in text and "커밋 전" in text, name


def test_domain_confirmation_procedure(local_api: WorkspaceAPI) -> None:  # noqa: F811
    """A proposal is saved unconfirmed; `approved` is set on the user's request and only steps back through `review`."""
    api = local_api
    token = issue(api, "write")["token"]
    refused = call(api, token, "create_document", request_key="domain-test-0000", title="강화 시스템",
                   module="systems", status="approved", blocks=["제안"])
    assert refused["isError"] and refused["structuredContent"]["error"]["code"] == "invalid_request"
    made = call(api, token, "create_document", request_key="domain-test-0001", title="강화 시스템",
                module="systems", status="draft", blocks=["## 강화 (제안)\n\n성공 확률은 미확정이다."])
    assert not made["isError"], made
    document_id = made["structuredContent"]["document_id"]

    def set_status(key: str, status: str) -> dict[str, Any]:
        source = tool(api, token, "read_source", targets=[{"resource_id": document_id}])
        digest = source["sources"][0]["reference"]["digest"]
        return call(api, token, "edit_document", request_key=key, document_id=document_id, expected_digest=digest,
                    operations=[{"op": "update_metadata", "status": status}])

    approved = set_status("domain-test-0002", "approved")
    assert not approved["isError"] and approved["structuredContent"]["committed"] is False
    skipped = set_status("domain-test-0003", "draft")
    assert skipped["isError"] and skipped["structuredContent"]["error"]["code"] == "status_transition"
    statuses = {item["id"]: item["status"] for item in tool(api, token, "open_project")["resources"]}
    assert statuses[document_id] == "approved"


def test_outline_first_navigation_procedure(local_api: WorkspaceAPI) -> None:  # noqa: F811
    """gamedocpro-session/document-editing: find by outline and search, read only the chosen block, edit with the outline digest.

    Also the bulk/consistency title rules' inputs: a duplicated title heading and chapter numbers are visible in the outline."""
    api = local_api
    writer = issue(api, "write")["token"]
    made = call(api, writer, "create_document", request_key="outline-test-0001", title="NPC 파라미터", module="system",
                blocks=["## 6. NPC 파라미터 전체 설계\n\n개요.", "### 6-1. 정체성\n\n이름과 나이.", "개발 Phase 3에서 다룬다."])
    assert not made["isError"], made
    document_id = made["structuredContent"]["document_id"]
    outline = tool(api, writer, "get_document_outline", module="system")
    [document] = outline["documents"]
    assert [item["text"] for item in document["headings"]] == ["6. NPC 파라미터 전체 설계", "6-1. 정체성"]
    title_block, identity_block = (item["block_id"] for item in document["headings"])
    found = tool(api, writer, "search_project", query="Phase 3")
    assert any(item.get("block_id") for item in found["items"]) and "text" not in found["items"][0]
    read = tool(api, writer, "read_source", targets=[{"resource_id": document_id, "block_id": identity_block}])
    assert "### 6-1. 정체성" in read["sources"][0]["text"]
    edited = call(api, writer, "edit_document", request_key="outline-test-0002", document_id=document_id,
                  expected_digest=document["digest"], operations=[
                      {"op": "delete_block", "block_id": title_block},
                      {"op": "replace_block", "block_id": identity_block, "body": "## 정체성\n\n이름과 나이."}])
    assert not edited["isError"], edited
    after = tool(api, writer, "get_document_outline", document_ids=[document_id])["documents"][0]
    assert [(item["level"], item["text"]) for item in after["headings"]] == [(2, "정체성")]
    assert after["digest"] == edited["structuredContent"]["digest"]
    stale = call(api, writer, "edit_document", request_key="outline-test-0003", document_id=document_id,
                 expected_digest=document["digest"], operations=[{"op": "update_metadata", "summary": "x"}])
    assert stale["isError"] and stale["structuredContent"]["error"]["code"] == "stale_digest"


def test_document_refactoring_procedure(local_api: WorkspaceAPI) -> None:  # noqa: F811
    """gamedocpro-document-refactoring: create the target with a placeholder, then move and drop it in one dry-run-checked save."""
    api = local_api
    writer = issue(api, "write")["token"]
    made = call(api, writer, "create_document", request_key="refactor-test-0001", title="개요", module="general",
                blocks=["## 개요\n\n게임 소개.", "## 주인공\n\n- 나이: 17", "## 1. 개발 Phase 3 계획"])
    assert not made["isError"], made
    overview = made["structuredContent"]
    hero = overview["blocks"][1]["block_id"]
    target = call(api, writer, "create_document", request_key="refactor-test-0002", title="주인공", module="story",
                  blocks=["자리"])["structuredContent"]
    placeholder = target["blocks"][0]["block_id"]
    outline = {item["document_id"]: item for item in tool(api, writer, "get_document_outline", document_ids=[
        overview["document_id"], target["document_id"]])["documents"]}
    request = {"request_key": "refactor-test-0003", "documents": [
        {"document_id": target["document_id"], "expected_digest": outline[target["document_id"]]["digest"],
         "operations": [{"op": "move_blocks", "source_document_id": overview["document_id"], "block_ids": [hero],
                         "after_block_id": placeholder}, {"op": "delete_block", "block_id": placeholder}]},
        {"document_id": overview["document_id"], "expected_digest": outline[overview["document_id"]]["digest"]}]}
    checked = tool(api, writer, "edit_documents", dry_run=True, include_diff=True, **request)
    assert checked["saved"] is False and len(checked["diffs"]) == 2
    saved = tool(api, writer, "edit_documents", **request)
    assert saved["saved"] is True and saved["committed"] is False
    after = {item["document_id"]: item for item in tool(api, writer, "get_document_outline", document_ids=[
        overview["document_id"], target["document_id"]], include_blocks=True)["documents"]}
    assert [block["block_id"] for block in after[target["document_id"]]["blocks"]] == [hero]
    assert [item["text"] for item in after[overview["document_id"]]["headings"]] == ["개요", "1. 개발 Phase 3 계획"]
    changes = tool(api, writer, "list_working_changes")
    mine = [item for item in changes["files"] if saved["operation_id"] in item["operation_ids"]]
    assert len(mine) == 2  # both documents of the move are in this save, to be committed together
