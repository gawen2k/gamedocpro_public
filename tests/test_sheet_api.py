"""Real typed sheet HTTP changes in isolated original/Git projects."""

from __future__ import annotations

import copy
import json
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.contracts import new_id

from test_asset_api import upload
from test_project_api import project_api as project_api
from test_workspace_api import WorkspaceAPI, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration


def sheet_input(api: WorkspaceAPI) -> tuple[dict[str, Any], dict[str, str]]:
    kinds = ["sheet", *(["col"] * 9)]
    sheet_id, *columns = api.ids(*kinds)
    ids = dict(zip(["code", "name", "hp", "decimal", "boss", "grade", "note", "ref", "asset"], columns, strict=True))
    specifications = [
        ("code", "text", False, {"unique": True}),
        ("name", "text", False, {}),
        ("hp", "integer", False, {"minimum": 0}),
        ("decimal", "decimal", True, {"scale": 2, "rounding": "half_even"}),
        ("boss", "boolean", False, {}),
        ("grade", "enum", False, {"enum_values": ["common", "rare"]}),
        ("note", "text", True, {}),
        ("ref", "ref", True, {"ref_kind": "row"}),
        ("asset", "asset_ref", True, {}),
    ]
    return {
        "request_id": new_id("req"),
        "schema": {
            "format_version": 1, "id": sheet_id, "title": "실제 몬스터 시트", "module": "combat",
            "status": "draft", "description": "타입과 원본 보존", "tags": [], "aliases": [], "related_ids": [],
            "columns": [
                {"id": ids[label], "label": label, "kind": kind, "description": label,
                 "nullable": nullable, "editable": True, "constraints": constraints}
                for label, kind, nullable, constraints in specifications
            ],
        },
    }, ids


def create_sheet(api: WorkspaceAPI) -> tuple[str, dict[str, str], list[str]]:
    payload, columns = sheet_input(api)
    response = api.post("sheets", payload)
    assert response.status_code == 200, response.text
    sheet_id = payload["schema"]["id"]
    row_ids = api.ids("row", "row")
    rows = []
    for index, row_id in enumerate(row_ids):
        values = {columns["code"]: f"00{index + 1}", columns["name"]: ["슬라임", "보스"][index],
                  columns["hp"]: [60, 240][index], columns["decimal"]: ["2.00", "10.00"][index],
                  columns["boss"]: bool(index), columns["grade"]: ["common", "rare"][index],
                  columns["note"]: ["", None][index], columns["ref"]: row_ids[0] if index else None,
                  columns["asset"]: None}
        rows.append({"row_id": row_id, "status": "draft", "values": values})
    inserted = api.post(f"sheets/{sheet_id}/rows", {
        "request_id": new_id("req"), "expected_schema_digest": api.get(f"sheets/{sheet_id}/schema")["digest"],
        "rows": rows,
    })
    assert inserted.status_code == 200, inserted.text
    return sheet_id, columns, row_ids


def patch_cell(api: WorkspaceAPI, sheet_id: str, row_id: str, column_id: str, value: Any, *, key: str | None = None) -> Any:
    current = api.get(f"sheets/{sheet_id}/rows/{row_id}")
    return api.client.patch(
        api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(key),
        json={"request_id": new_id("req"), "expected_schema_digest": current["schema_digest"],
              "cells": [{"row_id": row_id, "column_id": column_id,
                         "expected_row_digest": current["digest"], "value": value}]},
    )


