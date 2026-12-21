"""AI agent guidance: MCP initialize, write tool notes and the public web endpoint."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from gdp.agent_guidance import AGENT_GUIDANCE_PATH
from gdp.api import create_app
from gdp.planning import CATALOG, WEB_SCREEN_NOTE, WRITE_TOOLS
from gdp.planning_api import LOCAL_MCP_PATH
from gdp.project_config import ProjectSettings
from test_planning_local import issue, local_api, rpc  # noqa: F401  (fixture)
from test_workspace_api import ORIGIN as LOCAL_ORIGIN, WorkspaceAPI

ROOT = Path(__file__).resolve().parents[1]
IDENTIFIER, LABEL, NAME = "local", "로컬 실행", "gamedocpro-local"


def _check_initialize(result: dict[str, object], origin: str) -> None:
    identifier, label, name = IDENTIFIER, LABEL, NAME
    assert result["serverInfo"] == {"name": name, "title": f"GameDocPro ({label})", "version": "0.1.0"}
    instructions = result["instructions"]
    assert isinstance(instructions, str)
    assert f"GameDocPro {label} 환경({origin}, 서버 이름 {name})" in instructions
    assert f"expected_server에 {name}" in instructions
    assert f"GameDocPro {identifier} environment at {origin}" in instructions
    for phrase in ("웹 화면을 조작하지 말고", "read_source", "create_document", "edit_document", "edit_sheet",
                   "list_working_changes", "커밋 전 변경", "변경 사항 화면", "commit_working_changes",
                   "명시적으로 요청한 경우에만", "dry_run", "같은 expected_head·expected_generation",
                   "이 도구로 커밋에 성공한 경우에만 커밋됐다고 말하세요", "푸시는 하지 않습니다", "사용자에게 확인", "사용자를 따르세요", "get_document_outline", "search_project"):
        assert phrase in instructions


def test_write_tool_descriptions_point_away_from_the_web_screen() -> None:
    assert WRITE_TOOLS == {
        "create_document", "create_documents", "edit_document", "edit_documents",
        "replace_section", "append_to_section", "start_document_upload", "complete_document_upload",
        "edit_sheet", "start_media_upload", "complete_media_upload",
    }
    for name in WRITE_TOOLS:
        assert CATALOG[name][1].endswith(WEB_SCREEN_NOTE)
    assert "웹 화면을 조작해 고치지 말고" in WEB_SCREEN_NOTE and "커밋이 아닙니다" in WEB_SCREEN_NOTE
    assert not any(WEB_SCREEN_NOTE in CATALOG[name][1] for name in set(CATALOG) - WRITE_TOOLS)
    # The commit tool is dual-mode (ADR 0121): its preview reads, so it is not a write tool, and it
    # points away from committing through the web screen instead.
    assert "commit_working_changes" not in WRITE_TOOLS
    assert "웹 화면을 조작해 커밋하지 말고" in CATALOG["commit_working_changes"][1]


@pytest.mark.integration
def test_local_mcp_initialize_names_the_server_and_request_origin(local_api: WorkspaceAPI) -> None:  # noqa: F811
    response = rpc(local_api, issue(local_api)["token"], "initialize", protocolVersion="2025-11-25")
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert result["protocolVersion"] == "2025-11-25" and result["capabilities"] == {"tools": {}}
    _check_initialize(result, LOCAL_ORIGIN)


def test_agent_guidance_endpoint(tmp_path: Path) -> None:
    identifier, label, name = IDENTIFIER, LABEL, NAME
    schema = json.loads((ROOT / "schemas/agent-guidance.schema.json").read_text(encoding="utf-8"))
    app = create_app(project_settings=ProjectSettings(state_dir=tmp_path / "state"))
    for origin in (LOCAL_ORIGIN, "http://localhost:8765"):
        with TestClient(app, base_url=origin) as test_client:
            response = test_client.get(AGENT_GUIDANCE_PATH)
        assert response.status_code == 200, response.text
        body = response.json()
        Draft202012Validator(schema).validate(body)
        assert body["environment"] == identifier and body["environment_label"] == label
        assert body["origin"] == origin and body["mcp_url"] == origin + LOCAL_MCP_PATH
        assert body["mcp_server"] == name and body["mcp_title"] == f"GameDocPro ({label})"
        assert f"GameDocPro {label} 환경({origin})" in body["guidance"] and name in body["guidance"]
        assert "변경 사항 화면" in body["guidance"] and "화면 조작을 직접 요청하면 따르세요" in body["guidance"]
        assert body["mcp_url"] in body["summary"]


def test_example_matches_schema() -> None:
    schema = json.loads((ROOT / "schemas/agent-guidance.schema.json").read_text(encoding="utf-8"))
    example = json.loads((ROOT / "examples/agent-guidance/local.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(example)
