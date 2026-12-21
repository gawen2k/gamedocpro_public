"""Durable local mutation HTTP flows in isolated original-file/Git projects."""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from document_files import document_file, document_relative
from fastapi.testclient import TestClient
from gdp.api import create_app
from gdp.contracts import json_digest, new_id
from gdp.project_config import ProjectSettings
from httpx import Response

pytestmark = pytest.mark.integration
ORIGIN = "http://127.0.0.1:5173"


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.quotepath=false", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def test_read_only_hub_use_leaves_the_project_unopened_and_shutdown_never_commits(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gdp.projects import ProjectStore
    from gdp.workspace_api import WorkspaceHub

    hub = WorkspaceHub()
    store = ProjectStore(workspace_api.settings)
    engine = hub.get(store, workspace_api.project_id, manage_local=False)
    assert hub.unopened == {engine}
    calls: list[object] = []
    monkeypatch.setattr(engine.storage, "commit_selected", lambda: calls.append(engine))
    hub.close()
    assert calls == []

    managed = WorkspaceHub()
    existing = managed.get(store, workspace_api.project_id)
    assert managed.get(store, workspace_api.project_id, manage_local=False) is existing
    assert not managed.unopened
    monkeypatch.setattr(existing.storage, "commit_selected", lambda: calls.append(existing))
    managed.close()
    # ADR 0111: shutdown never commits saved work; it stays queued for the user's commit.
    assert calls == []


def change_set(*operations: dict[str, Any], request_id: str | None = None) -> dict[str, Any]:
    return {
        "format_version": 1,
        "change_set_id": new_id("changeset"),
        "request_id": request_id or new_id("req"),
        "summary": "임시 기획 원본 변경",
        "reason": None,
        "read_set": [],
        "operations": list(operations),
        "warnings": [],
    }


@dataclass
class WorkspaceAPI:
    client: TestClient
    settings: ProjectSettings
    project_id: str
    repo: Path
    token: str

    def path(self, suffix: str) -> str:
        return f"/api/v1/projects/{self.project_id}/{suffix}"

    def headers(self, key: str | None = None) -> dict[str, str]:
        return {
            "Origin": ORIGIN,
            "X-GDP-Session": self.token,
            "Idempotency-Key": key or new_id("req"),
        }
    def post(self, suffix: str, payload: dict[str, Any], *, key: str | None = None) -> Response:
        return self.client.post(self.path(suffix), headers=self.headers(key), json=payload)

    def get(self, suffix: str) -> dict[str, Any]:
        response = self.client.get(self.path(suffix), headers=self.headers())
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        return result

    def ids(self, *kinds: str) -> list[str]:
        response = self.post("ids", {"kinds": list(kinds)})
        assert response.status_code == 200, response.text
        return [str(value) for value in response.json()["ids"]]

    def apply(self, changes: dict[str, Any], *, key: str | None = None) -> dict[str, Any]:
        response = self.post("changes/apply", {"change_set": changes, "mode": "change"}, key=key)
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        return result

    def commit_all(self, message: str = "테스트 커밋") -> dict[str, Any] | None:
        """Commit every listed change like the 변경 사항 screen (ADR 0111: no internal flush)."""
        changes = self.get("git/changes")
        if not changes["files"]:
            return None
        response = self.post("git/commit", {"paths": [item["path"] for item in changes["files"]],
                                            "message": message, "expected_generation": changes["generation"]})
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()
        return result

    def cell_payload(self, sheet_id: str, row_id: str, column_id: str, value: Any) -> dict[str, Any]:
        schema = self.get(f"sheets/{sheet_id}/schema")
        row = next(
            item for item in self.get(f"sheets/{sheet_id}/rows")["rows"]
            if item["row"]["row_id"] == row_id
        )
        return {
            "request_id": new_id("req"),
            "expected_schema_digest": schema["digest"],
            "cells": [{
                "row_id": row_id,
                "column_id": column_id,
                "value": value,
                "expected_row_digest": row["digest"],
            }],
        }


@pytest.fixture
def workspace_api(tmp_path: Path) -> Iterator[WorkspaceAPI]:
    parent = tmp_path / "local"
    parent.mkdir()
    settings = ProjectSettings(state_dir=tmp_path / "registry", default_parent=parent)
    with TestClient(
        create_app(project_settings=settings),
        base_url="http://127.0.0.1:8765",
    ) as client:
        token = str(client.get("/api/v1/local-session").json()["token"])
        created = client.post(
            "/api/v1/projects",
            headers={
                "Origin": ORIGIN,
                "X-GDP-Session": token,
                "Idempotency-Key": "workspace-create-request",
            },
            json={
                "name": "저장 통합 시험",
                "parent_path": str(parent),
                "folder_name": "originals",
            },
        )
        assert created.status_code == 201, created.text
        yield WorkspaceAPI(
            client, settings, created.json()["id"], Path(created.json()["local_path"]), token
        )


def originals(api: WorkspaceAPI) -> dict[str, bytes]:
    """Only a temporary user's originals; exclude private cache/recovery files."""
    return {
        path.relative_to(api.repo).as_posix(): path.read_bytes()
        for directory in ("docs", "sheets", "assets", "views")
        if (api.repo / directory).exists()
        for path in (api.repo / directory).rglob("*") if path.is_file()
    }


def git_bytes(repo: Path, expression: str) -> bytes:
    return subprocess.run(
        ["git", "--no-pager", "-c", "core.fsmonitor=false", "show", expression],
        cwd=repo, capture_output=True, check=True,
    ).stdout


