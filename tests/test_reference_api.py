"""Reference query HTTP boundary over real temporary Git projects (G8, Q1~Q8, A1~A2)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
import yaml

from document_files import document_files
from gdp.contracts import json_digest, new_id
from test_asset_api import media_api as media_api
from test_asset_api import upload
from test_project_api import project_api as project_api
from test_sheet_api import create_sheet
from test_view_api import create_view
from test_workspace_api import WorkspaceAPI, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration


def query(api: WorkspaceAPI, target: dict[str, Any], **options: Any) -> dict[str, Any]:
    response = api.post("references/query", {"target": target, **options})
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    assert response.headers["etag"] == '"' + json_digest(result) + '"'
    assert result["returned_count"] == len(result["items"]) <= result["total_count"]
    return result


def create_doc(api: WorkspaceAPI, blocks: list[dict[str, Any]], *, status: str = "draft",
               title: str = "참조 문서") -> str:
    document_id = api.ids("doc")[0]
    response = api.post("documents", {"request_id": new_id("req"), "metadata": {
        "format_version": 1, "id": document_id, "title": title, "module": "combat", "status": status,
        "summary": "참조 요약", "tags": [], "aliases": [], "related_ids": [],
    }, "blocks": blocks})
    assert response.status_code == 200, response.text
    return document_id


def text_block(api: WorkspaceAPI, body: str) -> dict[str, Any]:
    return {"id": api.ids("blk")[0], "kind": "gd-block", "body": body}


def write_doc(api: WorkspaceAPI, document_id: str, body: str, *, related: list[str]) -> None:
    raw = {"format_version": 1, "id": document_id, "title": "직접 쓴 문서", "module": "combat", "status": "draft",
           "summary": "외부 원본", "tags": [], "aliases": [], "related_ids": related}
    path = next(iter(document_files(api.repo, document_id)), api.repo / "docs/combat" / f"{document_id}.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + yaml.safe_dump(raw, allow_unicode=True, sort_keys=False) + "---\n" + body,
                    encoding="utf-8")


def originals(api: WorkspaceAPI) -> dict[str, bytes]:
    return {path.relative_to(api.repo).as_posix(): path.read_bytes()
            for directory in ("docs", "sheets", "assets", "views", "captures") if (api.repo / directory).exists()
            for path in (api.repo / directory).rglob("*") if path.is_file()}


def locations(result: dict[str, Any]) -> set[tuple[str, str, str | None, str | None, str | None]]:
    return {(item["kind"], item["source"]["resource_id"], item["source"]["block_id"], item["source"]["row_id"],
             item["source"]["column_id"]) for item in result["items"]}


def test_g8_media_incoming_matches_existing_asset_view_usage(media_api: WorkspaceAPI) -> None:
    api = media_api
    asset_id = upload(api)
    first, second = api.ids("blk", "blk")
    document_id = create_doc(api, [
        {"id": first, "kind": "gd-media", "attrs": {"asset": asset_id}, "body": "첫 사용\n"},
        {"id": second, "kind": "gd-media", "attrs": {"asset": asset_id}, "body": "둘째 사용\n"},
    ])
    sheet_id, columns, row_ids = create_sheet(api)
    for row_id in row_ids:
        current = api.get(f"sheets/{sheet_id}/rows/{row_id}")
        response = api.client.patch(api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(), json={
            "request_id": new_id("req"), "expected_schema_digest": current["schema_digest"],
            "cells": [{"row_id": row_id, "column_id": columns["asset"], "expected_row_digest": current["digest"],
                       "value": asset_id}]})
        assert response.status_code == 200, response.text
    view = api.get(f"assets/{asset_id}")
    expected = {(item["resource_id"], item["kind"], item.get("block_id"), item.get("row_id"), item.get("column_id"))
                for item in view["references"]}
    result = query(api, {"target_kind": "asset", "resource_id": asset_id}, kinds=["embed_media", "cell_ref"])
    actual = {(item["source"]["resource_id"], "block" if item["source"]["block_id"] else "row",
               item["source"]["block_id"], item["source"]["row_id"], item["source"]["column_id"])
              for item in result["items"]}
    assert len(expected) == 4 and actual == expected
    assert {item["target_state"] for item in result["items"]} == {"current"}
    assert document_id in {item["source"]["resource_id"] for item in result["items"]}


def test_q1_sheet_contained_includes_row_targets_and_exact_excludes_them(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, row_ids = create_sheet(api)
    doc_id = create_doc(api, [{"id": api.ids("blk")[0], "kind": "gd-sheet", "attrs": {"sheet": sheet_id}, "body": ""}])
    target = {"target_kind": "sheet", "resource_id": sheet_id}
    contained = query(api, target)
    exact = query(api, target, scope="exact")
    row_ref = ("cell_ref", sheet_id, None, row_ids[1], columns["ref"])
    assert row_ref in locations(contained) and row_ref not in locations(exact)
    assert ("embed_sheet", doc_id) in {location[:2] for location in locations(exact)}
    assert contained["total_count"] == exact["total_count"] + 1
    cell = next(item for item in contained["items"] if item["kind"] == "cell_ref")
    assert cell["source"]["digest_scope"] == "row" and cell["source"]["target_kind"] == "cell"
    assert cell["target"]["row_id"] == row_ids[0] and cell["target_state"] == "current"
    assert cell["excerpt"] == "실제 몬스터 시트 · ref"
    assert cell["source_title"].startswith("실제 몬스터 시트 · ")


def test_q2_outgoing_keeps_broken_related_ids_as_missing_with_written_id(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    api.commit_all()
    document_id = api.ids("doc")[0]
    write_doc(api, document_id, f":::gd-block{{#blk_out}}\n[s](gd://sheet/{sheet_id})\n:::\n",
              related=[sheet_id, "doc_vanished"])
    result = query(api, {"target_kind": "doc", "resource_id": document_id}, direction="outgoing")
    by_target = {item["target_id"]: item for item in result["items"]}
    missing = by_target["doc_vanished"]
    assert missing["target"] is None and missing["target_state"] == "missing" and missing["kind"] == "related"
    assert missing["source"] == {"target_kind": "doc", "resource_id": document_id, "block_id": None,
                                 "row_id": None, "column_id": None,
                                 "observed_digest": missing["source"]["observed_digest"], "digest_scope": "resource"}
    assert {(item["kind"], item["target_state"]) for item in result["items"]} == {
        ("related", "missing"), ("related", "current"), ("link", "current")}
    exact = query(api, {"target_kind": "doc", "resource_id": document_id}, direction="outgoing", scope="exact")
    assert {item["kind"] for item in exact["items"]} == {"related"}
    block = query(api, {"target_kind": "block", "resource_id": document_id, "block_id": "blk_out"}, direction="outgoing")
    assert [(item["kind"], item["target_id"]) for item in block["items"]] == [("link", sheet_id)]


def test_q3_archived_sources_are_grouped_and_never_mixed_into_current_only(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    link = f"[시트](gd://sheet/{sheet_id})"
    current = create_doc(api, [text_block(api, link)])
    archived = create_doc(api, [text_block(api, link)], status="archived")
    target = {"target_kind": "sheet", "resource_id": sheet_id}
    first = query(api, target, kinds=["link"])
    assert [item["source"]["resource_id"] for item in first["items"]] == [current, archived]
    assert [item["source_group"] for item in first["items"]] == ["current", "archived"]
    assert (first["total_count"], first["current_count"], first["archived_count"]) == (2, 1, 1)
    only_current = query(api, target, kinds=["link"], archive="current_only")
    assert [item["source"]["resource_id"] for item in only_current["items"]] == [current]
    assert (only_current["total_count"], only_current["current_count"], only_current["archived_count"]) == (1, 1, 1)
    only_archived = query(api, target, kinds=["link"], archive="archived_only")
    assert [item["source_status"] for item in only_archived["items"]] == ["archived"]
    everything = query(api, target, archive="current_only")
    assert everything["counts_by_kind"]["link"] == 1


def test_q4_pages_cover_120_references_without_duplicates_or_gaps(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, row_ids = create_sheet(api)
    new_rows = api.ids(*(["row"] * 119))
    rows = [{"row_id": row_id, "status": "draft", "values": {
        columns["code"]: f"R{index:03d}", columns["name"]: "참조 행", columns["hp"]: 1, columns["decimal"]: None,
        columns["boss"]: False, columns["grade"]: "common", columns["note"]: None, columns["ref"]: row_ids[0],
        columns["asset"]: None}} for index, row_id in enumerate(new_rows)]
    inserted = api.post(f"sheets/{sheet_id}/rows", {
        "request_id": new_id("req"), "expected_schema_digest": api.get(f"sheets/{sheet_id}/schema")["digest"],
        "rows": rows})
    assert inserted.status_code == 200, inserted.text
    target = {"target_kind": "row", "resource_id": sheet_id, "row_id": row_ids[0]}
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        result = query(api, target, limit=50, **({"cursor": cursor} if cursor else {}))
        pages += 1
        assert result["total_count"] == 120 and result["current_count"] == 120
        assert result["counts_by_kind"] == {"cell_ref": 120}
        seen.extend(item["source"]["row_id"] for item in result["items"])
        assert result["has_more"] == (result["next_cursor"] is not None)
        cursor = result["next_cursor"]
        if cursor is None:
            break
    assert pages == 3 and len(seen) == 120 and len(set(seen)) == 120
    assert set(seen) == {row_ids[1], *new_rows}


def test_q5_cursor_is_bound_to_originals_and_conditions(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    for _ in range(3):
        create_doc(api, [text_block(api, f"[s](gd://sheet/{sheet_id})")])
    target = {"target_kind": "sheet", "resource_id": sheet_id}
    first = query(api, target, kinds=["link"], limit=1)
    cursor = first["next_cursor"]
    assert cursor
    other = api.post("references/query", {"target": target, "kinds": ["link"], "limit": 2, "cursor": cursor})
    assert other.status_code == 422 and other.json()["detail"]["code"] == "reference_cursor"
    broken = api.post("references/query", {"target": target, "kinds": ["link"], "limit": 1, "cursor": "not-a-cursor"})
    assert broken.status_code == 422 and broken.json()["detail"]["code"] == "reference_cursor"
    create_doc(api, [text_block(api, "새 원문")])
    stale = api.post("references/query", {"target": target, "kinds": ["link"], "limit": 1, "cursor": cursor})
    assert stale.status_code == 412 and stale.json()["detail"]["code"] == "stale_cursor"


def test_q6_missing_and_foreign_project_targets_have_the_same_404(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    doc_id = create_doc(api, [text_block(api, "원문")])
    missing = api.post("references/query", {"target": {"target_kind": "doc", "resource_id": "doc_not_here"}})
    created = api.client.post("/api/v1/projects", headers=api.headers(), json={
        "name": "다른 참조 공간", "parent_path": str(api.settings.default_parent),
        "folder_name": "other-references"})
    assert created.status_code == 201, created.text
    other = replace(api, project_id=created.json()["id"])
    foreign = other.post("references/query", {"target": {"target_kind": "doc", "resource_id": doc_id}})
    assert missing.status_code == foreign.status_code == 404
    assert missing.json()["detail"]["code"] == foreign.json()["detail"]["code"] == "resource_missing"
    assert missing.json() == foreign.json()
    for target in ({"target_kind": "block", "resource_id": doc_id, "block_id": "blk_not_here"},
                   {"target_kind": "row", "resource_id": "sheet_not_here", "row_id": "row_not_here"},
                   {"target_kind": "sheet", "resource_id": "sheet_not_here"}):
        assert api.post("references/query", {"target": target}).status_code == 404


def test_block_target_follows_its_current_owner_document(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    block = text_block(api, "옮겨진 원문")
    owner = create_doc(api, [block])
    linker = create_doc(api, [text_block(api, f"[b](gd://doc/{owner}#{block['id']})")])
    result = query(api, {"target_kind": "block", "resource_id": "doc_elsewhere", "block_id": block["id"]})
    assert result["target"]["resource_id"] == owner and result["target"]["block_id"] == block["id"]
    assert [(item["source"]["resource_id"], item["target_state"]) for item in result["items"]] == [(linker, "current")]


def test_q7_unparsed_document_is_409_without_partial_results(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    api.commit_all()
    bad = api.repo / "docs/combat/doc_broken.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"---\nformat_version: [\n---\n\xff")
    rejected = api.post("references/query", {"target": {"target_kind": "sheet", "resource_id": sheet_id}})
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"]["code"] == "reference_source_invalid"
    assert "items" not in rejected.json() and "total_count" not in rejected.json()


def test_q8_queries_change_no_original_git_state_search_cache_or_queue(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    (api.repo / "user-note.txt").write_text("사용자 staging은 그대로 둔다.\n", encoding="utf-8")
    git(api.repo, "add", "--", "user-note.txt")
    sheet_id, columns, row_ids = create_sheet(api)
    saved = create_view(api, sheet_id, columns)
    create_doc(api, [{"id": api.ids("blk")[0], "kind": "gd-sheet",
                      "attrs": {"sheet": sheet_id, "view": saved["view"]["id"]}, "body": ""}])
    api.commit_all()
    before = originals(api)
    head = git(api.repo, "rev-parse", "HEAD")
    index = (api.repo / ".git/index").read_bytes()
    status = api.get("git/status")
    cache = api.get("search/status")
    for target, options in (({"target_kind": "sheet", "resource_id": sheet_id}, {}),
                            ({"target_kind": "view", "resource_id": saved["view"]["id"]}, {}),
                            ({"target_kind": "row", "resource_id": sheet_id, "row_id": row_ids[0]}, {"direction": "outgoing"})):
        query(api, target, **options)
    assert originals(api) == before
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index
    after = api.get("git/status")
    assert (after["generation"], after.get("pending_count")) == (status["generation"], status.get("pending_count"))
    assert api.get("search/status") == cache


def test_view_incoming_and_view_of_outgoing(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, _ = create_sheet(api)
    view_id = create_view(api, sheet_id, columns)["view"]["id"]
    doc_id = create_doc(api, [{"id": api.ids("blk")[0], "kind": "gd-sheet",
                               "attrs": {"sheet": sheet_id, "view": view_id}, "body": ""}])
    incoming = query(api, {"target_kind": "view", "resource_id": view_id})
    assert [(item["kind"], item["source"]["resource_id"]) for item in incoming["items"]] == [("embed_view", doc_id)]
    outgoing = query(api, {"target_kind": "view", "resource_id": view_id}, direction="outgoing")
    assert [(item["kind"], item["target_id"], item["source"]["digest_scope"]) for item in outgoing["items"]] == [
        ("view_of", sheet_id, "resource")]
    sheet = query(api, {"target_kind": "sheet", "resource_id": sheet_id}, kinds=["embed_sheet", "view_of"])
    assert sheet["total_count"] == 2 and {item["kind"] for item in sheet["items"]} == {"embed_sheet", "view_of"}
    # counts_by_kind applies only the archive filter, so other kinds stay visible.
    assert sheet["counts_by_kind"] == {"embed_sheet": 1, "cell_ref": 1, "view_of": 1}


@pytest.mark.parametrize("payload", [
    {"target": {"target_kind": "doc", "resource_id": "doc_x"}, "limit": 101},
    {"target": {"target_kind": "doc", "resource_id": "doc_x"}, "kinds": ["link", "link"]},
    {"target": {"target_kind": "doc", "resource_id": "doc_x"}, "path": "docs/x.md"},
    {"target": {"target_kind": "doc", "resource_id": "doc_x", "observed_digest": "0" * 64}},
    {"target": {"target_kind": "block", "resource_id": "doc_x"}},
])
def test_invalid_inputs_are_422(workspace_api: WorkspaceAPI, payload: dict[str, Any]) -> None:
    assert workspace_api.post("references/query", payload).status_code == 422


def test_a2_local_queries_require_the_session_token_and_origin(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    doc_id = create_doc(api, [text_block(api, "원문")])
    body = {"target": {"target_kind": "doc", "resource_id": doc_id}}
    assert api.client.post(api.path("references/query"), json=body).status_code == 401
    foreign = api.client.post(api.path("references/query"), headers={**api.headers(), "Origin": "https://attacker.test"},
                              json=body)
    assert foreign.status_code == 403
    no_key = {key: value for key, value in api.headers().items() if key != "Idempotency-Key"}
    assert api.client.post(api.path("references/query"), headers=no_key, json=body).status_code == 200
