"""Actual HTTP raw downloads, cold shutdown and late authority."""
from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from document_files import document_file
from gdp.api import create_app
from gdp.document_export_snapshot import DocumentExportSnapshot
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore

from test_history_api import original_files, private_files
from test_history_projection import source
from test_project_api import project_api as project_api
from test_workspace_api import WorkspaceAPI, create_document, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration



@pytest.mark.parametrize("storage_state", ["uninitialized", "saved", "saved_pending"])
def test_cold_download_headers_exact_bytes_and_storage_state_preserve_all_files(workspace_api: WorkspaceAPI, storage_state: str) -> None:
    api = workspace_api
    if storage_state == "uninitialized":
        document_id = "doc_export"
        path = api.repo / "docs/raw.md"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"\xef\xbb\xbf" + source(document_id, blocks=[]).replace(b"\n", b"\r\n"))
    else:
        document_id, _ = create_document(api)
        path = document_file(api.repo, document_id)
        if storage_state == "saved":
            api.commit_all()
    raw = path.read_bytes()
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    originals, private = original_files(api.repo), private_files(state)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    with patch("gdp.storage.WorkspaceStorage.commit_selected") as flush, patch("gdp.storage.WorkspaceStorage._recover") as recover, \
         patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule:
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as cold:
            token = cold.get("/api/v1/local-session").json()["token"]
            response = cold.get(api.path(f"documents/{document_id}/export"), headers={"X-GDP-Session": token})
            assert response.status_code == 200, response.text
            assert response.content == raw
            assert response.headers["content-type"] == "text/markdown; charset=utf-8"
            assert response.headers["content-disposition"] == 'attachment; filename="parkd-document.md"'
            assert int(response.headers["content-length"]) == len(raw) and response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["x-gdp-export-sha256"] == hashlib.sha256(raw).hexdigest()
            assert response.headers["x-gdp-export-storage-state"] == storage_state and response.headers["x-gdp-export-version"] == "1"
            assert response.headers["x-gdp-project-id"] == api.project_id and response.headers["x-gdp-document-id"] == document_id
            assert response.headers["cache-control"] == "no-store"
        assert flush.call_count == recover.call_count == schedule.call_count == 0
    assert original_files(api.repo) == originals and private_files(state) == private
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index


@pytest.mark.parametrize("query", ["path=/etc/passwd", "filename=user.md", "format=html", "command=git", "storage=local"])
def test_document_download_query_is_closed_before_reading(workspace_api: WorkspaceAPI, query: str) -> None:
    with patch.object(DocumentExportSnapshot, "read", side_effect=AssertionError("invalid query must not read")):
        response = workspace_api.client.get(workspace_api.path(f"documents/doc_missing/export?{query}"), headers=workspace_api.headers())
    assert response.status_code == 422


def test_current_local_authority_and_document_identity_are_required(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    assert api.client.get(api.path("documents/doc_missing/export")).status_code == 401
    assert api.client.get(api.path("documents/sheet_wrong/export"), headers=api.headers()).status_code == 422
    assert api.client.get(api.path("documents/doc_missing/export"), headers=api.headers()).status_code == 404
    assert api.client.post(api.path("documents/doc_missing/export"), headers=api.headers(), json={}).status_code == 405


@pytest.mark.parametrize("private_error", [False, True])
def test_late_local_authority_overrides_bytes_and_private_error(workspace_api: WorkspaceAPI, private_error: bool) -> None:
    api = workspace_api
    document_id, _ = create_document(api)
    final, paths = DocumentExportSnapshot.final_check, ProjectStore.workspace_paths
    denied = False

    def final_check(self):
        nonlocal denied
        final(self)
        denied = True
        if private_error:
            raise ProjectError("document_export_private", "Private raw " + str(api.repo), 422)

    def current(self, *args, **kwargs):
        if denied:
            raise ProjectError("project_missing", "프로젝트를 찾을 수 없습니다.", 404)
        return paths(self, *args, **kwargs)

    with patch.object(DocumentExportSnapshot, "final_check", final_check), patch.object(ProjectStore, "workspace_paths", current):
        response = api.client.get(api.path(f"documents/{document_id}/export"), headers=api.headers())
    assert response.status_code == 404 and "Private raw" not in response.text and str(api.repo) not in response.text
