"""An isolated local project with two related documents and a read-only MCP connection."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.contracts import new_id
from gdp.planning_api import LOCAL_MCP_PATH
from gdp.project_config import ProjectSettings
from test_workspace_api import ORIGIN, WorkspaceAPI, git


@dataclass
class PlanningEnv:
    api: WorkspaceAPI
    client: TestClient
    project: str
    repo: Path
    docs: Path
    init: dict[str, object]
    access: str
    head_before: str
    originals_before: list[tuple[str, bytes]]
    rpc: Callable[..., dict[str, object]]


def connect(api: WorkspaceAPI, scope: str = "read", *, allow_commit: bool = False) -> str:
    """The token of a new local AI connection."""
    body: dict[str, Any] = {"name": "Test client", "scope": scope}
    if allow_commit:
        body["allow_commit"] = True
    response = api.post("planning/local/tokens", body)
    assert response.status_code == 201, response.text
    return str(response.json()["token"])


@contextmanager
def planning_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[PlanningEnv]:
    local = tmp_path / "projects"
    local.mkdir()
    settings = ProjectSettings(state_dir=tmp_path / "state", default_parent=local)
    app = create_app(project_settings=settings)
    with TestClient(app, base_url=ORIGIN, client=("127.0.0.1", 48001)) as client:
        session = client.get("/api/v1/local-session").json()["token"]
        created = client.post("/api/v1/projects", headers={
            "Origin": ORIGIN, "X-GDP-Session": session, "Idempotency-Key": new_id("req"),
        }, json={"name": "기획 프로젝트", "parent_path": str(local), "folder_name": "originals"})
        assert created.status_code == 201, created.text
        project, repo = created.json()["id"], Path(created.json()["local_path"])
        api = WorkspaceAPI(client, settings, project, repo, session)
        example = (Path(__file__).parents[1] / "examples/documents/captured-idea.md").read_text()
        docs = repo / "docs" / "exploration"
        docs.mkdir(parents=True)
        for label, status, body in (("a", "approved", "숲 입구 규칙. 달빛이 비친다."),
                                    ("b", "review", "숲 입구 미결 사항. 날씨 조건을 검토한다.")):
            text = (example.replace("doc_captured_idea", f"doc_forest_{label}")
                    .replace("blk_captured_idea", f"blk_forest_{label}")
                    .replace("status: idea", f"status: {status}")
                    .replace("source_capture_id: capture_example\n", "")
                    .replace("숲 입구 분위기의 자리표시자입니다.", body))
            (docs / f"doc_forest_{label}.md").write_text(text)
        access = connect(api)
        init: dict[str, object] = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                   "params": {"protocolVersion": "2025-11-25"}}
        assert client.post(LOCAL_MCP_PATH, json=init).status_code == 401

        def rpc(method: str, **params: object) -> dict[str, object]:
            response = client.post(LOCAL_MCP_PATH, headers={"Authorization": f"Bearer {access}"},
                                   json={**init, "method": method, "params": params})
            assert response.status_code == 200, response.text
            result: dict[str, object] = response.json()["result"]
            return result

        yield PlanningEnv(api, client, project, repo, docs, init, access, git(repo, "rev-parse", "HEAD"),
                          sorted((path.name, path.read_bytes()) for path in docs.glob("*.md")), rpc)
