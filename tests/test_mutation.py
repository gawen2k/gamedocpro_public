"""Shared mutation semantics over real isolated originals and Git repositories."""

from __future__ import annotations

from git_commit_helpers import commit_pending
import copy
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from gdp.contracts import ChangeSet, json_digest, new_id, row_shard
from gdp.document_names import document_filename
from gdp.git_snapshot import GitAuthor
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_codec import pretty_json
from gdp.storage import WorkspaceStorage

pytestmark = pytest.mark.integration
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *arguments],
        cwd=repo,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def changes(
    *operations: dict[str, Any], read_set: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "format_version": 1,
        "change_set_id": new_id("changeset"),
        "request_id": new_id("req"),
        "summary": "실제 원본 변경 검사",
        "reason": None,
        "read_set": read_set or [],
        "operations": list(operations),
        "warnings": [],
    }


LEGACY_CAPTURE = "captures/2026-09/capture_example.json"


@pytest.fixture
def engine(tmp_path: Path) -> MutationEngine:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "docs/exploration").mkdir(parents=True)
    source = (EXAMPLES / "documents/reference.md").read_bytes()
    (repo / "docs/exploration/doc_example.md").write_bytes(source)
    secondary = source.replace(b"doc_example", b"doc_secondary").split(b":::gd-block", 1)[0]
    secondary += b":::gd-block{#blk_secondary}\nSecondary original\n:::\n"
    (repo / "docs/exploration/doc_secondary.md").write_bytes(secondary)
    for directory in ("sheets", "assets"):
        shutil.copytree(EXAMPLES / directory, repo / directory)
    # A planning record left from before ADR 0111: committed, never read.
    (repo / LEGACY_CAPTURE).parent.mkdir(parents=True)
    (repo / LEGACY_CAPTURE).write_bytes(pretty_json({
        "attachment_ids": ["asset_reference"], "created_at": "2026-09-21T00:00:00Z", "format_version": 1,
        "id": "capture_example", "project_id": "project_example", "selection": {"resource_id": "doc_example"},
        "status": "saved", "text": "숲 입구 분위기의 자리표시자입니다.\n  아직 확정한 기획은 아니에요."}))
    asset = json.loads((repo / "assets/meta/asset_reference.json").read_bytes())
    asset["id"] = "asset_alternate"
    (repo / "assets/meta/asset_alternate.json").write_bytes(pretty_json(asset))
    (repo / "views").mkdir()
    (repo / "views/view_monsters.json").write_bytes(
        pretty_json(
            {
                "id": "view_monsters",
                "sheet_id": "sheet_monsters",
                "title": "일반 몬스터",
                "filter": None,
                "sort": [],
                "visible_columns": ["col_name", "col_hp"],
            }
        )
    )
    (repo / "settings").mkdir()
    (repo / "settings/settings_combat.json").write_bytes(
        pretty_json(
            {
                "id": "settings_combat",
                "format_version": 1,
                "combat": {"max_level": 10, "note": "initial"},
                "security": {"token": "fixture"},
            }
        )
    )
    git(repo, "init", "-q", "-b", "design")
    git(repo, "config", "user.name", "Fixture User")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "add", "docs", "sheets", "assets", "captures", "views", "settings")
    git(repo, "commit", "-qm", "Initial originals")
    return MutationEngine(
        WorkspaceStorage(
            repo, tmp_path / "state", author=GitAuthor("Fixture User", "fixture@example.invalid")
        )
    )


def test_resource_listing_projects_metadata_without_rows_columns_or_asset_blobs(
    engine: MutationEngine,
) -> None:
    listed = engine.resources()
    assert [item["id"] for item in listed["items"]] == [
        "asset_alternate", "asset_reference", "doc_example", "doc_secondary", "sheet_monsters"
    ]
    assert listed["total"] == 5
    assert all("source" not in item and "blob" not in item for item in listed["items"])
    asset_page = engine.resources(kind="asset", limit=1)
    assert asset_page["total"] == 2
    asset = asset_page["items"][0]
    assert asset["summary"] == "사용자 설명: 숲 입구 분위기의 자리표시자. 픽셀 의미 분석 없음."
    assert asset["aliases"] == [] and asset["related_ids"] == []
    assert engine.resources(kind="doc", module="exploration", status="draft")["total"] == 2
    first = engine.resources(limit=1)
    second = engine.resources(limit=1, offset=1, expected_digest=first["digest"])
    assert second["digest"] == first["digest"]
    with pytest.raises(ProjectError) as rejected:
        engine.resources(kind="doc", expected_digest=first["digest"])
    assert rejected.value.status == 412
    assert engine.storage.status()["generation"] == 0
    assert engine.storage.status()["pending_count"] == 0


