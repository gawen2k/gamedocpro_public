"""Write scope of the planning connections (ADR 0111).

A read connection neither lists nor runs the write tools; a write connection saves uncommitted work.
``create_document`` is the write call; its own contract is covered in ``test_planning_documents``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from document_files import document_files
from gdp.planning import WRITE_TOOLS
from gdp.planning_api import LOCAL_MCP_PATH
from planning_fixture import PlanningEnv, connect, planning_env

pytestmark = pytest.mark.integration


def key(label: str) -> str:
    return (label + "-" * 16)[:40]


def rpc(env: PlanningEnv, access: str, method: str, **params: object):  # type: ignore[no-untyped-def]
    return env.client.post(LOCAL_MCP_PATH, headers={"Authorization": f"Bearer {access}"},
                           json={**env.init, "id": 7, "method": method, "params": params})


def write_call(env: PlanningEnv, access: str, request_key: str, text: str):  # type: ignore[no-untyped-def]
    return rpc(env, access, "tools/call", name="create_document", arguments={
        "project_id": env.project, "request_key": request_key, "title": text, "blocks": [text]})


def created(env: PlanningEnv) -> list[Path]:
    """Documents created through the write tool; the fixture's own documents are in docs/exploration."""
    return [path for path in document_files(env.repo) if path.parent.name == "general"]


def test_only_a_write_connection_lists_and_runs_the_write_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        names = {tool["name"] for tool in rpc(env, env.access, "tools/list").json()["result"]["tools"]}
        assert "create_document" not in names and {"open_project", "get_context"} <= names
        denied = write_call(env, env.access, key("denied"), "읽기 연결")
        assert denied.status_code == 403 and denied.json()["id"] == 7
        assert created(env) == []

        access = connect(env.api, "write")
        tools = {tool["name"]: tool for tool in rpc(env, access, "tools/list").json()["result"]["tools"]}
        assert tools["create_document"]["annotations"] == {
            "title": "문서 만들기", "readOnlyHint": False, "destructiveHint": False, "openWorldHint": False,
            "idempotentHint": True}
        # Only the document, sheet and media tools write; every other tool reads on any connection (ADR 0111).
        # The commit tool reads by default and writes on dry_run false (ADR 0121), so it is not read-only.
        assert WRITE_TOOLS == {
            "create_document", "create_documents", "edit_document", "edit_documents",
            "replace_section", "append_to_section", "start_document_upload", "complete_document_upload",
            "edit_sheet", "start_media_upload", "complete_media_upload",
        }
        writing = WRITE_TOOLS | {"commit_working_changes"}
        assert all(tool["annotations"]["readOnlyHint"] is (name not in writing) for name, tool in tools.items())

        response = write_call(env, access, key("with-access"), "쓰기 연결로 저장")
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
        assert not result["isError"] and result["structuredContent"]["saved"] is True
        assert len(created(env)) == 1
        # Naming a write tool on the read connection never upgrades it.
        assert write_call(env, env.access, key("viewer"), "x").status_code == 403
        assert len(created(env)) == 1
