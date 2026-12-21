"""Actual HTTP source/job transport, cold reads and current/late permission."""
from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.sheet_import_service import SheetImportService
from test_history_api import original_files, private_files
from test_project_api import ProjectAPI, project_api as project_api
from test_workspace_api import WorkspaceAPI, git, workspace_api as workspace_api

pytestmark = pytest.mark.integration



def upload(api, raw=b"name,count\n001,12\n", *, key="source-key-000000000", request="req_source"):
    response = api.client.post(api.path("sheet-imports/sources?kind=csv"), content=raw,
        headers={**api.headers(key), "Content-Type": "application/octet-stream", "X-GDP-Request-ID": request})
    assert response.status_code == 200, response.text
    return response.json()


def prepare(api, source, **fields):
    response = api.post("sheet-imports", {"request_id": "req_prepare", "source_id": source["id"],
        "expected_source_sha256": source["sha256"], "mode": "new", "title": "Import", "columns": [
            {"position": 0}, {"position": 1, "kind": "integer"}], **fields}, key="prepare-key-000000000")
    assert response.status_code == 200, response.text
    return response.json()


def test_source_is_preserved_before_invalid_parse_and_downloads_after_discard(workspace_api):
    api = workspace_api
    raw = b"header\n\xff"
    source = upload(api, raw)
    assert source["preview"]["error_count"] == 1 and source["preview"]["errors"][0]["code"] == "invalid_utf8"
    assert api.client.get(api.path("sheet-imports/sources?request_id=req_source"), headers=api.headers()).json() == source
    view = prepare(api, source, columns=[{"position": 0}])
    assert view["status"] == "invalid"
    discarded = api.post("sheet-imports/"+view["id"]+"/discard", {"request_id": "req_discard", "expected_preview_digest": view["preview_digest"]})
    assert discarded.status_code == 200 and discarded.json()["status"] == "discarded"
    response = api.client.get(api.path("sheet-imports/sources/"+source["id"]+"/content"), headers=api.headers())
    assert response.content == raw
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == 'attachment; filename="parkd-sheet-import-source.csv"'
    assert response.headers["x-gdp-source-sha256"] == hashlib.sha256(raw).hexdigest()
    assert response.headers["x-gdp-source-id"] == source["id"] and response.headers["x-gdp-project-id"] == api.project_id
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff" and int(response.headers["content-length"]) == len(raw)


def test_http_prepare_apply_and_original_request_lookup_are_closed(workspace_api):
    api = workspace_api
    source = upload(api)
    view = prepare(api, source)
    assert view["status"] == "ready"
    assert api.client.get(api.path("sheet-imports?request_id=req_prepare"), headers=api.headers()).json() == view
    payload = {"request_id": "req_apply", "expected_preview_digest": view["preview_digest"]}
    response = api.post("sheet-imports/"+view["id"]+"/apply", payload, key="apply-key-000000000")
    assert response.status_code == 200, response.text
    assert response.json()["receipt"]["saved"] is True and response.json()["receipt"]["committed"] is False
    assert api.post("sheet-imports/"+view["id"]+"/apply", payload, key="apply-key-000000000").json()["receipt"] == response.json()["receipt"]
    assert api.post("sheet-imports/"+view["id"]+"/apply", {**payload, "operations": []}).status_code == 422


@pytest.mark.parametrize("suffix", ["sheet-imports?request_id=req_missing", "sheet-imports/sources?request_id=req_missing", "sheet-imports/targets"])
def test_cold_read_routes_never_create_journal_or_publish(workspace_api, suffix):
    api = workspace_api
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    before, originals = private_files(state), original_files(api.repo)
    with patch("gdp.storage.WorkspaceStorage._load", side_effect=AssertionError("cold initialization")), \
        patch("gdp.storage.WorkspaceStorage.commit_selected", side_effect=AssertionError("cold commit")), \
        patch("gdp.storage.WorkspaceStorage._recover", side_effect=AssertionError("cold recover")), \
        patch("gdp.workspace_api.WorkspaceHub.schedule", side_effect=AssertionError("schedule")):
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as client:
            token = client.get("/api/v1/local-session").json()["token"]
            response = client.get(api.path(suffix), headers={"X-GDP-Session": token})
            assert response.status_code == (200 if suffix.endswith("targets") else 404), response.text
    assert private_files(state) == before and original_files(api.repo) == originals


@pytest.mark.parametrize("suffix", ["sheet-imports/targets?path=/etc/passwd",
    "sheet-imports?request_id=req_one&request_id=req_two", "sheet-imports/sources?request_id=req_one&kind=csv"])
def test_read_query_is_closed(workspace_api, suffix):
    response = workspace_api.client.get(workspace_api.path(suffix), headers=workspace_api.headers())
    assert response.status_code == 422


def test_upload_requires_current_local_token_operation_origin_and_binary_type(workspace_api):
    api = workspace_api
    path = api.path("sheet-imports/sources?kind=csv")
    assert api.client.post(path, content=b"x\ny").status_code == 403
    response = api.client.post(path, content=b"x\ny", headers={**api.headers(), "X-GDP-Request-ID": "req_source"})
    assert response.status_code == 415
    assert api.client.post(path, content=b"x\ny", headers={**api.headers(), "Content-Type": "application/octet-stream", "X-GDP-Request-ID": "doc_wrong"}).status_code == 422


