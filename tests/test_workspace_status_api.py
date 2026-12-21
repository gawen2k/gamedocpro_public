"""Temporary Git/API workspace observations, authenticated jobs and stable cache proofs."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from document_files import document_file
from gdp.api import create_app
from gdp.contracts import new_id
from gdp.projects import ProjectStore
from gdp.question_store import MAX_RECORD_BYTES, QuestionStore
from gdp.sheet_schema_review_store import SheetSchemaReviewStore
from gdp.storage import WorkspaceStorage
from gdp.workspace_status_contracts import WorkspaceStatusSnapshot
from gdp.workspace_status_observation import WorkspaceStatusObserver

from test_history_api import original_files, private_files
from test_project_api import project_api as project_api
from test_workspace_api import WorkspaceAPI, create_document, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration



def status(api: WorkspaceAPI) -> dict[str, Any]:
    response = api.client.get(api.path("workspace/status"), headers=api.headers())
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store" and "X-GDP-Session" in response.headers["vary"]
    assert response.headers["etag"].startswith('"')
    value: dict[str, Any] = response.json()
    WorkspaceStatusSnapshot.model_validate(value)
    return value


def pending(api: WorkspaceAPI) -> Path:
    document_id, block_id = create_document(api)
    api.commit_all()
    current = api.get(f"documents/{document_id}")
    block = next(item for item in current["blocks"] if item["id"] == block_id)
    response = api.client.patch(api.path(f"documents/{document_id}/blocks/{block_id}"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": block["digest"], "body": "상태를 읽어도 저장 대기를 보존합니다.  001\n"})
    assert response.status_code == 200, response.text
    return document_file(api.repo, document_id)


def test_status_cold_read_cache_and_shutdown_never_recover_flush_schedule_or_alter_files(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    pending(api)
    (api.repo / "user-staged.txt").write_bytes(b"existing user staging\n")
    git(api.repo, "add", "--", "user-staged.txt")
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    originals, private = original_files(api.repo), private_files(state)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    with patch("gdp.workspace_api.WorkspaceHub.schedule", side_effect=AssertionError("no schedule")), \
         patch("gdp.storage.WorkspaceStorage._recover", side_effect=AssertionError("no recovery")), \
         patch("gdp.storage.WorkspaceStorage.commit_selected", side_effect=AssertionError("no flush")), \
         patch("gdp.storage.WorkspaceStorage.status", side_effect=AssertionError("no mutating status")):
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as cold:
            token = cold.get("/api/v1/local-session").json()["token"]
            headers = {**api.headers(), "X-GDP-Session": token}
            first = cold.get(api.path("workspace/status"), headers=headers)
            assert first.status_code == 200, first.text
            following = cold.get(api.path("workspace/status"), headers=headers)
            assert following.status_code == 200, following.text
            value = first.json()
            assert value["storage"]["saved"] and value["storage"]["pending_count"] == 1
            assert not value["storage"]["committed"] and not value["synced"]
            assert value["cursor"] == following.json()["cursor"]
    assert original_files(api.repo) == originals and private_files(state) == private
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index


def test_own_pending_is_not_external_and_real_external_source_changes_invalidate_cache(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    path = pending(api)
    first = status(api)
    assert first["storage"]["pending_count"] == 1 and first["external_change"] is False
    # App commits preserve the user's index, so a tracked change can appear
    # staged or unstaged depending on that independent index snapshot.
    assert first["git"]["tracked_changed_count"] >= 1
    path.write_bytes(path.read_bytes() + "\n외부에서 추가한 원문  001\n".encode())
    following = status(api)
    assert following["external_change"] is True
    assert following["source_manifest"] != first["source_manifest"] and following["cursor"] != first["cursor"]
    assert not following["storage"]["saved"] or following["storage"]["pending_conflict_count"] > 0


def test_cold_untracked_original_is_external_without_initializing_a_journal_or_writing_state(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    private = private_files(state)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    first = status(api)
    assert first["storage"]["journal"] == "uninitialized" and first["external_change"] is False
    (api.repo / "docs/cold-external.md").write_bytes(b"# External source before the first app write\n")
    originals = original_files(api.repo)
    with patch("gdp.storage.WorkspaceStorage._recover", side_effect=AssertionError("no recovery")), \
         patch("gdp.storage.WorkspaceStorage.commit_selected", side_effect=AssertionError("no flush")):
        following = status(api)
    assert following["storage"]["journal"] == "uninitialized" and following["external_change"] is True
    assert following["source_manifest"] != first["source_manifest"]
    assert not (state / "storage.json").exists() and private_files(state) == private
    assert original_files(api.repo) == originals
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index


def test_tracked_noncanonical_file_change_invalidates_status_cache_without_writes(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    readme = api.repo / "README.md"
    readme.write_bytes(b"# Existing tracked project notes\n")
    git(api.repo, "add", "--", "README.md")
    git(api.repo, "-c", "user.name=Status Fixture", "-c", "user.email=status@example.invalid",
        "commit", "-m", "Fixture: tracked project notes before workspace open")
    first = status(api)
    assert first["git"]["tracked_changed_count"] == 0 and first["external_change"] is False
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    private = private_files(state)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    readme.write_bytes(b"# A real external edit outside canonical source folders\n")
    originals = original_files(api.repo)
    with patch("gdp.storage.WorkspaceStorage._recover", side_effect=AssertionError("no recovery")), \
         patch("gdp.storage.WorkspaceStorage.commit_selected", side_effect=AssertionError("no flush")):
        following = status(api)
    assert following["git"]["tracked_changed_count"] == 1 and following["git"]["unstaged_count"] == 1
    assert following["external_change"] is True and following["source_manifest"] == first["source_manifest"]
    assert private_files(state) == private and original_files(api.repo) == originals
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index


def test_source_change_during_cache_hit_cannot_publish_a_stale_snapshot(workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    api = workspace_api
    path = pending(api)
    status(api)
    import gdp.workspace_status_observation as module
    original = module._inventory
    calls = 0

    def changing(*args: Any, **kwargs: Any):
        nonlocal calls
        result = original(*args, **kwargs)
        calls += 1
        if calls == 1:
            path.write_bytes(path.read_bytes() + b"\nexternal cache-hit change\n")
        return result

    monkeypatch.setattr(module, "_inventory", changing)
    response = api.client.get(api.path("workspace/status"), headers=api.headers())
    assert response.status_code == 409, response.text


def signed_job(api: WorkspaceAPI) -> tuple[QuestionStore, Path]:
    """A signed sheet schema review record, the only job family the status lists since ADR 0111."""
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    store = SheetSchemaReviewStore(WorkspaceStorage(api.repo, state), api.project_id)
    job_id = "sreview_" + "a" * 32
    path = store.path(job_id)
    store._write(path, {"view": {"id": job_id, "request_id": "req_status",
        "revision": 1, "status": "queued", "answer": "private answer omitted from status"}}, MAX_RECORD_BYTES)
    return store, path


def test_only_authenticated_job_projection_is_published_and_signature_key_change_invalidates_cache(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    store, path = signed_job(api)
    first = status(api)
    assert len(first["jobs"]) == 1
    assert first["jobs"][0] == {"id": path.stem, "kind": "sheet-schema-reviews", "request_id": "req_status",
                                "revision": 1, "status": "queued", "operation_id": None}
    assert "private answer" not in json.dumps(first)
    # The job record stays identical while its verification key changes.
    raw = path.read_bytes()
    store._key_path().write_bytes(b"k" * 32)
    following = status(api)
    assert path.read_bytes() == raw and following["jobs"] == [] and "job_record_unavailable" in following["issues"]


def test_tampered_job_revision_does_not_gain_status_authority(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    _, path = signed_job(api)
    first = status(api)
    raw = json.loads(path.read_bytes())
    raw["view"]["status"] = "completed"
    raw["view"]["revision"] = 99
    path.write_text(json.dumps(raw), encoding="utf-8")
    following = status(api)
    assert first["jobs"][0]["revision"] == 1 and not following["jobs"]
    assert "job_record_unavailable" in following["issues"]


def test_new_signed_revision_and_storage_generation_are_observed_without_starting_work(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    store, path = signed_job(api)
    first = status(api)
    raw = store._read(path, MAX_RECORD_BYTES)
    raw["view"]["revision"] = 2
    raw["view"]["status"] = "running"
    store._write(path, raw, MAX_RECORD_BYTES)
    following = status(api)
    assert following["jobs"][0]["revision"] == 2 and following["jobs"][0]["status"] == "running"
    assert following["cursor"] != first["cursor"]
    pending(api)
    saved = status(api)
    assert saved["storage"]["generation"] > (following["storage"]["generation"] or 0)


@pytest.mark.parametrize("suffix", ["workspace/status", "workspace/events"])
def test_status_and_stream_require_current_local_token_and_origin(workspace_api: WorkspaceAPI, suffix: str) -> None:
    api = workspace_api
    assert api.client.get(api.path(suffix)).status_code == 401
    denied = api.client.get(api.path(suffix), headers={**api.headers(), "Origin": "https://outside.invalid"})
    assert denied.status_code == 403


@pytest.mark.parametrize("suffix", ["workspace/status?extra=1", "workspace/status?storage=local",
    "workspace/events?cursor=invalid", "workspace/events?storage=local", "workspace/events?extra=1"])
def test_status_queries_are_closed_before_any_streaming_body(workspace_api: WorkspaceAPI, suffix: str) -> None:
    response = workspace_api.client.get(workspace_api.path(suffix), headers=workspace_api.headers())
    assert response.status_code == 422, response.text


def test_header_and_query_reconnect_positions_must_match(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    response = api.client.get(api.path("workspace/events?cursor=" + "a" * 32 + ":1"),
                              headers={**api.headers(), "Last-Event-ID": "b" * 32 + ":1"})
    assert response.status_code == 422


def test_final_current_authority_wins_after_observer_return(workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    api = workspace_api
    original = WorkspaceStatusObserver.read

    def wrapped(self: WorkspaceStatusObserver, **options: Any):
        snapshot = original(self, **options)
        (api.repo / "project.yaml").write_bytes((api.repo / "project.yaml").read_bytes().replace(api.project_id.encode(), b"proj_relocated_status"))
        return snapshot

    monkeypatch.setattr(WorkspaceStatusObserver, "read", wrapped)
    response = api.client.get(api.path("workspace/status"), headers=api.headers())
    assert response.status_code == 409, response.text
    assert "source_manifest" not in response.text and "jobs" not in response.text
