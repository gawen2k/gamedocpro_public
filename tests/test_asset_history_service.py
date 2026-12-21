"""Git-only publication, closed projections and final current authority."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from asset_history_http_fixture import commit_files, media_history_case, snapshot
from gdp.asset_history_contracts import AssetHistoryList
from gdp.asset_history_git import AssetHistoryGitReader
from gdp.asset_history_service import AssetHistoryService
from gdp.project_config import ProjectError

pytestmark = pytest.mark.integration


def service(case):
    return AssetHistoryService(case.engine, "proj_history_owned")


def test_metadata_listing_is_unverified_and_reads_no_current_original_or_private_journal(media_history_case):
    case = media_history_case
    case.engine.storage.state.mkdir(parents=True)
    (case.engine.storage.state / "storage.json").write_bytes(b"interrupted private state remains opaque")
    uploads = case.engine.storage.state / "uploads"
    uploads.mkdir()
    (uploads / "unfinished.json").write_bytes(b"unfinished upload stays unchanged")
    (case.engine.storage.repo / case.blob_path).unlink()
    before = snapshot(case)
    with patch.object(case.engine.storage, "_recover", side_effect=AssertionError("GET must not recover")), \
            patch.object(case.engine.storage, "_load", side_effect=AssertionError("GET must not initialize/load M1")), \
            patch.object(case.engine.storage, "commit_selected", side_effect=AssertionError("GET must not flush")):
        listing = service(case).list_asset(case.asset_id)
        detail = service(case).detail_asset(case.asset_id, head_oid=case.head_oid, commit_oid=case.head_oid)
    assert listing.head_oid == case.head_oid and listing.items
    assert detail.after is not None and detail.after.source
    assert detail.after.asset.title == "과거 미디어"
    assert snapshot(case) == before


@pytest.mark.parametrize("kind", ["list", "detail"])
def test_publication_rechecks_head_after_json_etag_callback(media_history_case, kind):
    case = media_history_case
    def advance(_view):
        commit_files(case.engine.storage.repo, {"note.txt": b"external later commit"})
    with pytest.raises(ProjectError) as error:
        if kind == "list": service(case).list_asset(case.asset_id, prepare_response=advance)
        else: service(case).detail_asset(case.asset_id, head_oid=case.head_oid, commit_oid=case.head_oid, prepare_response=advance)
    assert error.value.code == "history_head_changed" and error.value.status == 409


@pytest.mark.parametrize("kind", ["success", "private_error", "invalid_projection"])
def test_current_authority_overrides_success_private_error_and_projection_failure(media_history_case, kind):
    case = media_history_case
    active = True
    def check():
        if not active: raise ProjectError("access_revoked", "current authority revoked", 403)
    original = AssetHistoryGitReader.list_asset
    def read(reader, *args, **kwargs):
        nonlocal active
        payload = original(reader, *args, **kwargs)
        active = False
        if kind == "private_error": raise ProjectError("private", "private metadata must not escape", 409)
        return {} if kind == "invalid_projection" else payload
    with patch.object(AssetHistoryGitReader, "list_asset", read), pytest.raises(ProjectError) as error:
        service(case).list_asset(case.asset_id, authorize=check)
    assert error.value.code == "access_revoked" and error.value.status == 403


def test_public_response_actual_utf8_cap_is_checked_before_etag_publication(media_history_case):
    case = media_history_case
    called = []
    with patch("gdp.asset_history_service.MAX_PUBLIC_BYTES", 1), pytest.raises(ProjectError) as error:
        service(case).list_asset(case.asset_id, prepare_response=lambda value: called.append(value))
    assert error.value.status == 413 and called == []


def test_closed_projection_rejects_unknown_server_field_and_no_private_source_is_returned(media_history_case):
    case = media_history_case
    original = AssetHistoryGitReader.list_asset
    def invalid(reader, *args, **kwargs):
        return {**original(reader, *args, **kwargs), "untrusted_extra": "private original"}
    with patch.object(AssetHistoryGitReader, "list_asset", invalid), pytest.raises(ProjectError) as error:
        service(case).list_asset(case.asset_id)
    assert error.value.status == 503 and error.value.code == "history_invalid_projection"
    assert "private original" not in str(error.value)


def test_offset_requires_original_full_head_pin(media_history_case):
    with pytest.raises(ProjectError) as error:
        service(media_history_case).list_asset(media_history_case.asset_id, offset=1)
    assert error.value.code == "history_pin_required" and error.value.status == 422


def test_shared_deadline_is_rechecked_after_serialization_callback(media_history_case):
    case = media_history_case
    original = AssetHistoryGitReader.list_asset
    readers = []
    def read(reader, *args, **kwargs):
        readers.append(reader)
        return original(reader, *args, **kwargs)
    def expire(_view):
        readers[0]._deadline = 0
    with patch.object(AssetHistoryGitReader, "list_asset", read), pytest.raises(ProjectError) as error:
        service(case).list_asset(case.asset_id, prepare_response=expire)
    assert error.value.status == 413
