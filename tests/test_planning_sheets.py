"""External AI direct sheet edits and document module moves (ADR 0111 C extension).

``edit_sheet`` saves cell and row edits through the common Mutation Engine planner as ordinary
uncommitted work, like the web grid. ``edit_document``'s ``update_metadata.module`` moves the
document file and keeps its fixed IDs. Real local app, Git originals.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from gdp.codec import parse_document
from gdp.planning import CATALOG, TOOL_INFO, WRITE_TOOLS
from gdp.planning_api import LOCAL_MCP_PATH
from test_planning_documents import call, document_path, error, ok
from test_planning_local import issue, local_api, rpc  # noqa: F401 - local_api is a fixture
from planning_fixture import connect, planning_env
from test_planning_write import key as request_key
from test_workspace_api import WorkspaceAPI, change_set, git

pytestmark = pytest.mark.integration


def key(label: str) -> str:
    return request_key("sheet-" + label)


def head(api: WorkspaceAPI) -> str:
    return git(api.repo, "rev-parse", "HEAD")


def commit_all(api: WorkspaceAPI, message: str = "기준") -> None:
    """The user's commit of every pending file on the changes screen."""
    changes = api.get("git/changes")
    response = api.post("git/commit", {"paths": [item["path"] for item in changes["files"]], "message": message,
                                       "expected_generation": changes["generation"]})
    assert response.status_code == 200, response.text


def rows_on_disk(api: WorkspaceAPI, sheet_id: str) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for path in sorted((api.repo / "sheets" / sheet_id / "rows").glob("*.jsonl")):
        for line in path.read_text().splitlines():
            row = json.loads(line)
            rows[row["row_id"]] = row
    return rows


def sheet_bytes(api: WorkspaceAPI, sheet_id: str) -> dict[str, bytes]:
    return {str(path): path.read_bytes() for path in sorted((api.repo / "sheets" / sheet_id).rglob("*.*"))}


def monsters(api: WorkspaceAPI) -> tuple[str, dict[str, str], list[str]]:
    """A committed sheet with every common column kind and four rows; returns IDs."""
    sheet_id, name, hp, rate, boss, grade, parent, power, *rows = api.ids(
        "sheet", "col", "col", "col", "col", "col", "col", "col", "row", "row", "row", "row")
    columns = {"name": name, "hp": hp, "rate": rate, "boss": boss, "grade": grade, "parent": parent, "power": power}

    def column(column_id: str, label: str, kind: str, *, nullable: bool = False, **extra: Any) -> dict[str, Any]:
        return {"id": column_id, "label": label, "kind": kind, "description": label, "nullable": nullable,
                "editable": kind != "formula", **extra}

    api.apply(change_set({"op": "create_sheet", "schema": {
        "format_version": 1, "id": sheet_id, "title": "몬스터", "module": "combat", "status": "draft",
        "description": "AI 편집 시험", "tags": [], "aliases": [], "related_ids": [], "columns": [
            column(name, "이름", "text"), column(hp, "체력", "integer", constraints={"minimum": 0}),
            column(rate, "드롭률", "decimal", nullable=True, constraints={"scale": 2, "rounding": "half_even"}),
            column(boss, "보스", "boolean"),
            column(grade, "등급", "enum", constraints={"enum_values": ["common", "rare"]}),
            column(parent, "상위 몬스터", "ref", nullable=True, constraints={"ref_kind": "row"}),
            column(power, "전투력", "formula", nullable=True, formula={"op": "literal", "value": 1}),
        ]}}))
    schema_digest = api.get(f"sheets/{sheet_id}/schema")["digest"]
    api.apply(change_set({"op": "insert_rows", "sheet_id": sheet_id, "expected_schema_digest": schema_digest, "rows": [
        {"row_id": row_id, "status": "draft", "values": {
            name: label, hp: value, rate: None, boss: False, grade: "common", parent: None}}
        for row_id, label, value in zip(rows, ["슬라임", "고블린", "늑대", "유령"], [10, 20, 30, 40], strict=True)]}))
    commit_all(api)
    return sheet_id, columns, rows


def read_sheet(api: WorkspaceAPI, token: str, sheet_id: str, rows: list[str]) -> tuple[str, dict[str, str]]:
    read = ok(api, token, "read_source", targets=[{"resource_id": sheet_id},
                                                    *({"resource_id": sheet_id, "row_id": row} for row in rows)])
    schema, *row_sources = read["sources"]
    assert schema["reference"]["kind"] == "schema"
    return schema["reference"]["digest"], {item["reference"]["row_id"]: item["reference"]["digest"]
                                           for item in row_sources}


