"""Actual temporary Git/SQLite HTTP content, authority and no-write boundaries."""

from __future__ import annotations

import asyncio
import copy
import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from asset_history_http_fixture import (
    PNG, commit_files, git, media_history_http, seed, snapshot,
)
from gdp.api import create_app
from gdp.asset_history_api import content_response
from gdp.asset_history_content import VerifiedAssetContent, verified_content
from gdp.asset_history_git import AssetHistoryGitReader
from gdp.asset_history_contracts import AssetHistoryDetail, AssetHistoryList
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.sheet_codec import pretty_json

pytestmark = pytest.mark.integration


def prefix(api, case):
    return api.path(f"assets/{case.asset_id}/history")


def content_url(api, case):
    return prefix(api, case) + "/" + case.head_oid + "/content"


def get_content(api, case, *, method="GET", headers=None, **params):
    return api.client.request(method, content_url(api, case), headers=headers or api.headers(),
        params={"head_oid": case.head_oid, **params})


def assert_proof(response, case):
    sha = hashlib.sha256(case.source).hexdigest()
    assert response.headers["x-gdp-history-head"] == case.head_oid
    assert response.headers["x-gdp-history-commit"] == case.head_oid
    assert response.headers["x-gdp-history-asset-id"] == case.asset_id
    assert response.headers["x-gdp-content-sha256"] == sha
    assert response.headers["x-gdp-content-size"] == str(len(case.source))
    assert response.headers["x-gdp-content-verified"] == "true"
    assert response.headers["etag"] == '"' + sha + '"'
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_asset_history_list_detail_and_verified_get_head_roundtrip(media_history_http):
    api, case = media_history_http
    before = snapshot(case)
    listing = api.client.get(prefix(api, case), headers=api.headers())
    assert listing.status_code == 200, listing.text
    view = AssetHistoryList.model_validate(listing.json())
    assert view.head_oid == case.head_oid and view.items
    detail = api.client.get(prefix(api, case) + "/" + case.head_oid, headers=api.headers(), params={"head_oid": case.head_oid})
    assert detail.status_code == 200, detail.text
    projected = AssetHistoryDetail.model_validate(detail.json())
    assert projected.after is not None and projected.after.asset.id == case.asset_id
    assert detail.headers["cache-control"] == listing.headers["cache-control"] == "no-store"
    for method in ("GET", "HEAD"):
        opened = get_content(api, case, method=method)
        assert opened.status_code == 200, opened.text
        assert opened.content == (case.source if method == "GET" else b"")
        assert opened.headers["content-length"] == str(len(case.source))
        assert opened.headers["content-type"] == "image/png"
        assert opened.headers["content-disposition"].startswith("inline;")
        assert_proof(opened, case)
    assert snapshot(case) == before


@pytest.mark.parametrize("byte_range,start,end", [("bytes=0-7", 0, 7), ("bytes=4-", 4, None),
    ("bytes=-5", -5, None), ("bytes=0-999999", 0, None)])
def test_single_range_has_exact_verified_original_bytes(media_history_http, byte_range, start, end):
    api, case = media_history_http
    result = get_content(api, case, headers={**api.headers(), "Range": byte_range})
    assert result.status_code == 206, result.text
    expected = case.source[start:] if end is None else case.source[start:end + 1]
    actual_start = max(0, len(case.source) + start) if start < 0 else start
    actual_end = len(case.source) - 1 if end is None else min(end, len(case.source) - 1)
    assert result.content == expected
    assert result.headers["content-range"] == f"bytes {actual_start}-{actual_end}/{len(case.source)}"
    assert int(result.headers["content-length"]) == len(expected)
    assert_proof(result, case)


@pytest.mark.parametrize("byte_range", ["bytes=999999-", "bytes=-0", "bytes=7-1", "bytes=", "bytes=0-1,4-5", "items=0-1"])
def test_invalid_range_is_416_and_closes_verified_spool(media_history_http, byte_range):
    api, case = media_history_http
    closed = []
    original = VerifiedAssetContent.close
    def close(opened):
        closed.append(opened)
        original(opened)
    with patch.object(VerifiedAssetContent, "close", close):
        result = get_content(api, case, headers={**api.headers(), "Range": byte_range})
    assert result.status_code == 416 and result.content == b""
    assert result.headers["content-range"] == f"bytes */{len(case.source)}"
    assert_proof(result, case)
    assert closed and all(value.stream.closed for value in closed)


