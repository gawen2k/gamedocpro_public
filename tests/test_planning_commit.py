"""commit_working_changes: preview and commit uncommitted changes through the web commit path (ADR 0121).

Real local MCP, web API and Git originals. A preview reads only; a commit goes through
``commit_selected`` with the previewed HEAD/generation, a closed selection, a refusal of any
outside change, an app paragraph marking the MCP route and the connection-scoped idempotency key.
"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import patch

import pytest
from gdp.agent_guidance import SERVER_NAME
from gdp.git_changes import GitCommitResult
from gdp.git_snapshot import SnapshotConflictError, SnapshotError
from gdp.planning import CATALOG, DUAL_MODE_TOOLS, WRITE_TOOLS, is_write_call
from test_planning_documents import call, document_path, error, ok, read_document
from test_planning_local import issue, local_api, rpc  # noqa: F401 - local_api is a fixture
from test_planning_write import key as request_key
from test_workspace_api import WorkspaceAPI, change_set, git

pytestmark = pytest.mark.integration
TOOL = "commit_working_changes"


def key(label: str) -> str:
    return request_key("commit-" + label)


def server() -> str:
    return SERVER_NAME


def preview(api: WorkspaceAPI, token: str, **arguments: Any) -> dict[str, Any]:
    return ok(api, token, TOOL, expected_server=server(), **{"message": "기획 정리", **arguments})


def commit(api: WorkspaceAPI, token: str, planned: dict[str, Any], **arguments: Any) -> tuple[dict[str, Any], bool]:
    return call(api, token, TOOL, **{
        "expected_server": server(), "dry_run": False, "expected_head": planned["head"],
        "expected_generation": planned["generation"], "idempotency_key": planned["idempotency_key"],
        "message": "기획 정리", **arguments})


def head(api: WorkspaceAPI) -> str:
    return git(api.repo, "rev-parse", "HEAD")


def counts(api: WorkspaceAPI) -> tuple[str, int, int]:
    status = api.get("git/status")
    return head(api), status["generation"], status["pending_count"]


def documents(api: WorkspaceAPI, count: int, *, label: str = "문서") -> list[str]:
    """``count`` documents created by one save, so their files form one link group."""
    ids = api.ids(*["doc", "blk"] * count)
    api.apply(change_set(*({"op": "create_document", "metadata": {
        "format_version": 1, "id": ids[2 * number], "title": f"{label} {number}", "module": "story", "status": "draft",
        "summary": "", "tags": [], "aliases": [], "related_ids": []},
        "blocks": [{"id": ids[2 * number + 1], "kind": "gd-block", "body": f"# 개요\n\n{label} {number} 본문\n"}]}
        for number in range(count))))
    return [ids[2 * number] for number in range(count)]


def test_the_tool_is_dual_mode_and_described_for_explicit_requests() -> None:
    assert TOOL in CATALOG and TOOL in DUAL_MODE_TOOLS and TOOL not in WRITE_TOOLS
    assert not is_write_call(TOOL, {"project_id": "project_x"})
    assert not is_write_call(TOOL, {"dry_run": True})
    assert is_write_call(TOOL, {"dry_run": False}) and is_write_call(TOOL, {"dry_run": "false"})
    description = CATALOG[TOOL][1]
    for phrase in ("명시적으로 요청한 경우에만", "dry_run", "linked_files_required", "changes_changed", "푸시"):
        assert phrase in description
    schema = CATALOG[TOOL][0].model_json_schema()
    assert set(schema["required"]) == {"project_id", "expected_server", "message"}
    assert schema["properties"]["dry_run"]["default"] is True


def test_a_preview_reads_only_and_names_each_link_group_once(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    reader = issue(api, "read")["token"]
    ids = documents(api, 26)
    before = counts(api)

    # A read connection lists the tool and previews; it cannot commit.
    names = {item["name"] for item in rpc(api, reader, "tools/list").json()["result"]["tools"]}
    assert TOOL in names
    planned = preview(api, reader)
    assert counts(api) == before
    assert (planned["dry_run"], planned["committed"], planned["can_commit"]) == (True, False, True)
    assert planned["commit_allowed"] is False and planned["synced"] is False
    assert planned["blockers"] == [] and (planned["head"], planned["generation"]) == before[:2]
    assert planned["selection"] == "all" and planned["not_selected_count"] == 0
    assert planned["idempotency_key"].startswith("cmt_")
    [group] = planned["link_groups"]
    assert len(group["paths"]) == 26 and planned["link_check"] == {"complete": True, "missing_paths": []}
    assert len(planned["files"]) == 26 and all(item["link_group"] == group["id"] for item in planned["files"])
    assert all("linked_paths" not in item for item in planned["files"])
    assert {item["change"] for item in planned["files"]} == {"added"}
    assert {item["resource"]["id"] for item in planned["files"]} == set(ids)
    text = json.dumps(planned, ensure_ascii=False)
    for path in group["paths"]:
        assert text.count(json.dumps(path, ensure_ascii=False)) == 2  # the file entry and the group, never per file
    assert len(text) < 30_000 and planned["coverage"]["partial"] is False
    summary = {item["id"]: item for item in planned["documents"]}
    assert set(summary) == set(ids)
    assert summary[ids[0]]["title"] == "문서 0" and summary[ids[0]]["removed_lines"] == 0
    assert summary[ids[0]]["added_lines"] > 0 and summary[ids[0]]["changed_sections"] == ["개요"]
    assert planned["diffs"] == []
    final = planned["message"]["final"]
    assert planned["message"]["subject"] == "기획 정리" and final.startswith("기획 정리\n\nParkD-Commit-Via: mcp\n")
    assert final.count("Operation-ID: ") == 1

    # Only the requested document diff is returned.
    path = planned["files"][0]["path"]
    with_diff = preview(api, reader, include_diff_for=[path])
    assert [item["path"] for item in with_diff["diffs"]] == [path] and with_diff["diffs"][0]["hunks"]
    assert counts(api) == before

    # list_working_changes keeps its shape by default and can use the same groups.
    full = ok(api, reader, "list_working_changes")
    assert all(len(item["linked_paths"]) == 25 for item in full["files"]) and "link_groups" not in full
    grouped = ok(api, reader, "list_working_changes", linked_paths_format="groups")
    assert grouped["link_groups"] == planned["link_groups"]
    assert all("linked_paths" not in item and item["link_group"] == group["id"] for item in grouped["files"])
    # The full shape repeats 25 linked paths per file and the default budget cuts it; groups fit.
    assert full["coverage"]["partial"] is True and full["coverage"]["returned_files"] < 26
    assert grouped["coverage"]["partial"] is False and grouped["coverage"]["returned_files"] == 26

    refused = rpc(api, reader, "tools/call", name=TOOL, arguments={
        "project_id": api.project_id, "expected_server": server(), "message": "x", "dry_run": False,
        "expected_head": planned["head"], "expected_generation": planned["generation"]})
    assert refused.status_code == 403 and counts(api) == before


def test_a_commit_matches_the_web_commit_and_replays_once(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write", allow_commit=True)["token"]
    [first] = documents(api, 1, label="첫")
    api.commit_all("웹 커밋")
    web_log = api.get("git/log")["commits"][0]
    assert web_log["committed_via"] is None
    _, digest = read_document(api, token, first)
    text, _ = read_document(api, token, first)
    block = text.split(":::gd-block{#")[1].split("}")[0]
    ok(api, token, "edit_document", request_key=key("edit"), document_id=first, expected_digest=digest,
       operations=[{"op": "replace_block", "block_id": block, "body": "# 개요\n\n고친 본문\n\n## 전투\n\n새 규칙\n"}])
    [second] = documents(api, 1, label="둘")
    message = "전투 규칙 정리\n\n개요와 전투 절을 고쳤습니다."
    planned = preview(api, token, message=message)
    assert planned["can_commit"] and planned["commit_allowed"] is True and len(planned["files"]) == 2 and planned["link_groups"] == []
    summary = {item["id"]: item for item in planned["documents"]}
    assert summary[first]["change"] == "modified" and summary[first]["changed_sections"] == ["개요", "개요 > 전투"]
    assert summary[first]["metadata_changed"] is False and summary[second]["change"] == "added"
    before_head = head(api)

    done, failed = commit(api, token, planned, message=message)
    assert not failed, done
    assert set(GitCommitResult.model_fields) <= set(done)
    GitCommitResult.model_validate({name: done[name] for name in GitCommitResult.model_fields})
    assert (done["dry_run"], done["committed"]) == (False, True)
    assert head(api) == done["commit_oid"] == done["commit_hash"] and done["short_oid"] == done["commit_oid"][:7]
    assert done["message"] == message
    assert sorted(done["committed_paths"]) == sorted(done["paths"]) == sorted(item["path"] for item in planned["files"])
    assert done["remaining_paths"] == []
    assert done["generation"] == done["status"]["generation"]
    assert done["synced"] is False and done["error"] is None
    assert git(api.repo, "rev-parse", "HEAD^") == before_head
    assert done["operation_ids"] == [item["operation_id"] for item in done["operations"]] and len(done["operation_ids"]) == 2
    assert done["status"]["pending_count"] == 0 and done["status"]["head"] == done["commit_oid"]
    assert done["idempotency_key"] == planned["idempotency_key"]
    assert api.get("git/changes")["files"] == []

    # The same key returns the first result without a second commit.
    again, failed = commit(api, token, planned, message=message)
    assert not failed and again["commit_oid"] == done["commit_oid"] and again["commit_hash"] == done["commit_hash"]
    assert head(api) == done["commit_oid"]
    assert git(api.repo, "rev-list", "--count", "HEAD") == git(api.repo, "rev-list", "--count", done["commit_oid"])

    # The same key with a different message is refused with idempotency_conflict.
    conflict, failed = commit(api, token, planned, message="다른 커밋 메시지")
    assert failed and conflict["error"]["code"] == "idempotency_conflict" and conflict["error"]["status"] == 409

    # The log keeps the user's message and marks the MCP route + requester; the route lines stay hidden.
    entry = api.get("git/log")["commits"][0]
    assert (entry["subject"], entry["body"], entry["committed_via"]) == ("전투 규칙 정리", "개요와 전투 절을 고쳤습니다.", "mcp")
    raw = git(api.repo, "log", "-1", "--format=%B")
    assert "ParkD-Commit-Via: mcp" in raw and "ParkD-Commit-Client: " in raw and "ParkD-Commit-Requester: " in raw
    assert entry["contributors_unknown"] is False or entry["contributors"] == []


def test_a_commit_without_a_key_gets_one_and_a_subset_of_paths_stays_pending(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write", allow_commit=True)["token"]
    [one] = documents(api, 1, label="하나")
    [two] = documents(api, 1, label="둘")
    planned = preview(api, token)
    path = next(item["path"] for item in planned["files"] if item["resource"]["id"] == one)
    other_path = next(item["path"] for item in planned["files"] if item["resource"]["id"] == two)
    chosen = preview(api, token, paths=[path])
    assert chosen["selection"] == "paths" and chosen["not_selected_count"] == 1 and chosen["can_commit"]
    done, failed = call(api, token, TOOL, expected_server=server(), dry_run=False, message="하나만",
                        expected_head=chosen["head"], expected_generation=chosen["generation"], paths=[path])
    assert not failed, done
    assert done["idempotency_key"].startswith("cmt_") and done["paths"] == [path]
    assert done["committed_paths"] == [path] and done["remaining_paths"] == [other_path]
    assert done["message"] == "하나만" and done["synced"] is False and done["error"] is None
    left = api.get("git/changes")["files"]
    assert [item["resource"]["id"] for item in left] == [two]


def test_stale_head_generation_and_missing_links_commit_nothing(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write", allow_commit=True)["token"]
    pair = documents(api, 2)
    planned = preview(api, token)
    [group] = planned["link_groups"]
    before = counts(api)

    # A linked file left out is refused with the missing paths, never widened.
    partial = preview(api, token, paths=[group["paths"][0]])
    assert not partial["can_commit"] and partial["link_check"]["missing_paths"] == [group["paths"][1]]
    assert [item["code"] for item in partial["blockers"]] == ["linked_files_required"]
    refused = error(api, token, TOOL, expected_server=server(), dry_run=False, message="x", paths=[group["paths"][0]],
                    expected_head=planned["head"], expected_generation=planned["generation"])
    assert refused["code"] == "linked_files_required" and refused["details"]["paths"] == [group["paths"][1]]
    assert counts(api) == before

    # Another HEAD than the previewed one.
    parent = git(api.repo, "rev-list", "--max-parents=0", "HEAD")
    other = parent if parent != planned["head"] else "0" * 40
    stale_head = error(api, token, TOOL, expected_server=server(), dry_run=False, message="x",
                       expected_head=other, expected_generation=planned["generation"])
    assert (stale_head["code"], stale_head["status"]) == ("changes_changed", 412)
    assert stale_head["details"] == {"reason": "head", "head": planned["head"], "generation": planned["generation"]}
    assert counts(api) == before
    assert preview(api, token, expected_head=other)["blockers"][0]["reason"] == "head"

    # A save after the preview: the old generation commits nothing, not even the previewed files.
    documents(api, 1, label="나중")
    stale = error(api, token, TOOL, expected_server=server(), dry_run=False, message="x",
                  expected_head=planned["head"], expected_generation=planned["generation"])
    assert stale["code"] == "changes_changed" and stale["details"]["reason"] == "generation"
    assert stale["details"]["generation"] == planned["generation"] + 1 and stale["details"]["head"] == planned["head"]
    assert head(api) == before[0] and api.get("git/status")["pending_count"] == before[2] + 1
    late = preview(api, token, expected_generation=planned["generation"])
    assert [item["code"] for item in late["blockers"]] == ["changes_changed"] and not late["can_commit"]
    assert len(pair) == 2

    # Another server is refused before anything else.
    wrong = error(api, token, TOOL, expected_server="gamedocpro-elsewhere", message="x")
    assert wrong["code"] == "environment_mismatch"


def test_messages_are_checked_like_the_web_plus_a_subject_limit(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write", allow_commit=True)["token"]
    documents(api, 1)
    planned = preview(api, token)
    before = counts(api)
    for message, expected in (("   \n ", "invalid_commit_message"),
                              ("정리\n\nOperation-ID: op_forged", "invalid_commit_message"),
                              ("정리\n\nParkD-Commit-Via: mcp", "invalid_commit_message"),
                              ("가" * 201, "invalid_commit_message")):
        shown = preview(api, token, message=message)
        assert not shown["can_commit"] and shown["message"] is None
        assert [item["code"] for item in shown["blockers"]] == [expected]
        refused, failed = commit(api, token, planned, message=message)
        assert failed and refused["error"]["code"] == expected, refused
    assert error(api, token, TOOL, expected_server=server(), message="")["code"] == "invalid_request"
    assert counts(api) == before
    done, failed = commit(api, token, planned, message="가" * 200 + "\n\n" + "본문" * 100)
    assert not failed, done


def test_a_change_made_outside_the_app_blocks_the_commit(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write", allow_commit=True)["token"]
    [committed] = documents(api, 1, label="기록")
    api.commit_all()
    documents(api, 1, label="대기")
    planned = preview(api, token)
    assert planned["can_commit"]
    before = counts(api)

    # A committed file edited outside the app: the web would still commit, the MCP refuses.
    outside = document_path(api, committed)
    original = outside.read_bytes()
    outside.write_bytes(original + b"\n")
    shown = preview(api, token)
    assert not shown["can_commit"] and "external_changes" in [item["code"] for item in shown["blockers"]]
    refused, failed = commit(api, token, planned)
    assert failed and refused["error"]["code"] == "commit_blocked", refused
    assert refused["error"]["details"]["reasons"] == ["external_changes"]
    assert refused["error"]["details"]["paths"] == [str(outside.relative_to(api.repo))]
    assert counts(api) == before
    outside.write_bytes(original)
    done, failed = commit(api, token, planned, idempotency_key=key("after-outside"))
    assert not failed, done


def test_a_pending_file_changed_outside_needs_recovery(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write", allow_commit=True)["token"]
    [waiting] = documents(api, 1, label="대기")
    planned = preview(api, token)
    before_head = head(api)
    document_path(api, waiting).write_bytes(b"outside\n")
    shown = preview(api, token)
    assert "recovery_required" in [item["code"] for item in shown["blockers"]] and not shown["can_commit"]
    refused, failed = commit(api, token, planned)
    assert failed and refused["error"]["code"] == "recovery_required", refused
    assert head(api) == before_head


def test_deletions_commit_with_the_other_changes(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write", allow_commit=True)["token"]
    [old] = documents(api, 1, label="지울")
    api.commit_all()
    old_path = str(document_path(api, old).relative_to(api.repo))
    _, digest = read_document(api, token, old)
    ok(api, token, "edit_documents", request_key=key("delete"),
       documents=[{"document_id": old, "expected_digest": digest, "operations": [{"op": "delete_document"}]}])
    [fresh] = documents(api, 1, label="새")
    planned = preview(api, token)
    changes = {item["path"]: item for item in planned["files"]}
    assert changes[old_path]["change"] == "deleted" and changes[old_path]["resource"] == {
        "id": old, "kind": "doc", "title": "지울 0"}
    summary = {item["id"]: item for item in planned["documents"]}
    assert summary[old]["removed_lines"] > 0 and summary[old]["added_lines"] == 0
    done, failed = commit(api, token, planned)
    assert not failed, done
    assert git(api.repo, "ls-tree", "--name-only", "-r", "HEAD", "--", old_path) == ""
    assert done["status"]["pending_count"] == 0 and fresh


def test_local_commit_permission_defaults_off_and_toggles_cleanly(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    # Read token cannot enable commit on create or PATCH.
    bad = api.post("planning/local/tokens", {"name": "Reader", "scope": "read", "allow_commit": True})
    assert bad.status_code == 422
    reader = issue(api, "read")
    assert reader["allow_commit"] is False
    bad_patch = api.client.patch(api.path(f"planning/local/tokens/{reader['id']}"),
                                 headers=api.headers(), json={"allow_commit": True})
    assert bad_patch.status_code == 409 and bad_patch.json()["detail"]["code"] == "write_scope_required"

    # Default write token works identically for read/write but cannot commit until enabled.
    writer = issue(api, "write")
    assert writer["allow_commit"] is False
    opened = ok(api, writer["token"], "open_project")
    assert opened["access"]["scopes"] == ["planning:read", "planning:write"]
    created = ok(api, writer["token"], "create_document", request_key=key("perm-doc"), title="권한 문서", blocks=["본문"])
    assert created["saved"] is True and created["committed"] is False
    planned = preview(api, writer["token"])
    assert planned["can_commit"] is True and planned["commit_allowed"] is False
    before = counts(api)
    denied, failed = commit(api, writer["token"], planned)
    assert failed and denied["error"]["code"] == "commit_permission_required" and denied["error"]["status"] == 403
    assert "Git 커밋 허용" in denied["error"]["message"]
    assert counts(api) == before

    # Legacy DB without token_commit table also defaults to allow_commit=False.
    db_path = api.settings.state_dir / "planning-local" / "tokens.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("DROP TABLE token_commit")
    assert all(item["allow_commit"] is False for item in api.get("planning/local/tokens")["items"])
    denied_legacy, failed = commit(api, writer["token"], planned)
    assert failed and denied_legacy["error"]["code"] == "commit_permission_required"

    # Enable commit via PATCH -> open_project exposes planning:commit and commit succeeds.
    enabled = api.client.patch(api.path(f"planning/local/tokens/{writer['id']}"),
                               headers=api.headers(), json={"allow_commit": True})
    assert enabled.status_code == 200 and enabled.json()["allow_commit"] is True
    opened_after = ok(api, writer["token"], "open_project")
    assert opened_after["access"]["scopes"] == ["planning:read", "planning:write", "planning:commit"]
    done, failed = commit(api, writer["token"], planned)
    assert not failed and done["committed"] is True and done["remaining_paths"] == []

    # Disabling commit immediately blocks subsequent commits.
    disabled = api.client.patch(api.path(f"planning/local/tokens/{writer['id']}"),
                                headers=api.headers(), json={"allow_commit": False})
    assert disabled.status_code == 200 and disabled.json()["allow_commit"] is False
    documents(api, 1, label="재차단")
    planned2 = preview(api, writer["token"])
    assert planned2["commit_allowed"] is False
    blocked2, failed = commit(api, writer["token"], planned2)
    assert failed and blocked2["error"]["code"] == "commit_permission_required"


def test_concurrent_web_and_mcp_commit_allows_only_one_and_preserves_consistency(
    local_api: WorkspaceAPI,  # noqa: F811
) -> None:
    api = local_api
    token = issue(api, "write", allow_commit=True)["token"]
    documents(api, 1, label="동시")
    planned = preview(api, token)
    paths = [item["path"] for item in planned["files"]]
    before_count = int(git(api.repo, "rev-list", "--count", "HEAD"))

    def web_commit() -> tuple[int, dict[str, Any]]:
        r = api.post("git/commit", {"paths": paths, "message": "웹 동시 커밋",
                                    "expected_generation": planned["generation"]})
        return r.status_code, r.json()

    def mcp_commit() -> tuple[int, dict[str, Any]]:
        data, failed = commit(api, token, planned, message="MCP 동시 커밋")
        return (data["error"]["status"] if failed else 200), data

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_web = pool.submit(web_commit)
        f_mcp = pool.submit(mcp_commit)
        web_status, web_body = f_web.result()
        mcp_status, mcp_body = f_mcp.result()

    assert sorted([web_status, mcp_status]) == [200, 412], (web_status, web_body, mcp_status, mcp_body)
    if mcp_status == 412:
        assert mcp_body["error"]["code"] == "changes_changed"
    else:
        assert web_body["detail"]["code"] == "changes_changed"
    assert int(git(api.repo, "rev-list", "--count", "HEAD")) == before_count + 1
    assert api.get("git/changes")["files"] == []


def test_commit_failure_and_git_conflict_preserve_pending_changes(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write", allow_commit=True)["token"]
    documents(api, 1, label="실패")
    planned = preview(api, token)
    before = counts(api)

    with patch("gdp.git_snapshot.SnapshotGit.commit", side_effect=SnapshotError("disk full")):
        failed_body, failed = commit(api, token, planned, idempotency_key=key("fail-err"))
    assert failed and failed_body["error"]["code"] == "commit_failed" and failed_body["error"]["status"] == 503
    assert counts(api) == before

    with patch("gdp.git_snapshot.SnapshotGit.commit", side_effect=SnapshotConflictError("ref moved")):
        conflict_body, failed = commit(api, token, planned, idempotency_key=key("fail-conflict"))
    assert failed and conflict_body["error"]["code"] == "reconciliation_required" and conflict_body["error"]["status"] == 409
    assert head(api) == before[0] and api.get("git/status")["pending_count"] == before[2]