def test_edit_sheet_sets_typed_cells_and_inserts_deletes_and_archives_rows_in_one_uncommitted_save(
    local_api: WorkspaceAPI,  # noqa: F811
) -> None:
    api = local_api
    token = issue(api, "write")["token"]
    sheet_id, col, (first, second, third, fourth) = monsters(api)
    before_head = head(api)
    schema_digest, digests = read_sheet(api, token, sheet_id, [first, third, fourth])
    operations: list[dict[str, Any]] = [
        {"op": "set_cells", "cells": [
            {"row_id": first, "column_id": col["hp"], "value": 150},
            {"row_id": first, "column_id": col["rate"], "value": "0.5"},
            {"row_id": first, "column_id": col["boss"], "value": True},
            {"row_id": first, "column_id": col["grade"], "value": "rare"},
            {"row_id": first, "column_id": col["name"], "value": "007 슬라임"}]},
        {"op": "insert_rows", "rows": [{col["name"]: "새 몬스터", col["hp"]: 5, col["boss"]: False,
                                         col["grade"]: "common", col["rate"]: 1}]},
        {"op": "delete_rows", "row_ids": [third]},
        {"op": "archive_rows", "row_ids": [fourth]},
    ]
    edited = ok(api, token, "edit_sheet", request_key=key("edit"), sheet_id=sheet_id,
                expected_schema_digest=schema_digest, expected_row_digests=digests, operations=operations)
    assert (edited["saved"], edited["committed"], edited["synced"], edited["replayed"]) == (True, False, False, False)
    assert edited["link"].endswith(f"/p/{api.project_id}/sheets/{sheet_id}")
    assert edited["schema_digest"] == edited["previous_schema_digest"] == schema_digest
    [new] = edited["inserted_row_ids"]
    assert new.startswith("row_") and new not in {first, second, third, fourth}
    assert edited["deleted_row_ids"] == [third] and (edited["rows_complete"], edited["rows_omitted"]) == (True, 0)
    assert [item["row_id"] for item in edited["rows"]] == [first, new, fourth]
    assert all(path.startswith(f"sheets/{sheet_id}/rows/") for path in edited["changed_paths"])

    saved = rows_on_disk(api, sheet_id)
    assert saved[first]["values"] == {col["name"]: "007 슬라임", col["hp"]: 150, col["rate"]: "0.50",
                                      col["boss"]: True, col["grade"]: "rare", col["parent"]: None}
    assert saved[new] == {"row_id": new, "status": "draft", "values": {
        col["name"]: "새 몬스터", col["hp"]: 5, col["rate"]: "1.00", col["boss"]: False, col["grade"]: "common",
        col["parent"]: None}}
    assert third not in saved and saved[fourth]["status"] == "archived" and saved[second]["values"][col["hp"]] == 20
    # The returned digests are what read_source now observes.
    _, current = read_sheet(api, token, sheet_id, [first, new, fourth])
    assert {item["row_id"]: item["digest"] for item in edited["rows"]} == current

    # Saved, not committed: the changes screen and the shared read list the shards.
    assert head(api) == before_head and api.get("git/status")["pending_count"] == 1
    listed = ok(api, token, "list_working_changes")
    assert sorted(item["path"] for item in listed["files"]) == sorted(edited["changed_paths"])
    assert {item["change"] for item in listed["files"]} <= {"modified", "added", "deleted"}

    # The same key and input is a retry: the same result, applied once.
    on_disk = sheet_bytes(api, sheet_id)
    retried = ok(api, token, "edit_sheet", request_key=key("edit"), sheet_id=sheet_id,
                 expected_schema_digest=schema_digest, expected_row_digests=digests, operations=operations)
    assert retried["replayed"] is True
    assert {k: v for k, v in retried.items() if k != "replayed"} == {k: v for k, v in edited.items() if k != "replayed"}
    assert sheet_bytes(api, sheet_id) == on_disk and api.get("git/status")["pending_count"] == 1
    conflict = error(api, token, "edit_sheet", request_key=key("edit"), sheet_id=sheet_id,
                     expected_schema_digest=schema_digest, expected_row_digests=digests,
                     operations=[{"op": "archive_rows", "row_ids": [first]}])
    assert (conflict["code"], conflict["status"]) == ("idempotency_conflict", 409)

    # The old row digest is stale now: the AI must read again. Nothing is written.
    stale = error(api, token, "edit_sheet", request_key=key("stale"), sheet_id=sheet_id,
                  expected_schema_digest=schema_digest, expected_row_digests={first: digests[first]},
                  operations=[{"op": "set_cells", "cells": [{"row_id": first, "column_id": col["hp"], "value": 1}]}])
    assert (stale["code"], stale["status"]) == ("stale_digest", 412)
    stale_schema = error(api, token, "edit_sheet", request_key=key("stale-schema"), sheet_id=sheet_id,
                         expected_schema_digest="0" * 64, operations=[{"op": "insert_rows", "rows": [{}]}])
    assert (stale_schema["code"], stale_schema["status"]) == ("stale_digest", 412)
    assert sheet_bytes(api, sheet_id) == on_disk


