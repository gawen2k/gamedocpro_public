"""Explicit schema migration over temporary real originals, SQLite and Git.

Applying saves the migration as an ordinary uncommitted change (ADR 0111).
"""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.contracts import new_id, row_shard
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.sheet_codec import serialize_rows
from gdp.sheet_schema_review_store import SheetSchemaReviewStore
from gdp.storage import WorkspaceStorage
from test_workspace_api import git_bytes, originals, other_project
from test_sheet_api import create_sheet, patch_cell
from test_workspace_api import WorkspaceAPI, git, workspace_api as workspace_api

pytestmark = pytest.mark.integration


def tree(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()} if root.exists() else {}


def storage_for(api: WorkspaceAPI) -> WorkspaceStorage:
    repo, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    return WorkspaceStorage(repo, state)


def commit_all(api: WorkspaceAPI) -> str:
    """Commit every saved change through the 변경 사항 API, as the user does."""
    changes = api.get("git/changes")
    response = api.post("git/commit", {"paths": [item["path"] for item in changes["files"]], "message": "열 정의 시험 커밋",
                                       "expected_generation": changes["generation"]}, key=new_id("req"))
    assert response.status_code == 200, response.text
    oid: str = response.json()["commit_oid"]
    return oid


def schema_case(api: WorkspaceAPI):
    sheet, columns, rows = create_sheet(api)
    commit_all(api)
    current = api.get(f"sheets/{sheet}/schema")
    payload = {"request_id": new_id("req"), "sheet_id": sheet, "expected_schema_digest": current["digest"],
               "columns": copy.deepcopy(current["schema"]["columns"]), "column_mapping": {},
               "description": "원래 열 ID와 셀을 보존하고 표시명을 변경", "allow_value_loss": False}
    payload["columns"][0]["label"] = "원문 코드"
    return sheet, columns, rows, current, payload


def start(api: WorkspaceAPI, payload, *, key=None):
    return api.post(f"sheets/{payload['sheet_id']}/schema-reviews", payload, key=key)


def ready(api: WorkspaceAPI, payload, *, key=None):
    response = start(api, payload, key=key)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ready", response.text
    return response.json()


def decision(api: WorkspaceAPI, value, *, action="apply", body=None, key=None):
    body = body or {"request_id": new_id("req"), "expected_preview_digest": value["preview_digest"]}
    key = key or new_id("req")
    response = api.post(f"sheet-schema-reviews/{value['id']}/{action}", body, key=key)
    return response, body, key


def test_columns_only_review_keeps_originals_and_explicit_apply_saves_without_committing(workspace_api):
    api = workspace_api
    (api.repo / "user-notes.txt").write_bytes(b"User staging must stay untouched.\n")
    git(api.repo, "add", "--", "user-notes.txt")
    sheet, columns, rows, before_schema, payload = schema_case(api)
    before, index, head = originals(api), (api.repo / ".git/index").read_bytes(), git(api.repo, "rev-parse", "HEAD")
    key = new_id("req")
    value = ready(api, payload, key=key)
    assert value["sheet_id"] == sheet and value["storage"] == "local"
    assert value["preview"]["before_schema"] == before_schema["schema"]
    assert value["preview"]["affected_row_ids"] == [] and value["preview"]["discarded_values"] == 0
    assert value["preview"]["changed_files"] == [f"sheets/{sheet}/schema.json"]
    assert value["checkpoint"] is None and value["receipt"] is None
    assert originals(api) == before and git(api.repo, "rev-parse", "HEAD") == head
    assert (api.repo / ".git/index").read_bytes() == index
    assert start(api, payload, key=key).json() == value
    assert api.get(f"sheet-schema-reviews/{value['id']}") == value
    assert api.get(f"sheets/{sheet}/schema-reviews")["items"][0]["id"] == value["id"]
    response, body, action_key = decision(api, value)
    assert response.status_code == 200, response.text
    applied = response.json()
    assert applied["status"] == "applied" and applied["receipt"]["saved"]
    assert applied["receipt"]["committed"] is False and applied["receipt"]["commit_oid"] is None
    assert applied["checkpoint"] is None and git(api.repo, "rev-parse", "HEAD") == head
    # The pre-change originals stay in HEAD; the migration is a pending change.
    for path, source in before.items():
        if path.startswith(f"sheets/{sheet}/"):
            assert git_bytes(api.repo, f"HEAD:{path}") == source
    assert [item["path"] for item in api.get("git/changes")["files"]] == [f"sheets/{sheet}/schema.json"]
    after_schema = api.get(f"sheets/{sheet}/schema")["schema"]
    assert after_schema["columns"][0]["id"] == columns["code"] and after_schema["columns"][0]["label"] == "원문 코드"
    assert {name: value for name, value in before_schema["schema"].items() if name != "columns"} == {name: value for name, value in after_schema.items() if name != "columns"}
    assert all((api.repo / path).read_bytes() == source for path, source in before.items() if not path.endswith("schema.json"))
    commit_all(api)
    observed = api.get(f"sheet-schema-reviews/{value['id']}")
    assert observed["receipt"]["committed"] and observed["receipt"]["synced"] is False
    assert git_bytes(api.repo, f"{observed['receipt']['commit_oid']}:sheets/{sheet}/schema.json") == (api.repo / f"sheets/{sheet}/schema.json").read_bytes()
    assert (api.repo / ".git/index").read_bytes() == index
    assert "user-notes.txt" not in git(api.repo, "ls-tree", "-r", "--name-only", observed["receipt"]["commit_oid"])
    replay, _, _ = decision(api, value, body=body, key=action_key)
    assert replay.status_code == 200 and replay.json()["receipt"] == observed["receipt"], replay.text
    assert [api.get(f"sheets/{sheet}/rows/{row}")["row"]["values"][columns["code"]] for row in rows] == ["001", "002"]