def other_project(api: WorkspaceAPI) -> WorkspaceAPI:
    created = api.client.post("/api/v1/projects", headers=api.headers(), json={
        "name": "별개의 원문 기록", "parent_path": str(api.settings.default_parent),
        "folder_name": "other-capture-project",
    })
    assert created.status_code == 201, created.text
    return replace(api, project_id=created.json()["id"], repo=Path(created.json()["local_path"]))


def create_sheet(api: WorkspaceAPI) -> tuple[str, str, str, str, str]:
    sheet_id, hp_id, name_id, row_id, other_id = api.ids("sheet", "col", "col", "row", "row")
    schema = {
        "format_version": 1,
        "id": sheet_id,
        "title": "임시 몬스터",
        "module": "combat",
        "status": "draft",
        "description": "체력 원본 저장 시험",
        "tags": [],
        "aliases": [],
        "related_ids": [],
        "columns": [
            {
                "id": hp_id, "label": "체력", "kind": "integer",
                "description": "정수 체력", "nullable": False, "editable": True,
                "constraints": {"minimum": 0},
            },
            {
                "id": name_id, "label": "이름", "kind": "text",
                "description": "한글 이름", "nullable": False, "editable": True,
            },
        ],
    }
    api.apply(change_set({"op": "create_sheet", "schema": schema}))
    schema_digest = api.get(f"sheets/{sheet_id}/schema")["digest"]
    api.apply(change_set({
        "op": "insert_rows", "sheet_id": sheet_id, "expected_schema_digest": schema_digest,
        "rows": [
            {"row_id": row_id, "status": "draft", "values": {hp_id: 100, name_id: "슬라임"}},
            {"row_id": other_id, "status": "draft", "values": {hp_id: 300, name_id: "보스"}},
        ],
    }))
    return sheet_id, hp_id, name_id, row_id, other_id


def create_document(api: WorkspaceAPI, body: str = "체력 100, 보스 제외.\n") -> tuple[str, str]:
    document_id, block_id, other_id = api.ids("doc", "blk", "blk")
    api.apply(change_set({
        "op": "create_document",
        "metadata": {
            "format_version": 1, "id": document_id, "title": "임시 전투 규칙",
            "module": "combat", "status": "draft", "summary": "저장 시험",
            "tags": [], "aliases": [], "related_ids": [],
        },
        "blocks": [
            {"id": block_id, "kind": "gd-block", "body": body},
            {"id": other_id, "kind": "gd-block", "body": "예외: 보스 체력은 유지한다.\n"},
        ],
    }))
    return document_id, block_id


def document_input(
    api: WorkspaceAPI, *, title: str = "새 문서", module: str = "combat",
) -> dict[str, Any]:
    document_id, block_id = api.ids("doc", "blk")
    return {
        "request_id": new_id("req"),
        "metadata": {
            "format_version": 1, "id": document_id, "title": title,
            "module": module, "status": "draft", "summary": "사용자 원본 설명",
            "tags": ["한국어"], "aliases": [], "related_ids": [],
        },
        "blocks": [{"id": block_id, "kind": "gd-block", "body": "한글 본문과 예외.\n"}],
    }


