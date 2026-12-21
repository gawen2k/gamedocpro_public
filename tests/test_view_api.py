"""Saved-view and document-embed HTTP changes in isolated original/Git projects."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from gdp.api import create_app
from gdp.contracts import json_digest, new_id

from test_project_api import project_api as project_api
from test_sheet_api import create_sheet
from test_workspace_api import WorkspaceAPI, change_set, create_document, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration


def view_payload(api: WorkspaceAPI, sheet_id: str, columns: dict[str, str]) -> dict[str, Any]:
    return {
        "request_id": new_id("req"),
        "expected_schema_digest": api.get(f"sheets/{sheet_id}/schema")["digest"],
        "view": {
            "id": api.ids("view")[0], "sheet_id": sheet_id, "title": "일반 몬스터 보기",
            "filter": {"op": "and", "children": [
                {"op": "eq", "column_id": columns["boss"], "value": False},
                {"op": "is_null", "column_id": columns["note"], "value": False},
            ]},
            "sort": [{"column_id": columns["decimal"], "direction": "desc"}],
            "visible_columns": [columns["hp"], columns["code"]],
        },
    }


def create_view(api: WorkspaceAPI, sheet_id: str, columns: dict[str, str]) -> dict[str, Any]:
    payload = view_payload(api, sheet_id, columns)
    created = api.post("views", payload)
    assert created.status_code == 200, created.text
    return api.get(f"views/{payload['view']['id']}")


def edit_payload(saved: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "request_id": new_id("req"), "expected_digest": saved["digest"],
        "expected_schema_digest": saved["schema_digest"], "view": {**saved["view"], **changes},
    }


def patch_view(api: WorkspaceAPI, view_id: str, payload: dict[str, Any], key: str | None = None) -> Any:
    return api.client.patch(api.path(f"views/{view_id}"), headers=api.headers(key), json=payload)


def embed_payload(api: WorkspaceAPI, doc_id: str, saved: dict[str, Any], after: str | None) -> dict[str, Any]:
    return {
        "request_id": new_id("req"), "expected_digest": api.get(f"documents/{doc_id}")["digest"],
        "after_block_id": after, "block_id": api.ids("blk")[0], "sheet_id": saved["view"]["sheet_id"],
        "view_id": saved["view"]["id"], "expected_schema_digest": saved["schema_digest"],
        "expected_view_digest": saved["digest"],
    }


def original_bytes(api: WorkspaceAPI) -> dict[str, bytes]:
    return {path.relative_to(api.repo).as_posix(): path.read_bytes()
            for folder in ("docs", "sheets", "views") if (api.repo / folder).exists()
            for path in (api.repo / folder).rglob("*") if path.is_file()}


def test_view_create_reopen_and_committed_replay_keep_exact_originals_and_user_staging(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    # User staging must exist before the coordinator captures its initial Git
    # state; a later external index mutation correctly requires reconciliation.
    (api.repo / "user-note.txt").write_text("사용자가 staging한 원문\n", encoding="utf-8")
    git(api.repo, "add", "user-note.txt")
    staging = git(api.repo, "diff", "--cached", "--binary", "--", "user-note.txt")
    index_before = (api.repo / ".git/index").read_bytes()
    sheet_id, columns, _ = create_sheet(api)
    api.commit_all()
    before = original_bytes(api)
    payload = view_payload(api, sheet_id, columns)
    view_id = payload["view"]["id"]
    key = new_id("req")
    created = api.post("views", payload, key=key)
    assert created.status_code == 200, created.text
    first = created.json()
    assert first["saved"] and not first["committed"]
    assert first["request_id"] == payload["request_id"] and view_id in first["resource_ids"]
    assert first["changed_paths"] == [f"views/{view_id}.json"]
    assert first["id_map"] == {} and first["commit_oid"] is None
    assert all(original_bytes(api)[path] == source for path, source in before.items())
    saved = api.get(f"views/{view_id}")
    assert saved["view"] == payload["view"]
    assert saved["schema_digest"] == payload["expected_schema_digest"]
    response = api.client.get(api.path(f"views/{view_id}"), headers=api.headers())
    assert response.headers["etag"] == '"' + json_digest(saved) + '"'
    listed = api.get(f"views?sheet_id={sheet_id}")
    assert listed["items"] == [saved] and listed["total"] == 1
    api.commit_all()
    original = api.repo / f"views/{view_id}.json"
    assert json.loads(original.read_bytes()) == payload["view"]
    assert git(api.repo, "show", f"HEAD:views/{view_id}.json") == original.read_text().strip()
    # HEAD advances with app snapshots; preserving the user's index therefore
    # changes its diff against HEAD for newly app-managed paths. Check the real
    # index bytes and the user's own staged content instead.
    assert (api.repo / ".git/index").read_bytes() == index_before
    assert git(api.repo, "diff", "--cached", "--binary", "--", "user-note.txt") == staging
    assert git(api.repo, "show", ":user-note.txt") == "사용자가 staging한 원문"
    assert "user-note.txt" not in git(api.repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    head = git(api.repo, "rev-parse", "HEAD")
    replay = api.post("views", payload, key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["operation_id"] == first["operation_id"] and replay.json()["committed"]
    assert replay.json()["resource_ids"] == [view_id] and replay.json()["id_map"] == {}
    assert git(api.repo, "rev-parse", "HEAD") == head
    changed = {**payload, "view": {**payload["view"], "title": "다른 요청"}}
    assert api.post("views", changed, key=key).status_code == 409
    with TestClient(create_app(project_settings=api.settings),
                    base_url="http://127.0.0.1:8765") as client:
        reopened = replace(api, client=client, token=str(client.get("/api/v1/local-session").json()["token"]))
        assert reopened.get(f"views/{view_id}")["view"] == saved["view"]
        assert reopened.get(f"views/{view_id}")["digest"] == saved["digest"]


def test_view_query_semantics_accept_outside_cell_constraints_null_and_legacy_groups(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    payload = view_payload(api, sheet_id, columns)
    payload["view"]["filter"] = {"op": "or", "children": [
        {"op": "lt", "column_id": columns["hp"], "value": -1},
        {"op": "eq", "column_id": columns["grade"], "value": "outside-enum"},
        {"op": "is_null", "column_id": columns["note"], "value": None},
    ]}
    payload["view"]["visible_columns"] = []
    created = api.post("views", payload)
    assert created.status_code == 200, created.text
    view_id = payload["view"]["id"]
    raw_before = (api.repo / f"views/{view_id}.json").read_bytes()
    displayed = api.post(f"views/{view_id}/query", {})
    assert displayed.status_code == 200, displayed.text
    result = displayed.json()
    assert result["view"]["filter"] == payload["view"]["filter"] and result["view"]["visible_columns"] == []
    assert result["query"]["columns"] == list(columns.values()) and result["query"]["matched_count"] == 1
    assert (api.repo / f"views/{view_id}.json").read_bytes() == raw_before


def test_view_updates_stale_versions_and_fixed_identity_reject_without_source_changes(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    saved = create_view(api, sheet_id, columns)
    view_id = saved["view"]["id"]
    changed = patch_view(api, view_id, edit_payload(saved, title="새 제목"))
    assert changed.status_code == 200, changed.text
    before = original_bytes(api)
    assert patch_view(api, view_id, edit_payload(saved, title="낡은 제목")).status_code == 412
    fresh = api.get(f"views/{view_id}")
    assert patch_view(api, view_id, {**edit_payload(fresh), "expected_schema_digest": "0" * 64}).status_code == 412
    assert patch_view(api, new_id("view"), edit_payload(fresh)).status_code == 422
    assert original_bytes(api) == before
    assert api.get(f"views/{view_id}")["view"]["title"] == "새 제목"


def test_shared_upsert_cannot_retarget_existing_view_and_break_document_embed(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    other_sheet, other_columns, _ = create_sheet(api)
    saved = create_view(api, sheet_id, columns)
    doc_id, text_id = create_document(api)
    inserted = api.post(f"documents/{doc_id}/sheet-embeds", embed_payload(api, doc_id, saved, text_id))
    assert inserted.status_code == 200, inserted.text
    replacement = {**saved["view"], "sheet_id": other_sheet, "filter": None, "sort": [],
                   "visible_columns": [other_columns["name"]]}
    before = original_bytes(api)
    body = {"request_id": new_id("req"), "expected_digest": saved["digest"],
            "expected_schema_digest": api.get(f"sheets/{other_sheet}/schema")["digest"], "view": replacement}
    assert patch_view(api, saved["view"]["id"], body).status_code == 409
    common = api.post("changes/apply", {"change_set": change_set({
        "op": "upsert_view", "expected_digest": saved["digest"], "view": replacement,
    })})
    assert common.status_code == 409, common.text
    assert common.json()["detail"]["code"] == "view_identity"
    assert original_bytes(api) == before


@pytest.mark.parametrize("invalid", ["unknown_column", "duplicate_columns", "duplicate_sort", "is_null_string", "boolean_range", "wrong_integer", "deep_filter", "wide_filter"])
def test_invalid_saved_view_query_is_rejected_before_any_original_is_published(workspace_api: WorkspaceAPI, invalid: str) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    payload = view_payload(api, sheet_id, columns)
    view = payload["view"]
    if invalid == "unknown_column":
        view["visible_columns"] = [new_id("col")]
    elif invalid == "duplicate_columns":
        view["visible_columns"] = [columns["code"], columns["code"]]
    elif invalid == "duplicate_sort":
        view["sort"] *= 2
    elif invalid == "is_null_string":
        view["filter"] = {"op": "is_null", "column_id": columns["note"], "value": "yes"}
    elif invalid == "boolean_range":
        view["filter"] = {"op": "lt", "column_id": columns["boss"], "value": True}
    elif invalid == "wrong_integer":
        view["filter"] = {"op": "eq", "column_id": columns["hp"], "value": "60"}
    else:
        leaf = {"op": "eq", "column_id": columns["hp"], "value": 60}
        if invalid == "deep_filter":
            for _ in range(34):
                leaf = {"op": "and", "children": [leaf]}
            view["filter"] = leaf
        else:
            view["filter"] = {"op": "and", "children": [
                {"op": "or", "children": [copy.deepcopy(leaf) for _ in range(64)]} for _ in range(9)
            ]}
    before = original_bytes(api)
    rejected = api.post("views", payload)
    assert rejected.status_code == 422, rejected.text
    assert original_bytes(api) == before


def test_view_list_pages_detect_external_byte_changes_without_generation_change(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    create_view(api, sheet_id, columns)
    create_view(api, sheet_id, columns)
    api.commit_all()
    first = api.get("views?limit=1")
    next_page = api.get(f"views?limit=1&offset=1&expected_digest={first['digest']}")
    assert first["total"] == next_page["total"] == 2 and next_page["offset"] == 1
    assert first["items"][0]["view"]["id"] != next_page["items"][0]["view"]["id"]
    view_id = next_page["items"][0]["view"]["id"]
    original = api.repo / f"views/{view_id}.json"
    original.write_bytes(original.read_bytes() + b" \n")
    stale = api.client.get(api.path(f"views?limit=1&offset=1&expected_digest={first['digest']}"), headers=api.headers())
    assert stale.status_code == 412, stale.text
    assert api.get("views")["generation"] == first["generation"]
    assert api.client.get(api.path(f"views?sheet_id={new_id('sheet')}"), headers=api.headers()).status_code == 404


def test_view_list_etag_covers_limit_offset_and_is_stable_for_identical_representation(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    create_view(api, sheet_id, columns)
    create_view(api, sheet_id, columns)
    api.commit_all()
    responses = [api.client.get(api.path(suffix), headers=api.headers()) for suffix in (
        "views?limit=1&offset=0", "views?limit=2&offset=0", "views?limit=1&offset=1",
    )]
    for response in responses:
        assert response.status_code == 200, response.text
        assert response.headers["etag"] == '"' + json_digest(response.json()) + '"'
    # The source manifest is shared by all pages; the HTTP representations differ.
    assert len({response.json()["digest"] for response in responses}) == 1
    assert len({response.headers["etag"] for response in responses}) == 3
    repeated = api.client.get(api.path("views?limit=1&offset=0"), headers=api.headers())
    assert repeated.status_code == 200, repeated.text
    assert repeated.json() == responses[0].json()
    assert repeated.headers["etag"] == responses[0].headers["etag"]


def test_view_etag_covers_generation_and_schema_digest_without_changing_view(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    saved = create_view(api, sheet_id, columns)
    api.commit_all()
    suffix = f"views/{saved['view']['id']}"

    def read() -> Any:
        response = api.client.get(api.path(suffix), headers=api.headers())
        assert response.status_code == 200, response.text
        assert response.headers["etag"] == '"' + json_digest(response.json()) + '"'
        return response

    first = read()
    create_document(api)
    api.commit_all()
    advanced = read()
    assert advanced.json()["view"] == first.json()["view"]
    assert advanced.json()["digest"] == first.json()["digest"]
    assert advanced.json()["schema_digest"] == first.json()["schema_digest"]
    assert advanced.json()["generation"] > first.json()["generation"]
    assert advanced.headers["etag"] != first.headers["etag"]
    # An external schema metadata edit changes schema digest without changing
    # the coordinator generation or the saved view definition/digest.
    path = api.repo / f"sheets/{sheet_id}/schema.json"
    schema = json.loads(path.read_bytes())
    schema["title"] = "외부에서 바뀐 시트 제목"
    path.write_text(json.dumps(schema, ensure_ascii=False) + "\n", encoding="utf-8")
    changed_schema = read()
    assert changed_schema.json()["view"] == advanced.json()["view"]
    assert changed_schema.json()["digest"] == advanced.json()["digest"]
    assert changed_schema.json()["generation"] == advanced.json()["generation"]
    assert changed_schema.json()["schema_digest"] != advanced.json()["schema_digest"]
    assert changed_schema.headers["etag"] != advanced.headers["etag"]
    repeated = read()
    assert repeated.json() == changed_schema.json()
    assert repeated.headers["etag"] == changed_schema.headers["etag"]


def test_external_malformed_view_reports_domain_error_and_preserves_original(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    saved = create_view(api, sheet_id, columns)
    api.commit_all()
    view_id = saved["view"]["id"]
    original = api.repo / f"views/{view_id}.json"
    damaged = {**saved["view"], "unexpected_field": "사용자 원문 보존"}
    source = json.dumps(damaged, ensure_ascii=False).encode("utf-8")
    original.write_bytes(source)
    for method, suffix, body in [("GET", "views", None), ("GET", f"views/{view_id}", None),
                                 ("POST", f"views/{view_id}/query", {})]:
        response = api.client.request(method, api.path(suffix), headers=api.headers(), json=body)
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "invalid_original"
    assert original.read_bytes() == source


def test_view_request_above_two_mebibytes_is_rejected_before_mutation(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    api.commit_all()
    payload = view_payload(api, sheet_id, columns)
    payload["view"]["title"] = ""
    base = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    payload["view"]["title"] = "x" * (2 * 1024 * 1024 + 1 - len(base))
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(body) == 2 * 1024 * 1024 + 1
    before = original_bytes(api)
    generation = api.get("git/status")["generation"]
    rejected = api.client.post(api.path("views"), headers={**api.headers(), "Content-Type": "application/json"}, content=body)
    assert rejected.status_code == 413, rejected.text
    assert rejected.json()["detail"]["code"] == "request_too_large"
    assert original_bytes(api) == before and api.get("git/status")["generation"] == generation


def test_document_embed_insert_retry_preserves_all_other_bytes_and_same_sheet_cells(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, rows = create_sheet(api)
    saved = create_view(api, sheet_id, columns)
    doc_id, text_id = create_document(api)
    api.commit_all()
    before_doc = api.get(f"documents/{doc_id}")
    before_sources = original_bytes(api)
    payload = embed_payload(api, doc_id, saved, text_id)
    key = new_id("req")
    inserted = api.post(f"documents/{doc_id}/sheet-embeds", payload, key=key)
    assert inserted.status_code == 200, inserted.text
    after = api.get(f"documents/{doc_id}")
    embed = next(block for block in after["blocks"] if block["id"] == payload["block_id"])
    assert embed["kind"] == "gd-sheet" and not embed["editable"]
    assert embed["attrs"] == {"sheet": sheet_id, "view": saved["view"]["id"]}
    source = after["source"].encode("utf-8")
    assert source[:embed["start"]] + source[embed["end"]:] == before_doc["source"].encode("utf-8")
    assert all(original_bytes(api)[path] == source for path, source in before_sources.items() if not path.startswith("docs/"))
    row = api.get(f"sheets/{sheet_id}/rows/{rows[0]}")
    cells = {"request_id": new_id("req"), "expected_view_digest": saved["digest"],
             "expected_schema_digest": row["schema_digest"],
             "cells": [{"row_id": rows[0], "column_id": columns["hp"], "expected_row_digest": row["digest"], "value": 61}]}
    patched = api.client.patch(api.path(f"views/{saved['view']['id']}/cells"), headers=api.headers(), json=cells)
    assert patched.status_code == 200, patched.text
    assert api.get(f"sheets/{sheet_id}/rows/{rows[0]}")["row"]["values"][columns["hp"]] == 61
    assert api.get(f"documents/{doc_id}")["source"] == after["source"]
    api.commit_all()
    replay = api.post(f"documents/{doc_id}/sheet-embeds", payload, key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["operation_id"] == inserted.json()["operation_id"]
    assert len([block for block in api.get(f"documents/{doc_id}")["blocks"] if block["id"] == payload["block_id"]]) == 1


@pytest.mark.parametrize("stale", ["document", "schema", "view", "wrong_sheet"])
def test_document_embed_rejects_stale_or_mismatched_sources_atomically(workspace_api: WorkspaceAPI, stale: str) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    saved = create_view(api, sheet_id, columns)
    doc_id, text_id = create_document(api)
    payload = embed_payload(api, doc_id, saved, text_id)
    if stale == "wrong_sheet":
        other_sheet, _, _ = create_sheet(api)
        payload["sheet_id"] = other_sheet
        payload["expected_schema_digest"] = api.get(f"sheets/{other_sheet}/schema")["digest"]
    else:
        field = {"document": "expected_digest", "schema": "expected_schema_digest", "view": "expected_view_digest"}[stale]
        payload[field] = "0" * 64
    before = original_bytes(api)
    response = api.post(f"documents/{doc_id}/sheet-embeds", payload)
    assert response.status_code == (422 if stale == "wrong_sheet" else 412), response.text
    assert original_bytes(api) == before


def test_view_cells_guard_changed_filter_and_replay_before_stale_validation(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, rows = create_sheet(api)
    saved = create_view(api, sheet_id, columns)
    view_id = saved["view"]["id"]
    row = api.get(f"sheets/{sheet_id}/rows/{rows[0]}")
    frozen = {"request_id": new_id("req"), "expected_view_digest": saved["digest"],
              "expected_schema_digest": saved["schema_digest"],
              "cells": [{"row_id": rows[0], "column_id": columns["hp"], "expected_row_digest": row["digest"], "value": 61}]}
    suffix = f"views/{view_id}/cells"
    first_key = new_id("req")
    first = api.client.patch(api.path(suffix), headers=api.headers(first_key), json=frozen)
    assert first.status_code == 200, first.text
    api.commit_all()
    view_changed = patch_view(api, view_id, edit_payload(saved, filter={"op": "eq", "column_id": columns["boss"], "value": True}))
    assert view_changed.status_code == 200, view_changed.text
    before = original_bytes(api)
    before_generation = api.get("git/status")["generation"]
    replay = api.client.patch(api.path(suffix), headers=api.headers(first_key), json=frozen)
    assert replay.status_code == 200, replay.text
    assert replay.json()["operation_id"] == first.json()["operation_id"]
    current = api.get(f"sheets/{sheet_id}/rows/{rows[0]}")
    new_request = {**frozen, "request_id": new_id("req"), "cells": [{**frozen["cells"][0], "expected_row_digest": current["digest"], "value": 62}]}
    stale = api.client.patch(api.path(suffix), headers=api.headers(), json=new_request)
    assert stale.status_code == 412, stale.text
    assert original_bytes(api) == before and api.get("git/status")["generation"] == before_generation


@pytest.mark.parametrize("missing,status", [("Origin", 403), ("X-GDP-Session", 401), ("Idempotency-Key", 422)])
def test_view_writes_require_local_origin_session_and_idempotency(workspace_api: WorkspaceAPI, missing: str, status: int) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    payload = view_payload(api, sheet_id, columns)
    headers = api.headers()
    del headers[missing]
    before = original_bytes(api)
    rejected = api.client.post(api.path("views"), headers=headers, json=payload)
    assert rejected.status_code == status, rejected.text
    assert original_bytes(api) == before
    assert api.client.get(api.path("views")).status_code == 401


def test_other_project_cannot_resolve_view_or_mutate_shared_sheet(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    saved = create_view(api, sheet_id, columns)
    created = api.client.post("/api/v1/projects", headers=api.headers(), json={
        "name": "다른 프로젝트", "parent_path": str(api.settings.default_parent), "folder_name": "other-originals",
    })
    assert created.status_code == 201, created.text
    other = replace(api, project_id=created.json()["id"])
    view_id = saved["view"]["id"]
    assert other.get("views")["items"] == []
    assert other.client.get(other.path(f"views/{view_id}"), headers=other.headers()).status_code == 404
    assert other.post(f"views/{view_id}/query", {}).status_code == 404
    assert patch_view(other, view_id, edit_payload(saved, title="다른 공간의 수정")).status_code == 404
