"""The offline MCP edge, token lifecycle, original writes and stdio transport."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from uuid import uuid4

import pytest
from document_files import document_file
from fastapi.testclient import TestClient
from gdp.api import create_app
from gdp.contracts import new_id
from gdp.planning_api import LOCAL_MCP_PATH
from gdp.project_config import ProjectSettings
from test_project_backup_api import backup
from test_workspace_api import ORIGIN, WorkspaceAPI, create_document, git

pytestmark = pytest.mark.integration


@pytest.fixture
def local_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("gdp.workspace_api.WorkspaceHub.schedule", lambda *_args, **_kwargs: None)
    local = tmp_path / "projects"
    local.mkdir()
    settings = ProjectSettings(state_dir=tmp_path / "state", default_parent=local)
    app = create_app(project_settings=settings)
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 48001)) as client:
        token = client.get("/api/v1/local-session").json()["token"]
        response = client.post("/api/v1/projects", headers={"Origin": ORIGIN, "X-GDP-Session": token,
                               "Idempotency-Key": new_id("req")},
                               json={"name": "Offline planning", "parent_path": str(local),
                                     "folder_name": "originals"})
        assert response.status_code == 201, response.text
        created = response.json()
        yield WorkspaceAPI(client, settings, created["id"], Path(created["local_path"]), token)


def issue(api: WorkspaceAPI, scope: str = "read", *, allow_commit: bool = False) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "Test client", "scope": scope}
    if allow_commit:
        body["allow_commit"] = True
    response = api.post("planning/local/tokens", body)
    assert response.status_code == 201, response.text
    value: dict[str, Any] = response.json()
    return value


def rpc(api: WorkspaceAPI, token: str, method: str, **params: Any):
    return api.client.post(LOCAL_MCP_PATH, headers={"Authorization": "Bearer " + token}, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
    })


def tool(api: WorkspaceAPI, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    response = rpc(api, token, "tools/call", name=name, arguments={"project_id": api.project_id, **arguments})
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert not result["isError"], result
    value: dict[str, Any] = result["structuredContent"]
    return value


def test_loopback_origin_scope_revoke_and_token_exclusion_from_backup(local_api: WorkspaceAPI) -> None:
    api = local_api
    payload = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    token = issue(api)
    bearer = {"Authorization": "Bearer " + token["token"]}
    assert api.client.post(LOCAL_MCP_PATH, headers={"X-GDP-Session": api.token}, json=payload).status_code == 401
    assert api.client.post(LOCAL_MCP_PATH, headers={**bearer, "Origin": ORIGIN}, json=payload).status_code == 403
    assert api.client.post(LOCAL_MCP_PATH, headers={**bearer, "Host": "planning.example.test"}, json=payload).status_code == 400
    tools = rpc(api, token["token"], "tools/list").json()["result"]["tools"]
    assert "create_document" not in {item["name"] for item in tools}
    assert rpc(api, token["token"], "tools/call", name="create_document", arguments={}).status_code == 403
    items = api.get("planning/local/tokens")["items"]
    assert items == [{**{k: v for k, v in token.items() if k not in {"token", "last_used_at"}},
                      "last_used_at": items[0]["last_used_at"]}]
    assert items[0]["last_used_at"] is not None
    database = api.settings.state_dir / "planning-local" / "tokens.sqlite3"
    assert token["token"].encode() not in database.read_bytes()
    assert not database.is_relative_to(api.repo)
    saved = backup(api)
    archive = api.client.get(api.path("backups/" + saved["id"] + "/content"), headers=api.headers())
    assert archive.status_code == 200
    with zipfile.ZipFile(io.BytesIO(archive.content)) as bundle:
        assert not any("tokens.sqlite3" in name or "planning-local" in name for name in bundle.namelist())
        assert all(token["token"].encode() not in bundle.read(name) for name in bundle.namelist())
    assert api.post("planning/local/tokens/" + token["id"] + "/revoke", {}).status_code == 204
    assert rpc(api, token["token"], "ping").status_code == 401
    assert api.get("planning/local/tokens") == {"items": []}


def test_local_write_token_edits_saved_originals_without_committing(local_api: WorkspaceAPI) -> None:
    api = local_api
    document, _ = create_document(api)
    api.commit_all()
    configured = api.client.put(api.path("local-contributor"), headers=api.headers(), json={"name": "로컬 기획자"})
    assert configured.status_code == 200, configured.text
    token = issue(api, "write")["token"]
    source = document_file(api.repo, document)
    read = tool(api, token, "read_source", targets=[{"resource_id": document}])
    [original] = read["sources"]
    head = git(api.repo, "rev-parse", "HEAD")
    edited = tool(api, token, "edit_document", document_id=document, request_key="local-edit-" + "-" * 16,
                  expected_digest=original["reference"]["digest"],
                  operations=[{"op": "update_metadata", "tags": ["오프라인"]}])
    assert edited["saved"] is True and edited["committed"] is False
    assert "오프라인" in source.read_text()
    assert git(api.repo, "rev-parse", "HEAD") == head
    result = api.commit_all()
    assert result is not None
    entry = api.get("git/log")["commits"][0]
    assert entry["contributors"] == ["외부 AI 연결자: 로컬 기획자"] and not entry["contributors_unknown"]


def test_stdio_forwards_loopback_and_reports_a_stopped_app(local_api: WorkspaceAPI) -> None:
    api = local_api
    token = issue(api)["token"]
    message = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'

    class BridgeFixture(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            content = self.rfile.read(int(self.headers["Content-Length"]))
            response = api.client.post(self.path, content=content, headers={
                "Authorization": self.headers["Authorization"], "Content-Type": self.headers["Content-Type"],
            })
            self.send_response(response.status_code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(response.content)

        def log_message(self, _format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), BridgeFixture) as server:
        port = server.server_address[1]
        environment = {**os.environ, "GDP_PLANNING_LOCAL_URL": f"http://127.0.0.1:{port}{LOCAL_MCP_PATH}",
                       "GDP_PLANNING_LOCAL_TOKEN": token}
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            cli = subprocess.run([sys.executable, "-B", "-m", "gdp.planning_stdio"],
                                 input=message, capture_output=True, env=environment, timeout=15, check=True)
            assert json.loads(cli.stdout) == rpc(api, token, "tools/list").json()
        finally:
            server.shutdown()
            worker.join()
    stopped = subprocess.run([sys.executable, "-B", "-m", "gdp.planning_stdio"],
                             input=message, capture_output=True, env=environment, timeout=15, check=True)
    assert json.loads(stopped.stdout)["error"]["code"] == -32000


def test_assistant_resumes_with_the_original_connection_and_supports_retry(
    local_api: WorkspaceAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cli = tmp_path / "claude"
    cli.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "sys.stdin.read()\n"
        "print(json.dumps({'type': 'result', 'is_error': False}))\n",
        encoding="utf-8",
    )
    cli.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    api = local_api
    path = "assistant/runs"

    def start(**options: Any) -> dict[str, Any]:
        response = api.post(path, {"provider": "claude", "message": "Fixture", **options})
        assert response.status_code == 201, response.text
        return response.json()

    def finished(run: dict[str, Any]) -> dict[str, Any]:
        deadline = monotonic() + 5
        while monotonic() < deadline and run["status"] == "running":
            sleep(0.02)
            run = api.get(f"{path}/{run['id']}")
        assert run["status"] == "done", run
        return run

    request_id = uuid4().hex
    first = finished(start(request_id=request_id))
    assert first["scope"] == "read"
    assert start(request_id=request_id)["id"] == first["id"]

    for change in ({"transport": "mcp"}, {"scope": "write"}):
        denied = api.post(path, {"provider": "claude", "message": "Fixture", "session": first["session"], **change})
        assert denied.status_code == 409
        assert denied.json()["detail"]["code"] == "assistant_session_unknown"

    follow_up = finished(start(session=first["session"]))
    assert follow_up["conversation_id"] == first["conversation_id"]
    assert [run["id"] for run in api.get(path)["items"]] == [first["id"], follow_up["id"]]
    assert api.client.get(api.path(path)).status_code == 401

    forgotten = api.client.request("DELETE", api.path(f"assistant/conversations/{first['conversation_id']}"),
                                   headers=api.headers(), json={})
    assert forgotten.status_code == 200
    assert api.get(path)["items"] == []
