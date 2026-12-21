"""Closed HTTP cell undo review, actual receipt and cold authority boundaries."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.contracts import new_id
from gdp.projects import ProjectStore
from gdp.sheet_codec import load_json, parse_schema, pretty_json
from gdp.storage import WorkspaceStorage
from test_workspace_api import ORIGIN, WorkspaceAPI, create_document, create_sheet, git, workspace_api

pytestmark = pytest.mark.integration


def commit_all(api, message="사용자 커밋"):
    """Commit every listed change through POST /git/commit, as the 변경 사항 screen does."""
    changes = api.get("git/changes")
    response = api.post("git/commit", {"paths": [item["path"] for item in changes["files"]], "message": message,
                                       "expected_generation": changes["generation"]})
    assert response.status_code == 200, response.text
    return response.json()


def seed(api):
    sheet_id, column_id, _, row_id, _ = create_sheet(api)
    commit_all(api)
    changed = api.client.patch(api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(),
        json=api.cell_payload(sheet_id, row_id, column_id, 120))
    assert changed.status_code == 200, changed.text
    commit_all(api)
    head = git(api.repo, "rev-parse", "HEAD")
    schema = api.get(f"sheets/{sheet_id}/schema")
    row = next(row for row in api.get(f"sheets/{sheet_id}/rows")["rows"] if row["row"]["row_id"] == row_id)
    return sheet_id, {"request_id": new_id("req"), "head_oid": head, "commit_oid": head,
        "row_id": row_id, "column_id": column_id, "expected_schema_digest": schema["digest"], "expected_row_digest": row["digest"]}


def prepare(api, sheet_id, body):
    response = api.post(f"sheets/{sheet_id}/history-reverts", body, key="cell-api-prepare")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store" and response.headers.get("etag")
    assert response.json()["available"] is True, response.text
    return response.json()


def decision(view):
    return {"request_id": new_id("req"), "expected_preview_digest": view["preview_digest"]}


def snapshot(api):
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    return {"head": git(api.repo, "rev-parse", "HEAD"), "index": (api.repo / ".git/index").read_bytes(),
        "originals": {path.relative_to(api.repo).as_posix(): path.read_bytes() for path in api.repo.rglob("*")
                      if path.is_file() and ".git" not in path.relative_to(api.repo).parts},
        "journal": (state / "storage.json").read_bytes() if (state / "storage.json").exists() else None}


def test_http_cell_prepare_get_original_request_and_discard_are_read_only(workspace_api):
    api = workspace_api
    sheet_id, body = seed(api)
    before = snapshot(api)
    view = prepare(api, sheet_id, body)
    assert api.get(f"cell-history-reverts/{view['id']}") == view
    assert api.get(f"sheets/{sheet_id}/history-reverts?request_id={body['request_id']}") == view
    discarded = api.post(f"cell-history-reverts/{view['id']}/discard", decision(view))
    assert discarded.status_code == 200 and discarded.json()["status"] == "discarded"
    assert snapshot(api) == before


def test_http_cell_apply_saves_inverse_without_committing_and_exact_replay(workspace_api):
    api = workspace_api
    sheet_id, body = seed(api)
    view = prepare(api, sheet_id, body)
    action = decision(view)
    response = api.post(f"cell-history-reverts/{view['id']}/apply", action, key="cell-api-decision")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["receipt"]["saved"] and not result["receipt"]["committed"] and result["status"] == "applied"
    assert result["receipt"]["commit_oid"] is None and result["checkpoint"] is None
    assert git(api.repo, "rev-parse", "HEAD") == body["head_oid"]
    assert [item["path"] for item in api.get("git/changes")["files"]] == [view["preview"]["shard_path"]]
    after = snapshot(api)
    replay = api.post(f"cell-history-reverts/{view['id']}/apply", action, key="cell-api-decision")
    assert replay.status_code == 200 and replay.json()["receipt"] == result["receipt"]
    assert snapshot(api) == after
    commit = commit_all(api)["commit_oid"]
    committed = api.post(f"cell-history-reverts/{view['id']}/apply", action, key="cell-api-decision")
    assert committed.status_code == 200 and committed.json()["receipt"]["commit_oid"] == commit


@pytest.mark.parametrize("field", ["value", "change_set", "operations", "body", "schema_path", "shard_path"])
def test_http_cell_prepare_caller_cannot_supply_replacement_or_path(workspace_api, field):
    api = workspace_api
    sheet_id, body = seed(api)
    before = snapshot(api)
    response = api.post(f"sheets/{sheet_id}/history-reverts", {**body, field: "untrusted"})
    assert response.status_code == 422 and snapshot(api) == before


@pytest.mark.parametrize("action", ["apply", "discard"])
def test_http_cell_decisions_reject_caller_changeset_and_stale_preview(workspace_api, action):
    api = workspace_api
    sheet_id, body = seed(api)
    view = prepare(api, sheet_id, body)
    before = snapshot(api)
    response = api.post(f"cell-history-reverts/{view['id']}/{action}", {**decision(view), "change_set": {}})
    assert response.status_code == 422 and snapshot(api) == before
    stale = api.post(f"cell-history-reverts/{view['id']}/{action}", {**decision(view), "expected_preview_digest": "0" * 64})
    assert stale.status_code == 412 and snapshot(api) == before


@pytest.mark.parametrize("missing,status", [("Origin", 403), ("X-GDP-Session", 401), ("Idempotency-Key", 422)])
def test_http_cell_prepare_uses_current_operation_guards(workspace_api, missing, status):
    api = workspace_api
    sheet_id, body = seed(api)
    headers, before = api.headers(), snapshot(api)
    headers.pop(missing)
    response = api.client.post(api.path(f"sheets/{sheet_id}/history-reverts"), headers=headers, json=body)
    assert response.status_code == status and snapshot(api) == before


def test_http_cell_original_request_lookup_is_sheet_bound_and_queries_are_closed(workspace_api):
    api = workspace_api
    sheet_id, body = seed(api)
    view = prepare(api, sheet_id, body)
    foreign = api.client.get(api.path(f"sheets/sheet_other/history-reverts?request_id={body['request_id']}"), headers=api.headers())
    assert foreign.status_code == 404
    for suffix in (f"cell-history-reverts/{view['id']}?extra=1",
            f"sheets/{sheet_id}/history-reverts?request_id={body['request_id']}&request_id=req_other"):
        assert api.client.get(api.path(suffix), headers=api.headers()).status_code == 422
    assert api.client.get(api.path(f"cell-history-reverts/{view['id']}")).status_code == 401


def test_http_cell_review_explicitly_rejects_valid_current_unsafe_formula_display_without_changes(workspace_api):
    api = workspace_api
    sheet_id, body = seed(api)
    path = api.repo / f"sheets/{sheet_id}/schema.json"
    raw = load_json(path.read_bytes())
    raw["columns"].append({"id": "col_unsafe_formula", "label": "현재 큰 정수 정의", "kind": "formula",
        "description": "원본에서는 유효함", "nullable": True, "editable": False,
        "formula": {"op": "literal", "value": 9007199254740993}})
    source = pretty_json(raw)
    parsed = parse_schema(source)
    assert parsed.raw["columns"][-1]["formula"]["value"] == 9007199254740993
    path.write_bytes(source)
    before = snapshot(api)
    response = api.post(f"sheets/{sheet_id}/history-reverts", {**body, "expected_schema_digest": parsed.digest})
    assert response.status_code == 200 and response.json()["available"] is False, response.text
    assert response.json()["reason"] == "unsupported_target" and snapshot(api) == before


@pytest.mark.parametrize("failed_apply", [False, True])
def test_cold_cell_review_or_rejected_apply_never_commits(workspace_api, failed_apply):
    api = workspace_api
    with patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule:
        sheet_id, body = seed(api)
        view = prepare(api, sheet_id, body)
        create_document(api, "별도 저장 대기 원문은 cold 셀 취소가 커밋하지 않습니다.\n")
        if failed_apply:
            path = api.repo / view["preview"]["shard_path"]
            path.write_bytes(path.read_bytes() + b" ")
        before = snapshot(api)
        with patch.object(WorkspaceStorage, "commit_selected") as commit:
            with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as client:
                token = client.get("/api/v1/local-session").json()["token"]
                headers = {"Origin": ORIGIN, "X-GDP-Session": token, "Idempotency-Key": "cold-cell-review"}
                if failed_apply:
                    response = client.post(api.path(f"cell-history-reverts/{view['id']}/apply"), headers=headers, json=decision(view))
                    assert response.status_code in {409, 412, 422}, response.text
                else:
                    assert client.get(api.path(f"cell-history-reverts/{view['id']}"), headers=headers).status_code == 200
                    response = client.post(api.path(f"cell-history-reverts/{view['id']}/discard"), headers=headers, json=decision(view))
                    assert response.status_code == 200 and response.json()["status"] == "discarded", response.text
            assert commit.call_count == 0
        assert snapshot(api) == before