def test_edit_sheet_validates_values_like_the_web_and_saves_nothing_on_failure(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    sheet_id, col, (first, *_) = monsters(api)
    schema_digest, digests = read_sheet(api, token, sheet_id, [first])
    before = sheet_bytes(api, sheet_id)

    def edit(label: str, operations: list[dict[str, Any]], row_digests: dict[str, str] | None = None) -> dict[str, Any]:
        return error(api, token, "edit_sheet", request_key=key(label), sheet_id=sheet_id,
                     expected_schema_digest=schema_digest,
                     expected_row_digests=digests if row_digests is None else row_digests, operations=operations)

    def cell(column: str, value: Any) -> list[dict[str, Any]]:
        # A valid first cell proves the whole call is refused, not just the bad cell.
        return [{"op": "set_cells", "cells": [{"row_id": first, "column_id": col["name"], "value": "바뀌면 안 됨"},
                                              {"row_id": first, "column_id": col[column], "value": value}]}]

    for label, column, value in (("below-min", "hp", -1), ("hp-text", "hp", "10"), ("scale", "rate", "0.123"),
                                 ("rate-text", "rate", "abc"), ("enum", "grade", "legendary"),
                                 ("bool", "boss", "true"), ("null", "hp", None), ("ref-kind", "parent", "doc_x")):
        refused = edit(label, cell(column, value))
        assert (refused["code"], refused["status"]) == ("invalid_cell", 422), label
        assert refused["details"]["column_id"] == col[column] and refused["details"]["row_id"] == first
    formula = edit("formula", cell("power", 3))
    assert (formula["code"], formula["status"], formula["details"]["column_id"]) == ("readonly_column", 409, col["power"])
    unknown = edit("unknown", [{"op": "set_cells", "cells": [{"row_id": first, "column_id": "col_nope", "value": 1}]}])
    assert (unknown["code"], unknown["status"]) == ("column_missing", 404)
    missing_row = edit("missing-row", [{"op": "delete_rows", "row_ids": ["row_nope"]}], {"row_nope": "0" * 64})
    assert (missing_row["code"], missing_row["status"]) == ("target_missing", 404)
    no_digest = edit("no-digest", [{"op": "archive_rows", "row_ids": [first]}], {})
    assert (no_digest["code"], no_digest["status"], no_digest["details"]["row_id"]) == (
        "row_digest_required", 422, first)
    required = edit("required", [{"op": "insert_rows", "rows": [{col["name"]: "보스 없음", col["hp"]: 1}]}])
    assert (required["code"], required["details"]["column_id"], required["details"]["reason"]) == (
        "invalid_cell", col["boss"], "required")
    invalid_cases: list[list[dict[str, Any]]] = [
        [],
        [{"op": "set_cells", "cells": [{"row_id": first, "column_id": col["rate"], "value": 1.5}]}],
        cell("name", "중복"),
        [{"op": "delete_rows", "row_ids": [first]}, {"op": "archive_rows", "row_ids": [first]}],
        [{"op": "set_cells", "cells": [{"row_id": first, "column_id": col["hp"], "value": 1}]},
         {"op": "delete_rows", "row_ids": [first]}],
        [{"op": "rename_column", "column_id": col["hp"]}],
    ]
    for invalid in invalid_cases:
        assert edit("invalid", invalid)["code"] == "invalid_request", invalid
    assert sheet_bytes(api, sheet_id) == before and api.get("git/status")["pending_count"] == 0


def test_edit_sheet_result_stays_within_the_mcp_result_size(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    sheet_id, col, _ = monsters(api)
    schema_digest, _ = read_sheet(api, token, sheet_id, [])
    rows = [{col["name"]: f"몬스터 {number}", col["hp"]: number, col["boss"]: False, col["grade"]: "common"}
            for number in range(200)]
    response = rpc(api, token, "tools/call", name="edit_sheet", arguments={
        "project_id": api.project_id, "request_key": key("many"), "sheet_id": sheet_id,
        "expected_schema_digest": schema_digest, "operations": [{"op": "insert_rows", "rows": rows}]})
    result = response.json()["result"]
    value = result["structuredContent"]
    assert not result["isError"] and len(value["inserted_row_ids"]) == 200
    assert len(json.dumps(value, ensure_ascii=False, separators=(",", ":"))) + len(result["content"][0]["text"]) <= 40_000
    assert value["rows_complete"] is False and value["rows_omitted"] == 200 - len(value["rows"]) > 0
    assert [item["row_id"] for item in value["rows"]] == value["inserted_row_ids"][:len(value["rows"])]
    assert len(rows_on_disk(api, sheet_id)) == 204


def test_delete_rows_refuses_fixed_id_references_left_outside_the_call(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    sheet_id, col, (first, second, third, _) = monsters(api)
    schema_digest, digests = read_sheet(api, token, sheet_id, [first, second, third])
    edited = ok(api, token, "edit_sheet", request_key=key("parent"), sheet_id=sheet_id,
                expected_schema_digest=schema_digest, expected_row_digests={first: digests[first]},
                operations=[{"op": "set_cells", "cells": [{"row_id": first, "column_id": col["parent"],
                                                           "value": second}]}])
    document_id, block_id = api.ids("doc", "blk")
    api.apply(change_set({"op": "create_document", "metadata": {
        "format_version": 1, "id": document_id, "title": "고블린 설명", "module": "combat", "status": "draft",
        "summary": "", "tags": [], "aliases": [], "related_ids": []}, "blocks": [
        {"id": block_id, "kind": "gd-block",
         "body": f"[고블린](/p/{api.project_id}/sheets/{sheet_id}?row={second}) 참고.\n"}]}))
    commit_all(api)
    digests = {**digests, first: edited["rows"][0]["digest"]}
    before = sheet_bytes(api, sheet_id)

    def delete(label: str, operations: list[dict[str, Any]]) -> tuple[dict[str, Any], bool]:
        return call(api, token, "edit_sheet", request_key=key(label), sheet_id=sheet_id,
                    expected_schema_digest=schema_digest, expected_row_digests=digests, operations=operations)

    refused, failed = delete("ref-refused", [{"op": "delete_rows", "row_ids": [second]}])
    detail = refused["error"]
    assert failed and (detail["code"], detail["status"]) == ("row_referenced", 409)
    assert detail["details"]["row_ids"] == [second] and detail["details"]["total"] == 2
    assert {(item["resource_id"], item.get("row_id"), item.get("block_id"), item["kind"])
            for item in detail["details"]["references"]} == {
        (sheet_id, first, None, "cell_ref"), (document_id, None, block_id, "link")}
    # Clearing the cell in the same call leaves the document link: still refused.
    cleared, failed = delete("ref-clear", [
        {"op": "set_cells", "cells": [{"row_id": first, "column_id": col["parent"], "value": None}]},
        {"op": "delete_rows", "row_ids": [second]}])
    assert failed and [item["resource_id"] for item in cleared["error"]["details"]["references"]] == [document_id]
    # A cell written in the same call that points at the deleted row also refuses it.
    pointed, failed = delete("ref-new", [
        {"op": "insert_rows", "rows": [{col["name"]: "새", col["hp"]: 1, col["boss"]: False, col["grade"]: "rare",
                                        col["parent"]: third}]},
        {"op": "delete_rows", "row_ids": [third]}])
    assert failed and pointed["error"]["code"] == "row_referenced"
    [location] = pointed["error"]["details"]["references"]
    assert (location["resource_id"], location["column_id"], location["target_row_id"]) == (
        sheet_id, col["parent"], third)
    assert sheet_bytes(api, sheet_id) == before and api.get("git/status")["pending_count"] == 0
    # Archiving keeps the row and its ID, so references do not block it.
    archived, failed = delete("ref-archive", [{"op": "archive_rows", "row_ids": [second]}])
    assert not failed and rows_on_disk(api, sheet_id)[second]["status"] == "archived", archived

    # Once the document no longer links, deleting with the same-call cell change is allowed.
    read = ok(api, token, "read_source", targets=[{"resource_id": document_id}])
    ok(api, token, "edit_document", request_key=key("unlink"), document_id=document_id,
       expected_digest=read["sources"][0]["reference"]["digest"],
       operations=[{"op": "replace_block", "block_id": block_id, "body": "링크 없음"}])
    _, digests = read_sheet(api, token, sheet_id, [first, second])
    allowed, failed = call(api, token, "edit_sheet", request_key=key("ref-allowed"), sheet_id=sheet_id,
                           expected_schema_digest=schema_digest, expected_row_digests=digests, operations=[
                               {"op": "set_cells", "cells": [{"row_id": first, "column_id": col["parent"],
                                                              "value": None}]},
                               {"op": "delete_rows", "row_ids": [second]}])
    assert not failed, allowed
    assert second not in rows_on_disk(api, sheet_id) and allowed["deleted_row_ids"] == [second]


def test_edit_sheet_needs_the_write_scope_and_saves_an_uncommitted_row(
    local_api: WorkspaceAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    api = local_api
    reader = issue(api, "read")["token"]
    assert "edit_sheet" not in {tool["name"] for tool in rpc(api, reader, "tools/list").json()["result"]["tools"]}
    assert rpc(api, reader, "tools/call", name="edit_sheet", arguments={
        "project_id": api.project_id, "request_key": key("reader"), "sheet_id": "sheet_x",
        "expected_schema_digest": "0" * 64, "operations": [{"op": "insert_rows", "rows": [{}]}]}).status_code == 403
    writer = issue(api, "write")["token"]
    tools = {tool["name"]: tool for tool in rpc(api, writer, "tools/list").json()["result"]["tools"]}
    assert tools["edit_sheet"]["annotations"] == {"title": "시트 고치기", "readOnlyHint": False,
                                                  "destructiveHint": True, "openWorldHint": False,
                                                  "idempotentHint": True}
    description = tools["edit_sheet"]["description"]
    assert "커밋 전 변경" in description and "변경 사항 화면" in description and "read_source" in description
    assert "edit_sheet" in WRITE_TOOLS and TOOL_INFO["edit_sheet"][1] is False and "edit_sheet" in CATALOG

    (tmp_path / "second").mkdir()
    with planning_env(tmp_path / "second", monkeypatch) as env:
        # A committed sheet that the app did not create.
        shutil.copytree(Path(__file__).parents[1] / "examples/sheets/sheet_monsters", env.repo / "sheets/sheet_monsters")
        git(env.repo, "add", "sheets")
        git(env.repo, "-c", "user.name=Tester", "-c", "user.email=tester@example.test", "commit", "-q", "-m", "시트")
        sheet_head = git(env.repo, "rev-parse", "HEAD")
        access = connect(env.api, "write")

        def tool(name: str, **arguments: Any) -> tuple[dict[str, Any], bool]:
            response = env.client.post(LOCAL_MCP_PATH, headers={"Authorization": f"Bearer {access}"}, json={
                **env.init, "id": 9, "method": "tools/call",
                "params": {"name": name, "arguments": {"project_id": env.project, **arguments}}})
            assert response.status_code == 200, response.text
            result = response.json()["result"]
            return result["structuredContent"], bool(result["isError"])

        read, failed = tool("read_source", targets=[{"resource_id": "sheet_monsters"},
                                                    {"resource_id": "sheet_monsters", "row_id": "row_goblin"}])
        assert not failed, read
        schema_digest, row_digest = (item["reference"]["digest"] for item in read["sources"])
        shard = env.repo / "sheets/sheet_monsters/rows" / next(
            path.name for path in (env.repo / "sheets/sheet_monsters/rows").glob("*.jsonl")
            if "row_goblin" in path.read_text())

        def set_hp(label: str, value: int) -> tuple[dict[str, Any], bool]:
            return tool("edit_sheet", request_key=key(label), sheet_id="sheet_monsters",
                        expected_schema_digest=schema_digest, expected_row_digests={"row_goblin": row_digest},
                        operations=[{"op": "set_cells", "cells": [
                            {"row_id": "row_goblin", "column_id": "col_hp", "value": value},
                            {"row_id": "row_goblin", "column_id": "col_drop_rate", "value": "0.3"}]}])

        assert '"col_hp":120' in shard.read_text()
        edited, failed = set_hp("edited", 130)
        assert not failed and (edited["saved"], edited["committed"]) == (True, False), edited
        assert edited["link"].endswith(f"/p/{env.project}/sheets/sheet_monsters")
        assert '"col_drop_rate":"0.30","col_hp":130' in shard.read_text()
        assert git(env.repo, "rev-parse", "HEAD") == sheet_head
        listed, failed = tool("list_working_changes")
        assert not failed and [item["path"] for item in listed["files"]] == edited["changed_paths"]


def test_module_change_moves_the_file_and_keeps_fixed_ids(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    moved, block, linker, link_block, relative, relative_block = api.ids("doc", "blk", "doc", "blk", "doc", "blk")

    def document(document_id: str, title: str, block_id: str, body: str) -> dict[str, Any]:
        return {"op": "create_document", "metadata": {
            "format_version": 1, "id": document_id, "title": title, "module": "combat", "status": "draft",
            "summary": "", "tags": [], "aliases": [], "related_ids": []},
            "blocks": [{"id": block_id, "kind": "gd-block", "body": body}]}

    api.apply(change_set(
        document(moved, "옮길 문서", block, "보스 규칙.\n"),
        document(linker, "고정 링크 문서", link_block, f"[규칙](/p/{api.project_id}/docs/{moved}?block={block})\n"),
        document(relative, "상대 링크 문서", relative_block, f"[옆 문서](<고정 링크 문서--{linker[4:12]}.md>)\n")))
    commit_all(api)
    old = document_path(api, moved)
    read = ok(api, token, "read_source", targets=[{"resource_id": moved}])
    digest = read["sources"][0]["reference"]["digest"]

    edited = ok(api, token, "edit_document", request_key=key("module"), document_id=moved, expected_digest=digest,
                operations=[{"op": "update_metadata", "module": "exploration", "title": "옮긴 문서"}])
    new = document_path(api, moved)
    before_path = f"docs/combat/옮길 문서--{moved[4:12]}.md"
    after_path = f"docs/exploration/옮긴 문서--{moved[4:12]}.md"
    assert old == api.repo / before_path and new == api.repo / after_path
    assert not old.exists() and edited["metadata_updated"] is True
    assert sorted(edited["changed_paths"]) == sorted([before_path, after_path])
    parsed = parse_document(new.read_bytes())
    assert parsed.metadata["module"] == "exploration" and parsed.metadata["title"] == "옮긴 문서"
    assert [item.id for item in parsed.blocks if item.id] == [block] and parsed.digest == edited["digest"]
    # The fixed ID still reads, and the other document's fixed-ID link still finds the block.
    assert ok(api, token, "read_source", targets=[{"resource_id": moved, "block_id": block}])["sources"]
    found = ok(api, token, "find_references", target={"target_kind": "block", "resource_id": moved, "block_id": block})
    assert [item["source"]["resource_id"] for item in found["items"]] == [linker]
    # The move is one save: both paths are pending and must be committed together.
    listed = ok(api, token, "list_working_changes")
    assert {(item["path"], item["change"]) for item in listed["files"]} == {
        (before_path, "deleted"), (after_path, "added")}
    commit_all(api, "문서 이동")
    history = api.get(f"documents/{moved}/history")
    assert history["items"][0]["path_changed"] is True
    assert (history["items"][0]["before_path"], history["items"][0]["after_path"]) == (
        before_path, after_path)

    # A document with relative links, or one another document links to relatively, is not moved.
    for document_id in (relative, linker):
        current = ok(api, token, "read_source", targets=[{"resource_id": document_id}])["sources"][0]
        refused = error(api, token, "edit_document", request_key=key("relative-" + document_id), document_id=document_id,
                        expected_digest=current["reference"]["digest"],
                        operations=[{"op": "update_metadata", "module": "general"}])
        assert (refused["code"], refused["status"]) == ("relative_links", 409)
    assert refused["details"]["linking_document_ids"] == [relative]
    assert document_path(api, linker).parent.name == "combat" and api.get("git/status")["pending_count"] == 0
    invalid = error(api, token, "edit_document", request_key=key("module-bad"), document_id=moved,
                    expected_digest=edited["digest"], operations=[{"op": "update_metadata", "module": "../up"}])
    assert invalid["code"] == "invalid_request"
