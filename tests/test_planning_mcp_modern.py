"""MCP 2026-07-28 era on the planning endpoints and the Skills over MCP extension."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import yaml
from gdp.planning_api import LOCAL_MCP_PATH, PROTOCOLS
from gdp.planning_mcp_modern import (
    META_CAPABILITIES,
    META_SERVER_INFO,
    META_VERSION,
    SKILLS_EXTENSION,
)
from gdp.skills_catalog import load_catalog
from test_planning_local import issue, local_api, rpc  # noqa: F401  (fixture)
from test_workspace_api import WorkspaceAPI

pytestmark = pytest.mark.integration

VERSION = "2026-07-28"
NAMED = {"tools/call": "name", "resources/read": "uri"}


def body(method: str, identifier: object = 1, **params: Any) -> dict[str, Any]:
    meta = {META_VERSION: VERSION, META_CAPABILITIES: {}, "io.modelcontextprotocol/clientInfo": {
        "name": "modern-test", "version": "1.0"}}
    return {"jsonrpc": "2.0", "id": identifier, "method": method, "params": {"_meta": meta, **params}}


def headers_for(payload: dict[str, Any]) -> dict[str, str]:
    values = {"MCP-Protocol-Version": VERSION, "Mcp-Method": payload["method"]}
    named = NAMED.get(payload["method"])
    if named is not None:
        values["Mcp-Name"] = payload["params"][named]
    return values


def send(api: WorkspaceAPI, token: str, payload: dict[str, Any], **extra: str) -> Any:
    return api.client.post(LOCAL_MCP_PATH, json=payload,
                           headers={"Authorization": "Bearer " + token, **headers_for(payload), **extra})


def result(api: WorkspaceAPI, token: str, method: str, **params: Any) -> dict[str, Any]:
    response = send(api, token, body(method, **params))
    assert response.status_code == 200, response.text
    value: dict[str, Any] = response.json()["result"]
    assert value["resultType"] == "complete"
    return value


def error(response: Any, status: int, code: int) -> dict[str, Any]:
    assert response.status_code == status, response.text
    value: dict[str, Any] = response.json()["error"]
    assert value["code"] == code, value
    return value


def test_discover_names_environment_and_skills(local_api: WorkspaceAPI) -> None:  # noqa: F811
    token = issue(local_api)["token"]
    discovered = result(local_api, token, "server/discover")
    assert discovered["supportedVersions"] == [VERSION]
    assert discovered["capabilities"] == {"tools": {}, "resources": {}, "extensions": {SKILLS_EXTENSION: {}}}
    assert discovered["_meta"][META_SERVER_INFO]["name"] == "gamedocpro-local"
    assert "웹 화면을 조작하지 말고" in discovered["instructions"]
    assert discovered["ttlMs"] >= 0 and discovered["cacheScope"] == "public"


def test_tools_match_the_handshake_era(local_api: WorkspaceAPI) -> None:  # noqa: F811
    token = issue(local_api)["token"]
    listed = result(local_api, token, "tools/list")
    assert listed["tools"] == rpc(local_api, token, "tools/list").json()["result"]["tools"]
    assert listed["cacheScope"] == "private" and listed["ttlMs"] >= 0
    arguments = {"project_id": local_api.project_id}
    called = result(local_api, token, "tools/call", name="open_project", arguments=arguments)
    legacy = rpc(local_api, token, "tools/call", name="open_project", arguments=arguments).json()["result"]
    assert called["structuredContent"] == legacy["structuredContent"] and called["isError"] is False
    # A read connection cannot write in either era, with the same response.
    write = {"name": "create_document", "arguments": {**arguments, "request_key": "modern-write-0001",
                                                      "title": "t", "blocks": ["b"]}}
    modern_write = send(local_api, token, body("tools/call", **write))
    legacy_write = rpc(local_api, token, "tools/call", **write)
    assert modern_write.status_code == legacy_write.status_code == 403
    assert modern_write.json()["error"] == legacy_write.json()["error"]


def test_skills_are_listed_with_verifiable_files(local_api: WorkspaceAPI) -> None:  # noqa: F811
    token = issue(local_api)["token"]
    catalog = load_catalog()
    listed = result(local_api, token, "skills/list")
    assert listed["cacheScope"] == "public" and listed["ttlMs"] >= 0 and "nextCursor" not in listed
    assert [entry["frontmatter"]["name"] for entry in listed["skills"]] == [skill.name for skill in catalog.skills]
    for entry in listed["skills"]:
        name = entry["frontmatter"]["name"]
        assert entry["uri"] == f"skill://{name}/SKILL.md"
        assert entry["resources"][0]["uri"] == entry["uri"]
        assert result(local_api, token, "skills/get", uri=entry["uri"])["skill"] == entry
        for item in entry["resources"]:
            read = result(local_api, token, "resources/read", uri=item["uri"])
            assert read["cacheScope"] == "public"
            [content] = read["contents"]
            assert content["uri"] == item["uri"] and content["mimeType"] == "text/markdown"
            data = content["text"].encode()
            assert item["size"] == len(data) and item["digest"] == "sha256:" + hashlib.sha256(data).hexdigest()
            if item["uri"] == entry["uri"]:
                # The host verifies the entry against the served SKILL.md frontmatter.
                header = content["text"].split("---\n", 2)[1]
                assert yaml.safe_load(header) == entry["frontmatter"]
    assert result(local_api, token, "resources/list")["resources"] == []


def test_skills_unknown_targets_and_cursors(local_api: WorkspaceAPI) -> None:  # noqa: F811
    token = issue(local_api)["token"]
    for method, params in (("skills/get", {"uri": "skill://gamedocpro-none/SKILL.md"}),
                           ("resources/read", {"uri": "skill://gamedocpro-session/../manifest.toml"}),
                           ("resources/read", {"uri": "file:///etc/passwd"}),
                           ("skills/list", {"cursor": "next"})):
        error(send(local_api, token, body(method, **params)), 200, -32602)


def test_request_metadata_and_headers_are_checked(local_api: WorkspaceAPI) -> None:  # noqa: F811
    token = issue(local_api)["token"]
    auth = {"Authorization": "Bearer " + token}
    payload = body("tools/list")
    no_meta = {**payload, "params": {}}
    error(local_api.client.post(LOCAL_MCP_PATH, json=no_meta, headers={**auth, **headers_for(payload)}), 400, -32602)
    error(send(local_api, token, payload, **{"Mcp-Method": "tools/call"}), 400, -32020)
    error(send(local_api, token, payload, **{"MCP-Protocol-Version": "2025-11-25"}), 400, -32020)
    missing = local_api.client.post(LOCAL_MCP_PATH, json=payload, headers=auth)  # body names the era, header absent
    error(missing, 400, -32020)
    call = body("tools/call", name="list_projects", arguments={})
    error(send(local_api, token, call, **{"Mcp-Name": "open_project"}), 400, -32020)
    # A newer revision in both places, and an unknown header on a request without metadata.
    newer = body("tools/list")
    newer["params"]["_meta"][META_VERSION] = "2099-01-01"
    unsupported = error(send(local_api, token, newer, **{"MCP-Protocol-Version": "2099-01-01"}), 400, -32022)
    assert unsupported["data"]["supported"][0] == VERSION and set(PROTOCOLS) <= set(unsupported["data"]["supported"])
    assert unsupported["data"]["requested"] == "2099-01-01"
    plain = {"jsonrpc": "2.0", "id": 7, "method": "tools/list"}
    assert error(local_api.client.post(LOCAL_MCP_PATH, json=plain, headers={
        **auth, "MCP-Protocol-Version": "2099-01-01"}), 400, -32022)["data"]["supported"][0] == VERSION
    error(send(local_api, token, body("prompts/list")), 404, -32601)
    note = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": body("x")["params"]}
    assert local_api.client.post(LOCAL_MCP_PATH, json=note, headers={**auth, **headers_for({**note})}).status_code == 202


def test_handshake_era_is_unchanged_and_offers_no_skills(local_api: WorkspaceAPI) -> None:  # noqa: F811
    token = issue(local_api)["token"]
    started = rpc(local_api, token, "initialize", protocolVersion="2025-11-25").json()["result"]
    assert started["capabilities"] == {"tools": {}}
    assert rpc(local_api, token, "skills/list").json()["error"]["code"] == -32601
    assert rpc(local_api, token, "resources/read", uri="skill://gamedocpro-session/SKILL.md").json()["error"]["code"] == -32601


def test_invalid_skill_source_offers_no_skills(local_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr("gdp.planning_api.product_skills", lambda: None)
    token = issue(local_api)["token"]
    assert result(local_api, token, "server/discover")["capabilities"] == {"tools": {}}
    error(send(local_api, token, body("skills/list")), 404, -32601)
    assert result(local_api, token, "tools/list")["tools"]


def test_stdio_bridge_sends_modern_headers(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api)["token"]
    forwarded = ("Authorization", "Content-Type", "MCP-Protocol-Version", "Mcp-Method", "Mcp-Name")

    class Bridge(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content = self.rfile.read(int(self.headers["Content-Length"]))
            response = api.client.post(self.path, content=content, headers={
                name: self.headers[name] for name in forwarded if self.headers[name] is not None})
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(response.content)

        def log_message(self, _format: str, *args: object) -> None:
            pass

    messages = [body("server/discover"), body("resources/read", 2, uri="skill://gamedocpro-session/SKILL.md"),
                body("tools/call", 3, name="list_projects", arguments={})]
    with ThreadingHTTPServer(("127.0.0.1", 0), Bridge) as server:
        environment = {**os.environ, "GDP_PLANNING_LOCAL_TOKEN": token,
                       "GDP_PLANNING_LOCAL_URL": f"http://127.0.0.1:{server.server_address[1]}{LOCAL_MCP_PATH}"}
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            stdin = b"".join(json.dumps(item).encode() + b"\n" for item in messages)
            cli = subprocess.run([sys.executable, "-B", "-m", "gdp.planning_stdio"], input=stdin,
                                 capture_output=True, env=environment, timeout=15, check=True)
        finally:
            server.shutdown()
            worker.join()
    replies = [json.loads(line) for line in cli.stdout.splitlines()]
    assert [reply["id"] for reply in replies] == [1, 2, 3]
    assert all(reply["result"]["resultType"] == "complete" for reply in replies), replies
    assert replies[0]["result"]["capabilities"]["extensions"] == {SKILLS_EXTENSION: {}}