def test_table_mutation_keeps_escaped_cells_and_all_other_document_bytes(engine: MutationEngine) -> None:
    original = engine.document("doc_example")
    original_block = next(block for block in original["blocks"] if block["id"] == "blk_overview")
    body = "| 이름 | 체력 |\n| --- | --- |\n| 고블린\\|보스 제외 | 120 |\n"
    engine.apply(
        changes({"op": "replace_block", "resource_id": "doc_example", "block_id": "blk_overview",
                 "expected_digest": original_block["digest"], "body": body}),
        idempotency_key="table-direct-mutation-0001",
    )
    saved = engine.document("doc_example")
    assert saved["source"] == original["source"].replace(original_block["body"], body)
    table = next(block for block in saved["blocks"] if block["id"] == "blk_overview")
    assert table["editable"] and table["kind"] == "gd-block"
    updated = body.replace("120", "121")
    engine.apply(
        changes({"op": "replace_block", "resource_id": "doc_example", "block_id": "blk_overview",
                 "expected_digest": table["digest"], "body": updated}),
        idempotency_key="table-direct-mutation-0002",
    )
    assert engine.document("doc_example")["source"] == saved["source"].replace(body, updated)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_metadata_patch_replaces_unindented_sequences_and_keeps_key_comments_and_body_bytes(
    engine: MutationEngine, newline: str,
) -> None:
    path = engine.storage.repo / "docs/exploration/doc_example.md"
    source = path.read_text(encoding="utf-8")
    source = source.replace("tags: [예제, 탐험]\n", "tags: # 태그 설명\n- 예제\n- 탐험\n")
    source = source.replace("aliases: [안개숲]\n", "aliases: # 별칭 설명\n- 안개숲\n")
    source = source.replace(
        "related_ids: [sheet_monsters, asset_reference]\n",
        "related_ids: # 관련 자료\n- sheet_monsters\n- asset_reference\n",
    )
    before = b"\xef\xbb\xbf" + source.replace("\n", newline).encode("utf-8")
    path.write_bytes(before)
    # Establish this source as the connected project's initial Git version.
    # Editing a dirty original before adoption is a separately protected flow.
    git(engine.storage.repo, "add", "--", "docs/exploration/doc_example.md")
    git(engine.storage.repo, "commit", "-qm", "Initial metadata sequence fixture")
    document = engine.document("doc_example")
    patch = {
        "title": "수정한 탐험 규칙", "summary": "첫 줄\n둘째 줄",
        "tags": ["전투"], "aliases": ["별칭 하나", "두 줄\n별칭"],
        "related_ids": ["sheet_monsters"],
    }
    engine.apply(
        changes({"op": "patch_metadata", "resource_id": "doc_example",
                 "expected_digest": document["digest"], "patch": patch}),
        idempotency_key="metadata-unindented-sequences-0001",
    )
    after = path.read_bytes()
    reopened = engine.document("doc_example")
    assert all(reopened["metadata"][key] == value for key, value in patch.items())
    assert after.startswith(b"\xef\xbb\xbf")
    assert after.split(b"---", 2)[2] == before.split(b"---", 2)[2]
    for comment in ("tags: # 태그 설명", "aliases: # 별칭 설명", "related_ids: # 관련 자료"):
        assert (comment + newline).encode("utf-8") in after
    assert ("module: exploration" + newline).encode("utf-8") in after


def cell_change(engine: MutationEngine, value: Any = 121) -> dict[str, Any]:
    schema = engine.sheet_schema("sheet_monsters")
    row = next(
        item
        for item in engine.rows("sheet_monsters")["rows"]
        if item["row"]["row_id"] == "row_goblin"
    )
    return changes(
        {
            "op": "patch_cells",
            "sheet_id": "sheet_monsters",
            "expected_schema_digest": schema["digest"],
            "cells": [
                {
                    "row_id": "row_goblin",
                    "column_id": "col_hp",
                    "value": value,
                    "expected_row_digest": row["digest"],
                }
            ],
        }
    )


def read_resource(engine: MutationEngine, resource_id: str) -> dict[str, Any]:
    return {"resource_id": resource_id, "digest": engine.resource(resource_id)["digest"]}


def row_read(engine: MutationEngine, row_id: str = "row_goblin") -> dict[str, Any]:
    row = next(
        item for item in engine.rows("sheet_monsters")["rows"] if item["row"]["row_id"] == row_id
    )
    return {
        "resource_id": "sheet_monsters",
        "kind": "row",
        "row_id": row_id,
        "digest": row["digest"],
    }