def test_typed_sheet_create_rows_reopen_exact_commit_and_committed_replay(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    payload, _ = sheet_input(api)
    sheet_id = payload["schema"]["id"]
    key = new_id("req")
    created = api.post("sheets", payload, key=key)
    assert created.status_code == 200, created.text
    first = created.json()
    assert first["saved"] and first["resource_ids"] == [sheet_id]
    assert first["request_id"] == payload["request_id"] and first["commit_oid"] is None
    assert api.get("resources?kind=sheet")["items"][0]["id"] == sheet_id
    schema_response = api.client.get(api.path(f"sheets/{sheet_id}/schema"), headers=api.headers())
    schema = schema_response.json()
    assert schema_response.headers["etag"] == '"' + schema["digest"] + '"'
    assert schema["schema"]["id"] == sheet_id
    assert api.get(f"sheets/{sheet_id}/rows")["rows"] == []
    api.commit_all()
    replay = api.post("sheets", payload, key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["operation_id"] == first["operation_id"]
    assert replay.json()["resource_ids"] == [sheet_id] and replay.json()["committed"]
    assert api.post("sheets", {**payload, "schema": {**payload["schema"], "title": "다른 제목"}}, key=key).status_code == 409
    with TestClient(create_app(project_settings=api.settings),
                    base_url="http://127.0.0.1:8765") as client:
        reopened = replace(api, client=client, token=str(client.get("/api/v1/local-session").json()["token"]))
        assert reopened.get(f"sheets/{sheet_id}/schema")["digest"] == schema["digest"]
    original = api.repo / f"sheets/{sheet_id}/schema.json"
    assert json.loads(original.read_bytes())["id"] == sheet_id
    assert git(api.repo, "show", f"HEAD:sheets/{sheet_id}/schema.json") == original.read_text().strip()


def test_typed_row_direct_values_sorted_query_and_patch_preserve_fixed_id_and_shards(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, row_ids = create_sheet(api)
    api.commit_all()
    first = api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")
    assert first["row"]["values"][columns["code"]] == "001"
    assert first["row"]["values"][columns["note"]] == ""
    assert first["row"]["values"][columns["boss"]] is False
    assert first["display"]["digest"] == first["digest"]
    assert api.get(f"resources/{row_ids[0]}")["resource_id"] == sheet_id
    assert api.get(f"resources/{columns['hp']}")["resource_id"] == sheet_id
    queried = api.post(f"sheets/{sheet_id}/query", {"order_by": [{"column_id": columns["decimal"], "direction": "desc"}]})
    assert queried.status_code == 200, queried.text
    selected = queried.json()["rows"][0]
    assert selected["row_id"] == row_ids[1]
    before = {path.relative_to(api.repo).as_posix(): path.read_bytes()
              for path in (api.repo / f"sheets/{sheet_id}/rows").glob("*.jsonl")}
    key = new_id("req")
    payload = {"request_id": new_id("req"), "expected_schema_digest": queried.json()["schema_digest"],
               "cells": [{"row_id": selected["row_id"], "column_id": columns["hp"],
                          "expected_row_digest": selected["digest"], "value": 250}]}
    patched = api.client.patch(api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(key), json=payload)
    assert patched.status_code == 200, patched.text
    assert api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")["row"] == first["row"]
    assert api.get(f"sheets/{sheet_id}/rows/{row_ids[1]}")["row"]["values"][columns["hp"]] == 250
    expected_path = api.get(f"resources/{row_ids[1]}")["path"]
    for path, content in before.items():
        if path != expected_path:
            assert (api.repo / path).read_bytes() == content
    api.commit_all()
    assert git(api.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD") == expected_path
    replay = api.client.patch(api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(key), json=payload)
    assert replay.status_code == 200 and replay.json()["operation_id"] == patched.json()["operation_id"]


def test_row_duplicate_archive_stale_rejection_and_metadata_use_shared_mutation(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, row_ids = create_sheet(api)
    original = api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")
    duplicate = copy.deepcopy(original["row"])
    duplicate["row_id"] = api.ids("row")[0]
    duplicate["values"][columns["code"]] = "001-copy"
    payload = {"request_id": new_id("req"), "expected_schema_digest": original["schema_digest"], "rows": [duplicate]}
    key = new_id("req")
    inserted = api.post(f"sheets/{sheet_id}/rows", payload, key=key)
    assert inserted.status_code == 200, inserted.text
    assert api.post(f"sheets/{sheet_id}/rows", payload, key=key).json()["operation_id"] == inserted.json()["operation_id"]
    assert api.get(f"sheets/{sheet_id}/rows")["total"] == 3
    archive_payload = {"request_id": new_id("req"), "expected_schema_digest": original["schema_digest"],
                       "rows": [{"row_id": row_ids[0], "expected_row_digest": original["digest"]}]}
    assert patch_cell(api, sheet_id, row_ids[0], columns["hp"], 70).status_code == 200
    refused = api.post(f"sheets/{sheet_id}/rows/archive", archive_payload)
    assert refused.status_code == 412, refused.text
    refreshed = api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")
    archive_payload["rows"][0]["expected_row_digest"] = refreshed["digest"]
    archived = api.post(f"sheets/{sheet_id}/rows/archive", archive_payload)
    assert archived.status_code == 200, archived.text
    retained = api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")
    assert retained["row"]["status"] == "archived"
    assert retained["row"]["values"] == refreshed["row"]["values"]
    query = api.post(f"sheets/{sheet_id}/query", {})
    assert query.status_code == 200, query.text
    assert query.json()["archived_count"] == 1 and query.json()["matched_count"] == 2
    old_schema = api.get(f"sheets/{sheet_id}/schema")
    metadata = api.client.patch(api.path(f"sheets/{sheet_id}/metadata"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": old_schema["digest"],
        "patch": {"title": "고정 ID 유지", "description": "기획 설명 수정"},
    })
    assert metadata.status_code == 200, metadata.text
    assert api.get(f"sheets/{sheet_id}/schema")["schema"]["description"] == "기획 설명 수정"
    assert api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")["digest"] == retained["digest"]
    assert api.get(f"resources/{sheet_id}")["id"] == sheet_id


def test_frozen_duplicate_rejects_stale_source_row_before_publishing_any_new_row(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, row_ids = create_sheet(api)
    original = api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")
    clone_id = api.ids("row")[0]
    clone = copy.deepcopy(original["row"])
    clone["row_id"] = clone_id
    clone["values"][columns["code"]] = "001-clone"
    frozen = {"request_id": new_id("req"), "expected_schema_digest": original["schema_digest"],
              "rows": [clone], "source_rows": [{"row_id": row_ids[0], "expected_row_digest": original["digest"]}]}
    updated = patch_cell(api, sheet_id, row_ids[0], columns["hp"], 70)
    assert updated.status_code == 200, updated.text
    before = {path: path.read_bytes() for path in (api.repo / f"sheets/{sheet_id}").rglob("*") if path.is_file()}
    rejected = api.post(f"sheets/{sheet_id}/rows", frozen)
    assert rejected.status_code == 412, rejected.text
    assert all(path.read_bytes() == content for path, content in before.items())
    missing = api.client.get(api.path(f"sheets/{sheet_id}/rows/{clone_id}"), headers=api.headers())
    assert missing.status_code == 404
    assert api.get(f"sheets/{sheet_id}/rows")["total"] == 2
    assert api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")["row"]["values"][columns["hp"]] == 70


@pytest.mark.parametrize("kind,value", [("hp", "120"), ("decimal", "1.2"), ("boss", "false"), ("grade", "unknown"), ("ref", "row_missing"), ("asset", "asset_missing")])
def test_invalid_last_typed_cell_keeps_every_original_shard(workspace_api: WorkspaceAPI, kind: str, value: Any) -> None:
    api = workspace_api
    sheet_id, columns, row_ids = create_sheet(api)
    first = api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")
    second = api.get(f"sheets/{sheet_id}/rows/{row_ids[1]}")
    before = {path: path.read_bytes() for path in (api.repo / f"sheets/{sheet_id}").rglob("*") if path.is_file()}
    response = api.client.patch(api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_schema_digest": first["schema_digest"],
        "cells": [
            {"row_id": row_ids[0], "column_id": columns["hp"], "expected_row_digest": first["digest"], "value": 61},
            {"row_id": row_ids[1], "column_id": columns[kind], "expected_row_digest": second["digest"], "value": value},
        ],
    })
    assert response.status_code in {404, 422}, response.text
    assert all(path.read_bytes() == content for path, content in before.items())


def test_sheet_asset_ref_changes_only_selected_cell_and_direct_link_stays_valid(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, row_ids = create_sheet(api)
    old_asset = upload(api)
    new_asset = upload(api, description="대체 미디어 사용자 설명")
    for row_id in row_ids:
        saved = patch_cell(api, sheet_id, row_id, columns["asset"], old_asset)
        assert saved.status_code == 200, saved.text
    changed = patch_cell(api, sheet_id, row_ids[0], columns["asset"], new_asset)
    assert changed.status_code == 200, changed.text
    assert api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")["row"]["values"][columns["asset"]] == new_asset
    assert api.get(f"sheets/{sheet_id}/rows/{row_ids[1]}")["row"]["values"][columns["asset"]] == old_asset
    references = api.get(f"assets/{new_asset}")["references"]
    assert any(item["resource_id"] == sheet_id and item["row_id"] == row_ids[0] and item["column_id"] == columns["asset"] for item in references)


@pytest.mark.parametrize("missing,status", [("Origin", 403), ("X-GDP-Session", 401), ("Idempotency-Key", 422)])
def test_sheet_create_insert_metadata_and_archive_keep_write_guards(workspace_api: WorkspaceAPI, missing: str, status: int) -> None:
    api = workspace_api
    sheet_id, _, row_ids = create_sheet(api)
    sheet_payload, _ = sheet_input(api)
    row = api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")
    headers = api.headers()
    del headers[missing]
    operations = [
        ("POST", "sheets", sheet_payload),
        ("POST", f"sheets/{sheet_id}/rows", {"request_id": new_id("req"), "expected_schema_digest": row["schema_digest"], "rows": [row["row"]]}),
        ("PATCH", f"sheets/{sheet_id}/metadata", {"request_id": new_id("req"), "expected_digest": row["schema_digest"], "patch": {"title": "거부된 제목"}}),
        ("POST", f"sheets/{sheet_id}/rows/archive", {"request_id": new_id("req"), "expected_schema_digest": row["schema_digest"], "rows": [{"row_id": row_ids[0], "expected_row_digest": row["digest"]}]}),
    ]
    for method, suffix, payload in operations:
        response = api.client.request(method, api.path(suffix), headers=headers, json=payload)
        assert response.status_code == status, response.text
    assert api.get(f"sheets/{sheet_id}/rows/{row_ids[0]}")["row"] == row["row"]


def test_sheet_direct_row_and_query_remain_project_scoped(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, _, row_ids = create_sheet(api)
    other_sheet, _, _ = create_sheet(api)
    wrong_sheet = api.client.get(api.path(f"sheets/{other_sheet}/rows/{row_ids[0]}"), headers=api.headers())
    assert wrong_sheet.status_code == 404
    created = api.client.post("/api/v1/projects", headers=api.headers(), json={
        "name": "다른 시트 프로젝트", "parent_path": str(api.settings.default_parent), "folder_name": "other-sheets",
    })
    assert created.status_code == 201, created.text
    prefix = f"/api/v1/projects/{created.json()['id']}"
    assert api.client.get(f"{prefix}/sheets/{sheet_id}/schema", headers=api.headers()).status_code == 404
    assert api.client.get(f"{prefix}/sheets/{sheet_id}/rows/{row_ids[0]}", headers=api.headers()).status_code == 404
    assert api.client.post(f"{prefix}/sheets/{sheet_id}/query", headers=api.headers(), json={}).status_code == 404
    assert api.client.post(api.path(f"sheets/{sheet_id}/query"), json={}).status_code == 401


def test_sheet_formula_display_is_derived_and_formula_column_patch_is_rejected(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    payload, columns = sheet_input(api)
    sheet_id = payload["schema"]["id"]
    formula_id, error_id = api.ids("col", "col")
    payload["schema"]["columns"] += [
        {"id": formula_id, "label": "계산 체력", "kind": "formula", "description": "읽기 전용",
         "nullable": True, "editable": False,
         "formula": {"op": "add", "args": [{"op": "column", "column_id": columns["hp"]}, {"op": "literal", "value": 1}]}},
        {"id": error_id, "label": "0 나눔", "kind": "formula", "description": "명시 오류",
         "nullable": True, "editable": False,
         "formula": {"op": "divide", "args": [{"op": "literal", "value": 1}, {"op": "literal", "value": 0}]}},
    ]
    created = api.post("sheets", payload)
    assert created.status_code == 200, created.text
    row_id = api.ids("row")[0]
    values = {columns["code"]: "001", columns["name"]: "계산 원본", columns["hp"]: 60,
              columns["decimal"]: "2.00", columns["boss"]: False, columns["grade"]: "common",
              columns["note"]: None, columns["ref"]: None, columns["asset"]: None}
    inserted = api.post(f"sheets/{sheet_id}/rows", {
        "request_id": new_id("req"), "expected_schema_digest": api.get(f"sheets/{sheet_id}/schema")["digest"],
        "rows": [{"row_id": row_id, "status": "draft", "values": values}],
    })
    assert inserted.status_code == 200, inserted.text
    direct = api.get(f"sheets/{sheet_id}/rows/{row_id}")
    assert formula_id not in direct["row"]["values"] and error_id not in direct["row"]["values"]
    # Arithmetic results use exact canonical decimal strings; source integers stay integers.
    assert direct["display"]["values"][formula_id] == "61"
    assert error_id in direct["display"]["errors"] and error_id not in direct["display"]["values"]
    refused = patch_cell(api, sheet_id, row_id, formula_id, 100)
    assert refused.status_code == 409, refused.text
    assert api.get(f"sheets/{sheet_id}/rows/{row_id}")["row"]["values"] == values


def test_sheet_creation_rejects_unissued_ids_unsafe_module_and_wrong_request_kind(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    payload, _ = sheet_input(api)
    unissued = copy.deepcopy(payload)
    unissued["schema"]["columns"][0]["id"] = new_id("col")
    rejected = api.post("sheets", unissued)
    assert rejected.status_code == 422, rejected.text
    unsafe = copy.deepcopy(payload)
    unsafe["schema"]["module"] = "../outside"
    assert api.post("sheets", unsafe).status_code == 422
    assert api.post("sheets", {**payload, "request_id": new_id("doc")}).status_code == 422
    assert api.get("resources?kind=sheet")["items"] == []
