"""HTTP changes, selected-file commit and commit log (ADR 0111) on isolated local projects."""

from __future__ import annotations

from typing import Any

import pytest
from document_files import document_relative
from gdp.contracts import new_id
from gdp.storage import trailer_groups
from test_workspace_api import WorkspaceAPI, create_document, create_sheet, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration


def commit(api: WorkspaceAPI, paths: list[str], message: str, generation: int, *, key: str | None = None) -> Any:
    return api.post("git/commit", {"paths": paths, "message": message, "expected_generation": generation}, key=key)


def test_changes_diff_commit_and_log_round_trip(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    initial = git(api.repo, "rev-parse", "HEAD")
    document_id, block_id = create_document(api)
    changes = api.get("git/changes")
    assert changes["head"] == initial and changes["status"]["pending_count"] == 1
    doc = next(item for item in changes["files"] if item["path"] == document_relative(api.repo, document_id))
    assert doc["change"] == "added" and doc["resource"] == {"id": document_id, "kind": "doc", "title": "임시 전투 규칙"}
    diff = api.client.get(api.path("git/changes/diff"), params={"path": doc["path"]}, headers=api.headers())
    assert diff.status_code == 200, diff.text
    body = diff.json()
    assert body["change"] == "added" and not body["binary"] and body["target_oid"] is None
    assert any(line["kind"] == "add" and "체력 100" in line["text"] for hunk in body["hunks"] for line in hunk["lines"])
    paths = [item["path"] for item in changes["files"]]
    result = commit(api, paths, "전투 규칙 초안", changes["generation"])
    assert result.status_code == 200, result.text
    oid = result.json()["commit_oid"]
    assert result.json()["status"]["committed"] is True
    assert git(api.repo, "rev-parse", "HEAD") == oid and git(api.repo, "rev-parse", f"{oid}^") == initial
    assert api.get("git/changes")["files"] == []

    document = api.get(f"documents/{document_id}")
    block = next(item for item in document["blocks"] if item["id"] == block_id)
    edited = api.client.patch(api.path(f"documents/{document_id}/blocks/{block_id}"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": block["digest"], "body": "체력 120, 보스 제외.\n"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["committed"] is False
    modified = api.get("git/changes")["files"]
    assert [item["change"] for item in modified] == ["modified"]
    lines = api.client.get(api.path("git/changes/diff"), params={"path": modified[0]["path"]}, headers=api.headers()).json()
    kinds = {(line["kind"], line["text"]) for hunk in lines["hunks"] for line in hunk["lines"]}
    assert ("remove", "체력 100, 보스 제외.") in kinds and ("add", "체력 120, 보스 제외.") in kinds

    log = api.get("git/log?limit=1")
    assert [item["oid"] for item in log["commits"]] == [oid] and log["next_cursor"]
    entry = log["commits"][0]
    assert entry["subject"] == "전투 규칙 초안" and entry["body"] == "" and entry["changed_files"] == len(paths)
    assert entry["contributors"] == [] and entry["contributors_unknown"] is True
    assert entry["committed_at"].endswith("Z") and "Operation-ID" not in entry["body"]
    older = api.get(f"git/log?limit=5&cursor={log['next_cursor']}")
    assert older["commits"][-1]["oid"] == initial and older["next_cursor"] is None
    detail = api.get(f"git/commits/{oid}")
    assert detail["parent_oid"] == initial and {item["path"] for item in detail["files"]} == set(paths)
    committed = api.client.get(api.path(f"git/commits/{oid}/diff"), params={"path": doc["path"]}, headers=api.headers())
    assert committed.status_code == 200, committed.text
    assert committed.json()["base_oid"] == initial and committed.json()["target_oid"] == oid
    missing = api.client.get(api.path(f"git/commits/{oid}/diff"), params={"path": "docs/none.md"}, headers=api.headers())
    assert missing.status_code == 404
    unknown = api.client.get(api.path(f"git/commits/{'0' * 40}"), headers=api.headers())
    assert unknown.status_code == 404


def test_legacy_authors_are_preserved_and_contributors_are_unknown(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    git(api.repo, "-c", "user.name=ParkD", "-c", "user.email=parkd@localhost", "commit", "--allow-empty", "-m", "legacy")
    legacy = git(api.repo, "rev-parse", "HEAD")
    git(api.repo, "-c", "user.name=ParkD", "-c", "user.email=person@example.com", "commit", "--allow-empty", "-m", "person")
    log = api.get("git/log")
    assert [item["author_name"] for item in log["commits"][:2]] == ["ParkD", "ParkD"]
    assert all(item["contributors_unknown"] for item in log["commits"][:2])
    assert git(api.repo, "show", "-s", "--format=%an <%ae>", legacy) == "ParkD <parkd@localhost>"
    assert api.get(f"git/commits/{legacy}")["commit"]["author_name"] == "ParkD"


def test_saved_contributors_survive_name_changes_and_are_recorded_in_commit(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    def set_name(name: str) -> None:
        result = api.client.put(api.path("local-contributor"), headers=api.headers(), json={"name": name})
        assert result.status_code == 200, result.text
    set_name("민지")
    create_document(api)
    set_name("지훈")
    create_document(api, "다른 사용자 저장\n")
    changes = api.get("git/changes")
    result = commit(api, [item["path"] for item in changes["files"]], "두 사람의 변경", changes["generation"])
    assert result.status_code == 200, result.text
    entry = api.get("git/log")["commits"][0]
    assert entry["contributors"] == ["민지", "지훈"] and not entry["contributors_unknown"]
    assert "ParkD-Contributor" not in entry["body"]
    assert api.get(f"git/commits/{result.json()['commit_oid']}")["commit"]["contributors"] == ["민지", "지훈"]


def test_commit_reports_known_and_unknown_contributors_together(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    create_document(api)
    invalid = api.client.put(api.path("local-contributor"), headers=api.headers(), json={"name": "사용자\n위조"})
    assert invalid.status_code == 422
    configured = api.client.put(api.path("local-contributor"), headers=api.headers(), json={"name": "민지"})
    assert configured.status_code == 200
    create_document(api, "이름 설정 후 저장\n")
    changes = api.get("git/changes")
    result = commit(api, [item["path"] for item in changes["files"]], "혼합 변경", changes["generation"])
    assert result.status_code == 200, result.text
    entry = api.get("git/log")["commits"][0]
    assert entry["contributors"] == ["민지"] and entry["contributors_unknown"] is True


def test_commit_rejects_partial_operations_stale_lists_and_empty_input(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    head = git(api.repo, "rev-parse", "HEAD")
    create_sheet(api)
    changes = api.get("git/changes")
    # One row insert wrote two row shards: they are one operation and must be committed together.
    schema = next(item for item in changes["files"] if item["linked_paths"])
    assert schema["resource"]["kind"] == "sheet" and "/rows/" in schema["path"]
    partial = commit(api, [schema["path"]], "한 조각만", changes["generation"])
    assert partial.status_code == 409, partial.text
    detail = partial.json()["detail"]
    assert detail["code"] == "linked_files_required" and set(detail["details"]["paths"]) == set(schema["linked_paths"])
    stale = commit(api, [item["path"] for item in changes["files"]], "옛 목록", changes["generation"] - 1)
    assert stale.status_code == 412 and stale.json()["detail"]["code"] == "changes_changed"
    assert commit(api, [], "빈 선택", changes["generation"]).status_code == 422
    blank = commit(api, [schema["path"], *schema["linked_paths"]], "   ", changes["generation"])
    assert blank.status_code == 422 and blank.json()["detail"]["code"] == "invalid_commit_message"
    assert git(api.repo, "rev-parse", "HEAD") == head


def test_commit_replay_with_same_key_returns_the_same_commit(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    create_document(api)
    create_document(api, "두 번째 문서.\n")
    changes = api.get("git/changes")
    paths = [item["path"] for item in changes["files"]]
    key = new_id("req")
    first = commit(api, paths, "두 문서", changes["generation"], key=key)
    assert first.status_code == 200, first.text
    groups = trailer_groups(git(api.repo, "log", "-1", "--format=%B", first.json()["commit_oid"]))
    assert len(groups) == len(first.json()["operations"]) >= 2
    replay = commit(api, paths, "두 문서", changes["generation"], key=key)
    assert replay.status_code == 200 and replay.json()["commit_oid"] == first.json()["commit_oid"]
    assert git(api.repo, "rev-list", "--count", "HEAD") == "2"
