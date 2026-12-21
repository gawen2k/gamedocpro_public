"""Exact large-stream route guards and actual local project backup/restore HTTP."""
from __future__ import annotations

import hashlib
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from gdp.api import create_app
from gdp.contracts import new_id
from gdp.project_config import ProjectError, ProjectSettings
from gdp.projects import ProjectStore
from test_history_api import original_files, private_files
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration



def sha(raw): return hashlib.sha256(raw).hexdigest()
def req(): return new_id("req")
ROOT = "/api/v1/project-restores"


def upload(api, source=b"ordinary archive bytes exceed twenty-two"):
    response = api.client.post(ROOT, json={"request_id": req(), "size_bytes": len(source), "sha256": sha(source)}, headers=api.headers())
    assert response.status_code == 200, response.text
    return response.json()


def chunk(api, view, source, offset=0, **extra):
    return api.client.put(ROOT + f"/{view['id']}/chunks?offset={offset}", content=source, headers={**api.headers(), "Content-Type": "application/octet-stream", "X-GDP-Request-ID": req(), "X-GDP-Chunk-SHA256": sha(source), **extra})


def wait(client, path, headers):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        response = client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        result = response.json()
        if result["status"] not in {"queued", "collecting", "verifying", "restoring"}: return result
        time.sleep(.01)
    raise AssertionError("HTTP job deadline")


def backup(api):
    response = api.post("backups", {"request_id": req()})
    assert response.status_code == 200, response.text
    view = wait(api.client, api.path("backups/" + response.json()["id"] + ""), api.headers())
    assert view["status"] == "ready", view
    return view


def test_global_upload_intent_and_chunk_do_not_touch_project_originals_or_workspace_state(workspace_api):
    api = workspace_api
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    before = original_files(api.repo), private_files(state)
    source = b"x" * (2 * 1024 * 1024 + 1)
    view = upload(api, source)
    response = chunk(api, view, source)
    assert response.status_code == 200 and response.json()["uploaded_bytes"] == len(source)
    assert (original_files(api.repo), private_files(state)) == before


@pytest.mark.parametrize("query", ["offset=0&offset=0", "offset=0&path=/secret", "offset=0&storage=local"])
def test_chunk_closed_query_precedes_body_read(workspace_api, query):
    api = workspace_api
    view = upload(api)
    async def unread(self):
        raise AssertionError("body must not be read")
        yield b""
    with patch.object(Request, "stream", unread):
        response = api.client.put(ROOT + f"/{view['id']}/chunks?{query}", content=b"x", headers={**api.headers(), "Content-Type": "application/octet-stream", "X-GDP-Request-ID": req(), "X-GDP-Chunk-SHA256": sha(b"x")})
    assert response.status_code == 422


@pytest.mark.parametrize("declared,expected", [("invalid", 413), (str(8 * 1024 * 1024 + 1), 413), ("2", 422)])
def test_chunk_declared_length_is_bounded_and_exact(workspace_api, declared, expected):
    api = workspace_api
    view = upload(api)
    response = chunk(api, view, b"x", **{"Content-Length": declared})
    assert response.status_code == expected, response.text
    assert api.client.get(ROOT + "/" + view["id"], headers=api.headers()).json()["uploaded_bytes"] == 0


@pytest.mark.parametrize("fault", ["session", "origin", "key", "type", "hash"])
def test_root_chunk_current_authority_and_binary_identity_are_required_before_preserving(workspace_api, fault):
    api = workspace_api
    view = upload(api)
    changes = {"session": {"X-GDP-Session": "wrong"}, "origin": {"Origin": "https://evil.invalid"}, "key": {"Idempotency-Key": "short"}, "type": {"Content-Type": "application/json"}, "hash": {"X-GDP-Chunk-SHA256": "0" * 64}}[fault]
    response = chunk(api, view, b"x", **changes)
    assert response.status_code in {401, 403, 415, 422}, response.text
    assert api.client.get(ROOT + "/" + view["id"], headers=api.headers()).json()["uploaded_bytes"] == 0


@pytest.mark.parametrize("suffix", ["/api/v1/project-restores", "/api/v1/project-restores/prestore_" + "a" * 32 + "/chunks/extra"])
def test_exact_chunk_exemption_does_not_expand_other_body_limits(workspace_api, suffix):
    response = workspace_api.client.post(suffix, content=b"x" * 16385, headers={**workspace_api.headers(), "Content-Type": "application/json"})
    assert response.status_code == 413


@pytest.mark.parametrize("suffix", [ROOT + "?request_id=doc_wrong", "/project"])
def test_wrong_request_prefix_is_safe_validation_error(workspace_api, suffix):
    if suffix == "/project": suffix = workspace_api.path("backups?request_id=doc_wrong")
    response = workspace_api.client.get(suffix, headers=workspace_api.headers())
    assert response.status_code == 422, response.text