def operation(engine: MutationEngine, name: str) -> dict[str, Any]:
    doc = engine.document("doc_example")
    schema = engine.sheet_schema("sheet_monsters")
    block = next(item for item in doc["blocks"] if item["id"] == "blk_overview")
    if name == "create_document":
        metadata = {**doc["metadata"], "id": "tmp:created", "related_ids": []}
        return changes(
            {
                "op": name,
                "metadata": metadata,
                "blocks": [{"id": "tmp:block", "kind": "gd-block", "body": "새 문서 설명\n"}],
            }
        )
    if name == "replace_block":
        return changes(
            {
                "op": name,
                "resource_id": "doc_example",
                "block_id": "blk_overview",
                "expected_digest": block["digest"],
                "body": "바뀐 규칙\n",
            }
        )
    if name == "insert_block":
        return changes(
            {
                "op": name,
                "resource_id": "doc_example",
                "after_block_id": "blk_overview",
                "expected_digest": doc["digest"],
                "block": {"id": "tmp:inserted", "kind": "gd-block", "body": "삽입 설명\n"},
            }
        )
    if name == "move_blocks":
        return changes(
            {
                "op": name,
                "source_id": "doc_example",
                "target_id": "doc_secondary",
                "block_ids": ["blk_overview"],
                "after_block_id": "blk_secondary",
            },
            read_set=[read_resource(engine, "doc_example"), read_resource(engine, "doc_secondary")],
        )
    if name == "patch_metadata":
        return changes(
            {
                "op": name,
                "resource_id": "doc_example",
                "expected_digest": doc["digest"],
                "patch": {"title": "제목 변경"},
            }
        )
    if name == "archive_resource":
        return changes(
            {
                "op": name,
                "resource_id": "doc_example",
                "expected_digest": doc["digest"],
                "redirect_id": "doc_secondary",
            }
        )
    if name == "create_sheet":
        raw = {
            **schema["schema"],
            "id": "tmp:sheet",
            "related_ids": [],
            "columns": [{**schema["schema"]["columns"][0], "id": "tmp:column"}],
        }
        return changes({"op": name, "schema": raw})
    if name == "insert_rows":
        row = copy.deepcopy(engine.rows("sheet_monsters")["rows"][0]["row"])
        row["row_id"] = "tmp:row"
        return changes(
            {
                "op": name,
                "sheet_id": "sheet_monsters",
                "expected_schema_digest": schema["digest"],
                "rows": [row],
            }
        )
    if name == "patch_cells":
        return cell_change(engine)
    if name == "archive_rows":
        return changes(
            {"op": name, "sheet_id": "sheet_monsters", "row_ids": ["row_goblin"]},
            read_set=[row_read(engine)],
        )
    if name == "update_sheet_schema":
        raw = copy.deepcopy(schema["schema"])
        raw["columns"][0]["label"] = "식별 코드"
        return changes(
            {
                "op": name,
                "sheet_id": "sheet_monsters",
                "expected_digest": schema["digest"],
                "schema": raw,
                "migration": {
                    "description": "표시명만 변경",
                    "column_mapping": {},
                    "affected_row_ids": [],
                },
            }
        )
    if name == "replace_media_reference":
        media = next(item for item in doc["blocks"] if item["id"] == "blk_reference")
        return changes(
            {
                "op": name,
                "asset_id": "asset_alternate",
                "target": {
                    "resource_id": "doc_example",
                    "block_id": "blk_reference",
                    "kind": "block",
                    "digest": media["digest"],
                },
            }
        )
    if name == "set_media_layout":
        media = next(item for item in doc["blocks"] if item["id"] == "blk_reference")
        return changes({"op": name, "resource_id": "doc_example", "block_id": "blk_reference",
                        "expected_digest": media["digest"], "align": "right", "width": "33%"})
    if name == "update_asset_description":
        return changes(
            {
                "op": name,
                "asset_id": "asset_reference",
                "expected_digest": engine.resource("asset_reference")["digest"],
                "description": "사용자가 제공한 새 설명",
                "tags": ["수정"],
                "source_capture_id": "capture_example",
            }
        )
    if name == "upsert_view":
        return changes(
            {
                "op": name,
                "expected_digest": None,
                "view": {
                    "id": "tmp:view",
                    "sheet_id": "sheet_monsters",
                    "title": "체력 순서",
                    "filter": {"op": "eq", "column_id": "col_is_boss", "value": False},
                    "sort": [{"column_id": "col_hp", "direction": "desc"}],
                    "visible_columns": ["col_name", "col_hp"],
                },
            }
        )
    if name == "update_settings":
        return changes(
            {
                "op": name,
                "settings_id": "settings_combat",
                "expected_digest": engine.resource("settings_combat")["digest"],
                "patches": [{"path": "/combat/max_level", "value": 11}],
            }
        )
    raise AssertionError(name)


@pytest.mark.parametrize(
    "name",
    [
        "create_document",
        "replace_block",
        "insert_block",
        "move_blocks",
        "patch_metadata",
        "archive_resource",
        "create_sheet",
        "insert_rows",
        "patch_cells",
        "archive_rows",
        "update_sheet_schema",
        "replace_media_reference",
        "set_media_layout",
        "update_asset_description",
        "upsert_view",
        "update_settings",
    ],
)
def test_all_operations_publish_exact_originals(engine: MutationEngine, name: str) -> None:
    payload = operation(engine, name)
    previous = git(engine.storage.repo, "rev-parse", "HEAD")
    index_before = git(engine.storage.repo, "ls-files", "--stage")
    preview = engine.preview(payload)
    assert preview["changed_paths"]
    assert git(engine.storage.repo, "diff", "HEAD", "--") == ""
    assert git(engine.storage.repo, "ls-files", "--stage") == index_before
    result = engine.apply(payload, idempotency_key="operation-test")
    assert result["saved"] and not result["committed"]
    assert result["changed_paths"] == preview["changed_paths"]
    assert git(engine.storage.repo, "rev-parse", "HEAD") == previous
    assert commit_pending(engine.storage)["pending_count"] == 0
    for path in result["changed_paths"]:
        committed = subprocess.run(
            ["git", "show", f"HEAD:{path}"],
            cwd=engine.storage.repo,
            capture_output=True,
            check=True,
        ).stdout
        assert committed == (engine.storage.repo / path).read_bytes()
    assert git(engine.storage.repo, "ls-files", "--stage") == index_before
    message = git(engine.storage.repo, "log", "-1", "--format=%B")
    assert f"Request-ID: {payload['request_id']}" in message
    repeated = MutationEngine(WorkspaceStorage(engine.storage.repo, engine.storage.state)).apply(
        payload, idempotency_key="operation-test"
    )
    assert repeated["operation_id"] == result["operation_id"]
    assert repeated["committed"]
    assert repeated["id_map"] == preview["id_map"]


