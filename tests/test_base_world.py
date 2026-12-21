"""Base world link (ADR 0127): a read-only link in project.yaml to another project."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from gdp.contracts import new_id
from gdp.planning import MCP_RESULT_CHARS, run_planning
from gdp.project_config import ProjectError
from gdp.project_contracts import ProjectMetadata
from gdp.project_rename import serialize
from gdp.projects import ProjectStore
from gdp.reference_graph import LinkTarget, parse_link
from gdp.workspace_api import WorkspaceHub
from test_planning_local import issue, tool
from test_planning_local import local_api as local_api
from planning_fixture import planning_env
from test_workspace_api import ORIGIN, WorkspaceAPI, create_document, git, other_project
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration

EXAMPLE = (Path(__file__).parents[1] / "examples/documents/captured-idea.md").read_text()


def write_document(repo: Path, label: str, module: str, title: str, body: str) -> str:
    folder = repo / "docs" / module
    folder.mkdir(parents=True, exist_ok=True)
    document = yaml.safe_load(EXAMPLE.split("---")[1])
    document = {key: value for key, value in document.items() if key != "source_capture_id"}
    document.update(id=f"doc_{label}", title=title, module=module, status="draft")
    (folder / f"doc_{label}.md").write_text(
        "---\n" + yaml.safe_dump(document, allow_unicode=True) + f"---\n\n:::gd-block{{#blk_{label}}}\n{body}\n:::\n")
    return f"doc_{label}"


def put_link(api: WorkspaceAPI, base: dict[str, Any] | None, digest: str, key: str | None = None,
             request_id: str | None = None) -> Any:
    return api.client.put(api.path("base-world"), headers=api.headers(key), json={
        "request_id": request_id or new_id("req"), "base": base, "expected_digest": digest})


def code(response: Any) -> str:
    return str(response.json()["detail"]["code"])


def test_metadata_without_a_link_keeps_its_bytes_and_a_rename_keeps_the_link() -> None:
    plain = {"format_version": 1, "id": "proj_" + "1" * 32, "name": "본편", "description": "",
             "created_at": "2026-12-15T00:00:00.000000Z"}
    assert yaml.safe_load(serialize(ProjectMetadata.model_validate(plain))) == plain
    linked = {**plain, "base_world": {"project_id": "proj_" + "2" * 32, "modules": ["lore"]}}
    assert yaml.safe_load(serialize(ProjectMetadata.model_validate(linked))) == linked
    for bad in ({"project_id": "proj_x", "modules": ["lore"]}, {"project_id": "proj_" + "2" * 32, "modules": []},
                {"project_id": "proj_" + "2" * 32, "modules": ["lore", "lore"]}):
        with pytest.raises(ValueError):
            ProjectMetadata.model_validate({**plain, "base_world": bad})


def test_project_links_are_references_only_inside_their_own_project() -> None:
    own, other = "proj_" + "1" * 32, "proj_" + "2" * 32
    assert parse_link(f"gd://project/{own}/doc/doc_a#blk_b", own) == LinkTarget("block", "blk_b", "doc_a")
    assert parse_link(f"gd://project/{own}/sheet/sheet_a?row=row_b", own) == LinkTarget("row", "row_b", "sheet_a")
    for link in (f"gd://project/{other}/doc/doc_a", f"gd://project/{own}/doc", f"gd://project/{own}/block/blk_a",
                 f"gd://project/{own}/doc/doc_a/more"):
        assert parse_link(link, own) is None, link


def test_local_link_is_one_uncommitted_change_and_lists_only_the_linked_modules(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    base = other_project(api)
    write_document(base.repo, "world", "lore", "세계관과 악업", "세계는 별에 깃든 인격이다.")
    write_document(base.repo, "net", "tech", "네트워크 설계", "서버가 판정한다.")
    head, before = git(api.repo, "rev-parse", "HEAD"), yaml.safe_load((api.repo / "project.yaml").read_text())
    view = api.get("base-world")
    assert (view["state"], view["link"], view["resources"]) == ("none", None, [])

    link = {"project_id": base.project_id, "modules": ["lore"]}
    stale = put_link(api, link, "0" * 64)
    assert stale.status_code == 412 and code(stale) == "stale_digest"
    for bad, expected in (({**link, "project_id": api.project_id}, "base_world_self"),
                          ({**link, "project_id": "proj_" + "f" * 32}, "base_world_inaccessible"),
                          ({**link, "modules": ["lore", "없는모듈"]}, "base_world_module_missing")):
        refused = put_link(api, bad, view["digest"])
        assert code(refused) == expected, refused.text
    assert api.get("git/changes")["files"] == []

    key, request_id = new_id("req"), new_id("req")
    saved = put_link(api, link, view["digest"], key, request_id)
    assert saved.status_code == 200 and saved.json()["saved"] is True and saved.json()["committed"] is False, saved.text
    replay = put_link(api, link, view["digest"], key, request_id)
    assert replay.json()["operation_id"] == saved.json()["operation_id"]
    assert yaml.safe_load((api.repo / "project.yaml").read_text()) == {**before, "base_world": link}
    assert [item["path"] for item in api.get("git/changes")["files"]] == ["project.yaml"]
    assert git(api.repo, "rev-parse", "HEAD") == head

    shown = api.get("base-world")
    assert (shown["state"], shown["name"], shown["missing_modules"]) == ("available", "별개의 원문 기록", [])
    assert [(item["id"], item["module"]) for item in shown["resources"]] == [("doc_world", "lore")]
    # The base world never enters this project's own structure, and the link is not followed back.
    assert api.get("structure")["resources"] == []
    back = base.get("base-world")
    assert back["state"] == "none"

    renamed = api.client.put(api.path("name"), headers=api.headers(), json={
        "request_id": new_id("req"), "name": "미궁 도시", "expected_digest": shown["digest"]})
    assert renamed.status_code == 200, renamed.text
    assert api.get("base-world")["link"] == link
    (base.repo / "docs/lore/doc_world.md").unlink()
    assert api.get("base-world")["missing_modules"] == ["lore"]

    digest = api.get("base-world")["digest"]
    assert put_link(api, None, digest).status_code == 200
    assert "base_world" not in yaml.safe_load((api.repo / "project.yaml").read_text())
    assert code(put_link(api, None, api.get("base-world")["digest"])) == "base_world_unchanged"


def test_local_token_stays_bound_to_its_own_project(local_api: WorkspaceAPI) -> None:
    api = local_api
    create_document(api, "미궁 입구 규칙.\n")
    base = other_project(api)
    write_document(base.repo, "world", "lore", "미궁의 기원", "미궁은 세계가 만든 덫이다.")
    link = {"project_id": base.project_id, "modules": ["lore"]}
    assert put_link(api, link, api.get("base-world")["digest"]).status_code == 200
    token = issue(api)["token"]
    for name, arguments in (("open_project", {}), ("get_context", {"query": "미궁"}), ("search_project", {"query": "미궁"})):
        result = tool(api, token, name, **arguments)
        assert result["base_world"] == {**link, "state": "inaccessible"}, name
        assert "미궁의 기원" not in str(result)


def test_planning_reads_show_the_base_world_as_its_own_section(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        second = other_project(env.api)
        base, repo = second.project_id, second.repo
        write_document(repo, "origin", "lore", "숲의 기원", "숲 입구는 세계가 만든 경계다.")
        link = {"project_id": base, "modules": ["lore"]}
        assert put_link(env.api, link, env.api.get("base-world")["digest"]).status_code == 200
        name = second.get("name")["name"]
        hub = WorkspaceHub()
        store = ProjectStore(env.api.settings)

        # A connection is bound to one project, so the section is read here through the shared entry point.
        def call(name: str, **arguments: Any) -> dict[str, Any]:
            return run_planning(
                name, arguments, origin=ORIGIN, secret=b"base-world-test-secret", binding="base-world-test",
                list_projects=lambda: [], engine_for=lambda project: hub.get(store, project, manage_local=False),
                default_result_chars=MCP_RESULT_CHARS, access_for=lambda _project: {"scopes": ["planning:read"]})

        def refused(name: str, **arguments: Any) -> str:
            with pytest.raises(ProjectError) as caught:
                call(name, **arguments)
            return str(caught.value.code)

        opened = call("open_project", project_id=env.project)
        section = opened["base_world"]
        assert section["state"] == "available" and section["name"] == name
        assert [item["id"] for item in section["resources"]] == ["doc_origin"]
        assert section["resources"][0]["gd_link"] == f"gd://project/{base}/doc/doc_origin"
        assert "doc_origin" not in {item["id"] for item in opened["resources"]}
        assert "base_world" not in call("open_project", project_id=env.project, module="exploration")

        found = call("search_project", project_id=env.project, query="숲 입구")
        hits = found["base_world"]["items"]
        assert hits and {item["resource_id"] for item in hits} == {"doc_origin"}
        assert all(f"/p/{base}/docs/doc_origin" in item["link"] for item in hits)
        assert "doc_origin" not in {item["resource_id"] for item in found["items"]}
        assert "base_world" not in call("search_project", project_id=env.project, query="숲 입구", module="exploration")

        request = {"project_id": env.project, "query": "숲 입구"}
        context = call("get_context", **request)
        shared = context["base_world"]
        assert {item["reference"]["resource_id"] for item in shared["sources"]} == {"doc_origin"}
        assert context["sources"] and "doc_origin" not in {i["reference"]["resource_id"] for i in context["sources"]}

        def answer(project: str, source: dict[str, Any]) -> dict[str, Any]:
            return {"project_id": project, "context_id": source["context_id"],
                    "expected_context_digest": source["context_digest"],
                    "result": {"type": "answer", "text": "숲 입구의 기원", "evidence_source_ids": [1]}}

        assert call("submit_result", **answer(base, shared))["scope"] == "verified"
        assert call("submit_result", **answer(env.project, context))["scope"] == "verified"
        assert refused("submit_result", **answer(env.project, shared)) == "context_stale"

        # The section keeps to its share and the whole result to the caller's limit.
        for number in range(12):
            write_document(repo, f"long{number}", "lore", f"숲 입구 전승 {number}", "숲 입구 " + "긴 전승 " * 400)
        for name in ("get_context", "search_project", "open_project"):
            arguments = {"project_id": env.project, "max_result_chars": 8000}
            result = call(name, **(arguments if name == "open_project" else {**arguments, "query": "숲 입구"}))
            assert result["base_world"]["state"] == "available" and result["base_world"]["coverage"]["partial"] is True
            size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
            assert size <= 4000, (name, size)
            assert result.get("sources") or result.get("items") or result.get("resources"), name

        # A broken base project is reported and leaves this project's own answer alone.
        (repo / "project.yaml").write_text("id: broken\n")
        broken = call("search_project", project_id=env.project, query="숲 입구")
        assert broken["items"] and broken["base_world"]["state"] == "unavailable"
