"""Real HTTP originals/Git undo and current security boundaries."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.block_history_revert_store import BlockHistoryRevertStore
from gdp.contracts import new_id
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.storage import WorkspaceStorage
from test_project_api import project_api as project_api
from test_workspace_api import WorkspaceAPI, create_document, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration



def commit_all(api: WorkspaceAPI, message: str = "테스트 커밋") -> dict[str, Any]:
    """Commit every saved change through the user's commit API (ADR 0111)."""
    changes = api.get("git/changes")
    response = api.post("git/commit", {"paths": [item["path"] for item in changes["files"]], "message": message,
        "expected_generation": changes["generation"]}, key=new_id("req"))
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


def seed(api: WorkspaceAPI) -> tuple[str, str, dict[str, Any]]:
    document_id, block_id = create_document(api, "체력 100, 야간에는 제외.\n")
    commit_all(api)
    current = api.get(f"documents/{document_id}")
    block = next(block for block in current["blocks"] if block["id"] == block_id)
    edited = api.client.patch(api.path(f"documents/{document_id}/blocks/{block_id}"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": block["digest"], "body": "체력 110, 야간에는 제외.\n"})
    assert edited.status_code == 200, edited.text
    commit_all(api)
    current = api.get(f"documents/{document_id}")
    head = git(api.repo, "rev-parse", "HEAD")
    return document_id, block_id, {"request_id": new_id("req"), "head_oid": head, "commit_oid": head,
        "block_id": block_id, "expected_document_digest": current["digest"]}


def prepare(api: WorkspaceAPI, document_id: str, payload: dict[str, Any], *, key: str = "prepare-http-history-revert") -> dict[str, Any]:
    response = api.post(f"documents/{document_id}/history-reverts", payload, key=key)
    assert response.status_code == 200 and response.json()["available"], response.text
    return response.json()


def decision(view: dict[str, Any]) -> dict[str, str]:
    return {"request_id": new_id("req"), "expected_preview_digest": view["preview_digest"]}


def snapshot(api: WorkspaceAPI) -> dict[str, Any]:
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    return {"head": git(api.repo, "rev-parse", "HEAD"), "index": (api.repo / ".git/index").read_bytes(),
        "originals": {path.relative_to(api.repo).as_posix(): path.read_bytes() for path in api.repo.rglob("*")
                      if path.is_file() and ".git" not in path.relative_to(api.repo).parts},
        "journal": (state / "storage.json").read_bytes() if (state / "storage.json").exists() else None}


def test_http_review_reopen_request_lookup_and_discard_keep_originals_and_pending_queue(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, _, payload = seed(api)
    create_document(api, "别の pending original 999.\n")
    before = snapshot(api)
    with patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule, patch.object(WorkspaceStorage, "commit_selected") as flush:
        view = prepare(api, document_id, payload)
        opened = api.get(f"history-reverts/{view['id']}")
        recovered = api.get(f"documents/{document_id}/history-reverts?request_id={payload['request_id']}")
        discarded = api.post(f"history-reverts/{view['id']}/discard", decision(view), key="discard-http-history-revert")
        assert discarded.status_code == 200 and discarded.json()["status"] == "discarded"
        assert opened["preview"] == recovered["preview"] == view["preview"]
        assert schedule.call_count == flush.call_count == 0
    assert snapshot(api) == before


def test_http_explicit_apply_saves_without_commit_and_the_user_commit_resolves_the_same_request(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, _, payload = seed(api)
    create_document(api, "사용자가 아직 커밋하지 않은 다른 문서 321.\n")
    other_paths = {item["path"] for item in api.get("git/changes")["files"]}
    view = prepare(api, document_id, payload)
    body, key = decision(view), "apply-http-history-revert"
    result = api.post(f"history-reverts/{view['id']}/apply", body, key=key)
    assert result.status_code == 200, result.text
    applied = result.json()
    assert applied["status"] == "applied" and applied["receipt"]["saved"] and not applied["receipt"]["committed"]
    assert applied["receipt"]["commit_oid"] is None and applied["checkpoint_status"] == "not_started" and not applied["receipt"]["synced"]
    assert "체력 100" in api.get(f"documents/{document_id}")["source"]
    assert git(api.repo, "rev-parse", "HEAD") == payload["head_oid"]
    pending = {item["path"] for item in api.get("git/changes")["files"]}
    assert pending == other_paths | {view["preview"]["path"]}
    before = snapshot(api)
    assert api.post(f"history-reverts/{view['id']}/apply", body, key=key).json()["receipt"] == applied["receipt"]
    assert snapshot(api) == before
    commit = commit_all(api, "되돌리기와 다른 문서 커밋")
    replayed = api.post(f"history-reverts/{view['id']}/apply", body, key=key).json()
    assert replayed["status"] == "applied" and replayed["receipt"]["committed"]
    assert replayed["receipt"]["commit_oid"] == commit["commit_oid"] and replayed["receipt"]["operation_id"] == applied["receipt"]["operation_id"]
    assert git(api.repo, "rev-list", "--count", f"{payload['head_oid']}..HEAD") == "1"


@pytest.mark.parametrize("field", ["body", "operations", "change_set", "provider", "parent_oid", "raw_path", "current_source", "permission"])
def test_http_prepare_does_not_accept_caller_written_mutation_or_historical_scope(workspace_api: WorkspaceAPI, field: str) -> None:
    api = workspace_api
    document_id, _, payload = seed(api)
    before = snapshot(api)
    response = api.post(f"documents/{document_id}/history-reverts", {**payload, field: "forged authority"})
    assert response.status_code == 422 and snapshot(api) == before


@pytest.mark.parametrize("action", ["apply", "discard"])
@pytest.mark.parametrize("field", ["body", "change_set", "commit_oid", "checkpoint", "saved", "raw_path"])
def test_http_decision_is_only_request_and_approved_digest(workspace_api: WorkspaceAPI, action: str, field: str) -> None:
    api = workspace_api
    document_id, _, payload = seed(api)
    view = prepare(api, document_id, payload)
    before = snapshot(api)
    response = api.post(f"history-reverts/{view['id']}/{action}", {**decision(view), field: "forged authority"})
    assert response.status_code == 422 and snapshot(api) == before


@pytest.mark.parametrize("missing,status", [("Origin", 403), ("X-GDP-Session", 401), ("Idempotency-Key", 422)])
def test_http_prepare_requires_current_local_operation_guards(workspace_api: WorkspaceAPI, missing: str, status: int) -> None:
    api = workspace_api
    document_id, _, payload = seed(api)
    headers = api.headers()
    headers.pop(missing)
    before = snapshot(api)
    response = api.client.post(api.path(f"documents/{document_id}/history-reverts"), headers=headers, json=payload)
    assert response.status_code == status and snapshot(api) == before


@pytest.mark.parametrize("suffix", ["history-reverts/hrevert_" + "f" * 32, "documents/doc_missing/history-reverts?request_id=req_missing"])
def test_http_get_checks_local_session_before_private_record_existence(workspace_api: WorkspaceAPI, suffix: str) -> None:
    api = workspace_api
    response = api.client.get(api.path(suffix))
    assert response.status_code == 401


def test_http_original_request_lookup_is_document_bound_and_closed(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, _, payload = seed(api)
    view = prepare(api, document_id, payload)
    assert api.get(f"documents/{document_id}/history-reverts?request_id={payload['request_id']}")["id"] == view["id"]
    for suffix in (
        f"documents/doc_other/history-reverts?request_id={payload['request_id']}",
        f"documents/{document_id}/history-reverts?request_id=req_missing",
    ):
        assert api.client.get(api.path(suffix), headers=api.headers()).status_code == 404
    for suffix in (
        f"history-reverts/{view['id']}?raw_path=.git/config",
        f"documents/{document_id}/history-reverts?request_id={payload['request_id']}&request_id=req_other",
    ):
        assert api.client.get(api.path(suffix), headers=api.headers()).status_code == 422


def test_cold_review_only_app_shutdown_has_no_commit(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, _, payload = seed(api)
    create_document(api, "조회가 커밋하면 안 되는 기존 pending 원문.\n")
    before = snapshot(api)
    with patch.object(WorkspaceStorage, "commit_selected") as flush, patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule:
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as client:
            token = client.get("/api/v1/local-session").json()["token"]
            headers = {"Origin": "http://127.0.0.1:5173", "X-GDP-Session": token, "Idempotency-Key": "cold-review-history-request"}
            response = client.post(api.path(f"documents/{document_id}/history-reverts"), headers=headers, json=payload)
            assert response.status_code == 200 and response.json()["available"], response.text
            view = response.json()
            assert client.get(api.path(f"history-reverts/{view['id']}"), headers=headers).status_code == 200
            assert client.post(api.path(f"history-reverts/{view['id']}/discard"),
                headers={**headers, "Idempotency-Key": "cold-review-history-discard"}, json=decision(view)).status_code == 200
        assert flush.call_count == schedule.call_count == 0
    assert snapshot(api) == before


def test_cold_rejected_apply_cannot_commit_unrelated_pending_on_shutdown(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, _, payload = seed(api)
    create_document(api, "기존 pending 자료는 실패한 취소가 커밋하면 안 된다.\n")
    view = prepare(api, document_id, payload)
    path = api.repo / view["preview"]["path"]
    path.write_bytes(path.read_bytes() + b"external text outside the review\n")
    before = snapshot(api)
    with patch.object(WorkspaceStorage, "commit_selected") as flush:
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as client:
            token = client.get("/api/v1/local-session").json()["token"]
            response = client.post(api.path(f"history-reverts/{view['id']}/apply"),
                headers={"Origin": "http://127.0.0.1:5173", "X-GDP-Session": token, "Idempotency-Key": "cold-rejected-history-apply"}, json=decision(view))
            assert response.status_code in {409, 412}, response.text
        assert flush.call_count == 0
    assert snapshot(api) == before


@pytest.mark.parametrize("private_error", [False, True])
def test_http_late_local_read_denial_precedes_saved_review_or_private_error(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch, private_error: bool,
) -> None:
    api = workspace_api
    document_id, _, payload = seed(api)
    view = prepare(api, document_id, payload)
    before = snapshot(api)
    original_read, original_paths = BlockHistoryRevertStore.read, ProjectStore.workspace_paths
    revoked = False

    def paths(store: ProjectStore, *args: Any, **kwargs: Any) -> Any:
        if revoked:
            raise ProjectError("permission_revoked", "현재 접근 권한이 없습니다.", 403)
        return original_paths(store, *args, **kwargs)

    def read(store: BlockHistoryRevertStore, job_id: str) -> dict[str, Any]:
        nonlocal revoked
        value = original_read(store, job_id)
        revoked = True
        if private_error:
            raise ProjectError("private_fixture_missing", "비공개 상태 오류", 404)
        return value

    with monkeypatch.context() as scoped:
        scoped.setattr(ProjectStore, "workspace_paths", paths)
        scoped.setattr(BlockHistoryRevertStore, "read", read)
        response = api.client.get(api.path(f"history-reverts/{view['id']}"), headers=api.headers())
    assert revoked and response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "permission_revoked"
    assert "체력 100" not in response.text and "체력 110" not in response.text and "private_fixture" not in response.text
    assert snapshot(api) == before


def test_http_permission_revoked_after_saved_intent_does_not_publish_original(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = workspace_api
    document_id, _, payload = seed(api)
    view = prepare(api, document_id, payload)
    before = snapshot(api)
    original_write, original_paths = WorkspaceStorage._write_state, ProjectStore.workspace_paths
    revoked = False

    def paths(store: ProjectStore, *args: Any, **kwargs: Any) -> Any:
        if revoked:
            raise ProjectError("permission_revoked", "현재 접근 권한이 없습니다.", 403)
        return original_paths(store, *args, **kwargs)

    def write(storage: WorkspaceStorage, state: dict[str, Any]) -> None:
        nonlocal revoked
        original_write(storage, state)
        if any(not entry["saved"] for entry in state["pending"]):
            revoked = True

    with monkeypatch.context() as scoped:
        scoped.setattr(ProjectStore, "workspace_paths", paths)
        scoped.setattr(WorkspaceStorage, "_write_state", write)
        response = api.post(f"history-reverts/{view['id']}/apply", decision(view), key="http-revoke-before-publication")
    after = snapshot(api)
    assert revoked and response.status_code == 403, response.text
    assert {key: after[key] for key in ("originals", "head", "index")} == {key: before[key] for key in ("originals", "head", "index")}
    assert "체력 100" not in response.text and "체력 110" not in response.text
