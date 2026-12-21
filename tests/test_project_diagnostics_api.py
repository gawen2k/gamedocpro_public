"""Real Git/SQLite HTTP diagnostics enforce read authority and preserve state."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.project_config import ProjectError
from gdp.project_diagnostics_contracts import ProjectDiagnosticsExport, ProjectDiagnosticsView
from gdp.project_diagnostics_observation import ProjectDiagnosticsObserver
from gdp.projects import ProjectStore
from gdp.search_index import SearchIndex

from test_history_api import original_files, private_files
from test_project_api import project_api as project_api
from test_workspace_api import WorkspaceAPI, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration



def test_diagnostic_get_export_and_cold_shutdown_do_not_initialize_state_or_flush(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    originals, private = original_files(api.repo), private_files(state)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    with patch("gdp.storage.WorkspaceStorage.commit_selected") as flush, \
         patch("gdp.storage.WorkspaceStorage._recover") as recover, \
         patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule:
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as cold:
            token = cold.get("/api/v1/local-session").json()["token"]
            for suffix, model in (("", ProjectDiagnosticsView), ("/export", ProjectDiagnosticsExport)):
                response = cold.get(api.path("diagnostics" + suffix), headers={"X-GDP-Session": token})
                assert response.status_code == 200, response.text
                result = model.model_validate(response.json())
                assert result.storage.journal == "uninitialized" and result.git.head_oid == head
                assert response.headers["cache-control"] == "no-store"
                if suffix:
                    assert response.headers["content-disposition"].startswith("attachment;")
                    assert str(api.repo) not in response.text and "branch" not in response.json()["git"]
        assert flush.call_count == recover.call_count == schedule.call_count == 0
    assert originals == original_files(api.repo) and private == private_files(state)
    assert head == git(api.repo, "rev-parse", "HEAD") and index == (api.repo / ".git/index").read_bytes()


def test_v2_cache_diagnostics_and_export_remain_readonly_after_explicit_rebuild(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    rebuilt = api.post("search/rebuild", {})
    assert rebuilt.status_code == 200, rebuilt.text
    assert rebuilt.json()["cache"]["index_version"] == "parkd-search-v2"
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    originals, private = original_files(api.repo), private_files(state)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    with patch.object(SearchIndex, "__init__", side_effect=AssertionError("diagnostics must not activate search")), \
         patch("gdp.storage.WorkspaceStorage.commit_selected", side_effect=AssertionError("no diagnostic flush")), \
         patch("gdp.storage.WorkspaceStorage._recover", side_effect=AssertionError("no diagnostic recovery")), \
         patch("gdp.workspace_api.WorkspaceHub.schedule", side_effect=AssertionError("no diagnostic scheduling")):
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as cold:
            token = cold.get("/api/v1/local-session").json()["token"]
            for suffix, model in (("", ProjectDiagnosticsView), ("/export", ProjectDiagnosticsExport)):
                response = cold.get(api.path("diagnostics" + suffix), headers={"X-GDP-Session": token})
                assert response.status_code == 200, response.text
                value = model.model_validate(response.json())
                assert value.cache.state == "current" and value.cache.status == "ready"
                assert value.cache.indexed_count == rebuilt.json()["cache"]["indexed_count"]
    assert originals == original_files(api.repo) and private == private_files(state)
    assert head == git(api.repo, "rev-parse", "HEAD") and index == (api.repo / ".git/index").read_bytes()


@pytest.mark.parametrize("query", ["path=/etc/passwd", "command=status", "rebuild=true", "storage=local"])
def test_query_contract_is_closed_before_observation(workspace_api: WorkspaceAPI, query: str) -> None:
    with patch.object(ProjectDiagnosticsObserver, "source", side_effect=AssertionError("invalid query must not observe")):
        response = workspace_api.client.get(workspace_api.path("diagnostics?" + query), headers=workspace_api.headers())
    assert response.status_code == 422


def test_current_local_authority_and_other_project_are_required(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    assert api.client.get(api.path("diagnostics")).status_code == 401
    assert api.client.get(api.path("diagnostics/export"), headers={"X-GDP-Session": "invalid"}).status_code == 401
    assert api.client.get("/api/v1/projects/proj_missing/diagnostics", headers=api.headers()).status_code == 404
    assert api.client.post(api.path("diagnostics"), headers=api.headers(), json={}).status_code == 405


@pytest.mark.parametrize("suffix", ["", "/export"])
def test_late_local_authority_overrides_observed_values_and_private_errors(workspace_api: WorkspaceAPI, suffix: str) -> None:
    api = workspace_api
    original = ProjectDiagnosticsObserver.runtime
    denied = False
    paths = ProjectStore.workspace_paths

    def read(self: ProjectDiagnosticsObserver):
        nonlocal denied
        value = original(self)
        denied = True
        return value

    def current(self: ProjectStore, *args, **kwargs):
        if denied:
            raise ProjectError("project_missing", "프로젝트를 찾을 수 없습니다.", 404)
        return paths(self, *args, **kwargs)

    with patch.object(ProjectDiagnosticsObserver, "runtime", read), patch.object(ProjectStore, "workspace_paths", current):
        response = api.client.get(api.path("diagnostics" + suffix), headers=api.headers())
    assert response.status_code == 404 and "observed_at" not in response.text and str(api.repo) not in response.text