def test_if_range_only_honors_exact_sha_etag_and_head_range_has_no_body(media_history_http):
    api, case = media_history_http
    etag = '"' + hashlib.sha256(case.source).hexdigest() + '"'
    full = get_content(api, case, headers={**api.headers(), "Range": "bytes=0-3", "If-Range": '"wrong"'})
    assert full.status_code == 200 and full.content == case.source
    partial = get_content(api, case, method="HEAD", headers={**api.headers(), "Range": "bytes=0-3", "If-Range": etag})
    assert partial.status_code == 206 and partial.content == b"" and partial.headers["content-length"] == "4"


@pytest.mark.parametrize("query", ["unknown=1", "head_oid=HEAD", "head_oid=" + "1" * 40 + "&head_oid=" + "2" * 40,
    "head_oid=" + "1" * 40 + "&parent_oid=" + "2" * 40, "head_oid=" + "1" * 40 + "&storage=other"])
def test_content_query_is_closed_before_private_git_lookup(media_history_http, query):
    api, case = media_history_http
    with patch.object(AssetHistoryGitReader, "selected_version") as reader:
        result = api.client.get(content_url(api, case) + "?" + query, headers=api.headers())
    assert result.status_code == 422 and reader.call_count == 0


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_history_content_has_no_write_method(media_history_http, method):
    api, case = media_history_http
    assert get_content(api, case, method=method).status_code == 405