def test_one_cell_changes_one_shard_and_preserves_other_bytes(engine: MutationEngine) -> None:
    repo = engine.storage.repo
    originals = {
        file.relative_to(repo).as_posix(): file.read_bytes()
        for file in repo.rglob("*")
        if file.is_file() and ".git" not in file.parts
    }
    payload = cell_change(engine, 140)
    result = engine.apply(payload, idempotency_key="one-cell")
    shard = f"sheets/sheet_monsters/rows/{row_shard('row_goblin')}.jsonl"
    assert result["changed_paths"] == [shard]
    for path, original in originals.items():
        if path != shard:
            assert (repo / path).read_bytes() == original
    assert engine.rows("sheet_monsters")["rows"][0]["row"]["values"]["col_hp"] == 140


def test_noop_preserves_bytes_mtime_generation_and_head(engine: MutationEngine) -> None:
    schema_path = engine.storage.repo / "sheets/sheet_monsters/schema.json"
    row_path = engine.storage.repo / f"sheets/sheet_monsters/rows/{row_shard('row_goblin')}.jsonl"
    before = (schema_path.read_bytes(), row_path.read_bytes(), row_path.stat().st_mtime_ns)
    head = git(engine.storage.repo, "rev-parse", "HEAD")
    result = engine.apply(cell_change(engine, 120), idempotency_key="noop")
    assert result["changed_paths"] == [] and result["generation"] == 0
    assert before == (schema_path.read_bytes(), row_path.read_bytes(), row_path.stat().st_mtime_ns)
    assert git(engine.storage.repo, "rev-parse", "HEAD") == head


def test_stale_row_and_actual_read_set_are_checked_atomically(engine: MutationEngine) -> None:
    original = cell_change(engine, 150)
    engine.apply(cell_change(engine, 130), idempotency_key="first")
    with pytest.raises(ProjectError) as caught:
        engine.apply(original, idempotency_key="stale")
    assert caught.value.status == 412
    payload = cell_change(engine, 140)
    payload["read_set"] = [{"resource_id": "doc_secondary", "digest": "0" * 64}]
    with pytest.raises(ProjectError) as caught:
        engine.apply(payload, idempotency_key="read-stale")
    assert caught.value.status == 412
    assert engine.storage.status()["pending_count"] == 1


def test_idempotency_precedes_stale_validation_and_rejects_reuse(engine: MutationEngine) -> None:
    payload = cell_change(engine, 130)
    first = engine.apply(payload, idempotency_key="retry")
    repeated = engine.apply(payload, idempotency_key="retry")
    assert repeated["operation_id"] == first["operation_id"]
    different = copy.deepcopy(payload)
    different["operations"][0]["cells"][0]["value"] = 131
    with pytest.raises(ProjectError) as caught:
        engine.apply(different, idempotency_key="retry")
    assert caught.value.status == 409


def test_tmp_ids_are_consistent_in_cross_resource_references(engine: MutationEngine) -> None:
    create_sheet = operation(engine, "create_sheet")["operations"][0]
    create_doc = operation(engine, "create_document")["operations"][0]
    create_doc["metadata"]["related_ids"] = ["tmp:sheet"]
    create_doc["blocks"] = [
        {"id": "tmp:embed", "kind": "gd-sheet", "body": "", "attrs": {"sheet": "tmp:sheet"}}
    ]
    schema = create_sheet["schema"]
    insert = {
        "op": "insert_rows",
        "sheet_id": "tmp:sheet",
        "expected_schema_digest": json_digest(schema),
        "rows": [{"row_id": "tmp:newrow", "status": "draft", "values": {"tmp:column": "001"}}],
    }
    payload = changes(create_sheet, create_doc, insert)
    preview = engine.preview(payload)
    assert preview["id_map"] == engine.preview(payload)["id_map"]
    result = engine.apply(payload, idempotency_key="temporary")
    mapping = result["id_map"]
    doc = engine.document(mapping["tmp:created"])
    assert doc["metadata"]["related_ids"] == [mapping["tmp:sheet"]]
    assert mapping["tmp:embed"] in doc["source"]
    assert engine.rows(mapping["tmp:sheet"])["rows"][0]["row"]["values"] == {
        mapping["tmp:column"]: "001"
    }


def test_issued_ids_are_durable_idempotent_and_unknown_ids_rejected(engine: MutationEngine) -> None:
    ids = engine.issue_ids(["doc", "blk"], idempotency_key="ids-request")
    restarted = MutationEngine(WorkspaceStorage(engine.storage.repo, engine.storage.state))
    assert ids == restarted.issue_ids(["doc", "blk"], idempotency_key="ids-request")
    with pytest.raises(ProjectError) as caught:
        restarted.issue_ids(["row"], idempotency_key="ids-request")
    assert caught.value.status == 409
    payload = operation(engine, "create_document")
    payload["operations"][0]["metadata"]["id"] = new_id("doc")
    with pytest.raises(ProjectError, match="발급"):
        engine.preview(payload)
    payload["operations"][0]["metadata"]["id"] = ids[0]
    payload["operations"][0]["blocks"][0]["id"] = ids[1]
    typed = ChangeSet.model_validate(payload)
    assert restarted.apply(typed, idempotency_key="issued-document")["saved"]


