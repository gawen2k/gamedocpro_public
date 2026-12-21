"""expected_server on the write tools: a write meant for another environment is refused (docs/dev/planning-mcp.md)."""

from __future__ import annotations

from typing import Any

import pytest
from gdp.agent_guidance import SERVER_NAME
from gdp.planning import CATALOG, DUAL_MODE_TOOLS, WRITE_TOOLS
from test_planning_local import issue, local_api, rpc, tool  # noqa: F401  (fixture)
from test_planning_mcp_modern import result
from test_workspace_api import WorkspaceAPI

pytestmark = pytest.mark.integration


def call(api: WorkspaceAPI, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    response = rpc(api, token, "tools/call", name=name, arguments={"project_id": api.project_id, **arguments})
    assert response.status_code == 200, response.text
    value: dict[str, Any] = response.json()["result"]
    return value


def code_of(reply: dict[str, Any]) -> str | None:
    return reply["structuredContent"]["error"]["code"] if reply["isError"] else None


def test_every_write_tool_accepts_the_optional_field() -> None:
    for name in WRITE_TOOLS:
        schema = CATALOG[name][0].model_json_schema()
        assert "expected_server" in schema["properties"] and "expected_server" not in schema.get("required", []), name
    for name in set(CATALOG) - WRITE_TOOLS - DUAL_MODE_TOOLS:
        assert "expected_server" not in CATALOG[name][0].model_json_schema().get("properties", {}), name
    # The commit tool requires it even for a preview (ADR 0121).
    for name in DUAL_MODE_TOOLS:
        assert "expected_server" in CATALOG[name][0].model_json_schema()["required"], name


def test_mismatched_server_writes_nothing(local_api: WorkspaceAPI) -> None:  # noqa: F811
    server, other = SERVER_NAME, "another-server"
    api = local_api
    token = issue(api, "write")["token"]
    opened = tool(api, token, "open_project")
    assert opened["server"]["name"] == server
    before = tool(api, token, "list_working_changes")["files"]

    refused = call(api, token, "create_document", request_key="expected-server-0001", title="엉뚱한 환경",
                   blocks=["x"], expected_server=other)
    assert code_of(refused) == "environment_mismatch"
    assert refused["structuredContent"]["error"]["status"] == 409
    assert refused["structuredContent"]["error"]["details"] == {"expected_server": other, "server": server}
    for name, arguments in (("edit_document", {"document_id": "doc_none", "expected_digest": "0" * 64,
                                               "operations": [{"op": "delete_block", "block_id": "blk_none"}]}),
                            ("edit_sheet", {"sheet_id": "sheet_none", "expected_schema_digest": "0" * 64,
                                            "operations": [{"op": "delete_rows", "row_ids": ["row_none"]}]})):
        reply = call(api, token, name, request_key="expected-server-0002", expected_server=other, **arguments)
        assert code_of(reply) == "environment_mismatch", (name, reply)
    assert tool(api, token, "list_working_changes")["files"] == before
    assert "엉뚱한 환경" not in {item["title"] for item in tool(api, token, "open_project")["resources"]}

    # The matching name and an omitted name both write; a retry with or without the name is the same request.
    made = call(api, token, "create_document", request_key="expected-server-0003", title="맞는 환경",
                blocks=["x"], expected_server=server)
    assert not made["isError"], made
    again = call(api, token, "create_document", request_key="expected-server-0003", title="맞는 환경", blocks=["x"])
    assert again["structuredContent"]["replayed"] is True
    assert again["structuredContent"]["document_id"] == made["structuredContent"]["document_id"]
    plain = call(api, token, "create_document", request_key="expected-server-0004", title="이름 없음", blocks=["x"])
    assert not plain["isError"], plain


def test_both_eras_refuse_and_name_the_same_server(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    modern = result(api, token, "tools/call", name="create_document", arguments={
        "project_id": api.project_id, "request_key": "expected-server-0101", "title": "t", "blocks": ["b"],
        "expected_server": "gamedocpro"})
    assert code_of(modern) == "environment_mismatch"
    discovered = result(api, token, "server/discover")["_meta"]["io.modelcontextprotocol/serverInfo"]["name"]
    started = rpc(api, token, "initialize", protocolVersion="2025-11-25").json()["result"]["serverInfo"]["name"]
    opened = result(api, token, "tools/call", name="open_project", arguments={"project_id": api.project_id})
    assert discovered == started == opened["structuredContent"]["server"]["name"] == "gamedocpro-local"
    instructions = result(api, token, "server/discover")["instructions"]
    assert "expected_server" in instructions and "gamedocpro-local" in instructions


def test_scope_and_format_are_checked_first(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    reader = issue(api)["token"]
    denied = rpc(api, reader, "tools/call", name="create_document", arguments={
        "project_id": api.project_id, "request_key": "expected-server-0201", "title": "t", "blocks": ["b"],
        "expected_server": "gamedocpro"})
    assert denied.status_code == 403  # a read connection learns nothing about other environments
    writer = issue(api, "write")["token"]
    for bad in ("GameDocPro", "gamedocpro dev", "-dev", "x" * 65, ""):
        reply = call(api, writer, "create_document", request_key="expected-server-0202", title="t", blocks=["b"],
                     expected_server=bad)
        assert code_of(reply) == "invalid_request", bad
