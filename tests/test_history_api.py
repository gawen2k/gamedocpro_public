"""Real temporary Git history GETs and current project/session boundaries."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from document_files import document_file
from gdp.api import create_app
from gdp.contracts import new_id
from gdp.history_contracts import DocumentHistoryDetail, DocumentHistoryList
from gdp.projects import ProjectStore
from test_workspace_api import other_project
from test_project_api import project_api as project_api
from test_workspace_api import WorkspaceAPI, change_set, create_document, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration


def get_history(api: WorkspaceAPI, document_id: str, suffix: str = "", **params: Any) -> Response:
    return api.client.get(api.path(f"documents/{document_id}/history{suffix}"), headers=api.headers(), params=params)


def private_files(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def original_files(repo: Path) -> dict[str, bytes]:
    return {path.relative_to(repo).as_posix(): path.read_bytes() for path in repo.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(repo).parts}


def test_history_get_preserves_pending_originals_head_staging_queue_and_schedule(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, block_id = create_document(api)
    api.commit_all()
    current = api.get(f"documents/{document_id}")
    block = next(block for block in current["blocks"] if block["id"] == block_id)
    source_path = document_file(api.repo, document_id)
    committed_source = source_path.read_bytes()
    edited = api.client.patch(api.path(f"documents/{document_id}/blocks/{block_id}"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": block["digest"], "body": "미커밋 새 값 101.\n",
    })
    assert edited.status_code == 200, edited.text
    assert source_path.read_bytes() != committed_source
    staged = api.repo / "user-staging.txt"
    staged.write_text("사용자 staging은 이력 조회가 건드리지 않는다.\n")
    git(api.repo, "add", "--", "user-staging.txt")
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    originals, queue = original_files(api.repo), private_files(state)
    with patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule, patch("gdp.storage.WorkspaceStorage.commit_selected") as flush:
        first = get_history(api, document_id)
        assert first.status_code == 200, first.text
        value = first.json()
        assert value["head_oid"] == head and value["scope"] == "first_parent"
        commit_oid = value["items"][0]["commit"]["commit_oid"]
        detail = get_history(api, document_id, f"/{commit_oid}", head_oid=head)
        assert detail.status_code == 200, detail.text
        historical = detail.json()
        assert historical["after"]["source"].encode() == committed_source
        assert "미커밋 새 값" not in detail.text
        assert schedule.call_count == flush.call_count == 0
    assert original_files(api.repo) == originals and private_files(state) == queue
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index
    # The app middleware applies its stronger uniform no-store policy after
    # route rendering. Do not mistake that deliberate override for a write.
    assert first.headers["cache-control"] == detail.headers["cache-control"] == "no-store"
    assert first.headers["etag"].startswith('"') and "X-GDP-Session" in first.headers["vary"]


def test_cold_history_only_app_shutdown_preserves_existing_pending_queue_and_git(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, block_id = create_document(api)
    api.commit_all()
    current = api.get(f"documents/{document_id}")
    block = next(block for block in current["blocks"] if block["id"] == block_id)
    edited = api.client.patch(api.path(f"documents/{document_id}/blocks/{block_id}"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": block["digest"], "body": "콜드 이력 조회 전에 이미 저장된 미커밋 값.\n",
    })
    assert edited.status_code == 200, edited.text
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    originals, queue = original_files(api.repo), private_files(state)
    # This separate app has never visited status/resources/documents or any
    # editing route. Reading history alone must not enroll a flush on close.
    with patch("gdp.storage.WorkspaceStorage.commit_selected") as flush, patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule:
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as cold:
            token = cold.get("/api/v1/local-session").json()["token"]
            listing = cold.get(api.path(f"documents/{document_id}/history"), headers={"X-GDP-Session": token})
            assert listing.status_code == 200, listing.text
            detail = cold.get(api.path(f"documents/{document_id}/history/{head}"),
                              headers={"X-GDP-Session": token}, params={"head_oid": head})
            assert detail.status_code == 200, detail.text
        assert flush.call_count == schedule.call_count == 0
    assert original_files(api.repo) == originals and private_files(state) == queue
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index


def test_history_get_is_independent_of_current_document_path_and_untracked_content(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, _ = create_document(api)
    api.commit_all()
    listing = get_history(api, document_id)
    assert listing.status_code == 200, listing.text
    item = listing.json()["items"][0]
    source = api.repo / item["after_path"]
    before = source.read_bytes()
    source.rename(source.with_name("external-current-name.md"))
    private = source.parent / "untracked-private.md"
    private.write_bytes(b"untracked private contents, never Git history")
    detail = get_history(api, document_id, "/" + item["commit"]["commit_oid"], head_oid=listing.json()["head_oid"])
    assert detail.status_code == 200, detail.text
    assert detail.json()["after"]["path"] == item["after_path"]
    assert detail.json()["after"]["source"].encode() == before
    assert "untracked private" not in detail.text


def test_history_http_reports_real_mutation_block_relocation_without_claiming_deletion(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    source_id, block_id = create_document(api, "원문 수치 100, 야간 제외.\n")
    target_id, target_block = create_document(api, "목적 문서의 원문.\n")
    api.commit_all()
    source = api.get(f"documents/{source_id}")
    target = api.get(f"documents/{target_id}")
    # Document merges were removed by ADR 0111; their past commits are read like any relocation.
    mutation = change_set({"op": "move_blocks", "source_id": source_id, "target_id": target_id,
                           "block_ids": [block_id], "after_block_id": target_block})
    mutation["read_set"] = [{"resource_id": identity, "kind": "resource", "digest": version["digest"]}
                            for identity, version in ((source_id, source), (target_id, target))]
    result = api.apply(mutation)
    assert result["saved"]
    api.commit_all()
    head = git(api.repo, "rev-parse", "HEAD")
    for selected_id in (source_id, target_id):
        detail = get_history(api, selected_id, "/" + head, head_oid=head)
        assert detail.status_code == 200, detail.text
        relocation = next(change for change in detail.json()["block_changes"] if change["block_id"] == block_id)
        assert relocation["changes"] == ["relocated"]
        assert relocation["before"]["document_id"] == source_id
        assert relocation["after"]["document_id"] == target_id
        assert relocation["before"]["source"] == relocation["after"]["source"]
        assert relocation["before"]["body"] == relocation["after"]["body"] == "원문 수치 100, 야간 제외.\n"


@pytest.mark.parametrize("query", [
    "raw_path=.git/config", "operations=write", "provider=codex", "limit=0", "limit=101",
    "offset=-1", "offset=1000001", "limit=1.0", "limit=+1", "offset=true", "limit=1&limit=2",
    "storage=local", "head_oid=HEAD", "head_oid=" + "A" * 40, "offset=1",
])
def test_history_http_closed_queries_reject_unsupported_or_unpinned_reads(workspace_api: WorkspaceAPI, query: str) -> None:
    api = workspace_api
    response = api.client.get(api.path("documents/doc_missing/history?") + query, headers=api.headers())
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("suffix", ["", "/" + "1" * 40 + "?head_oid=" + "1" * 40])
@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_history_has_no_mutation_or_ai_method(workspace_api: WorkspaceAPI, method: str, suffix: str) -> None:
    api = workspace_api
    response = getattr(api.client, method)(api.path("documents/doc_missing/history" + suffix), headers=api.headers())
    assert response.status_code == 405, response.text


@pytest.mark.parametrize("suffix", ["", "/" + "1" * 40 + "?head_oid=" + "1" * 40])
def test_history_local_session_is_required_before_git_existence_lookup(workspace_api: WorkspaceAPI, suffix: str) -> None:
    api = workspace_api
    with patch("gdp.history_git.HistoryGitReader.list_document") as listing, patch("gdp.history_git.HistoryGitReader.detail_document") as detail:
        response = api.client.get(api.path("documents/doc_missing/history" + suffix))
    assert response.status_code == 401 and listing.call_count == detail.call_count == 0


def test_history_cross_site_origin_is_rejected_without_private_contents(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    response = api.client.get(api.path("documents/doc_missing/history"), headers={"X-GDP-Session": api.token, "Origin": "https://other.example.test"})
    assert response.status_code == 403


@pytest.mark.parametrize("commit", ["HEAD", "main", "a" * 7, "../config", "A" * 40])
def test_history_detail_requires_full_object_ids_and_explicit_head(workspace_api: WorkspaceAPI, commit: str) -> None:
    api = workspace_api
    response = get_history(api, "doc_missing", "/" + commit, head_oid="1" * 40)
    assert response.status_code in {404, 422}, response.text
    assert get_history(api, "doc_missing", "/" + "1" * 40).status_code == 422


def test_history_stale_head_pin_returns_conflict_and_leaves_external_commit(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, _ = create_document(api)
    api.commit_all()
    first = get_history(api, document_id).json()
    git(api.repo, "-c", "user.name=External", "-c", "user.email=external@example.test", "commit", "--allow-empty", "-m", "사용자 외부 commit")
    updated = git(api.repo, "rev-parse", "HEAD")
    for response in (
        get_history(api, document_id, head_oid=first["head_oid"]),
        get_history(api, document_id, "/" + first["items"][0]["commit"]["commit_oid"], head_oid=first["head_oid"]),
    ):
        assert response.status_code == 409 and response.json()["detail"]["code"] == "history_head_changed"
    assert git(api.repo, "rev-parse", "HEAD") == updated


@pytest.mark.parametrize("kind", ["list", "detail"])
def test_history_rechecks_head_after_closed_projection_validation(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    api = workspace_api
    document_id, _ = create_document(api)
    api.commit_all()
    head = git(api.repo, "rev-parse", "HEAD")
    model = DocumentHistoryList if kind == "list" else DocumentHistoryDetail
    original = model.model_validate
    observed = []

    def raced(cls: Any, value: Any, *args: Any, **kwargs: Any) -> Any:
        view = original(value, *args, **kwargs)
        observed.append(view.head_oid)
        git(api.repo, "-c", "user.name=External", "-c", "user.email=external@example.test",
            "commit", "--allow-empty", "-m", "투영 검증 중 외부 HEAD 변경")
        return view

    monkeypatch.setattr(model, "model_validate", classmethod(raced))
    response = get_history(api, document_id, "/" + head if kind == "detail" else "", head_oid=head)
    assert observed == [head]
    assert response.status_code == 409 and response.json()["detail"]["code"] == "history_head_changed"
    assert "체력 100" not in response.text
    assert git(api.repo, "rev-parse", "HEAD") != head


def test_history_other_project_document_and_commit_are_not_disclosed(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, _ = create_document(api)
    api.commit_all()
    own = get_history(api, document_id).json()
    other = other_project(api)
    other_id, _ = create_document(other, "다른 프로젝트의 비공개 문서.\n")
    other.commit_all()
    own_doc = get_history(other, document_id, "/" + own["items"][0]["commit"]["commit_oid"], head_oid=git(other.repo, "rev-parse", "HEAD"))
    assert own_doc.status_code in {404, 409}
    other_head = git(other.repo, "rev-parse", "HEAD")
    cross = get_history(api, other_id, "/" + other_head, head_oid=own["head_oid"])
    assert cross.status_code in {404, 409} and "비공개 문서" not in cross.text
