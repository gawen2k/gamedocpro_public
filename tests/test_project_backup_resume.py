"""A new browser finds the original stopped restore without starting anything."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.project_backup_contracts import ProjectRestoreActivateInput, ProjectRestoreApplyInput, ProjectRestoreReviewInput
from gdp.project_backup_resume import restore_for_project
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.project_api import MEDIA_COOKIE
from gdp.storage import WorkspaceStorage
from test_project_backup_service import jobs as jobs, verified_restore, req, key, wait, project

pytestmark = pytest.mark.integration


def complete(jobs, tmp_path):
    target, original, verified = verified_restore(jobs, tmp_path)
    reviewed = target.review(verified.id, ProjectRestoreReviewInput(request_id=req(), parent_path=str(target.projects.settings.default_parent), folder_name="restored"), key(), authorize=lambda: None)
    payload = ProjectRestoreApplyInput(request_id=req(), expected_review_digest=reviewed.review.digest)
    token = key()
    queued = target.action(verified.id, "apply", payload, token, authorize=lambda: None)
    result = wait(target, queued)
    assert result.status == "restored", result
    return target, original, result


def test_fresh_local_http_session_recovers_stopped_result_with_no_file_or_execution(jobs, tmp_path):
    target, original, result = complete(jobs, tmp_path)
    try:
        with TestClient(create_app(project_settings=target.projects.settings), base_url="http://127.0.0.1:8765") as client:
            token = client.get("/api/v1/local-session").json()["token"]
            root = "/api/v1/projects/" + original.id + "/restore"
            with patch.object(WorkspaceStorage, "recover", side_effect=AssertionError("recover")), patch.object(WorkspaceStorage, "commit_selected", side_effect=AssertionError("commit_selected")), patch.object(ProjectStore, "publish_restored", side_effect=AssertionError("publish")):
                response = client.get(root, headers={"X-GDP-Session": token})
            assert response.status_code == 200, response.text
            assert response.json() == {"view": result.model_dump(mode="json"), "continuation": None}
            assert client.get(root).status_code == 401
            assert client.get(root, headers={"Cookie": MEDIA_COOKIE + "=" + token}).status_code == 401
            assert client.get(root + "?path=/secret", headers={"X-GDP-Session": token}).status_code == 422
    finally:
        target.close()


def test_original_pending_activation_key_and_body_survive_lost_browser_hint(jobs, tmp_path):
    target, original, result = complete(jobs, tmp_path)
    try:
        payload = ProjectRestoreActivateInput(request_id=req(), expected_restore_id=result.id)
        token = key()
        with patch.object(target.projects, "activate_restored", side_effect=OSError("lost before effect")), pytest.raises(OSError):
            target.activate(original.id, payload, token, authorize=lambda: None)
        before = target.store.path(result.id).read_bytes()
        with patch.object(target.projects, "activate_restored", side_effect=AssertionError("GET activated")):
            recovered = restore_for_project(target, target.projects, original.id, authorize=lambda: None)
        assert recovered.continuation.action == "activate"
        assert recovered.continuation.body == payload and recovered.continuation.key == token
        assert target.store.path(result.id).read_bytes() == before
        assert target.activate(original.id, recovered.continuation.body, recovered.continuation.key, authorize=lambda: None).activated
        assert restore_for_project(target, target.projects, original.id, authorize=lambda: None).continuation is None
    finally:
        target.close()


def test_binding_must_match_signed_job_source_and_current_authority_wins(jobs, tmp_path):
    target, original, result = complete(jobs, tmp_path)
    try:
        raw = target.store.read(result.id)
        raw["view"]["expected_sha256"] = "0" * 64
        raw["input"]["sha256"] = "0" * 64
        # Even a validly signed but inconsistent record cannot substitute a bundle.
        target.store.write(raw)
        with pytest.raises(ProjectError):
            restore_for_project(target, target.projects, original.id, authorize=lambda: None)
        calls = 0
        def denied():
            nonlocal calls
            calls += 1
            if calls >= 2:
                raise ProjectError("forbidden", "late denial", 403)
        with pytest.raises(ProjectError) as failure:
            restore_for_project(target, target.projects, original.id, authorize=denied)
        assert failure.value.status == 403
    finally:
        target.close()


def test_ordinary_project_lookup_is_readonly_missing_and_creates_no_job_spool(jobs):
    original = project(jobs)
    assert not jobs.store.root.exists()
    with pytest.raises(ProjectError) as failure:
        restore_for_project(jobs, jobs.projects, original.id, authorize=lambda: None)
    assert failure.value.status == 404 and not jobs.store.root.exists()
