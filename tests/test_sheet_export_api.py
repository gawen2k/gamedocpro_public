"""Actual HTTP saved-sheet downloads preserve originals, queue and authority."""
from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.sheet_export_snapshot import SheetExportSnapshot

from test_history_api import original_files, private_files
from test_project_api import project_api as project_api
from test_sheet_api import create_sheet
from test_workspace_api import WorkspaceAPI, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration



@pytest.mark.parametrize("format", ["csv", "tsv"])
def test_cold_http_download_preserves_pending_index_state_and_has_bounded_binary_headers(workspace_api: WorkspaceAPI, format: str) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    originals, private = original_files(api.repo), private_files(state)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    with patch("gdp.storage.WorkspaceStorage.commit_selected") as flush, patch("gdp.storage.WorkspaceStorage._recover") as recover, \
         patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule:
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as cold:
            token = cold.get("/api/v1/local-session").json()["token"]
            response = cold.get(api.path(f"sheets/{sheet_id}/export?format={format}"), headers={"X-GDP-Session": token})
            assert response.status_code == 200, response.text
            assert response.headers["content-type"] == "application/zip" and response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["content-disposition"] == 'attachment; filename="parkd-sheet-export.zip"'
            assert int(response.headers["content-length"]) == len(response.content)
            assert response.headers["x-gdp-export-sha256"] == hashlib.sha256(response.content).hexdigest()
            assert response.headers["x-gdp-project-id"] == api.project_id and response.headers["x-gdp-sheet-id"] == sheet_id
            assert response.headers["x-gdp-export-format"] == format and response.headers["cache-control"] == "no-store"
        assert flush.call_count == recover.call_count == schedule.call_count == 0
    assert original_files(api.repo) == originals and private_files(state) == private
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index


@pytest.mark.parametrize("query", ["path=/etc/passwd", "format=xlsx", "format=csv&format=tsv", "storage=local", "columns=col_private"])
def test_download_query_is_closed_before_source_reads(workspace_api: WorkspaceAPI, query: str) -> None:
    api = workspace_api
    with patch.object(SheetExportSnapshot, "read", side_effect=AssertionError("invalid request must not read")):
        response = api.client.get(api.path(f"sheets/sheet_missing/export?{query}"), headers=api.headers())
    assert response.status_code == 422


def test_download_current_authority_and_fixed_sheet_scope_are_required(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    assert api.client.get(api.path("sheets/sheet_missing/export")).status_code == 401
    assert api.client.get(api.path("sheets/doc_wrong/export"), headers=api.headers()).status_code == 422
    assert api.client.get(api.path("sheets/sheet_missing/export"), headers=api.headers()).status_code == 404
    assert api.client.post(api.path("sheets/sheet_missing/export"), headers=api.headers(), json={}).status_code == 405


@pytest.mark.parametrize("private_error", [False, True])
def test_late_project_authority_denial_overrides_completed_zip(workspace_api: WorkspaceAPI, private_error: bool) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    final = SheetExportSnapshot.final_check
    paths = ProjectStore.workspace_paths
    denied = False

    def final_check(self):
        nonlocal denied
        final(self)
        denied = True
        if private_error:
            raise ProjectError("private_error", "Private raw source " + str(api.repo), 422)

    def current(self, *args, **kwargs):
        if denied:
            raise ProjectError("project_missing", "프로젝트를 찾을 수 없습니다.", 404)
        return paths(self, *args, **kwargs)

    with patch.object(SheetExportSnapshot, "final_check", final_check), patch.object(ProjectStore, "workspace_paths", current):
        response = api.client.get(api.path(f"sheets/{sheet_id}/export"), headers=api.headers())
    assert response.status_code == 404 and response.headers["content-type"].startswith("application/json")
    assert "schema_source" not in response.text and str(api.repo) not in response.text