def test_cold_job_get_and_shutdown_do_not_initialize_or_recover_workspace(workspace_api):
    api = workspace_api
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    before = original_files(api.repo), private_files(state)
    with patch("gdp.storage.WorkspaceStorage._load", side_effect=AssertionError("load")), patch("gdp.storage.WorkspaceStorage._recover", side_effect=AssertionError("recover")), patch("gdp.storage.WorkspaceStorage.commit_selected", side_effect=AssertionError("commit_selected")), patch("gdp.workspace_api.WorkspaceHub.schedule", side_effect=AssertionError("schedule")):
        for suffix in [ROOT + "/prestore_" + "a" * 32, api.path("backups/pbackup_" + "a" * 32)]:
            assert api.client.get(suffix, headers=api.headers()).status_code == 404
    assert (original_files(api.repo), private_files(state)) == before


def test_actual_backup_native_cookie_download_has_fixed_complete_metadata_and_real_sha(workspace_api):
    api = workspace_api
    view = backup(api)
    response = api.client.get(api.path("backups/" + view["id"] + "/content"))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    assert response.headers["content-disposition"] == 'attachment; filename="parkd-project-backup.zip"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert int(response.headers["content-length"]) == len(response.content) == view["artifact"]["size_bytes"]
    assert response.headers["x-gdp-backup-sha256"] == sha(response.content) == view["artifact"]["sha256"]
    assert response.headers["x-gdp-project-id"] == api.project_id and response.headers["x-gdp-backup-id"] == view["id"]
    assert api.client.get(api.path("backups/" + view["id"] + "/content"), headers={"X-GDP-Session": "wrong"}).status_code == 401


def test_late_actual_project_access_denial_supersedes_successful_backup_metadata(workspace_api):
    api = workspace_api
    view = backup(api)
    original = ProjectStore.workspace_paths
    calls = 0
    def denied(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls >= 3: raise ProjectError("permission_changed", "권한 확인 필요", 403)
        return original(self, *args, **kwargs)
    with patch.object(ProjectStore, "workspace_paths", denied):
        response = api.client.get(api.path("backups/" + view["id"]), headers=api.headers())
    assert response.status_code == 403 and calls >= 3


@pytest.mark.parametrize("initialized", [False, True])
def test_http_new_registry_restore_registers_stopped_and_only_explicit_activation_opens(workspace_api, tmp_path, initialized):
    api = workspace_api
    preserved = None
    source_bytes = b"\xef\xbb\xbf# private preserved source\r\n<!-- raw unknown markup -->\nlast"
    if initialized:
        from test_document_import_api import upload as upload_md
        api.get("resources?kind=doc")
        api.get("git/status")
        _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
        assert (state / "storage.json").is_file()
        preserved = upload_md(api, source_bytes)
    view = backup(api)
    archive = api.client.get(api.path("backups/" + view["id"] + "/content"), headers=api.headers()).content
    parent = tmp_path / "target-local"; parent.mkdir()
    settings = ProjectSettings(state_dir=tmp_path / "target-registry", default_parent=parent)
    with TestClient(create_app(project_settings=settings), base_url="http://127.0.0.1:8765") as client:
        token = client.get("/api/v1/local-session").json()["token"]
        def headers(): return {"Origin": "http://127.0.0.1:5173", "X-GDP-Session": token, "Idempotency-Key": req()}
        source = client.post(ROOT, json={"request_id": req(), "size_bytes": len(archive), "sha256": sha(archive)}, headers=headers()).json()
        response = client.put(ROOT + f"/{source['id']}/chunks?offset=0", content=archive, headers={**headers(), "Content-Type": "application/octet-stream", "X-GDP-Request-ID": req(), "X-GDP-Chunk-SHA256": sha(archive)})
        assert response.status_code == 200, response.text
        response = client.post(ROOT + f"/{source['id']}/verify", json={"request_id": req()}, headers=headers()); assert response.status_code == 200, response.text
        verified = wait(client, ROOT + "/" + source["id"], headers()); assert verified["status"] == "verified", verified
        response = client.post(ROOT + f"/{source['id']}/review", json={"request_id": req(), "parent_path": str(parent), "folder_name": "restored"}, headers=headers()); assert response.status_code == 200, response.text
        reviewed = response.json()
        response = client.post(ROOT + f"/{source['id']}/apply", json={"request_id": req(), "expected_review_digest": reviewed["review"]["digest"]}, headers=headers()); assert response.status_code == 200, response.text
        result = wait(client, ROOT + "/" + source["id"], headers()); assert result["status"] == "restored", result
        assert result["result"]["paused"] and result["result"]["readonly"] and result["project_id"] == api.project_id
        root = "/api/v1/projects/" + api.project_id
        assert client.post(root + "/open", json={}, headers=headers()).status_code == 409
        assert client.get(root + "/resources?kind=doc", headers=headers()).status_code == 409
        response = client.post(root + "/restore/activate", json={"request_id": req(), "expected_restore_id": source["id"]}, headers=headers())
        assert response.status_code == 200, response.text
        assert client.post(root + "/open", json={}, headers=headers()).status_code == 200
        assert client.get(root + "/resources?kind=doc", headers=headers()).status_code == 200
        if preserved is not None:
            response = client.get(root + "/document-imports/sources/" + preserved["id"] + "/content", headers=headers())
            assert response.status_code == 200, response.text
            assert response.content == source_bytes and sha(response.content) == preserved["sha256"]