def test_legacy_capture_provenance_is_opaque_metadata_and_the_record_stays_unread(engine: MutationEngine) -> None:
    """ADR 0111 D: ``source_capture_id`` no longer needs a readable capture; the old record is left untouched."""
    capture_bytes = (engine.storage.repo / LEGACY_CAPTURE).read_bytes()
    assert "capture_example" not in engine._index().resources
    for label, capture_id in (("kept", "capture_example"), ("missing", "capture_missing")):
        payload = operation(engine, "create_document")
        doc_id, block_id = engine.issue_ids(["doc", "blk"], idempotency_key=f"capture-linked-{label}-ids")
        payload["operations"][0]["metadata"].update(id=doc_id, source_capture_id=capture_id)
        payload["operations"][0]["blocks"][0]["id"] = block_id
        assert engine.preview(payload)["id_map"] == {}
        receipt = engine.apply(payload, idempotency_key=f"capture-linked-{label}-apply")
        document = engine.document(doc_id)
        assert receipt["saved"] and document["metadata"]["source_capture_id"] == capture_id
        changed = changes({"op": "patch_metadata", "resource_id": doc_id,
            "expected_digest": document["digest"], "patch": {"title": "검토 제목"}},
            read_set=[read_resource(engine, doc_id)])
        engine.apply(changed, idempotency_key=f"capture-linked-{label}-title")
        assert engine.document(doc_id)["metadata"]["source_capture_id"] == capture_id
        changed["operations"][0]["patch"] = {"source_capture_id": "capture_other"}
        with pytest.raises(ProjectError):
            engine.preview(changed)
    assert (engine.storage.repo / LEGACY_CAPTURE).read_bytes() == capture_bytes


def test_asset_capture_provenance_can_be_kept_or_cleared_but_not_pointed_elsewhere(engine: MutationEngine) -> None:
    def describe(capture_id: str | None) -> dict[str, Any]:
        return changes({"op": "update_asset_description", "asset_id": "asset_reference",
                        "expected_digest": engine.resource("asset_reference")["digest"],
                        "description": "사용자 설명", "tags": [], "source_capture_id": capture_id})

    with pytest.raises(ProjectError) as caught:
        engine.preview(describe("capture_other"))
    assert caught.value.code == "source_capture_readonly"
    engine.apply(describe("capture_example"), idempotency_key="asset-provenance-kept")
    assert engine._index().get("asset_reference").raw["source_capture_id"] == "capture_example"
    engine.apply(describe(None), idempotency_key="asset-provenance-cleared")
    assert engine._index().get("asset_reference").raw.get("source_capture_id") is None
    with pytest.raises(ProjectError):
        engine.preview(describe("capture_example"))


@pytest.mark.parametrize("source", [b"", b"# indexed ID absent\n", b"---\ninvalid: true\n---\nraw\n"])
def test_create_document_preserves_unindexed_original_at_issued_path(engine: MutationEngine, source: bytes) -> None:
    doc_id, block_id = engine.issue_ids(["doc", "blk"], idempotency_key="occupied-document-ids")
    payload = operation(engine, "create_document")
    metadata = payload["operations"][0]["metadata"]
    metadata["id"] = doc_id
    target = engine.storage.repo / "docs/exploration" / document_filename(doc_id, metadata["title"])
    target.write_bytes(source)
    payload["operations"][0]["blocks"][0]["id"] = block_id
    # The unreadable file keeps its name and bytes; the new document takes a longer ID part.
    engine.apply(payload, idempotency_key="occupied-document-apply")
    assert target.read_bytes() == source
    assert engine._index().get(doc_id, "doc").path == f"docs/exploration/{document_filename(doc_id, metadata['title'], [target.name])}"


@pytest.mark.parametrize("value", [True, 1.25, "140", 100001, -1])
def test_invalid_cells_leave_all_originals_untouched(engine: MutationEngine, value: Any) -> None:
    payload = cell_change(engine, value)
    with pytest.raises(ProjectError):
        engine.apply(payload, idempotency_key="invalid-cell")
    assert git(engine.storage.repo, "status", "--porcelain") == ""


def test_duplicate_targets_and_missing_implicit_read_set_rejected(engine: MutationEngine) -> None:
    payload = cell_change(engine)
    payload["operations"][0]["cells"] *= 2
    with pytest.raises(ProjectError) as caught:
        engine.preview(payload)
    assert caught.value.code == "duplicate_target"
    move = operation(engine, "move_blocks")
    move["read_set"] = []
    with pytest.raises(ProjectError) as caught:
        engine.preview(move)
    assert caught.value.code == "missing_read_set"


def test_text_and_setting_tmp_literals_are_preserved(engine: MutationEngine) -> None:
    payload = cell_change(engine)
    payload["operations"][0]["cells"][0].update(column_id="col_name", value="tmp:literal")
    setting = operation(engine, "update_settings")["operations"][0]
    setting["patches"] = [{"path": "/combat/note", "value": "tmp:literal"}]
    payload["operations"].append(setting)
    engine.apply(payload, idempotency_key="literal")
    row = engine.rows("sheet_monsters")["rows"][0]["row"]
    assert row["values"]["col_name"] == "tmp:literal"
    saved = json.loads((engine.storage.repo / "settings/settings_combat.json").read_bytes())
    assert saved["combat"]["note"] == "tmp:literal"


