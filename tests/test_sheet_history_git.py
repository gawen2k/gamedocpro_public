"""Historical schema/shard proofs against real isolated Git repositories."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

import gdp.sheet_history_git as sheet_module
from gdp.contracts import row_shard
from gdp.project_config import ProjectError
from gdp.sheet_codec import pretty_json, serialize_rows
from gdp.sheet_history_git import SheetHistoryGitReader
from gdp.storage import WorkspaceStorage
from test_sheet_codec import row, schema_data

pytestmark = pytest.mark.integration


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    result = subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}", *args], cwd=repo,
        env=WorkspaceStorage._git_environment(), input=data, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    return result.stdout


def commit(repo: Path, paths: list[str], message: str = "Sheet fixture change") -> str:
    if paths:
        git(repo, "add", "--", *paths)
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").decode().strip()


def write_sheet(repo: Path, schema: dict[str, Any], rows: list[dict[str, Any]], *, raw_schema: bytes | None = None) -> None:
    root = repo / "sheets" / schema["id"]
    (root / "rows").mkdir(parents=True, exist_ok=True)
    (root / "schema.json").write_bytes(pretty_json(schema) if raw_schema is None else raw_schema)
    for path in (root / "rows").glob("*.jsonl"):
        path.unlink()
    shards: dict[str, dict[str, dict[str, Any]]] = {}
    for value in rows:
        shards.setdefault(row_shard(value["row_id"]), {})[value["row_id"]] = value
    for shard, values in shards.items():
        source = serialize_rows(values)
        assert source is not None
        (root / "rows" / f"{shard}.jsonl").write_bytes(source)


def init_storage(tmp_path: Path, *, sha256: bool = False, populated: bool = True) -> WorkspaceStorage:
    repo = tmp_path / "repo"
    repo.mkdir()
    args = ["init", "--initial-branch=work/sheet-history", "--template="]
    if sha256:
        args.append("--object-format=sha256")
    git(repo, *args)
    git(repo, "config", "user.name", "Sheet History Fixture")
    git(repo, "config", "user.email", "history@example.invalid")
    if populated:
        write_sheet(repo, schema_data(), [row(), row("row_other")])
        commit(repo, ["sheets"], "최초 시트 원문\n\nReason: 타입과 ID 보존")
    return WorkspaceStorage(repo, tmp_path / "state")


@pytest.fixture
def workspace(tmp_path: Path) -> WorkspaceStorage:
    return init_storage(tmp_path)


def head(storage: WorkspaceStorage) -> str:
    return git(storage.repo, "rev-parse", "HEAD").decode().strip()


def detail(storage: WorkspaceStorage, oid: str | None = None, parent: str | None = None) -> dict[str, Any]:
    current = head(storage)
    return SheetHistoryGitReader(storage).detail_sheet("sheet_codec", current, oid or current, parent)


def test_root_preserves_exact_schema_and_all_shards_with_raw_stored_types(workspace: WorkspaceStorage) -> None:
    result = detail(workspace)
    assert result["before"] is None and result["parent_oid"] is None
    version = result["after"]
    assert version["sheet_id"] == "sheet_codec" and version["path"] == "sheets/sheet_codec/schema.json"
    assert version["schema_file"]["source"].encode() == (workspace.repo / version["path"]).read_bytes()
    assert len(version["shards"]) == 2
    assert {value["path"]: value["source"].encode() for value in version["shards"]} == {
        str(path.relative_to(workspace.repo)): path.read_bytes() for path in (workspace.repo / "sheets/sheet_codec/rows").glob("*.jsonl")}
    values = next(value for value in version["rows"] if value["row_id"] == "row_codec")["values"]
    assert values["col_code"] == "001" and values["col_rate"] == "0.10" and values["col_note"] == ""
    assert values["col_target"] is None and type(values["col_hp"]) is int
    assert "Reason: 타입과 ID 보존" in result["commit"]["message"]
    assert "+" in result["raw_diff"] and "sheets/sheet_codec/schema.json" in result["raw_diff"]


@pytest.mark.parametrize("sha256", [False, True])
def test_project_store_empty_sheet_scaffold_is_verified_and_excluded(tmp_path: Path, sha256: bool) -> None:
    storage = init_storage(tmp_path, sha256=sha256, populated=False)
    marker = storage.repo / "sheets/.gitkeep"
    marker.parent.mkdir()
    marker.write_bytes(b"")
    initial = commit(storage.repo, ["sheets/.gitkeep"], "ProjectStore initial empty scaffold")
    assert SheetHistoryGitReader(storage).list_sheet("sheet_codec")["items"] == []
    write_sheet(storage.repo, schema_data(), [row()])
    changed = commit(storage.repo, ["sheets/sheet_codec"], "Create first sheet")
    index = (storage.repo / ".git/index").read_bytes()
    page = SheetHistoryGitReader(storage).list_sheet("sheet_codec")
    result = detail(storage)
    assert len(page["items"]) == 1 and page["items"][0]["commit"]["commit_oid"] == changed
    assert result["parent_oid"] == initial and result["before"] is None and result["after"] is not None
    assert ".gitkeep" not in result["raw_diff"] and all(".gitkeep" not in value["path"] for value in result["after"]["shards"])
    assert marker.read_bytes() == b"" and (storage.repo / ".git/index").read_bytes() == index
    assert not storage.state.exists()


@pytest.mark.parametrize("linked", [False, True])
def test_sheet_scaffold_exception_never_allows_nonempty_or_linked_marker(workspace: WorkspaceStorage, linked: bool) -> None:
    marker = workspace.repo / "sheets/.gitkeep"
    if linked:
        marker.symlink_to("../private-marker")
    else:
        marker.write_bytes(b"PRIVATE ORIGINAL MUST NOT BE SILENTLY SKIPPED")
    commit(workspace.repo, ["sheets/.gitkeep"], "Invalid scaffold original")
    with pytest.raises(ProjectError) as failure:
        detail(workspace)
    assert failure.value.code == "invalid_layout" and failure.value.status == 422
    assert "PRIVATE ORIGINAL" not in failure.value.message


def test_multiple_shards_use_each_commits_schema_for_type_change(workspace: WorkspaceStorage) -> None:
    schema = schema_data()
    schema["columns"][2]["kind"] = "text"
    schema["columns"][2]["label"] = "체력 문자열"
    schema["columns"] = list(reversed(schema["columns"]))
    rows = [row(), row("row_other")]
    for value in rows:
        value["values"]["col_hp"] = "0100"
    write_sheet(workspace.repo, schema, rows)
    changed = commit(workspace.repo, ["sheets"], "Schema type and stored values")
    result = detail(workspace, changed)
    assert result["before"]["rows"][0]["values"]["col_hp"] == 100
    assert result["after"]["rows"][0]["values"]["col_hp"] == "0100"
    assert any(value["column_id"] == "col_hp" for value in result["column_changes"])
    assert len(result["cell_changes"]) == 2
    assert '"0100"' in result["raw_diff"]


def test_raw_formatting_change_is_listed_without_invented_semantic_changes(workspace: WorkspaceStorage) -> None:
    root = head(workspace)
    path = workspace.repo / "sheets/sheet_codec/schema.json"
    path.write_bytes(json.dumps(schema_data(), ensure_ascii=False, separators=(",", ":")).encode() + b"\r\n")
    shard_path = workspace.repo / "sheets/sheet_codec/rows" / f"{row_shard('row_codec')}.jsonl"
    shard_path.write_bytes(json.dumps(row(), ensure_ascii=False, indent=None).encode() + b"\r\n")
    changed = commit(workspace.repo, ["sheets"], "Whitespace only")
    result = detail(workspace)
    assert result["source_changed"] and not result["path_changed"]
    assert not result["metadata_changes"] and not result["column_changes"] and not result["row_changes"] and not result["cell_changes"]
    assert result["before"]["schema_digest"] == result["after"]["schema_digest"]
    assert result["raw_diff"] and "schema.json" in result["raw_diff"] and ".jsonl" in result["raw_diff"]
    page = SheetHistoryGitReader(workspace).list_sheet("sheet_codec")
    assert [entry["commit"]["commit_oid"] for entry in page["items"]] == [changed, root]


def test_deleted_current_sheet_still_reads_historical_root_and_deletion(workspace: WorkspaceStorage) -> None:
    root = head(workspace)
    git(workspace.repo, "rm", "-r", "--", "sheets/sheet_codec")
    deleted = commit(workspace.repo, [], "Remove sheet originals")
    result = detail(workspace, deleted)
    assert result["before"] is not None and result["after"] is None
    assert detail(workspace, root)["after"]["rows"][0]["row_id"]
    assert "-" in result["raw_diff"] and "schema.json" in result["raw_diff"]
    assert len(SheetHistoryGitReader(workspace).list_sheet("sheet_codec")["items"]) == 2


def test_noncanonical_folder_rename_is_explicitly_rejected(workspace: WorkspaceStorage) -> None:
    git(workspace.repo, "mv", "--", "sheets/sheet_codec", "sheets/renamed-private")
    commit(workspace.repo, ["sheets"], "Rename canonical folder")
    with pytest.raises(ProjectError) as failure:
        detail(workspace)
    assert failure.value.code == "invalid_layout" and failure.value.status == 422
    assert "renamed-private" not in failure.value.message


def test_duplicate_fixed_sheet_ids_are_not_resolved_by_directory_name(workspace: WorkspaceStorage) -> None:
    path = workspace.repo / "sheets/copied/schema.json"
    path.parent.mkdir()
    path.write_bytes(pretty_json(schema_data()))
    commit(workspace.repo, ["sheets/copied"], "Duplicate identity")
    with pytest.raises(ProjectError) as failure:
        detail(workspace)
    assert failure.value.code == "history_duplicate_id" and failure.value.status == 409


@pytest.mark.parametrize("malformation", ["wrong_shard", "blank_row", "duplicate_row", "bad_type", "duplicate_key", "stored_formula"])
def test_invalid_historical_rows_are_closed_without_repair(workspace: WorkspaceStorage, malformation: str) -> None:
    path = workspace.repo / "sheets/sheet_codec/rows" / f"{row_shard('row_codec')}.jsonl"
    if malformation == "wrong_shard":
        path.rename(path.with_name("00.jsonl" if path.stem != "00" else "01.jsonl"))
    elif malformation == "blank_row":
        path.write_bytes(path.read_bytes() + b"\n")
    elif malformation == "duplicate_row":
        path.write_bytes(path.read_bytes() * 2)
    elif malformation == "bad_type":
        value = row()
        value["values"]["col_hp"] = True
        path.write_bytes(json.dumps(value).encode() + b"\n")
    elif malformation == "duplicate_key":
        path.write_bytes(path.read_bytes().replace(b'"col_hp":100', b'"col_hp":100,"col_hp":101'))
    else:
        schema = schema_data()
        schema["columns"].append({"id": "col_derived", "label": "Derived", "kind": "formula", "description": "",
            "nullable": True, "editable": False, "formula": {"op": "column", "column_id": "col_hp"}})
        value = row()
        value["values"]["col_derived"] = 100
        write_sheet(workspace.repo, schema, [value])
    commit(workspace.repo, ["sheets"], "Invalid original fixture")
    with pytest.raises(ProjectError) as failure:
        detail(workspace)
    assert failure.value.status in {409, 422}


def test_derived_formula_is_schema_only_and_no_current_query_values_are_read(workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    schema = schema_data()
    schema["columns"].append({"id": "col_derived", "label": "Derived", "kind": "formula", "description": "",
        "nullable": True, "editable": False, "formula": {"op": "column", "column_id": "col_hp"}})
    write_sheet(workspace.repo, schema, [row(), row("row_other")])
    commit(workspace.repo, ["sheets"], "Formula definition only")
    for name in ("read_file", "status", "recover", "lookup", "commit_selected"):
        monkeypatch.setattr(workspace, name, lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("current workspace access")))
    result = detail(workspace)
    assert all("col_derived" not in value["values"] for value in result["after"]["rows"])
    assert all(value["column_id"] != "col_derived" for value in result["cell_changes"])


def test_dirty_worktree_staging_refs_and_queue_remain_byte_identical(workspace: WorkspaceStorage) -> None:
    path = workspace.repo / "sheets/sheet_codec/schema.json"
    path.write_bytes(b"UNSAVED USER EDIT NOT IN HISTORY")
    user = workspace.repo / "user.txt"
    user.write_bytes(b"staged user bytes")
    git(workspace.repo, "add", "--", "user.txt")
    workspace.state.mkdir(mode=0o700)
    journal = workspace.state / "storage.json"
    journal.write_bytes(b'{"pending":"opaque caller-owned recovery"}')
    journal.chmod(0o600)
    paths = [path, user, workspace.repo / ".git/index", journal]
    before = {value: value.read_bytes() for value in paths}
    refs, status = git(workspace.repo, "show-ref"), git(workspace.repo, "status", "--porcelain=v1", "-z")
    page = SheetHistoryGitReader(workspace).list_sheet("sheet_codec")
    result = detail(workspace, page["items"][0]["commit"]["commit_oid"])
    assert "UNSAVED USER EDIT" not in result["after"]["schema_file"]["source"]
    assert before == {value: value.read_bytes() for value in paths}
    assert refs == git(workspace.repo, "show-ref") and status == git(workspace.repo, "status", "--porcelain=v1", "-z")
    assert sorted(value.name for value in workspace.state.iterdir()) == ["storage.json"]


def test_external_diff_textconv_filters_and_foreign_git_environment_are_disabled(workspace: WorkspaceStorage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    marker = tmp_path / "executed"
    evil = tmp_path / "evil"
    evil.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 0\n")
    evil.chmod(0o700)
    (workspace.repo / ".gitattributes").write_text("sheets/** diff=evil\n")
    commit(workspace.repo, [".gitattributes"], "Attribute fixture")
    for key in ("diff.external", "diff.evil.command", "diff.evil.textconv", "filter.evil.clean"):
        git(workspace.repo, "config", key, str(evil))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "not-this-repo"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", str(evil))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(tmp_path))
    page = SheetHistoryGitReader(workspace).list_sheet("sheet_codec")
    assert detail(workspace, page["items"][0]["commit"]["commit_oid"])["raw_diff"]
    assert not marker.exists()


@pytest.mark.parametrize("bad", ["HEAD", "HEAD~1", "-h", "a" * 39, "A" * 40, "a" * 40 + ":sheets/x/schema.json"])
def test_refs_and_options_require_full_object_ids_before_git(workspace: WorkspaceStorage, bad: str) -> None:
    with pytest.raises(ProjectError) as failure:
        SheetHistoryGitReader(workspace).detail_sheet("sheet_codec", bad, bad)
    assert failure.value.code == "history_invalid_commit" and failure.value.status == 400


@pytest.mark.parametrize("bad", ["-h", "sheet_x/../private", "sheet_", "doc_other", "sheet_a\nprivate"])
def test_sheet_identity_cannot_be_a_path_or_option(workspace: WorkspaceStorage, bad: str) -> None:
    with pytest.raises(ProjectError) as failure:
        SheetHistoryGitReader(workspace).list_sheet(bad)
    assert failure.value.code == "history_invalid_sheet" and failure.value.status == 400


@pytest.mark.parametrize("name", ["unsafe\nname", "unsafe\tname", ".hidden"])
def test_unsafe_git_tree_paths_are_rejected_without_using_worktree_paths(workspace: WorkspaceStorage, name: str) -> None:
    path = workspace.repo / "sheets" / name / "schema.json"
    path.parent.mkdir()
    path.write_bytes(pretty_json(schema_data()))
    commit(workspace.repo, ["sheets"], "Unsafe path fixture")
    with pytest.raises(ProjectError) as failure:
        detail(workspace)
    assert failure.value.code == "history_invalid_sheet" and failure.value.status == 422


def test_symlink_schema_and_orphan_shards_are_not_followed(workspace: WorkspaceStorage) -> None:
    schema = workspace.repo / "sheets/sheet_codec/schema.json"
    schema.unlink()
    schema.symlink_to("../../../outside-private")
    commit(workspace.repo, ["sheets"], "Symlink schema")
    with pytest.raises(ProjectError) as failure:
        detail(workspace)
    assert failure.value.code == "history_invalid_sheet" and failure.value.status == 422


def test_orphan_rows_are_explicit_layout_error(workspace: WorkspaceStorage) -> None:
    path = workspace.repo / "sheets/sheet_orphan/rows/00.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    commit(workspace.repo, ["sheets"], "Orphan shard")
    with pytest.raises(ProjectError) as failure:
        detail(workspace)
    assert failure.value.code == "invalid_layout" and failure.value.status == 422


def test_merge_requires_one_real_direct_parent_and_never_lists_second_parent_commits(workspace: WorkspaceStorage) -> None:
    root = head(workspace)
    git(workspace.repo, "switch", "-c", "work/other")
    (workspace.repo / "other.txt").write_text("Other branch")
    other = commit(workspace.repo, ["other.txt"], "Other branch")
    git(workspace.repo, "switch", "work/sheet-history")
    schema = schema_data()
    schema["title"] = "Changed title"
    write_sheet(workspace.repo, schema, [row(), row("row_other")])
    main = commit(workspace.repo, ["sheets"], "Main title")
    git(workspace.repo, "merge", "--no-ff", "work/other", "-m", "Real merge")
    merge = head(workspace)
    with pytest.raises(ProjectError) as required:
        detail(workspace, merge)
    assert required.value.code == "history_parent_required"
    first, second = detail(workspace, merge, main), detail(workspace, merge, other)
    assert first["commit"]["parent_oids"] == [main, other] and not first["source_changed"]
    assert second["source_changed"] and second["metadata_changes"]
    with pytest.raises(ProjectError) as wrong:
        detail(workspace, merge, root)
    assert wrong.value.code == "history_invalid_parent"
    assert detail(workspace, other)["commit"]["commit_oid"] == other
    assert other not in {value["commit"]["commit_oid"] for value in SheetHistoryGitReader(workspace).list_sheet("sheet_codec")["items"]}


def test_unreachable_objects_and_stale_head_are_rejected(workspace: WorkspaceStorage) -> None:
    root = head(workspace)
    tree = git(workspace.repo, "rev-parse", "HEAD^{tree}").decode().strip()
    detached = git(workspace.repo, "commit-tree", tree, data=b"Unreachable root\n").decode().strip()
    with pytest.raises(ProjectError) as unrelated:
        SheetHistoryGitReader(workspace).detail_sheet("sheet_codec", root, detached)
    assert unrelated.value.status == 404 and unrelated.value.code == "history_invalid_commit"
    (workspace.repo / "note").write_text("advance")
    commit(workspace.repo, ["note"], "Advance")
    with pytest.raises(ProjectError) as stale:
        SheetHistoryGitReader(workspace).list_sheet("sheet_codec", root)
    assert stale.value.code == "history_head_changed" and stale.value.status == 409


def test_head_change_during_projection_is_rejected_at_publication(workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    reader = SheetHistoryGitReader(workspace)
    original = reader._sheet_version
    current = head(workspace)
    tree = git(workspace.repo, "rev-parse", "HEAD^{tree}").decode().strip()
    next_oid = git(workspace.repo, "commit-tree", tree, "-p", current, data=b"Concurrent HEAD\n").decode().strip()

    def changed(oid: str | None, identity: str) -> dict[str, Any] | None:
        result = original(oid, identity)
        if oid == current:
            git(workspace.repo, "update-ref", "HEAD", next_oid, current)
        return result

    monkeypatch.setattr(reader, "_sheet_version", changed)
    with pytest.raises(ProjectError) as failure:
        reader.detail_sheet("sheet_codec", current, current)
    assert failure.value.code == "history_head_changed" and failure.value.status == 409


def test_shallow_boundary_refuses_missing_parent_instead_of_treating_it_as_root(workspace: WorkspaceStorage) -> None:
    (workspace.repo / "note").write_text("Second commit")
    current = commit(workspace.repo, ["note"], "Boundary commit")
    (workspace.repo / ".git/shallow").write_text(current + "\n")
    with pytest.raises(ProjectError) as failure:
        detail(workspace)
    assert failure.value.code == "history_shallow_boundary" and failure.value.status == 409


def test_pages_count_scanned_commits_and_share_identical_projection_after_one_hundred(workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    root = head(workspace)
    tree = git(workspace.repo, "rev-parse", "HEAD^{tree}").decode().strip()
    current = root
    for number in range(101):
        current = git(workspace.repo, "commit-tree", tree, "-p", current, data=f"Unrelated {number}\n".encode()).decode().strip()
    git(workspace.repo, "update-ref", "HEAD", current, root)
    original = sheet_module.sheet_version
    projected = 0

    def project(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal projected
        projected += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(sheet_module, "sheet_version", project)
    page = SheetHistoryGitReader(workspace).list_sheet("sheet_codec")
    assert page["items"] == [] and page["scanned_commits"] == 100 and page["has_more"] and page["next_offset"] == 100
    assert projected == 1
    final = SheetHistoryGitReader(workspace).list_sheet("sheet_codec", current, offset=100)
    assert final["scanned_commits"] == 2 and not final["has_more"] and final["next_offset"] is None
    assert final["items"][0]["commit"]["commit_oid"] == root


@pytest.mark.parametrize("constant,maximum", [("MAX_SCHEMA_BYTES", 8), ("MAX_SHARD_BYTES", 8), ("MAX_VERSION_BYTES", 8),
    ("MAX_SCHEMA_INDEX_BYTES", 8), ("MAX_TREE_BYTES", 8), ("MAX_TREE_PATHS", 1), ("MAX_SCHEMA_PATHS", 0), ("MAX_RAW_DIFF_BYTES", 8),
    ("MAX_PROJECTED_SOURCE_BYTES", 8), ("MAX_PROJECTED_ROWS", 1), ("MAX_PROJECTED_STORED_CELLS", 1)])
def test_size_budgets_fail_closed_with_preserved_index(workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch, constant: str, maximum: int) -> None:
    before = (workspace.repo / ".git/index").read_bytes()
    monkeypatch.setattr(sheet_module, constant, maximum)
    with pytest.raises(ProjectError) as failure:
        detail(workspace)
    assert failure.value.status == 413 and failure.value.code == "history_budget"
    assert before == (workspace.repo / ".git/index").read_bytes()


def test_expired_shared_git_deadline_rejects_before_subprocess(workspace: WorkspaceStorage) -> None:
    reader = SheetHistoryGitReader(workspace)
    reader._deadline = time.monotonic() - 1
    with pytest.raises(ProjectError) as failure:
        reader.list_sheet("sheet_codec")
    assert failure.value.code == "history_budget" and failure.value.status == 413


@pytest.mark.parametrize("constant,maximum", [("MAX_PROJECTED_ROWS", 3), ("MAX_PROJECTED_STORED_CELLS", 15)])
def test_distinct_manifests_reserve_cumulative_projection_before_materializing(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch, constant: str, maximum: int,
) -> None:
    schema = schema_data()
    schema["title"] = "New version with shared row blobs"
    write_sheet(workspace.repo, schema, [row(), row("row_other")])
    commit(workspace.repo, ["sheets"], "Changed schema manifest")
    monkeypatch.setattr(sheet_module, constant, maximum)
    original = sheet_module.sheet_version
    calls = 0

    def project(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(sheet_module, "sheet_version", project)
    with pytest.raises(ProjectError) as failure:
        detail(workspace)
    assert failure.value.code == "history_budget" and failure.value.status == 413
    assert calls == 1


def test_sha256_repository_full_object_ids_are_preserved(tmp_path: Path) -> None:
    storage = init_storage(tmp_path, sha256=True)
    result = detail(storage)
    assert len(result["head_oid"]) == 64 and len(result["after"]["schema_file"]["blob_oid"]) == 64


def test_unborn_repository_has_empty_truthful_history(tmp_path: Path) -> None:
    storage = init_storage(tmp_path, populated=False)
    page = SheetHistoryGitReader(storage).list_sheet("sheet_codec")
    assert page["head_oid"] is None and page["items"] == [] and page["scanned_commits"] == 0
    assert not page["has_more"] and page["next_offset"] is None
