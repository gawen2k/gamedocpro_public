"""Project rename (ADR 0123): project.yaml saved as one uncommitted change."""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from gdp.contracts import new_id
from test_workspace_api import WorkspaceAPI, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration


def rename(api: WorkspaceAPI, name: str, digest: str, *, key: str | None = None,
           request_id: str | None = None) -> Any:
    return api.client.put(api.path("name"), headers=api.headers(key), json={
        "request_id": request_id or new_id("req"), "name": name, "expected_digest": digest})


def test_local_rename_saves_project_yaml_without_committing(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    head = git(api.repo, "rev-parse", "HEAD")
    before = yaml.safe_load((api.repo / "project.yaml").read_text(encoding="utf-8"))
    view = api.get("name")
    assert view["name"] == before["name"] and len(view["digest"]) == 64

    key, request_id = new_id("req"), new_id("req")
    response = rename(api, "  새 전투 기획  ", view["digest"], key=key, request_id=request_id)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["saved"] is True and result["committed"] is False and result["name"] == "새 전투 기획"
    assert git(api.repo, "rev-parse", "HEAD") == head

    after = yaml.safe_load((api.repo / "project.yaml").read_text(encoding="utf-8"))
    assert after == {**before, "name": "새 전투 기획"}
    assert api.get("name")["name"] == "새 전투 기획"
    project = api.client.get(f"/api/v1/projects/{api.project_id}", headers=api.headers())
    assert project.status_code == 200 and project.json()["name"] == "새 전투 기획", project.text
    changes = api.get("git/changes")
    assert [item["path"] for item in changes["files"]] == ["project.yaml"]

    replay = rename(api, "  새 전투 기획  ", view["digest"], key=key, request_id=request_id)
    assert replay.status_code == 200, replay.text
    assert replay.json()["operation_id"] == result["operation_id"]

    committed = api.post("git/commit", {"paths": ["project.yaml"], "message": "이름 변경",
                                        "expected_generation": changes["generation"]})
    assert committed.status_code == 200, committed.text
    assert git(api.repo, "show", "HEAD:project.yaml").count("새 전투 기획") == 1


def test_local_rename_refuses_stale_unchanged_and_invalid_names(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    view = api.get("name")
    stale = rename(api, "다른 이름", "0" * 64)
    assert stale.status_code == 412 and stale.json()["detail"]["code"] == "stale_digest", stale.text
    same = rename(api, f" {view['name']} ", view["digest"])
    assert same.status_code == 422 and same.json()["detail"]["code"] == "project_name_unchanged", same.text
    for bad in ("   ", "두 줄\n이름", "가" * 81):
        response = rename(api, bad, view["digest"])
        assert response.status_code == 422, (bad, response.text)
    assert api.get("git/changes")["files"] == []
    assert api.get("name") == view