def test_apply_never_commits_an_unrelated_pending_user_save(workspace_api):
    api = workspace_api
    sheet, _, _, _, payload = schema_case(api)
    other, _, _ = create_sheet(api)  # An unrelated saved change that the user has not committed.
    value = ready(api, payload)
    head = git(api.repo, "rev-parse", "HEAD")
    pending = {item["path"] for item in api.get("git/changes")["files"]}
    assert pending and all(path.startswith(f"sheets/{other}/") for path in pending)
    with patch.object(WorkspaceStorage, "commit_selected", side_effect=AssertionError("apply cannot commit")):
        response, body, key = decision(api, value)
    assert response.status_code == 200, response.text
    assert response.json()["receipt"]["committed"] is False and git(api.repo, "rev-parse", "HEAD") == head
    after = {item["path"] for item in api.get("git/changes")["files"]}
    assert after == pending | {f"sheets/{sheet}/schema.json"}
    commit = commit_all(api)
    replay, _, _ = decision(api, value, body=body, key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["receipt"]["committed"] and replay.json()["receipt"]["commit_oid"] == commit


def test_defaults_and_formula_columns_migrate_all_rows_without_storing_derived_values(workspace_api):
    api = workspace_api
    sheet, columns, rows, _, payload = schema_case(api)
    added, formula = api.ids("col", "col")
    payload["columns"] += [
        {"id": added, "label": "기본 증가량", "kind": "integer", "description": "명시 기본값", "nullable": False,
         "editable": True, "default": 5, "constraints": {"minimum": 0, "maximum": 9}},
        {"id": formula, "label": "계산 체력", "kind": "formula", "description": "현재 체력과 기본값", "nullable": False,
         "editable": False, "formula": {"op": "add", "args": [{"op": "column", "column_id": columns["hp"]}, {"op": "column", "column_id": added}]}},
    ]
    value = ready(api, payload)
    assert value["preview"]["added_column_ids"] == sorted([added, formula])
    assert sorted(value["preview"]["affected_row_ids"]) == sorted(rows)
    assert value["preview"]["total_rows"] == len(rows)
    response, _, _ = decision(api, value)
    assert response.status_code == 200, response.text
    by_id = {row: api.get(f"sheets/{sheet}/rows/{row}") for row in rows}
    for row, expected in zip(rows, [65, 245], strict=True):
        assert by_id[row]["row"]["values"][added] == 5
        assert formula not in by_id[row]["row"]["values"]
        assert by_id[row]["display"]["values"][formula] == str(expected)
        assert by_id[row]["row"]["values"][columns["code"]] in {"001", "002"}


def test_removed_values_require_explicit_loss_consent_and_remain_in_prechange_git(workspace_api):
    api = workspace_api
    sheet, columns, rows, _, payload = schema_case(api)
    payload["columns"] = [column for column in payload["columns"] if column["id"] != columns["code"]]
    payload["column_mapping"] = {columns["code"]: None}
    before = originals(api)
    rejected = start(api, payload)
    assert rejected.status_code in {409, 422}, rejected.text
    assert originals(api) == before
    payload.update(request_id=new_id("req"), allow_value_loss=True)
    value = ready(api, payload)
    assert value["preview"]["removed_column_ids"] == [columns["code"]]
    assert value["preview"]["discarded_values"] == len(rows)
    assert sorted(value["preview"]["affected_row_ids"]) == sorted(rows)
    response, _, _ = decision(api, value)
    assert response.status_code == 200, response.text
    assert response.json()["checkpoint"] is None and response.json()["receipt"]["committed"] is False
    for path, source in before.items():
        if path.startswith(f"sheets/{sheet}/"):
            assert git_bytes(api.repo, f"HEAD:{path}") == source
    assert all(columns["code"] not in api.get(f"sheets/{sheet}/rows/{row}")["row"]["values"] for row in rows)


def test_explicit_new_column_mapping_preserves_values_and_fixed_row_ids(workspace_api):
    api = workspace_api
    sheet, columns, rows, _, payload = schema_case(api)
    replacement = api.ids("col")[0]
    column = next(column for column in payload["columns"] if column["id"] == columns["code"])
    column["id"] = replacement
    payload["column_mapping"] = {columns["code"]: replacement}
    value = ready(api, payload)
    assert value["preview"]["discarded_values"] == 0
    response, _, _ = decision(api, value)
    assert response.status_code == 200, response.text
    assert [api.get(f"sheets/{sheet}/rows/{row}")["row"]["values"][replacement] for row in rows] == ["001", "002"]
    assert all(columns["code"] not in api.get(f"sheets/{sheet}/rows/{row}")["row"]["values"] for row in rows)


@pytest.mark.parametrize("fault", ["conversion", "missing_mapping", "cycle", "invalid_default", "unissued_id"])
def test_invalid_full_migrations_do_not_change_any_original(workspace_api, fault):
    api = workspace_api
    _, columns, _, _, payload = schema_case(api)
    if fault == "conversion":
        next(column for column in payload["columns"] if column["id"] == columns["hp"])["kind"] = "text"
    elif fault == "missing_mapping":
        payload["columns"] = payload["columns"][1:]
        payload["allow_value_loss"] = True
    else:
        new_column = api.ids("col")[0] if fault != "unissued_id" else new_id("col")
        extra = {"id": new_column, "label": "새 열", "kind": "integer", "description": "전체 보류 검증", "nullable": False, "editable": True, "default": 2}
        if fault == "cycle":
            extra.update(kind="formula", editable=False, default=None, formula={"op": "column", "column_id": new_column})
        elif fault == "invalid_default":
            extra["constraints"] = {"minimum": 10}
        payload["columns"].append(extra)
    before, head, index = originals(api), git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    response = start(api, payload)
    assert response.status_code in {409, 422}, response.text
    assert originals(api) == before and git(api.repo, "rev-parse", "HEAD") == head
    assert (api.repo / ".git/index").read_bytes() == index


@pytest.mark.parametrize("field", ["schema", "operations", "read_set", "automatic"])
def test_prepare_cannot_supply_unreviewed_mutation_or_metadata_authority(workspace_api, field):
    api = workspace_api
    _, _, _, _, payload = schema_case(api)
    before = originals(api)
    response = start(api, {**payload, field: {}})
    assert response.status_code == 422, response.text
    assert originals(api) == before


def test_stale_row_or_extra_shard_hides_old_review_and_never_overwrites_external_changes(workspace_api):
    api = workspace_api
    sheet, columns, rows, _, payload = schema_case(api)
    value = ready(api, payload)
    patched = patch_cell(api, sheet, rows[0], columns["hp"], 61)
    assert patched.status_code == 200, patched.text
    before, head = originals(api), git(api.repo, "rev-parse", "HEAD")
    observed = api.get(f"sheet-schema-reviews/{value['id']}")
    assert observed["status"] == "conflicted" and observed["preview"] is None
    response, _, _ = decision(api, value)
    assert response.status_code in {409, 412}, response.text
    assert originals(api) == before and git(api.repo, "rev-parse", "HEAD") == head


def test_first_no_change_apply_revalidates_an_external_row_and_never_acknowledges_stale_review(workspace_api):
    api = workspace_api
    sheet, columns, rows, current, payload = schema_case(api)
    payload["columns"] = copy.deepcopy(current["schema"]["columns"])
    response = start(api, payload)
    assert response.status_code == 200, response.text
    value = response.json()
    assert value["status"] == "no_change" and value["preview"]["changed_files"] == []
    path = api.repo / f"sheets/{sheet}/rows/{row_shard(rows[0])}.jsonl"
    records = {record["row_id"]: record for record in (json.loads(line) for line in path.read_bytes().splitlines())}
    records[rows[0]]["values"][columns["hp"]] = 61
    path.write_bytes(serialize_rows(records))
    storage = storage_for(api)
    before = originals(api), tree(storage.state), git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    observed = api.get(f"sheet-schema-reviews/{value['id']}")
    assert observed["status"] == "conflicted" and observed["preview"] is None
    applied, _, _ = decision(api, value)
    assert applied.status_code == 412, applied.text
    assert (originals(api), tree(storage.state), git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()) == before


def test_unknown_prepare_and_apply_ack_replay_only_the_same_key_body_and_terminal_winner(workspace_api, monkeypatch):
    api = workspace_api
    _, _, _, _, payload = schema_case(api)
    key = new_id("req")
    original_remember = SheetSchemaReviewStore.remember
    def lost(self, *args, **kwargs):
        raise ProjectError("sheet_schema_review_ack_pending", "response lost", 503)
    with monkeypatch.context() as change:
        change.setattr(SheetSchemaReviewStore, "remember", lost)
        missing_ack = start(api, payload, key=key)
    assert missing_ack.status_code == 503, missing_ack.text
    value = ready(api, payload, key=key)
    assert start(api, payload, key=new_id("req")).status_code == 409
    changed = copy.deepcopy(payload); changed["description"] += " changed"
    assert start(api, changed, key=key).status_code == 409
    action_body = {"request_id": new_id("req"), "expected_preview_digest": value["preview_digest"]}
    action_key = new_id("req")
    with monkeypatch.context() as change:
        change.setattr(SheetSchemaReviewStore, "remember", lost)
        action, _, _ = decision(api, value, body=action_body, key=action_key)
    assert action.status_code == 503, action.text
    before, head = originals(api), git(api.repo, "rev-parse", "HEAD")
    assert api.get(f"sheet-schema-reviews/{value['id']}")["status"] == "applied"
    replay, _, _ = decision(api, value, body=action_body, key=action_key)
    assert replay.status_code == 200 and replay.json()["status"] == "applied", replay.text
    assert SheetSchemaReviewStore.remember is original_remember
    assert originals(api) == before and git(api.repo, "rev-parse", "HEAD") == head
    foreign_key, _, _ = decision(api, value, body=action_body, key=new_id("req"))
    assert foreign_key.status_code == 409, foreign_key.text
    discarded, _, _ = decision(api, value, action="discard")
    assert discarded.status_code == 409, discarded.text


def test_cold_list_and_detail_do_not_initialize_or_recover_pending_storage(workspace_api):
    api = workspace_api
    sheet, columns, rows, _, payload = schema_case(api)
    storage = storage_for(api)
    before = tree(storage.state), originals(api), git(api.repo, "rev-parse", "HEAD")
    with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as client:
        cold = replace(api, client=client, token=client.get("/api/v1/local-session").json()["token"])
        with patch.object(WorkspaceStorage, "recover", side_effect=AssertionError("GET cannot recover")), patch.object(WorkspaceStorage, "commit_selected", side_effect=AssertionError("GET cannot commit")):
            assert cold.get(f"sheets/{sheet}/schema-reviews")["items"] == []
            response = client.get(cold.path("sheet-schema-reviews/sreview_" + "0" * 32), headers=cold.headers())
            assert response.status_code == 404, response.text
    assert (tree(storage.state), originals(api), git(api.repo, "rev-parse", "HEAD")) == before
    assert not (storage.state / "sheet-schema-reviews").exists()
    value = ready(api, payload)
    patched = patch_cell(api, sheet, rows[0], columns["hp"], 62)
    assert patched.status_code == 200, patched.text
    before = tree(storage.state), originals(api), git(api.repo, "rev-parse", "HEAD")
    with patch.object(WorkspaceStorage, "recover", side_effect=AssertionError("GET cannot recover")), patch.object(WorkspaceStorage, "commit_selected", side_effect=AssertionError("GET cannot commit")):
        assert api.get(f"sheet-schema-reviews/{value['id']}")["status"] == "conflicted"
        assert api.get(f"sheets/{sheet}/schema-reviews")["items"][0]["status"] == "conflicted"
    assert (tree(storage.state), originals(api), git(api.repo, "rev-parse", "HEAD")) == before


def test_interrupted_original_publication_is_held_on_get_and_same_apply_resumes(workspace_api, monkeypatch):
    api = workspace_api
    sheet, _, _, _, payload = schema_case(api)
    value = ready(api, payload)
    body = {"request_id": new_id("req"), "expected_preview_digest": value["preview_digest"]}
    key = new_id("req")
    replace_file = WorkspaceStorage._replace_file
    interrupted = False
    def lost(self, path, content):
        nonlocal interrupted
        replace_file(self, path, content)
        if path == f"sheets/{sheet}/schema.json" and not interrupted:
            interrupted = True
            raise OSError("original publication acknowledgement lost")
    with monkeypatch.context() as change:
        change.setattr(WorkspaceStorage, "_replace_file", lost)
        response, _, _ = decision(api, value, body=body, key=key)
    assert response.status_code == 503 and response.json()["detail"]["code"] == "storage_unavailable", response.text
    assert interrupted
    storage = storage_for(api)
    before = originals(api), tree(storage.state), git(api.repo, "rev-parse", "HEAD")
    with patch.object(WorkspaceStorage, "recover", side_effect=AssertionError("GET cannot recover")), patch.object(WorkspaceStorage, "commit_selected", side_effect=AssertionError("GET cannot commit")):
        observed = api.client.get(api.path(f"sheet-schema-reviews/{value['id']}"), headers=api.headers())
    assert observed.status_code in {200, 409}, observed.text
    if observed.status_code == 200:
        assert observed.json()["receipt"] is None
    assert (originals(api), tree(storage.state), git(api.repo, "rev-parse", "HEAD")) == before
    resumed, _, _ = decision(api, value, body=body, key=key)
    assert resumed.status_code == 200 and resumed.json()["status"] == "applied" and resumed.json()["receipt"]["saved"], resumed.text
    assert resumed.json()["receipt"]["committed"] is False
    commit_all(api)
    current = api.get(f"sheet-schema-reviews/{value['id']}")
    assert current["receipt"]["committed"]
    replay, _, _ = decision(api, value, body=body, key=key)
    assert replay.status_code == 200 and replay.json()["receipt"] == current["receipt"], replay.text


def test_closed_query_auth_cross_project_and_no_store_headers(workspace_api):
    api = workspace_api
    sheet, _, _, _, payload = schema_case(api)
    value = ready(api, payload)
    path = f"sheet-schema-reviews/{value['id']}"
    response = api.client.get(api.path(path), headers=api.headers())
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store" and "Origin" in response.headers["vary"]
    assert response.headers["etag"].startswith('"')
    for query in ("?storage=local", "?path=private"):
        assert api.client.get(api.path(path) + query, headers=api.headers()).status_code == 422
    assert api.client.get(api.path(path)).status_code == 401
    foreign = other_project(api)
    assert foreign.client.get(foreign.path(path), headers=foreign.headers()).status_code == 404
    assert start(api, {**payload, "request_id": new_id("req"), "sheet_id": "sheet_missing"}).status_code == 404
    assert api.get(f"sheets/{sheet}/schema-reviews")["total"] == 1