@pytest.mark.parametrize("endpoint", ["documents", "changes/apply"])
def test_legacy_capture_records_are_kept_unread_and_source_provenance_is_opaque(
    workspace_api: WorkspaceAPI, endpoint: str,
) -> None:
    """ADR 0111 D: planning records stay on disk untouched and unread; provenance IDs are plain metadata."""
    api = workspace_api
    capture_path = api.repo / "captures/2026-10/capture_document_source.json"
    message_path = api.repo / "conversations/conv_legacy/msg_legacy.json"
    for path, value in ((capture_path, {"format_version": 1, "id": "capture_document_source", "project_id": "project_foreign",
                                        "text": "원문 100, 야간 제외, 아직 미정.\n", "attachment_ids": [],
                                        "created_at": "2026-10-14T00:00:00Z", "selection": {}, "status": "saved"}),
                        (message_path, {"not": "a valid message any more"})):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False) + "\n")
    before = {path: path.read_bytes() for path in (capture_path, message_path)}
    payload = document_input(api)
    payload["metadata"]["source_capture_id"] = "capture_document_source"
    changes = change_set({"op": "create_document", "metadata": payload["metadata"], "blocks": payload["blocks"]},
        request_id=payload["request_id"])
    request = payload if endpoint == "documents" else {"change_set": changes, "mode": "change"}
    key = new_id("req")
    response = api.post(endpoint, request, key=key)
    assert response.status_code == 200, response.text
    document_id = payload["metadata"]["id"]
    assert api.get(f"documents/{document_id}")["metadata"]["source_capture_id"] == "capture_document_source"
    listed = api.client.get(f"/api/v1/projects/{api.project_id}/resources", headers=api.headers()).json()
    assert {item["id"] for item in listed["items"]} == {document_id}
    assert not listed["diagnostics"]
    assert {path: path.read_bytes() for path in before} == before
    replay = api.post(endpoint, request, key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["operation_id"] == response.json()["operation_id"]


def test_document_create_metadata_replay_and_reopen_keep_original_and_fixed_ids(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    payload = document_input(api, title="전투 규칙")
    document_id = payload["metadata"]["id"]
    block_id = payload["blocks"][0]["id"]
    initial_head = git(api.repo, "rev-parse", "HEAD")
    key = new_id("req")
    created = api.post("documents", payload, key=key)
    assert created.status_code == 200, created.text
    assert created.json()["saved"] is True
    assert api.get("git/status")["synced"] is False
    first_generation = created.json()["generation"]
    replay = api.post("documents", payload, key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["generation"] == first_generation
    different = {**payload, "metadata": {**payload["metadata"], "title": "다른 제목"}}
    assert api.post("documents", different, key=key).status_code == 409
    # Commit the creation first so the metadata edit becomes its own commit (same-file saves share a commit).
    api.commit_all("전투 규칙 만들기")
    original = api.get(f"documents/{document_id}")
    metadata_payload = {
        "request_id": new_id("req"), "expected_digest": original["digest"],
        "patch": {"title": "수정한 전투 규칙", "summary": "제목과 설명 수정", "tags": ["전투"]},
    }
    metadata_key = new_id("req")
    edited = api.client.patch(
        api.path(f"documents/{document_id}/metadata"),
        headers=api.headers(metadata_key), json=metadata_payload,
    )
    assert edited.status_code == 200, edited.text
    changed = api.get(f"documents/{document_id}")
    assert changed["metadata"]["id"] == document_id
    assert changed["metadata"]["title"] == "수정한 전투 규칙"
    assert [
        (block["id"], block["kind"], block["body"], block["attrs"], block["digest"])
        for block in changed["blocks"]
    ] == [
        (block["id"], block["kind"], block["body"], block["attrs"], block["digest"])
        for block in original["blocks"]
    ]
    assert changed["source"].split("---", 2)[2] == original["source"].split("---", 2)[2]
    stale = api.client.patch(
        api.path(f"documents/{document_id}/metadata"), headers=api.headers(),
        json={**metadata_payload, "request_id": new_id("req"), "patch": {"title": "오래된 제목"}},
    )
    assert stale.status_code == 412, stale.text
    assert api.get(f"documents/{document_id}")["source"] == changed["source"]
    metadata_replay = api.client.patch(
        api.path(f"documents/{document_id}/metadata"),
        headers=api.headers(metadata_key), json=metadata_payload,
    )
    assert metadata_replay.status_code == 200, metadata_replay.text
    assert metadata_replay.json()["generation"] == edited.json()["generation"]
    api.commit_all()
    assert git(api.repo, "rev-list", "--count", f"{initial_head}..HEAD") == "2"
    path = document_relative(api.repo, document_id)
    assert git(api.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD") == path
    assert git(api.repo, "show", f"HEAD:{path}") == changed["source"].strip()
    with TestClient(
        create_app(project_settings=api.settings),
        base_url="http://127.0.0.1:8765",
    ) as client:
        token = str(client.get("/api/v1/local-session").json()["token"])
        reopened = WorkspaceAPI(client, api.settings, api.project_id, api.repo, token)
        assert reopened.get(f"documents/{document_id}")["source"] == changed["source"]
        assert reopened.get(f"resources/{block_id}")["resource_id"] == document_id
        assert reopened.get("resources")["items"][0]["title"] == "수정한 전투 규칙"


def test_document_status_patch_follows_transitions_and_keeps_body_uncommitted(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    payload = document_input(api, title="상태 문서")
    document_id = payload["metadata"]["id"]
    assert api.post("documents", payload).status_code == 200
    api.commit_all("상태 문서 만들기")
    head = git(api.repo, "rev-parse", "HEAD")
    original = api.get(f"documents/{document_id}")
    assert original["metadata"]["status"] == "draft"

    def patch(expected: str, status: str) -> Any:
        return api.client.patch(
            api.path(f"documents/{document_id}/metadata"), headers=api.headers(),
            json={"request_id": new_id("req"), "expected_digest": expected, "patch": {"status": status}},
        )

    reviewed = patch(original["digest"], "review")
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["committed"] is False
    changed = api.get(f"documents/{document_id}")
    assert changed["metadata"]["status"] == "review"
    assert changed["source"].split("---", 2)[2] == original["source"].split("---", 2)[2]
    assert git(api.repo, "rev-parse", "HEAD") == head
    rejected = patch(changed["digest"], "idea")
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"]["code"] == "status_transition"
    assert patch(original["digest"], "approved").status_code == 412
    assert api.get(f"documents/{document_id}")["source"] == changed["source"]
    assert patch(changed["digest"], "approved").status_code == 200
    assert api.get(f"documents/{document_id}")["metadata"]["status"] == "approved"


def test_document_module_move_changes_module_and_path_uncommitted_and_refuses_relative_links(
    workspace_api: WorkspaceAPI,
) -> None:
    """Tree drag to another module folder (ADR 0108 amendment) uses the shared edit path."""
    api = workspace_api
    document_id, block_id = create_document(api)
    api.commit_all("문서 만들기")
    head = git(api.repo, "rev-parse", "HEAD")
    original = api.get(f"documents/{document_id}")
    before_path = document_file(api.repo, document_id)
    assert before_path.parent.name == "combat"

    fixed_key, fixed_request = new_id("req"), new_id("req")

    def move(expected: str, module: str, key: str | None = None) -> Any:
        return api.client.patch(api.path(f"documents/{document_id}/module"), headers=api.headers(key),
                                json={"request_id": new_id("req") if key is None else fixed_request,
                                      "expected_digest": expected, "module": module})

    moved = move(original["digest"], "growth", key=fixed_key)
    assert moved.status_code == 200, moved.text
    assert (moved.json()["saved"], moved.json()["committed"]) == (True, False)
    assert move(original["digest"], "growth", key=fixed_key).json() == moved.json()
    assert not before_path.exists()
    assert document_file(api.repo, document_id) == api.repo / "docs" / "growth" / before_path.name
    changed = api.get(f"documents/{document_id}")
    assert changed["metadata"]["module"] == "growth"
    assert [block["id"] for block in changed["blocks"]] == [block["id"] for block in original["blocks"]]
    assert changed["source"].split("---", 2)[2] == original["source"].split("---", 2)[2]
    assert git(api.repo, "rev-parse", "HEAD") == head
    assert move(original["digest"], "combat").status_code == 412
    assert move(changed["digest"], "../escape").status_code == 422

    linked_id, _ = create_document(api, body="[다른 문서](../other/doc_x.md)\n")
    linked = api.get(f"documents/{linked_id}")
    refused = api.client.patch(api.path(f"documents/{linked_id}/module"), headers=api.headers(),
                               json={"request_id": new_id("req"), "expected_digest": linked["digest"], "module": "growth"})
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == "relative_links"
    assert api.get(f"documents/{linked_id}")["metadata"]["module"] == "combat"
    del block_id


def test_document_body_edit_saves_changed_blocks_together_and_refuses_the_whole_save(
    workspace_api: WorkspaceAPI,
) -> None:
    """The whole-document editor saves through the shared MCP edit path as one uncommitted save."""
    api = workspace_api
    document_id, block_id = create_document(api)
    api.commit_all("문서 만들기")
    head = git(api.repo, "rev-parse", "HEAD")
    original = api.get(f"documents/{document_id}")
    other_id = next(block["id"] for block in original["blocks"] if block["id"] and block["id"] != block_id)
    (new_id_value, *_) = api.ids("blk")

    def edit(expected: str, *operations: dict[str, Any], key: str | None = None, request: str | None = None) -> Any:
        return api.client.patch(api.path(f"documents/{document_id}/body"), headers=api.headers(key), json={
            "request_id": request or new_id("req"), "expected_digest": expected, "operations": list(operations)})

    key, request = new_id("req"), new_id("req")
    operations: list[dict[str, Any]] = [
        {"op": "replace_block", "block_id": block_id, "body": "체력 150, 보스 제외."},
        {"op": "insert_blocks", "after_block_id": block_id, "blocks": [{"id": new_id_value, "body": "새 문단."}]},
        {"op": "delete_block", "block_id": other_id},
    ]
    saved = edit(original["digest"], *operations, key=key, request=request)
    assert saved.status_code == 200, saved.text
    assert (saved.json()["saved"], saved.json()["committed"]) == (True, False)
    assert edit(original["digest"], *operations, key=key, request=request).json() == saved.json()
    changed = api.get(f"documents/{document_id}")
    assert [(block["id"], block["body"]) for block in changed["blocks"] if block["id"]] == [
        (block_id, "체력 150, 보스 제외.\n"), (new_id_value, "새 문단.\n")]
    assert git(api.repo, "rev-parse", "HEAD") == head

    assert edit(original["digest"], operations[0]).status_code == 412
    assert edit(changed["digest"]).status_code == 422
    refused = edit(changed["digest"], {"op": "replace_block", "block_id": block_id, "body": "저장되면 안 됨."},
                   {"op": "replace_block", "block_id": new_id_value, "body": "[보스] 전용"})
    assert refused.status_code == 422, refused.text
    assert refused.json()["detail"]["code"] == "invalid_block_body"
    assert refused.json()["detail"]["details"]["operation_index"] == 1

    linking_id, _ = create_document(api, body=f"[규칙](gd://doc/{document_id}#{new_id_value})\n")
    referenced = edit(changed["digest"], {"op": "replace_block", "block_id": block_id, "body": "저장되면 안 됨."},
                      {"op": "delete_block", "block_id": new_id_value})
    assert referenced.status_code == 409, referenced.text
    assert referenced.json()["detail"]["code"] == "block_referenced"
    assert api.get(f"documents/{document_id}")["source"] == changed["source"]
    del linking_id


@pytest.mark.parametrize("start", ["draft", "idea"])
def test_document_status_can_be_confirmed_directly_and_leaves_approved_only_through_review(
    workspace_api: WorkspaceAPI, start: str,
) -> None:
    api = workspace_api
    payload = document_input(api, title="바로 확정")
    payload["metadata"]["status"] = start
    document_id = payload["metadata"]["id"]
    assert api.post("documents", payload).status_code == 200

    def patch(status: str) -> Any:
        current = api.get(f"documents/{document_id}")["digest"]
        return api.client.patch(
            api.path(f"documents/{document_id}/metadata"), headers=api.headers(),
            json={"request_id": new_id("req"), "expected_digest": current, "patch": {"status": status}},
        )

    confirmed = patch("approved")
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["committed"] is False
    assert api.get(f"documents/{document_id}")["metadata"]["status"] == "approved"
    for target in ("draft", "idea"):
        rejected = patch(target)
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["detail"]["code"] == "status_transition"
    assert patch("review").status_code == 200


def test_resource_list_pages_filter_top_level_and_reject_changed_manifest(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    ids = []
    for title, module in [("전투", "combat"), ("강화", "items"), ("합성", "items")]:
        payload = document_input(api, title=title, module=module)
        created = api.post("documents", payload)
        assert created.status_code == 200, created.text
        ids.append(payload["metadata"]["id"])
    sheet_id, *_ = create_sheet(api)
    api.commit_all()
    before_head = git(api.repo, "rev-parse", "HEAD")
    first_response = api.client.get(api.path("resources?limit=2"), headers=api.headers())
    assert first_response.status_code == 200, first_response.text
    first = first_response.json()
    assert first_response.headers["etag"] == '"' + json_digest(first) + '"'
    assert first["total"] == 4
    second = api.get(f"resources?limit=2&offset=2&expected_digest={first['digest']}")
    listed = first["items"] + second["items"]
    assert [item["id"] for item in listed] == sorted([*ids, sheet_id])
    assert {item["kind"] for item in listed} == {"doc", "sheet"}
    assert all("source" not in item and "blocks" not in item for item in listed)
    assert second["digest"] == first["digest"]
    filtered = api.get("resources?kind=doc&module=items&status=draft")
    assert {item["title"] for item in filtered["items"]} == {"강화", "합성"}
    assert filtered["total"] == 2
    assert api.get("resources?kind=asset")["items"] == []
    assert git(api.repo, "rev-parse", "HEAD") == before_head
    assert api.get("git/status")["pending_count"] == 0
    target = listed[0]
    path = api.repo / target["path"]
    source = path.read_bytes()
    assert target["kind"] == "doc"
    path.write_bytes(source.replace("한글 본문".encode(), "외부 편집 본문".encode()))
    rejected = api.client.get(
        api.path(f"resources?limit=2&offset=2&expected_digest={first['digest']}"),
        headers=api.headers(),
    )
    assert rejected.status_code == 412, rejected.text
    refreshed = api.get("resources?limit=2")
    assert refreshed["generation"] == first["generation"]
    assert refreshed["digest"] != first["digest"]
    # An external file move also keeps links on IDs and invalidates page manifests.
    moved = api.repo / "docs/relocated" / path.name
    moved.parent.mkdir()
    path.rename(moved)
    assert api.get(f"resources/{target['id']}")["path"] == f"docs/relocated/{path.name}"
    block_id = next(
        block["id"] for block in api.get(f"documents/{target['id']}")["blocks"] if block["id"]
    )
    assert api.get(f"resources/{block_id}")["resource_id"] == target["id"]
    assert api.get("resources")["digest"] != refreshed["digest"]


@pytest.mark.parametrize(
    "query", ["limit=0", "limit=1001", "offset=-1", "kind=row", "status=final", "expected_digest=abc"]
)
def test_resource_list_rejects_invalid_page_query(workspace_api: WorkspaceAPI, query: str) -> None:
    api = workspace_api
    response = api.client.get(api.path(f"resources?{query}"), headers=api.headers())
    assert response.status_code == 422, response.text


def test_resource_list_is_project_scoped_and_keeps_invalid_document_diagnostics(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    document_id, _ = create_document(api)
    api.commit_all()
    invalid = api.repo / "docs/combat/invalid.md"
    invalid.write_text("없는 메타데이터 원문은 보존한다.\n", encoding="utf-8")
    listed = api.get("resources")
    assert [item["id"] for item in listed["items"]] == [document_id]
    assert listed["diagnostics"] == [{"path": "docs/combat/invalid.md", "code": "invalid_document"}]
    created = api.client.post(
        "/api/v1/projects", headers=api.headers(),
        json={"name": "두 번째 프로젝트", "parent_path": str(api.settings.default_parent),
              "folder_name": "other-originals"},
    )
    assert created.status_code == 201, created.text
    prefix = f"/api/v1/projects/{created.json()['id']}"
    other = api.client.get(f"{prefix}/resources", headers=api.headers())
    assert other.status_code == 200, other.text
    assert other.json()["items"] == []
    assert other.json()["diagnostics"] == []
    assert api.client.get(f"{prefix}/documents/{document_id}", headers=api.headers()).status_code == 404
    missing_session = api.client.get(api.path("resources"))
    assert missing_session.status_code == 401


def test_document_endpoints_reject_unissued_id_unsafe_module_and_wrong_kind(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    payload = document_input(api)
    unissued = {**payload, "metadata": {**payload["metadata"], "id": new_id("doc")}}
    assert api.post("documents", unissued).status_code == 422
    unsafe = {**payload, "metadata": {**payload["metadata"], "module": "../escape"}}
    assert api.post("documents", unsafe).status_code == 422
    assert api.get("resources")["items"] == []
    sheet_id, *_ = create_sheet(api)
    schema = api.get(f"sheets/{sheet_id}/schema")
    rejected = api.client.patch(
        api.path(f"documents/{sheet_id}/metadata"), headers=api.headers(),
        json={"request_id": new_id("req"), "expected_digest": schema["digest"],
              "patch": {"title": "문서로 가장한 시트"}},
    )
    assert rejected.status_code == 422, rejected.text
    assert api.get(f"sheets/{sheet_id}/schema")["schema"]["title"] == "임시 몬스터"


@pytest.mark.parametrize(
    "missing,status", [("Origin", 403), ("X-GDP-Session", 401), ("Idempotency-Key", 422)]
)
def test_document_create_and_metadata_require_write_guards(
    workspace_api: WorkspaceAPI, missing: str, status: int,
) -> None:
    api = workspace_api
    payload = document_input(api)
    document_id, _ = create_document(api)
    original = api.get(f"documents/{document_id}")
    headers = api.headers()
    del headers[missing]
    create = api.client.post(api.path("documents"), headers=headers, json=payload)
    assert create.status_code == status, create.text
    patch = api.client.patch(
        api.path(f"documents/{document_id}/metadata"), headers=headers,
        json={"request_id": new_id("req"), "expected_digest": original["digest"],
              "patch": {"title": "거부된 제목"}},
    )
    assert patch.status_code == status, patch.text
    assert api.get(f"documents/{document_id}")["source"] == original["source"]


def test_fixed_block_resource_link_follows_block_moved_to_another_document(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    source_id, block_id = create_document(api)
    target = document_input(api, title="이동 목적 문서")
    target_id = target["metadata"]["id"]
    assert api.post("documents", target).status_code == 200
    source = api.get(f"documents/{source_id}")
    destination = api.get(f"documents/{target_id}")
    moved = change_set({
        "op": "move_blocks", "source_id": source_id, "target_id": target_id,
        "block_ids": [block_id], "after_block_id": target["blocks"][0]["id"],
    })
    moved["read_set"] = [
        {"resource_id": source_id, "kind": "resource", "digest": source["digest"]},
        {"resource_id": target_id, "kind": "resource", "digest": destination["digest"]},
    ]
    api.apply(moved)
    resolved = api.get(f"resources/{block_id}")
    assert resolved["kind"] == "block"
    assert resolved["resource_id"] == target_id
    assert block_id not in [block["id"] for block in api.get(f"documents/{source_id}")["blocks"]]
    assert block_id in [block["id"] for block in api.get(f"documents/{target_id}")["blocks"]]


def test_local_cell_save_reopen_exact_commit_and_partial_revert(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, hp_id, name_id, row_id, other_id = create_sheet(api)
    api.commit_all()
    initial_head = git(api.repo, "rev-parse", "HEAD")
    before_rows = api.get(f"sheets/{sheet_id}/rows")["rows"]
    payload = api.cell_payload(sheet_id, row_id, hp_id, 120)
    key = new_id("req")
    changed = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(key), json=payload
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["saved"] is True
    assert changed.json()["committed"] is False
    assert git(api.repo, "rev-parse", "HEAD") == initial_head
    saved_status = api.get("git/status")
    assert saved_status["saved"] is True and saved_status["pending_count"] >= 1
    assert saved_status["synced"] is False

    with TestClient(
        create_app(project_settings=api.settings),
        base_url="http://127.0.0.1:8765",
    ) as reopened_client:
        reopened = replace(
            api, client=reopened_client,
            token=str(reopened_client.get("/api/v1/local-session").json()["token"]),
        )
        rows = reopened.get(f"sheets/{sheet_id}/rows")["rows"]
        selected = next(item for item in rows if item["row"]["row_id"] == row_id)
        other = next(item for item in rows if item["row"]["row_id"] == other_id)
        assert selected["row"]["values"] == {hp_id: 120, name_id: "슬라임"}
        assert other == next(item for item in before_rows if item["row"]["row_id"] == other_id)
        replay = reopened.client.patch(
            reopened.path(f"sheets/{sheet_id}/cells"), headers=reopened.headers(key), json=payload
        )
        assert replay.status_code == 200, replay.text
        assert replay.json()["operation_id"] == changed.json()["operation_id"]
        assert replay.json()["generation"] == changed.json()["generation"]
        reopened.commit_all()
        change_head = git(api.repo, "rev-parse", "HEAD")
        diff = git(api.repo, "show", "--format=", change_head)
        assert '100' in diff and '120' in diff and row_id in diff
        assert git(api.repo, "rev-list", "--count", f"{initial_head}..HEAD") == "1"

        preview = reopened.post("git/revert/preview", {
            "request_id": new_id("req"), "commit_oid": change_head,
            "resource_id": sheet_id, "row_id": row_id, "column_id": hp_id,
        })
        assert preview.status_code == 200, preview.text
        reverted = reopened.post("git/revert/apply", {
            "change_set": preview.json()["change_set"], "mode": "change",
        })
        assert reverted.status_code == 200, reverted.text
        reverted_rows = reopened.get(f"sheets/{sheet_id}/rows")["rows"]
        assert next(item for item in reverted_rows if item["row"]["row_id"] == row_id)[
            "row"
        ]["values"][hp_id] == 100
        reopened.commit_all()
        assert git(api.repo, "rev-list", "--count", f"{initial_head}..HEAD") == "2"
        assert git(api.repo, "merge-base", "--is-ancestor", change_head, "HEAD") == ""
        assert reopened.get("git/status")["committed"] is True


def test_document_patch_preserves_other_block_and_commits_only_changed_original(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    document_id, block_id = create_document(api)
    api.commit_all()
    document = api.get(f"documents/{document_id}")
    before = document["source"].encode()
    block = next(item for item in document["blocks"] if item["id"] == block_id)
    response = api.client.patch(
        api.path(f"documents/{document_id}/blocks/{block_id}"),
        headers=api.headers(),
        json={"request_id": new_id("req"), "expected_digest": block["digest"],
              "body": "体力 120。한글 조건과 예외 보존.\n"},
    )
    assert response.status_code == 200, response.text
    after = api.get(f"documents/{document_id}")["source"].encode()
    assert after != before
    assert "예외: 보스 체력은 유지한다.\n".encode() in after
    assert after == before.replace(block["body"].encode(), "体力 120。한글 조건과 예외 보존.\n".encode())
    api.commit_all()
    paths = git(api.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()
    assert paths == [document_relative(api.repo, document_id)]


def test_workspace_table_save_metadata_and_partial_revert_preserve_other_original_bytes(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    body = "| 이름 | 체력 |\n| --- | ---: |\n| A\\|B | 120 |\n"
    document_id, block_id = create_document(api, body)
    api.commit_all()
    before = api.get(f"documents/{document_id}")
    block = next(item for item in before["blocks"] if item["id"] == block_id)
    assert block["kind"] == "gd-block" and block["editable"]
    replacement = body.replace("120", "121")
    changed = api.client.patch(
        api.path(f"documents/{document_id}/blocks/{block_id}"), headers=api.headers(),
        json={"request_id": new_id("req"), "expected_digest": block["digest"], "body": replacement},
    )
    assert changed.status_code == 200, changed.text
    saved = api.get(f"documents/{document_id}")
    assert saved["source"] == before["source"].replace(body, replacement)
    assert "예외: 보스 체력은 유지한다.\n" in saved["source"]
    api.commit_all()
    changed_commit = git(api.repo, "rev-parse", "HEAD")
    renamed = api.client.patch(
        api.path(f"documents/{document_id}/metadata"), headers=api.headers(),
        json={"request_id": new_id("req"), "expected_digest": saved["digest"],
              "patch": {"title": "표를 포함한 규칙"}},
    )
    assert renamed.status_code == 200, renamed.text
    title_saved = api.get(f"documents/{document_id}")
    assert next(item for item in title_saved["blocks"] if item["id"] == block_id)["body"] == replacement
    api.commit_all()
    preview = api.post("git/revert/preview", {
        "request_id": new_id("req"), "commit_oid": changed_commit,
        "resource_id": document_id, "block_id": block_id,
    })
    assert preview.status_code == 200, preview.text
    restored = api.post("git/revert/apply", {"change_set": preview.json()["change_set"]})
    assert restored.status_code == 200, restored.text
    current = api.get(f"documents/{document_id}")
    assert current["source"] == title_saved["source"].replace(replacement, body)
    assert current["metadata"]["title"] == "표를 포함한 규칙"
    assert api.get(f"resources/{block_id}")["resource_id"] == document_id


def test_user_staging_is_preserved_and_excluded_from_snapshot(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    staged = api.repo / "user-notes.txt"
    staged.write_text("사용자 staging 원본\n", encoding="utf-8")
    git(api.repo, "add", "--", staged.name)
    index_before = (api.repo / ".git/index").read_bytes()
    create_sheet(api)
    api.commit_all()
    assert (api.repo / ".git/index").read_bytes() == index_before
    assert git(api.repo, "show", f":{staged.name}") == "사용자 staging 원본"
    assert staged.read_text(encoding="utf-8") == "사용자 staging 원본\n"
    assert staged.name not in git(api.repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()


def test_stale_and_question_changes_leave_all_original_bytes_unchanged(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    sheet_id, hp_id, _, row_id, _ = create_sheet(api)
    api.commit_all()
    stale = api.cell_payload(sheet_id, row_id, hp_id, 200)
    valid = api.cell_payload(sheet_id, row_id, hp_id, 120)
    response = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(), json=valid
    )
    assert response.status_code == 200, response.text
    rows_before = api.get(f"sheets/{sheet_id}/rows")
    original_files = {
        path.relative_to(api.repo): path.read_bytes()
        for path in (api.repo / "sheets").rglob("*") if path.is_file()
    }
    refused = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(), json=stale
    )
    assert refused.status_code == 412, refused.text
    fresh = api.cell_payload(sheet_id, row_id, hp_id, 150)
    proposal = change_set({"op": "patch_cells", "sheet_id": sheet_id,
                           "expected_schema_digest": fresh["expected_schema_digest"],
                           "cells": fresh["cells"]})
    question = api.post("changes/apply", {"change_set": proposal, "mode": "question"})
    assert question.status_code == 403, question.text
    assert api.get(f"sheets/{sheet_id}/rows") == rows_before
    assert all((api.repo / path).read_bytes() == source for path, source in original_files.items())


@pytest.mark.parametrize(
    "missing,status", [("Origin", 403), ("X-GDP-Session", 401), ("Idempotency-Key", 422)]
)
def test_workspace_write_requires_origin_local_session_and_key(
    workspace_api: WorkspaceAPI, missing: str, status: int,
) -> None:
    api = workspace_api
    headers = api.headers()
    del headers[missing]
    response = api.client.post(api.path("ids"), headers=headers, json={"kinds": ["doc"]})
    assert response.status_code == status, response.text
    assert git(api.repo, "rev-list", "--count", "HEAD") == "1"
    if missing == "X-GDP-Session":
        assert api.client.get(api.path("git/status"), headers=headers).status_code == 401


def test_symlink_original_cannot_expose_external_content(workspace_api: WorkspaceAPI, tmp_path: Path) -> None:
    api = workspace_api
    document_id, _ = create_document(api)
    api.commit_all()
    document = document_file(api.repo, document_id)
    external = tmp_path / "private-outside.md"
    external.write_text("외부 private-marker\n", encoding="utf-8")
    document.unlink()
    document.symlink_to(external)
    response = api.client.get(api.path(f"documents/{document_id}"), headers=api.headers())
    assert response.status_code in {409, 422}, response.text
    assert "private-marker" not in response.text
    assert external.read_text(encoding="utf-8") == "외부 private-marker\n"


def test_workspace_body_limit_allows_document_over_onboarding_limit(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    document_id, _ = create_document(api, "원본 저장 " * 4000 + "\n")
    assert len(api.get(f"documents/{document_id}")["source"].encode()) > 16_384
    before = git(api.repo, "rev-parse", "HEAD")
    too_large = json.dumps({"kinds": ["doc"], "padding": "x" * (2 * 1024 * 1024)})
    response = api.client.post(
        api.path("ids"), headers={**api.headers(), "Content-Type": "application/json"},
        content=too_large,
    )
    assert response.status_code == 413, response.text
    assert git(api.repo, "rev-parse", "HEAD") == before


def test_issued_ids_are_idempotent_and_key_payload_conflicts_are_rejected(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    key = new_id("req")
    first = api.post("ids", {"kinds": ["doc", "blk"]}, key=key)
    assert first.status_code == 200, first.text
    replay = api.post("ids", {"kinds": ["doc", "blk"]}, key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first.json()
    conflict = api.post("ids", {"kinds": ["sheet", "col"]}, key=key)
    assert conflict.status_code == 409, conflict.text
    assert git(api.repo, "rev-list", "--count", "HEAD") == "1"


def test_saved_snapshot_is_never_committed_by_a_timer(
    workspace_api: WorkspaceAPI,
) -> None:
    """ADR 0111: saves stay uncommitted until the user commits selected files."""
    api = workspace_api
    head = git(api.repo, "rev-parse", "HEAD")
    create_document(api)
    # Longer than the former 2 s idle timer; reads must not arm a commit either.
    deadline = time.monotonic() + 2.6
    while time.monotonic() < deadline:
        assert api.get("git/status")["committed"] is False
        time.sleep(0.2)
    assert git(api.repo, "rev-parse", "HEAD") == head
    assert api.get("git/status")["pending_count"] == 1


def test_direct_patch_replay_after_commit_does_not_repeat_the_operation(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    sheet_id, hp_id, _, row_id, _ = create_sheet(api)
    api.commit_all()
    payload = api.cell_payload(sheet_id, row_id, hp_id, 120)
    key = new_id("req")
    first = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(key), json=payload
    )
    assert first.status_code == 200, first.text
    api.commit_all()
    head = git(api.repo, "rev-parse", "HEAD")
    replay = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(key), json=payload
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["operation_id"] == first.json()["operation_id"]
    assert replay.json()["generation"] == first.json()["generation"]
    assert replay.json()["committed"] is True
    assert git(api.repo, "rev-parse", "HEAD") == head
    rows = api.get(f"sheets/{sheet_id}/rows")["rows"]
    assert next(item for item in rows if item["row"]["row_id"] == row_id)["row"]["values"][hp_id] == 120
    conflict = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(key),
        json={**payload, "cells": [{**payload["cells"][0], "value": 130}]},
    )
    assert conflict.status_code == 409, conflict.text
    assert git(api.repo, "rev-parse", "HEAD") == head


def test_partial_revert_preserves_other_cells_and_rejects_later_target_change(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    sheet_id, hp_id, name_id, row_id, _ = create_sheet(api)
    api.commit_all()
    update = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(),
        json=api.cell_payload(sheet_id, row_id, hp_id, 120),
    )
    assert update.status_code == 200, update.text
    api.commit_all()
    target_commit = git(api.repo, "rev-parse", "HEAD")
    unrelated = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(),
        json=api.cell_payload(sheet_id, row_id, name_id, "새 이름"),
    )
    assert unrelated.status_code == 200, unrelated.text
    preview = api.post("git/revert/preview", {
        "request_id": new_id("req"), "commit_oid": target_commit,
        "resource_id": sheet_id, "row_id": row_id, "column_id": hp_id,
    })
    assert preview.status_code == 200, preview.text
    later = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(),
        json=api.cell_payload(sheet_id, row_id, hp_id, 130),
    )
    assert later.status_code == 200, later.text
    stale_apply = api.post("git/revert/apply", {
        "change_set": preview.json()["change_set"], "mode": "change",
    })
    assert stale_apply.status_code == 412, stale_apply.text
    conflict = api.post("git/revert/preview", {
        "request_id": new_id("req"), "commit_oid": target_commit,
        "resource_id": sheet_id, "row_id": row_id, "column_id": hp_id,
    })
    assert conflict.status_code == 409, conflict.text
    selected = next(
        item for item in api.get(f"sheets/{sheet_id}/rows")["rows"]
        if item["row"]["row_id"] == row_id
    )
    assert selected["row"]["values"] == {hp_id: 130, name_id: "새 이름"}


def test_partial_revert_changes_only_target_after_unrelated_same_row_edit(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    sheet_id, hp_id, name_id, row_id, _ = create_sheet(api)
    api.commit_all()
    changed = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(),
        json=api.cell_payload(sheet_id, row_id, hp_id, 120),
    )
    assert changed.status_code == 200, changed.text
    api.commit_all()
    target_commit = git(api.repo, "rev-parse", "HEAD")
    unrelated = api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(),
        json=api.cell_payload(sheet_id, row_id, name_id, "새 이름"),
    )
    assert unrelated.status_code == 200, unrelated.text
    preview = api.post("git/revert/preview", {
        "request_id": new_id("req"), "commit_oid": target_commit,
        "resource_id": sheet_id, "row_id": row_id, "column_id": hp_id,
    })
    assert preview.status_code == 200, preview.text
    applied = api.post("git/revert/apply", {
        "change_set": preview.json()["change_set"], "mode": "change",
    })
    assert applied.status_code == 200, applied.text
    selected = next(
        item for item in api.get(f"sheets/{sheet_id}/rows")["rows"]
        if item["row"]["row_id"] == row_id
    )
    assert selected["row"]["values"] == {hp_id: 100, name_id: "새 이름"}
    api.commit_all()
    assert git(api.repo, "merge-base", "--is-ancestor", target_commit, "HEAD") == ""
