"""Protocol and planning evidence through the local MCP connection."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from gdp.planning_api import LOCAL_MCP_PATH
from planning_fixture import planning_env
from test_workspace_api import ORIGIN, git

pytestmark = pytest.mark.integration


def test_results_are_submitted_with_evidence_that_is_still_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        rpc, project, docs, repo = env.rpc, env.project, env.docs, env.repo
        head_before, originals_before = env.head_before, env.originals_before
        request = {"project_id": project, "mode": "question", "query": "숲 입구"}
        tools = rpc("tools/list")["tools"]
        assert isinstance(tools, list)
        names = {tool["name"] for tool in tools}
        assert names == {"list_projects", "open_project", "get_context", "read_source", "read_section", "submit_result",
                         "find_references", "get_project_structure", "list_recent_changes", "get_resource_history",
                         "list_working_changes",
                         "get_document_outline", "search_project", "commit_working_changes"}
        external_context = rpc("tools/call", name="get_context", arguments=request)["structuredContent"]
        assert isinstance(external_context, dict)
        assert {"review", "approved"} <= {source["document_status"] for source in external_context["sources"]}
        wrong = rpc("tools/call", name="get_context", arguments={**request, "project_id": "project_other"})
        assert wrong["isError"] is True

        def answer(context: dict[str, object], source_id: int) -> dict[str, object]:
            return {"project_id": project, "context_id": context["context_id"],
                    "expected_context_digest": context["context_digest"],
                    "result": {"type": "answer", "text": "숲 입구 기획 자료를 확인했습니다.",
                               "evidence_source_ids": [source_id]}}

        accepted = rpc("tools/call", name="submit_result", arguments=answer(external_context, 1))["structuredContent"]
        assert isinstance(accepted, dict)
        assert urlsplit(accepted["evidence"][0]["link"]).path.startswith(f"/p/{project}/docs/")
        forged = rpc("tools/call", name="submit_result", arguments=answer(external_context, 256))
        assert forged["structuredContent"] == {"error": {
            "code": "invalid_evidence", "message": "실제로 읽은 근거만 제출할 수 있습니다.", "status": 422,
        }}
        assert head_before == git(repo, "rev-parse", "HEAD")
        assert originals_before == sorted((path.name, path.read_bytes()) for path in docs.glob("*.md"))

        path = docs / "doc_forest_a.md"
        path.write_text(path.read_text().replace("status: approved", "status: draft"))
        stale = rpc("tools/call", name="submit_result", arguments=answer(external_context, 1))
        assert stale["structuredContent"] == {"error": {
            "code": "context_stale", "message": "근거 원문이 변경됐습니다. 문맥을 다시 읽어 주세요.", "status": 412,
        }}
        [connection] = env.api.get("planning/local/tokens")["items"]
        assert env.api.post(f"planning/local/tokens/{connection['id']}/revoke", {}).status_code == 204
        assert env.client.post(LOCAL_MCP_PATH, headers={"Authorization": f"Bearer {env.access}"},
                               json=env.init).status_code == 401


def test_find_references_has_the_same_items_and_errors_through_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        template = (env.docs / "doc_forest_a.md").read_text()
        linker = (template.replace("doc_forest_a", "doc_forest_link").replace("blk_forest_a", "blk_forest_link")
                  .replace("status: approved", "status: draft")
                  .replace("숲 입구 규칙. 달빛이 비친다.",
                           f"[규칙](gd://doc/doc_forest_a#blk_forest_a) "
                           f"[미결](/p/{env.project}/docs/doc_forest_b)"))
        (env.docs / "doc_forest_link.md").write_text(linker)
        head = git(env.repo, "rev-parse", "HEAD")
        originals = sorted((path.name, path.read_bytes()) for path in env.docs.glob("*.md"))

        tools = {tool["name"]: tool for tool in env.rpc("tools/list")["tools"]}  # type: ignore[union-attr]
        listed = tools["find_references"]
        assert listed["annotations"] == {"title": "참조 찾기", "readOnlyHint": True, "destructiveHint": False,
                                         "openWorldHint": False}
        assert "저장하지 않습니다" in listed["description"]
        assert listed["inputSchema"]["additionalProperties"] is False

        request = {"project_id": env.project, "target": {"target_kind": "doc", "resource_id": "doc_forest_a"}}
        external = env.rpc("tools/call", name="find_references", arguments=request)
        assert external["isError"] is False
        mcp_result = external["structuredContent"]
        assert isinstance(mcp_result, dict)
        assert set(mcp_result) == {"project_id", "target", "direction", "scope", "items", "total_count",
                                   "returned_count", "has_more", "next_cursor", "coverage"}
        assert (mcp_result["direction"], mcp_result["scope"], mcp_result["total_count"]) == ("incoming", "contained", 1)
        assert mcp_result["coverage"] == {"partial": False}
        [item] = mcp_result["items"]
        assert set(item) == {"kind", "source", "source_title", "source_status", "target_id", "target",
                             "target_state", "excerpt", "count", "link"}
        assert item["target_id"] == "blk_forest_a"
        assert (item["kind"], item["source"]["block_id"], item["target"]["block_id"], item["target_state"]) == (
            "link", "blk_forest_link", "blk_forest_a", "current")
        assert item["link"] == f"{ORIGIN}/p/{env.project}/docs/doc_forest_link?block=blk_forest_link"
        assert str(env.repo) not in json.dumps(mcp_result, ensure_ascii=False)

        outgoing = {**request, "target": {"target_kind": "doc", "resource_id": "doc_forest_link"},
                    "direction": "outgoing", "limit": 1}
        first = env.rpc("tools/call", name="find_references", arguments=outgoing)["structuredContent"]
        assert isinstance(first, dict) and first["total_count"] == 2 and first["has_more"] is True
        assert first["coverage"] == {"partial": True} and first["next_cursor"]
        second = env.rpc("tools/call", name="find_references",
                         arguments={**outgoing, "cursor": first["next_cursor"]})["structuredContent"]
        assert isinstance(second, dict) and second["has_more"] is False
        assert {entry["target"]["resource_id"] for entry in [*first["items"], *second["items"]]} == {  # type: ignore[index]
            "doc_forest_a", "doc_forest_b"}

        missing = {**request, "target": {"target_kind": "doc", "resource_id": "doc_not_here"}}
        mcp_missing = env.rpc("tools/call", name="find_references", arguments=missing)
        assert mcp_missing["isError"] is True
        assert mcp_missing["structuredContent"] == {"error": {
            "code": "resource_missing", "message": "현재 프로젝트에서 대상 자료를 찾을 수 없습니다.", "status": 404}}
        invalid = {**request, "kinds": ["link", "link"]}
        mcp_invalid = env.rpc("tools/call", name="find_references", arguments=invalid)
        assert mcp_invalid["structuredContent"]["error"]["code"] == "invalid_request"  # type: ignore[index]

        broken = (template.replace("doc_forest_a", "doc_forest_broken").replace("blk_forest_a", "blk_forest_broken")
                  .replace("status: approved", "status: draft")
                  .replace("숲 입구 규칙. 달빛이 비친다.", "[사라짐](gd://doc/doc_forest_gone)"))
        (env.docs / "doc_forest_broken.md").write_text(broken)
        dangling = {**request, "target": {"target_kind": "doc", "resource_id": "doc_forest_broken"},
                    "direction": "outgoing"}
        mcp_dangling = env.rpc("tools/call", name="find_references", arguments=dangling)["structuredContent"]
        [gone] = mcp_dangling["items"]  # type: ignore[index]
        assert (gone["target"], gone["target_state"], gone["target_id"]) == (None, "missing", "doc_forest_gone")
        (env.docs / "doc_forest_broken.md").unlink()

        foreign = env.rpc("tools/call", name="find_references", arguments={**request, "project_id": "project_other"})
        assert foreign["isError"] is True
        assert foreign["structuredContent"]["error"]["code"] == "project_missing"  # type: ignore[index]
        assert foreign["structuredContent"]["error"]["status"] == 404  # type: ignore[index]

        assert git(env.repo, "rev-parse", "HEAD") == head
        assert sorted((path.name, path.read_bytes()) for path in env.docs.glob("*.md")) == originals


def test_list_recent_changes_has_the_same_facts_and_errors_through_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        head = git(env.repo, "rev-parse", "HEAD")
        originals = sorted((path.name, path.read_bytes()) for path in env.docs.glob("*.md"))

        tools = {tool["name"]: tool for tool in env.rpc("tools/list")["tools"]}  # type: ignore[union-attr]
        listed = tools["list_recent_changes"]
        assert listed["annotations"] == {"title": "최근 변경 자료", "readOnlyHint": True, "destructiveHint": False,
                                         "openWorldHint": False}
        assert "저장하지 않습니다" in listed["description"]
        assert listed["inputSchema"]["additionalProperties"] is False

        request = {"project_id": env.project}
        external = env.rpc("tools/call", name="list_recent_changes", arguments=request)
        assert external["isError"] is False
        mcp_result = external["structuredContent"]
        assert isinstance(mcp_result, dict)
        assert set(mcp_result) == {"project_id", "generation", "head", "kind", "module", "since", "until",
                                   "since_generation", "exclude_tags", "exclude_modules", "items", "coverage"}
        assert mcp_result["head"] == head
        ids = {item["id"] for item in mcp_result["items"]}
        assert {"doc_forest_a"} <= ids
        forest = next(item for item in mcp_result["items"] if item["id"] == "doc_forest_a")
        # The fixture writes its documents without a commit: no commit time is invented for them.
        assert git(env.repo, "log", "--format=%H", "--", "docs/exploration/doc_forest_a.md") == ""
        assert (forest["modified_state"], forest["modified_at"], forest["commit_oid"]) == ("unknown", None, None)
        assert mcp_result["coverage"]["history_complete"] is True
        assert str(env.repo) not in json.dumps(mcp_result, ensure_ascii=False)

        # The web route gives the same facts over the local API.
        web = env.client.get(f"/api/v1/projects/{env.project}/resources/recent",
                                     headers=env.api.headers())
        assert web.status_code == 200, web.text
        assert {key: value for key, value in mcp_result.items() if key != "project_id"} == web.json()

        filtered = {**request, "kind": "doc", "limit": 1}
        mcp_filtered = env.rpc("tools/call", name="list_recent_changes", arguments=filtered)["structuredContent"]
        assert len(mcp_filtered["items"]) == 1 and mcp_filtered["kind"] == "doc"  # type: ignore[index,arg-type]
        assert mcp_filtered["coverage"]["partial"] is (mcp_filtered["coverage"]["total"] > 1)  # type: ignore[index]

        # A period and exclusions (ADR 0130) give the same facts on every surface.
        period = {**request, "since": "2020-01-01T09:00:00+09:00", "exclude_modules": ["combat"]}
        mcp_period = env.rpc("tools/call", name="list_recent_changes", arguments=period)["structuredContent"]
        assert mcp_period["since"] == "2020-01-01T00:00:00Z"  # type: ignore[index]
        web_period = env.client.get(
            f"/api/v1/projects/{env.project}/resources/recent?since=2020-01-01T00:00:00Z"
            "&exclude_modules=combat", headers=env.api.headers())
        assert web_period.status_code == 200, web_period.text
        assert {key: value for key, value in mcp_period.items() if key != "project_id"} == web_period.json()  # type: ignore[union-attr]
        naive = env.rpc("tools/call", name="list_recent_changes", arguments={**request, "since": "2020-01-01T00:00:00"})
        assert naive["structuredContent"]["error"]["code"] == "resource_range"  # type: ignore[index]

        invalid = {**request, "limit": 0}
        mcp_invalid = env.rpc("tools/call", name="list_recent_changes", arguments=invalid)
        assert mcp_invalid["structuredContent"]["error"]["code"] == "invalid_request"  # type: ignore[index]

        foreign = env.rpc("tools/call", name="list_recent_changes", arguments={"project_id": "project_other"})
        assert foreign["isError"] is True
        assert foreign["structuredContent"]["error"]["code"] == "project_missing"  # type: ignore[index]

        assert git(env.repo, "rev-parse", "HEAD") == head
        assert sorted((path.name, path.read_bytes()) for path in env.docs.glob("*.md")) == originals


def test_get_project_structure_has_the_same_facts_and_errors_through_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        template = (env.docs / "doc_forest_a.md").read_text()
        linker = (template.replace("doc_forest_a", "doc_forest_link").replace("blk_forest_a", "blk_forest_link")
                  .replace("status: approved", "status: draft")
                  .replace("숲 입구 규칙. 달빛이 비친다.", "[규칙](gd://doc/doc_forest_a#blk_forest_a)"))
        (env.docs / "doc_forest_link.md").write_text(linker)
        head = git(env.repo, "rev-parse", "HEAD")
        originals = sorted((path.name, path.read_bytes()) for path in env.docs.glob("*.md"))

        tools = {tool["name"]: tool for tool in env.rpc("tools/list")["tools"]}  # type: ignore[union-attr]
        listed = tools["get_project_structure"]
        assert listed["annotations"] == {"title": "프로젝트 구조 조회", "readOnlyHint": True, "destructiveHint": False,
                                         "openWorldHint": False}
        assert "저장하지 않습니다" in listed["description"]
        assert listed["inputSchema"]["additionalProperties"] is False

        request = {"project_id": env.project}
        external = env.rpc("tools/call", name="get_project_structure", arguments=request)
        assert external["isError"] is False
        mcp_result = external["structuredContent"]
        assert isinstance(mcp_result, dict)
        assert set(mcp_result) == {"project_id", "generation", "manifest_digest", "module", "modules", "resources",
                                   "relations", "relations_state", "relations_issue", "coverage"}
        assert {"doc_forest_a", "doc_forest_link"} <= {item["id"] for item in mcp_result["resources"]}
        assert {"kind": "link", "source_id": "doc_forest_link", "target_id": "doc_forest_a",
                "target_state": "current", "position": 0, "count": 1} in mcp_result["relations"]
        assert mcp_result["relations_state"] == "complete" and mcp_result["coverage"]["partial"] is False
        assert str(env.repo) not in json.dumps(mcp_result, ensure_ascii=False)

        module = next(item["module"] for item in mcp_result["resources"] if item["id"] == "doc_forest_a")
        filtered = {**request, "module": module, "relation_kinds": ["link"]}
        mcp_filtered = env.rpc("tools/call", name="get_project_structure", arguments=filtered)["structuredContent"]
        assert {item["module"] for item in mcp_filtered["resources"]} == {module}  # type: ignore[index]
        assert {item["kind"] for item in mcp_filtered["relations"]} == {"link"}  # type: ignore[index]

        invalid = {**request, "relation_kinds": ["link", "link"]}
        mcp_invalid = env.rpc("tools/call", name="get_project_structure", arguments=invalid)
        assert mcp_invalid["structuredContent"]["error"]["code"] == "invalid_request"  # type: ignore[index]

        foreign = env.rpc("tools/call", name="get_project_structure", arguments={"project_id": "project_other"})
        assert foreign["isError"] is True
        assert foreign["structuredContent"]["error"]["code"] == "project_missing"  # type: ignore[index]

        assert git(env.repo, "rev-parse", "HEAD") == head
        assert sorted((path.name, path.read_bytes()) for path in env.docs.glob("*.md")) == originals


def test_get_resource_history_has_the_same_facts_and_errors_through_mcp_and_web(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One resource's commits and queued saves (ADR 0130) on every surface, reading only."""
    with planning_env(tmp_path, monkeypatch) as env:
        head = git(env.repo, "rev-parse", "HEAD")
        originals = sorted((path.name, path.read_bytes()) for path in env.docs.glob("*.md"))
        tools = {tool["name"]: tool for tool in env.rpc("tools/list")["tools"]}  # type: ignore[union-attr]
        listed = tools["get_resource_history"]
        assert listed["annotations"] == {"title": "자료 변경 이력", "readOnlyHint": True, "destructiveHint": False,
                                         "openWorldHint": False}
        assert "저장하지 않습니다" in listed["description"]
        assert listed["inputSchema"]["additionalProperties"] is False

        request = {"project_id": env.project, "resource_id": "doc_forest_a", "limit": 5}
        external = env.rpc("tools/call", name="get_resource_history", arguments=request)
        assert external["isError"] is False
        mcp_result = external["structuredContent"]
        assert isinstance(mcp_result, dict)
        assert mcp_result["resource"]["id"] == "doc_forest_a" and mcp_result["head"] == head
        assert mcp_result["coverage"]["history_complete"] is True
        assert str(env.repo) not in json.dumps(mcp_result, ensure_ascii=False)
        web = env.client.get(
            f"/api/v1/projects/{env.project}/resources/doc_forest_a/change-history?limit=5",
            headers=env.api.headers())
        assert web.status_code == 200, web.text
        assert {key: value for key, value in mcp_result.items() if key != "project_id"} == web.json()

        missing = env.rpc("tools/call", name="get_resource_history",
                          arguments={"project_id": env.project, "resource_id": "doc_missing"})
        assert missing["structuredContent"]["error"]["code"] == "resource_missing"  # type: ignore[index]
        invalid = env.rpc("tools/call", name="get_resource_history", arguments={**request, "limit": 0})
        assert invalid["structuredContent"]["error"]["code"] == "invalid_request"  # type: ignore[index]
        foreign = env.rpc("tools/call", name="get_resource_history",
                          arguments={**request, "project_id": "project_other"})
        assert foreign["structuredContent"]["error"]["code"] == "project_missing"  # type: ignore[index]

        assert git(env.repo, "rev-parse", "HEAD") == head
        assert sorted((path.name, path.read_bytes()) for path in env.docs.glob("*.md")) == originals