@pytest.mark.parametrize("private_error", [False, True])
def test_late_current_project_authority_overrides_ready_or_private_error(workspace_api, private_error):
    api = workspace_api
    source = upload(api)
    original = SheetImportService.prepare
    paths = ProjectStore.workspace_paths
    denied = False
    def prepare_then_revoke(self, *args, **kwargs):
        nonlocal denied
        value = original(self, *args, **kwargs)
        denied = True
        kwargs["authorize"]()
        if private_error:
            raise ProjectError("private", str(api.repo), 422)
        return value
    def current(self, *args, **kwargs):
        if denied:
            raise ProjectError("project_missing", "missing", 404)
        return paths(self, *args, **kwargs)
    with patch.object(SheetImportService, "prepare", prepare_then_revoke), patch.object(ProjectStore, "workspace_paths", current):
        response = api.post("sheet-imports", {"request_id": "req_prepare", "source_id": source["id"], "expected_source_sha256": source["sha256"],
            "mode": "new", "columns": [{"position": 0}, {"position": 1}]})
    assert response.status_code == 404 and str(api.repo) not in response.text


@pytest.mark.parametrize("size", [600 * 1024, 3 * 1024 * 1024])
def test_source_transport_accepts_valid_long_cell_above_both_old_middleware_limits(workspace_api, size):
    api = workspace_api
    raw = b"text\n" + b"x" * size + b"\n"
    source = upload(api, raw)
    assert source["size_bytes"] == len(raw) and source["preview"]["row_count"] == 1
    assert source["preview"]["error_count"] == 0 and source["preview"]["samples_truncated"]
    download = api.client.get(api.path("sheet-imports/sources/"+source["id"]+"/content"), headers=api.headers())
    assert download.content == raw


@pytest.mark.parametrize("kind,size", [("csv", 32*1024*1024+1), ("tsv", 32*1024*1024+1), ("parkd_zip", 64*1024*1024+1)])
def test_source_transport_checks_actual_chunk_bytes_without_declared_length(workspace_api, kind, size):
    from gdp.sheet_import_source import SheetImportSourceStore
    api = workspace_api
    def chunks():
        for _ in range(size // (1024*1024)):
            yield b"x" * (1024*1024)
        yield b"x" * (size % (1024*1024))
    with patch.object(SheetImportSourceStore, "save", side_effect=AssertionError("oversize must not publish")):
        response = api.client.post(api.path("sheet-imports/sources?kind="+kind), content=chunks(), headers={
            **api.headers(), "Content-Type": "application/octet-stream", "X-GDP-Request-ID": "req_source"})
    assert response.status_code == 413


@pytest.mark.parametrize("query", ["kind=csv&kind=parkd_zip", "kind=invalid", "kind=csv&path=/etc/passwd"])
def test_source_closed_query_rejects_before_request_stream_is_read(workspace_api, query):
    from starlette.requests import Request
    async def unread(self):
        raise AssertionError("invalid query must not read body")
        yield b""
    with patch.object(Request, "stream", unread):
        response = workspace_api.client.post(workspace_api.path("sheet-imports/sources?"+query), content=b"x\ny\n", headers={
            **workspace_api.headers(), "Content-Type": "application/octet-stream", "X-GDP-Request-ID": "req_source"})
    assert response.status_code == 422


@pytest.mark.parametrize("declared,expected", [(str(32*1024*1024+1), 413), ("invalid", 413), ("2", 422)])
def test_source_declared_length_is_bounded_and_must_match_actual_bytes(workspace_api, declared, expected):
    from gdp.sheet_import_source import SheetImportSourceStore
    with patch.object(SheetImportSourceStore, "save", side_effect=AssertionError("incomplete bytes must not publish")):
        response = workspace_api.client.post(workspace_api.path("sheet-imports/sources?kind=csv"), content=b"x\ny\n", headers={
            **workspace_api.headers(), "Content-Length": declared, "Content-Type": "application/octet-stream", "X-GDP-Request-ID": "req_source"})
    assert response.status_code == expected


def test_valid_256_column_prepare_mapping_can_exceed_onboarding_body_limit(workspace_api):
    api = workspace_api
    raw = (",".join(["header"] * 256)+"\n"+",".join(["value"]*256)+"\n").encode()
    source = upload(api, raw)
    view = prepare(api, source, columns=[{"position": i, "label": "가져올 열 " * 30} for i in range(256)])
    assert view["status"] == "ready" and view["preview"]["counts"]["source_columns"] == 256


@pytest.mark.parametrize("suffix,size", [("sheet-imports/sources/extra", 16385), ("other-route", 16385), ("ids", 2*1024*1024+1), ("sheet-imports", 16*1024*1024+1)])
def test_transport_exception_does_not_expand_other_path_or_prepare_ceiling(workspace_api, suffix, size):
    response = workspace_api.client.post(workspace_api.path(suffix), content=b"x"*size, headers={
        **workspace_api.headers(), "Content-Type": "application/json"})
    assert response.status_code == 413