def test_question_and_security_settings_cannot_write(engine: MutationEngine) -> None:
    with pytest.raises(ProjectError) as caught:
        engine.apply(cell_change(engine), idempotency_key="question", mode="question")
    assert caught.value.status == 403
    payload = operation(engine, "update_settings")
    payload["operations"][0]["patches"] = [{"path": "/security/token", "value": "overwrite"}]
    with pytest.raises(ProjectError) as caught:
        engine.preview(payload)
    assert caught.value.code == "protected_settings"


def test_document_span_edits_preserve_comments_bom_crlf_and_opaque_content(
    engine: MutationEngine,
) -> None:
    path = engine.storage.repo / "docs/exploration/doc_example.md"
    original = path.read_bytes().replace(b"title: ", b"# keep metadata comment\ntitle: ")
    original = b"\xef\xbb\xbf" + original.replace(b"\n", b"\r\n")
    path.write_bytes(original)
    git(engine.storage.repo, "add", "docs/exploration/doc_example.md")
    git(engine.storage.repo, "commit", "-qm", "External original")
    payload = operation(engine, "patch_metadata")
    engine.apply(payload, idempotency_key="metadata-span")
    saved = path.read_bytes()
    assert saved.startswith(b"\xef\xbb\xbf")
    assert b"# keep metadata comment\r\n" in saved
    assert original.split(b"---\r\n", 2)[2] == saved.split(b"---\r\n", 2)[2]
    assert b":::future-callout" in saved


def test_unknown_raw_blocks_and_readonly_columns_are_rejected(engine: MutationEngine) -> None:
    doc = engine.document("doc_example")
    raw = next(item for item in doc["blocks"] if item["id"] == "blk_unknown")
    payload = changes(
        {
            "op": "replace_block",
            "resource_id": "doc_example",
            "block_id": "blk_unknown",
            "expected_digest": raw["digest"],
            "body": "삭제",
        }
    )
    with pytest.raises(ProjectError) as caught:
        engine.preview(payload)
    assert caught.value.code == "readonly_block"
    schema_path = engine.storage.repo / "sheets/sheet_monsters/schema.json"
    schema = json.loads(schema_path.read_bytes())
    next(column for column in schema["columns"] if column["id"] == "col_hp")["editable"] = False
    schema_path.write_bytes(pretty_json(schema))
    payload = cell_change(engine)
    with pytest.raises(ProjectError) as caught:
        engine.preview(payload)
    assert caught.value.code == "readonly_column"


def test_unique_and_reference_constraints_are_real(engine: MutationEngine) -> None:
    path = engine.storage.repo / "sheets/sheet_monsters/schema.json"
    raw = json.loads(path.read_bytes())
    raw["columns"][0]["constraints"] = {"unique": True}
    path.write_bytes(pretty_json(raw))
    insert = operation(engine, "insert_rows")
    with pytest.raises(ProjectError) as caught:
        engine.preview(insert)
    assert caught.value.code == "unique_constraint"
    payload = operation(engine, "create_document")
    payload["operations"][0]["metadata"]["related_ids"] = ["doc_missing"]
    with pytest.raises(ProjectError) as caught:
        engine.preview(payload)
    assert caught.value.code == "resource_missing"


def test_formula_cycles_and_dangling_column_ids_are_rejected(engine: MutationEngine) -> None:
    payload = operation(engine, "create_sheet")
    column = payload["operations"][0]["schema"]["columns"][0]
    column.update(
        kind="formula", editable=False, formula={"op": "column", "column_id": "tmp:column"}
    )
    with pytest.raises(ProjectError) as caught:
        engine.preview(payload)
    assert caught.value.code == "formula_cycle"
    column["formula"]["column_id"] = "col_missing"
    with pytest.raises(ProjectError) as caught:
        engine.preview(payload)
    assert caught.value.code == "formula_reference"


def test_incomplete_asset_does_not_change_reference(engine: MutationEngine) -> None:
    payload = operation(engine, "replace_media_reference")
    asset = json.loads((engine.storage.repo / "assets/meta/asset_alternate.json").read_bytes())
    blob = asset["blob"]
    (
        engine.storage.repo
        / f"assets/blobs/{blob['sha256'][:2]}/{blob['sha256']}.{blob['extension']}"
    ).write_bytes(b"invalid")
    with pytest.raises(ProjectError) as caught:
        engine.preview(payload)
    assert caught.value.code == "attachment_incomplete"


def test_schema_migration_requires_exact_affected_rows(engine: MutationEngine) -> None:
    payload = operation(engine, "update_sheet_schema")
    op = payload["operations"][0]
    op["schema"]["columns"] = op["schema"]["columns"][1:]
    op["migration"]["column_mapping"] = {"col_code": None}
    with pytest.raises(ProjectError) as caught:
        engine.preview(payload)
    assert caught.value.code == "missing_read_set"
    rows = [item["row"]["row_id"] for item in engine.rows("sheet_monsters")["rows"]]
    payload["read_set"] = [row_read(engine, row_id) for row_id in rows]
    op["migration"]["affected_row_ids"] = rows[:-1]
    with pytest.raises(ProjectError) as caught:
        engine.preview(payload)
    assert caught.value.code == "migration_plan"
    op["migration"]["affected_row_ids"] = rows
    engine.apply(payload, idempotency_key="migrate")
    assert all(
        "col_code" not in item["row"]["values"] for item in engine.rows("sheet_monsters")["rows"]
    )


