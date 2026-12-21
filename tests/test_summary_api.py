"""Actual temporary HTTP/Git summaries and late read/write authorization."""
from __future__ import annotations

import time
from dataclasses import replace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.contracts import new_id
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.summary_snapshot import SummarySnapshot
from test_history_api import original_files, private_files
from test_workspace_api import WorkspaceAPI, create_document, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration



def test_cold_summary_observation_never_initializes_recovers_schedules_or_runs_model(workspace_api):
    api = workspace_api
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    originals, private = original_files(api.repo), private_files(state)
    with patch("gdp.storage.WorkspaceStorage._recover", side_effect=AssertionError("no recovery")), \
         patch("gdp.storage.WorkspaceStorage.commit_selected", side_effect=AssertionError("no flush")), \
         patch("gdp.workspace_api.WorkspaceHub.schedule", side_effect=AssertionError("no scheduling")):
        with TestClient(create_app(project_settings=api.settings),
                        base_url="http://127.0.0.1:8765") as cold:
            token = cold.get("/api/v1/local-session").json()["token"]
            response = cold.get(api.path("summaries"), headers={"X-GDP-Session": token})
            assert response.status_code == 200, response.text
            assert response.json()["state"] in {"missing", "unverified"} and response.json()["coverage"] == "empty"
            assert response.headers["cache-control"] == "no-store" and response.headers["etag"]
    assert original_files(api.repo) == originals and private_files(state) == private


@pytest.mark.parametrize("query", ["scope=module", "module=../../private", "scope=project&scope=module", "path=/etc/passwd", "storage=local"])
def test_summary_query_is_closed_before_reading_originals(workspace_api, query):
    with patch.object(SummarySnapshot, "read", side_effect=AssertionError("query cannot read")):
        response = workspace_api.client.get(workspace_api.path("summaries?" + query), headers=workspace_api.headers())
    assert response.status_code == 422, response.text


def test_late_read_authority_removes_completed_summary_observation(workspace_api):
    api = workspace_api
    read, paths, denied = SummarySnapshot.read, ProjectStore.workspace_paths, False
    def observed(self):
        nonlocal denied
        value = read(self)
        denied = True
        return value
    def current(self, *args, **kwargs):
        if denied: raise ProjectError("project_missing", "프로젝트 없음", 404)
        return paths(self, *args, **kwargs)
    with patch.object(SummarySnapshot, "read", observed), patch.object(ProjectStore, "workspace_paths", current):
        response = api.client.get(api.path("summaries"), headers=api.headers())
    assert response.status_code == 404 and "manifest_digest" not in response.text
