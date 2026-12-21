"""Security and environment separation of the product skills over MCP (docs/dev/agent-compatibility.md).

Skills are guidance with no project data. These tests pin that the server, not the skills, keeps
connections in their environment and project, and that reading skills grants nothing.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from gdp.planning_api import LOCAL_MCP_PATH
from gdp.skills_catalog import load_catalog
from planning_fixture import planning_env
from test_planning_local import issue, local_api, rpc  # noqa: F401  (fixture)
from test_planning_mcp_modern import body, error, headers_for, result, send
from test_workspace_api import WorkspaceAPI

pytestmark = pytest.mark.integration

CATALOG = load_catalog()
SKILL_TEXT = [item.data.decode() for skill in CATALOG.skills for item in skill.files]


def test_discover_names_the_server_and_skills_stay_neutral(local_api: WorkspaceAPI) -> None:  # noqa: F811
    token = issue(local_api)["token"]
    discovered = result(local_api, token, "server/discover")
    assert discovered["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "gamedocpro-local"
    assert "GameDocPro 로컬 실행 환경" in discovered["instructions"]
    # The server identity comes from the server, not from the skills.
    listed = result(local_api, token, "skills/list")["skills"]
    assert [[item["digest"] for item in entry["resources"]] for entry in listed] == [
        [item.digest for item in skill.files] for skill in CATALOG.skills]


def test_skills_carry_no_project_data_or_connection_state(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    reader, writer = issue(api)["token"], issue(api, "write")["token"]
    read_list = send(api, reader, body("skills/list")).json()["result"]
    assert read_list == send(api, writer, body("skills/list")).json()["result"]
    served = json.dumps(read_list, ensure_ascii=False) + "".join(
        result(api, reader, "resources/read", uri=item["uri"])["contents"][0]["text"]
        for entry in read_list["skills"] for item in entry["resources"])
    for secret in (api.project_id, str(api.repo), reader, writer, "Offline planning"):
        assert secret not in served
    assert not re.search(r"https?://", served)


def test_skills_need_a_valid_connection(local_api: WorkspaceAPI) -> None:  # noqa: F811
    for payload in (body("skills/list"), body("resources/read", uri="skill://gamedocpro-session/SKILL.md")):
        unauthenticated = local_api.client.post("/api/v1/planning/local/mcp", json=payload, headers=headers_for(payload))
        assert unauthenticated.status_code == 401
        wrong = send(local_api, "x" * 43, payload)
        assert wrong.status_code == 401


@pytest.mark.parametrize("uri", [
    "skill://gamedocpro-session/./SKILL.md", "skill://gamedocpro-session/%2e%2e/manifest.toml",
    "skill://gamedocpro-session/../gamedocpro-sheet-editing/SKILL.md", "skill://gamedocpro-session/SKILL.md?x=1",
    "skill://gamedocpro-session/SKILL.md#top", "SKILL://gamedocpro-session/SKILL.md", "skill:///etc/passwd",
    "skill://manifest.toml", "skill://gamedocpro-session/", "skill://gamedocpro-session/references/../SKILL.md",
])
def test_skill_files_resolve_only_exact_uris(local_api: WorkspaceAPI, uri: str) -> None:  # noqa: F811
    error(send(local_api, issue(local_api)["token"], body("resources/read", uri=uri)), 200, -32602)


def test_local_connection_stays_in_its_project(local_api: WorkspaceAPI) -> None:  # noqa: F811
    """A tool call naming another project fails in both eras; nothing falls back to a different project."""
    token = issue(local_api, "write")["token"]
    other = "proj_" + "z" * 26
    for reply in (result(local_api, token, "tools/call", name="open_project", arguments={"project_id": other}),
                  rpc(local_api, token, "tools/call", name="open_project", arguments={"project_id": other}).json()["result"]):
        assert reply["isError"] and reply["structuredContent"]["error"]["code"] == "project_missing"
    created = result(local_api, token, "tools/call", name="create_document", arguments={
        "project_id": other, "request_key": "security-other-0001", "title": "t", "blocks": ["b"]})
    assert created["isError"] and created["structuredContent"]["error"]["code"] == "project_missing"


def test_reading_skills_grants_no_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        def post(payload: dict[str, Any]) -> Any:
            return env.client.post(LOCAL_MCP_PATH, json=payload, headers={
                "Authorization": f"Bearer {env.access}", **headers_for(payload)})

        for entry in post(body("skills/list")).json()["result"]["skills"]:
            post(body("skills/get", uri=entry["uri"]))
        denied = post(body("tools/call", name="edit_document", arguments={
            "project_id": env.project, "request_key": "security-write-0001", "document_id": "doc_forest_a",
            "expected_digest": "0" * 64, "operations": [{"op": "delete_block", "block_id": "blk_forest_a"}]}))
        assert denied.status_code == 403
        assert sorted((path.name, path.read_bytes()) for path in env.docs.glob("*.md")) == env.originals_before


def test_skill_text_has_no_credentials_or_addresses() -> None:
    for text in SKILL_TEXT:
        assert not re.search(r"https?://|Bearer\s+\S{12,}|-----BEGIN|client_secret", text)


ROOT = Path(__file__).resolve().parents[1]