def test_repeated_reads_reuse_codec_cache_and_targeted_setting_skips_other_codecs(
    engine: MutationEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gdp.mutation as mutation
    import gdp.resource_index as resource_index

    engine.document("doc_example")  # one initial scan, then metadata-only fast paths

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unrelated original was reparsed")

    monkeypatch.setattr(resource_index, "parse_document", forbidden)
    monkeypatch.setattr(resource_index, "parse_schema", forbidden)
    monkeypatch.setattr(resource_index, "parse_rows", forbidden)
    monkeypatch.setattr(mutation, "parse_document", forbidden)
    monkeypatch.setattr(mutation, "validate_row", forbidden)
    engine.document("doc_example")
    engine.rows("sheet_monsters")
    payload = changes(
        {
            "op": "update_settings",
            "settings_id": "settings_combat",
            "expected_digest": engine.resource("settings_combat")["digest"],
            "patches": [{"path": "/combat/max_level", "value": 11}],
        }
    )
    engine.apply(payload, idempotency_key="target-cache")
    assert engine.document("doc_example")["metadata"]["id"] == "doc_example"


@pytest.mark.parametrize("target", ["resource", "block", "document", "schema", "rows", "preview"])
def test_warmed_cache_recovers_journal_before_selecting_originals(
    engine: MutationEngine,
    target: str,
) -> None:
    document = engine.document("doc_example")
    schema = engine.sheet_schema("sheet_monsters")
    block = next(item for item in document["blocks"] if item["id"] == "blk_overview")
    payload = cell_change(engine, 135)
    payload["operations"].extend(
        [
            {
                "op": "replace_block",
                "resource_id": "doc_example",
                "block_id": "blk_overview",
                "expected_digest": block["digest"],
                "body": "저널 복구로 발행한 새 원문\n",
            },
            {
                "op": "patch_metadata",
                "resource_id": "sheet_monsters",
                "expected_digest": schema["digest"],
                "patch": {"title": "복구된 시트"},
            },
        ]
    )
    repo = engine.storage.repo
    paths = (
        "docs/exploration/doc_example.md",
        "sheets/sheet_monsters/schema.json",
        f"sheets/sheet_monsters/rows/{row_shard('row_goblin')}.jsonl",
    )
    before = {path: (repo / path).read_bytes() for path in paths}
    # Model the gap after an API's preliminary status call, before the engine's
    # read lock: a different process durably saves intent but publishes no bytes.
    assert engine.storage.status()["generation"] == document["generation"]
    script = """
import json, os, sys
from pathlib import Path
from gdp.mutation import MutationEngine
from gdp.storage import WorkspaceStorage

class JournalOnlyCrashStorage(WorkspaceStorage):
    def _replace_file(self, path, content):
        os._exit(73)

storage = JournalOnlyCrashStorage(Path(sys.argv[1]), Path(sys.argv[2]))
MutationEngine(storage).apply(json.loads(sys.argv[3]), idempotency_key='journal-only-crash')
"""
    child = subprocess.run(
        [sys.executable, "-c", script, str(repo), str(engine.storage.state), json.dumps(payload)],
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert child.returncode == 73, child.stderr.decode()
    journal = json.loads((engine.storage.state / "storage.json").read_bytes())
    assert len(journal["pending"]) == 1 and journal["pending"][0]["saved"] is False
    assert all((repo / path).read_bytes() == value for path, value in before.items())
    cached = engine._cached_index
    assert cached is not None and cached.is_current()

    if target == "resource":
        result = engine.resource("doc_example")
        assert result["digest"] != document["digest"]
    elif target == "block":
        result = engine.resource("blk_overview")
        assert result["digest"] != block["digest"]
    elif target == "document":
        result = engine.document("doc_example")
        assert "저널 복구로 발행한 새 원문\n" in result["source"]
        assert result["digest"] != document["digest"]
    elif target == "schema":
        result = engine.sheet_schema("sheet_monsters")
        assert result["schema"]["title"] == "복구된 시트"
        assert result["digest"] != schema["digest"]
    elif target == "rows":
        result = engine.rows("sheet_monsters")
        selected = next(item for item in result["rows"] if item["row"]["row_id"] == "row_goblin")
        assert selected["row"]["values"]["col_hp"] == 135
    else:
        stale = changes({**payload["operations"][1], "body": "복구 전 digest의 새 변경\n"})
        with pytest.raises(ProjectError) as caught:
            engine.preview(stale)
        assert caught.value.status == 412
        result = engine.storage.status()
    assert result["generation"] == document["generation"] + 1
    assert engine.storage.status()["pending_count"] == 1
    assert all((repo / path).read_bytes() != value for path, value in before.items())


def test_external_changed_doc_refreshes_only_that_codec(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gdp.resource_index as module

    before = engine.document("doc_example")
    source = engine.storage.repo / "docs/exploration/doc_example.md"
    source.write_bytes(source.read_bytes().replace("안개숲 탐험".encode(), "외부 제목".encode(), 1))
    calls: list[bytes] = []
    original = module.parse_document

    def tracked(value: bytes, **kwargs: Any) -> Any:
        calls.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(module, "parse_document", tracked)
    after = engine.document("doc_example")
    assert len(calls) == 1
    assert after["digest"] != before["digest"] and "외부 제목" in after["metadata"]["title"]


def test_schema_read_never_substitutes_for_row_read(engine: MutationEngine) -> None:
    archive = changes(
        {"op": "archive_rows", "sheet_id": "sheet_monsters", "row_ids": ["row_goblin"]},
        read_set=[read_resource(engine, "sheet_monsters")],
    )
    engine.apply(cell_change(engine, 135), idempotency_key="newer-row")
    with pytest.raises(ProjectError) as caught:
        engine.apply(archive, idempotency_key="archive-unread-row")
    assert caught.value.code == "missing_read_set"
    row = engine.rows("sheet_monsters")["rows"][0]["row"]
    assert row["status"] == "draft" and row["values"]["col_hp"] == 135


@pytest.mark.parametrize("dependency", ["formula", "view"])
def test_schema_dependencies_guard_cached_formula_graph_and_views(
    engine: MutationEngine,
    monkeypatch: pytest.MonkeyPatch,
    dependency: str,
) -> None:
    if dependency == "formula":
        create = operation(engine, "create_sheet")
        result = engine.apply(create, idempotency_key="formula-dependency-sheet")
        sheet_id = result["id_map"]["tmp:sheet"]
        dependency_path = f"sheets/{sheet_id}/schema.json"
    else:
        dependency_path = "views/view_monsters.json"
    payload = operation(engine, "update_sheet_schema")
    target_path = engine.storage.repo / "sheets/sheet_monsters/schema.json"
    original = target_path.read_bytes()
    save = engine.storage.save

    def race(files: Any, expected: Any, **kwargs: Any) -> Any:
        assert dependency_path in expected
        path = engine.storage.repo / dependency_path
        raw = json.loads(path.read_bytes())
        raw["title"] = "외부에서 바뀐 의존 자료"
        path.write_bytes(pretty_json(raw))
        return save(files, expected, **kwargs)

    monkeypatch.setattr(engine.storage, "save", race)
    with pytest.raises(ProjectError) as caught:
        engine.apply(payload, idempotency_key="schema-dependency-race")
    assert caught.value.status in {409, 412}
    assert target_path.read_bytes() == original


def test_cached_asset_hash_still_guards_blob_at_publication(
    engine: MutationEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = operation(engine, "replace_media_reference")
    engine.preview(payload)  # blob hash is cached
    index = engine._cached_index
    assert index is not None and "asset_alternate" in index.verified_assets
    asset = index.resources["asset_alternate"].raw["blob"]
    blob_path = f"assets/blobs/{asset['sha256'][:2]}/{asset['sha256']}.{asset['extension']}"
    doc_path = engine.storage.repo / "docs/exploration/doc_example.md"
    original_doc = doc_path.read_bytes()
    save = engine.storage.save

    def race(files: Any, expected: Any, **kwargs: Any) -> Any:
        assert blob_path in expected
        (engine.storage.repo / blob_path).write_bytes(b"changed after planning")
        return save(files, expected, **kwargs)

    monkeypatch.setattr(engine.storage, "save", race)
    with pytest.raises(ProjectError) as caught:
        engine.apply(payload, idempotency_key="asset-race")
    assert caught.value.status in {409, 412}
    assert doc_path.read_bytes() == original_doc


def test_invalid_last_cell_in_thousand_cell_batch_leaves_every_shard_unchanged(
    engine: MutationEngine,
) -> None:
    schema = engine.sheet_schema("sheet_monsters")
    ids = engine.issue_ids(["row"] * 1000)
    template = engine.rows("sheet_monsters")["rows"][0]["row"]
    rows = [{**copy.deepcopy(template), "row_id": row_id} for row_id in ids]
    engine.apply(
        changes(
            {
                "op": "insert_rows",
                "sheet_id": "sheet_monsters",
                "expected_schema_digest": schema["digest"],
                "rows": rows,
            }
        ),
        idempotency_key="bulk-rows",
    )
    originals = {
        path: path.read_bytes()
        for path in (engine.storage.repo / "sheets/sheet_monsters/rows").glob("*.jsonl")
    }
    digests = {
        item["row"]["row_id"]: item["digest"]
        for item in engine.rows("sheet_monsters", limit=10000)["rows"]
    }
    cells = [
        {
            "row_id": row_id,
            "column_id": "col_hp",
            "value": 150,
            "expected_row_digest": digests[row_id],
        }
        for row_id in ids
    ]
    cells[-1]["value"] = 100001
    payload = changes(
        {
            "op": "patch_cells",
            "sheet_id": "sheet_monsters",
            "expected_schema_digest": schema["digest"],
            "cells": cells,
        }
    )
    with pytest.raises(ProjectError):
        engine.apply(payload, idempotency_key="invalid-bulk")
    assert all(path.read_bytes() == original for path, original in originals.items())
    assert engine.storage.status()["pending_count"] == 1
    assert all(
        item["row"]["values"]["col_hp"] == 120
        for item in engine.rows("sheet_monsters", limit=10000)["rows"]
        if item["row"]["row_id"] in ids
    )
    cells[-1]["value"] = 150
    saved = engine.apply(payload, idempotency_key="valid-bulk")
    assert saved["saved"] and saved["generation"] == 2
    assert set(saved["changed_paths"]) == {
        f"sheets/sheet_monsters/rows/{row_shard(row_id)}.jsonl" for row_id in ids
    }
    assert all(
        item["row"]["values"]["col_hp"] == 150
        for item in engine.rows("sheet_monsters", limit=10000)["rows"]
        if item["row"]["row_id"] in ids
    )