def test_native_media_cookie_is_content_only_and_cross_site_is_denied(media_history_http):
    api, case = media_history_http
    native = api.client.get(content_url(api, case), params={"head_oid": case.head_oid})
    assert native.status_code == 200 and native.content == case.source
    assert api.client.get(prefix(api, case)).status_code == 401
    assert api.client.get(content_url(api, case), params={"head_oid": case.head_oid}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    api.client.cookies.clear()
    with patch.object(AssetHistoryGitReader, "selected_version") as reader:
        assert api.client.get(content_url(api, case), params={"head_oid": case.head_oid}).status_code == 401
    assert reader.call_count == 0


@pytest.mark.parametrize("mime,extension,source", [("image/svg+xml", "svg", b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'),
    ("text/html", "html", b'<html><script>alert(1)</script></html>')])
def test_svg_html_and_unsafe_filenames_are_attachments_with_no_external_execution(media_history_http, mime, extension, source):
    api, _ = media_history_http
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    case = seed(api.repo, state, source=source, mime=mime, extension=extension, kind="file")
    metadata = {**case.asset, "original_filename": "../unsafe\r\nContent-Type:text/html"}
    case.head_oid = commit_files(api.repo, {case.metadata_path: pretty_json(metadata)})
    result = get_content(api, case)
    assert result.status_code == 200 and result.content == source
    assert result.headers["content-type"] == "application/octet-stream"
    assert result.headers["content-disposition"].startswith("attachment;")
    assert "unsafe" not in result.headers["content-disposition"]
    assert result.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert_proof(result, case)


def test_explicit_download_of_safe_image_is_attachment(media_history_http):
    api, case = media_history_http
    result = get_content(api, case, download="true")
    assert result.status_code == 200 and result.content == PNG
    assert result.headers["content-type"] == "application/octet-stream"
    assert result.headers["content-disposition"].startswith("attachment;")


@pytest.mark.parametrize("problem", ["valid", "missing", "corrupt"])
def test_actual_local_lfs_http_get_head_verify_full_object_without_current_fallback(media_history_http, problem):
    api, _ = media_history_http
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    case = seed(api.repo, state, mode="lfs")
    # A perfectly valid working copy must not rescue a missing/corrupt local
    # historical LFS object. Metadata remains listable and explicitly unverified.
    (api.repo / case.blob_path).write_bytes(case.source)
    if problem == "missing": case.object_path.unlink()
    elif problem == "corrupt": case.object_path.write_bytes(b"x" * len(case.source))
    before = snapshot(case)
    assert api.client.get(prefix(api, case), headers=api.headers()).status_code == 200
    for method in ("GET", "HEAD"):
        result = get_content(api, case, method=method)
        assert result.status_code == (200 if problem == "valid" else 409), result.text
        if problem == "valid":
            assert_proof(result, case)
            assert result.headers["x-gdp-storage-mode"] == "lfs"
            assert result.content == (case.source if method == "GET" else b"")
        else:
            assert "x-gdp-content-verified" not in result.headers
    assert snapshot(case) == before


def test_verified_empty_file_get_head_and_range(media_history_http):
    api, _ = media_history_http
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    case = seed(api.repo, state, source=b"", kind="file", extension="bin", mime="application/octet-stream")
    for method in ("GET", "HEAD"):
        result = get_content(api, case, method=method)
        assert result.status_code == 200 and result.content == b"" and result.headers["content-length"] == "0"
        assert_proof(result, case)
    ranged = get_content(api, case, headers={**api.headers(), "Range": "bytes=0-"})
    assert ranged.status_code == 416 and ranged.headers["content-range"] == "bytes */0"


@pytest.mark.parametrize("journal", ["absent", "corrupt", "pending", "unsaved"])
def test_cold_read_shutdown_keeps_originals_index_pending_uploads_and_does_not_recover(media_history_http, journal):
    api, case = media_history_http
    state = case.engine.storage.state
    if journal in {"pending", "unsaved"}:
        if journal == "unsaved":
            with patch.object(case.engine.storage, "_replace_file", side_effect=OSError("fixture interrupted publication")):
                with pytest.raises(OSError):
                    case.engine.storage.save({"docs/pending.txt": b"pending user original"}, {"docs/pending.txt": None},
                        operation_id="op_history_pending", request_id="req_history_pending", idempotency_key="history-pending-key", fingerprint="history-pending-fingerprint", message="unrelated pending fixture")
        else:
            case.engine.storage.save({"docs/pending.txt": b"pending user original"}, {"docs/pending.txt": None},
                operation_id="op_history_pending", request_id="req_history_pending", idempotency_key="history-pending-key", fingerprint="history-pending-fingerprint", message="unrelated pending fixture")
    elif journal == "corrupt":
        state.mkdir(parents=True)
        (state / "storage.json").write_bytes(b"opaque corrupt private recovery state")
    uploads = state / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    (uploads / "expired-private-upload.json").write_bytes(b"must not cleanup even if old")
    staged = api.repo / "user-staged.txt"
    staged.write_bytes(b"user staging")
    git(api.repo, "add", "--", staged.name)
    before = snapshot(case)
    with patch("gdp.storage.WorkspaceStorage.commit_selected") as flush, \
            patch("gdp.storage.WorkspaceStorage._recover") as recover, \
            patch("gdp.storage.WorkspaceStorage._load", side_effect=AssertionError("history must not load private state")), \
            patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule, \
            patch("gdp.assets.UploadStore.__init__", side_effect=AssertionError("no upload cleanup")), \
            patch("gdp.asset_api.asset_view", side_effect=AssertionError("no current asset view")):
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as cold:
            token = cold.get("/api/v1/local-session").json()["token"]
            for method, suffix, params in [("GET", "", {}), ("GET", "/" + case.head_oid, {"head_oid": case.head_oid}),
                    ("GET", "/" + case.head_oid + "/content", {"head_oid": case.head_oid}),
                    ("HEAD", "/" + case.head_oid + "/content", {"head_oid": case.head_oid})]:
                result = cold.request(method, prefix(api, case) + suffix, params=params, headers={"X-GDP-Session": token})
                assert result.status_code == 200, result.text
        assert flush.call_count == recover.call_count == schedule.call_count == 0
    assert snapshot(case) == before


def test_head_change_after_content_response_construction_is_409_and_spool_closes(media_history_http):
    api, case = media_history_http
    original = content_response
    opened_values = []
    def advance(opened, request, **kwargs):
        opened_values.append(opened)
        result = original(opened, request, **kwargs)
        commit_files(api.repo, {"external-note.txt": b"later HEAD"})
        return result
    with patch("gdp.asset_history_api.content_response", advance):
        result = get_content(api, case)
    assert result.status_code == 409 and result.json()["detail"]["code"] == "history_head_changed"
    assert opened_values and all(value.stream.closed for value in opened_values)


def test_stream_response_checks_current_authority_before_sending_headers(media_history_http):
    api, case = media_history_http
    active = True
    def authorize():
        if not active: raise ProjectError("late_revocation", "revoked before response.start", 403)
    opened = verified_content(AssetHistoryGitReader(case.engine.storage), case.asset_id, case.head_oid, case.head_oid, authorize)
    request = Request({"type": "http", "method": "GET", "headers": []})
    result = content_response(opened, request)
    active = False
    sent = []
    async def send(message): sent.append(message)
    async def receive(): return {"type": "http.disconnect"}
    with pytest.raises(ProjectError) as error:
        asyncio.run(result({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send))
    assert error.value.status == 403 and sent == [] and opened.stream.closed


def test_stream_disconnect_closes_owned_verified_snapshot(media_history_http):
    from starlette.requests import ClientDisconnect
    api, case = media_history_http
    opened = verified_content(AssetHistoryGitReader(case.engine.storage), case.asset_id, case.head_oid, case.head_oid)
    result = content_response(opened, Request({"type": "http", "method": "GET", "headers": []}))
    async def send(message):
        if message["type"] == "http.response.body": raise OSError("fixture client disconnected")
    async def receive(): return {"type": "http.disconnect"}
    with pytest.raises(ClientDisconnect):
        asyncio.run(result({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send))
    assert opened.closed and opened.stream.closed
