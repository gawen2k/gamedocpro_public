"""Read-only document history against real isolated Git objects and indexes."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest
import gdp.history_git as history_module

from gdp.history_contracts import DocumentHistoryDetail, DocumentHistoryList
from gdp.history_git import HistoryGitReader
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage
from test_history_projection import source

pytestmark = pytest.mark.integration


def git(repo: Path, *args: str, data: bytes | None = None) -> bytes:
    environment = WorkspaceStorage._git_environment()
    result = subprocess.run(["git", "-c", f"core.hooksPath={os.devnull}", *args], cwd=repo,
                            env=environment, input=data, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    return result.stdout


def commit(repo: Path, paths: list[str], message: str) -> str:
    git(repo, "add", "--", *paths)
    git(repo, "commit", "-m", message)
    return git(repo, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def history_workspace(tmp_path: Path) -> WorkspaceStorage:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=work/history", "--template=")
    git(repo, "config", "user.name", "History Fixture")
    git(repo, "config", "user.email", "history@example.invalid")
    (repo / "docs/sample").mkdir(parents=True)
    (repo / "docs/sample/a.md").write_bytes(source())
    (repo / "docs/sample/b.md").write_bytes(source("doc_two", blocks=[]))
    commit(repo, ["docs/sample/a.md", "docs/sample/b.md"], "최초 원문\n\nReason: 원문 보존")
    return WorkspaceStorage(repo, tmp_path / "state")


def list_view(storage: WorkspaceStorage, **kwargs: object) -> DocumentHistoryList:
    return DocumentHistoryList.model_validate({"project_id": "proj_fixture",
        **HistoryGitReader(storage).list_document("doc_one", **kwargs)})


def detail_view(storage: WorkspaceStorage, oid: str, parent: str | None = None) -> DocumentHistoryDetail:
    head = git(storage.repo, "rev-parse", "HEAD").decode().strip()
    return DocumentHistoryDetail.model_validate({"project_id": "proj_fixture",
        **HistoryGitReader(storage).detail_document("doc_one", head, oid, parent)})


def test_root_commit_has_absent_before_and_complete_original(history_workspace: WorkspaceStorage) -> None:
    page = list_view(history_workspace)
    assert page.scope == "first_parent" and page.scanned_commits == 1
    assert len(page.items) == 1 and page.items[0].commit.subject == "최초 원문"
    detail = detail_view(history_workspace, page.items[0].commit.commit_oid)
    assert detail.before is None and detail.parent_oid is None
    assert detail.after is not None
    assert detail.after.source.encode() == (history_workspace.repo / "docs/sample/a.md").read_bytes()
    assert detail.block_changes[0].changes == ["added"]
    assert "Reason: 원문 보존" in detail.commit.message and "+++ b/docs/sample/a.md" in detail.raw_diff


def test_past_path_lookup_follows_fixed_document_id_after_rename(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    root = git(repo, "rev-parse", "HEAD").decode().strip()
    old = repo / "docs/sample/a.md"
    old.rename(repo / "docs/sample/new-name.md")
    rename = commit(repo, ["docs/sample/a.md", "docs/sample/new-name.md"], "Rename file only")
    page = list_view(history_workspace)
    assert len(page.items) == 2
    assert page.items[0].commit.commit_oid == rename and not page.items[0].source_changed
    assert page.items[0].before_path == "docs/sample/a.md" and page.items[0].after_path == "docs/sample/new-name.md"
    detail = detail_view(history_workspace, root)
    assert detail.after is not None and detail.after.path == "docs/sample/a.md"
    moved = detail_view(history_workspace, rename)
    assert moved.path_changed and moved.block_changes == []


def test_rename_and_same_path_reuse_diff_only_selected_document_blobs(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    (repo / "docs/sample/a.md").rename(repo / "docs/sample/renamed.md")
    (repo / "docs/sample/renamed.md").write_bytes(source(title="Selected new title"))
    (repo / "docs/sample/a.md").write_bytes(source("doc_new", blocks=[("blk_new", "UNRELATED PRIVATE RAW\n", "")]))
    changed = commit(repo, ["docs/sample/a.md", "docs/sample/renamed.md"], "Rename and reuse old path")
    detail = detail_view(history_workspace, changed)
    assert detail.before is not None and detail.after is not None
    assert detail.before.document_id == detail.after.document_id == "doc_one"
    assert detail.before.path == "docs/sample/a.md" and detail.after.path == "docs/sample/renamed.md"
    assert "Selected new title" in detail.raw_diff and "UNRELATED PRIVATE RAW" not in detail.raw_diff
    assert "doc_new" not in detail.raw_diff


@pytest.mark.parametrize("direction", ["removed", "added"])
def test_same_path_different_document_id_added_removed_diff_refuses_unrelated_source(
    history_workspace: WorkspaceStorage, direction: str,
) -> None:
    repo = history_workspace.repo
    (repo / "docs/sample/a.md").write_bytes(source("doc_new", blocks=[("blk_new", "UNRELATED PRIVATE RAW\n", "")]))
    changed = commit(repo, ["docs/sample/a.md"], "Replace path identity")
    document_id = "doc_one" if direction == "removed" else "doc_new"
    with pytest.raises(ProjectError) as problem:
        HistoryGitReader(history_workspace).detail_document(document_id, changed, changed)
    assert problem.value.code == "history_path_reused" and problem.value.status == 409


def test_move_blocks_reports_owner_and_original_not_deletion(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    (repo / "docs/sample/a.md").write_bytes(source(blocks=[]))
    (repo / "docs/sample/b.md").write_bytes(source("doc_two"))
    moved = commit(repo, ["docs/sample/a.md", "docs/sample/b.md"], "Move fixed block")
    change = detail_view(history_workspace, moved).block_changes[0]
    assert change.changes == ["relocated"] and change.after is not None and change.before is not None
    assert change.before.document_id == "doc_one" and change.after.document_id == "doc_two"
    assert change.after.body == change.before.body


def test_pages_use_scanned_first_parent_offset_and_skip_unrelated_commits(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    (repo / "notes.txt").write_text("unrelated")
    commit(repo, ["notes.txt"], "Unrelated")
    (repo / "docs/sample/a.md").write_bytes(source(title="Changed"))
    newest = commit(repo, ["docs/sample/a.md"], "Document title")
    first = list_view(history_workspace, limit=1)
    assert first.items[0].commit.commit_oid == newest and first.next_offset == 1
    second = list_view(history_workspace, head_oid=first.head_oid, offset=first.next_offset, limit=1)
    assert second.scanned_commits == 2 and not second.has_more and second.next_offset is None
    assert second.items[0].commit.subject == "최초 원문"


def test_empty_bounded_page_has_truthful_continuation_after_one_hundred_scanned_commits(
    history_workspace: WorkspaceStorage,
) -> None:
    repo = history_workspace.repo
    root = git(repo, "rev-parse", "HEAD").decode().strip()
    tree = git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    current = root
    for index in range(101):
        current = git(repo, "commit-tree", tree, "-p", current,
                      data=f"Unrelated empty commit {index}\n".encode()).decode().strip()
    git(repo, "update-ref", "HEAD", current, root)
    page = list_view(history_workspace)
    assert page.items == [] and page.scanned_commits == 100 and page.has_more
    assert page.next_offset == 100
    next_page = list_view(history_workspace, head_oid=page.head_oid, offset=100)
    assert next_page.scanned_commits == 2 and len(next_page.items) == 1 and not next_page.has_more
    assert next_page.items[0].commit.commit_oid == root


def test_merge_lists_all_real_parents_and_explicit_parent_changes_comparison(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    root = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "switch", "-c", "work/other")
    (repo / "other.txt").write_text("branch data")
    other = commit(repo, ["other.txt"], "Other side")
    git(repo, "switch", "work/history")
    (repo / "docs/sample/a.md").write_bytes(source(title="Main change"))
    main = commit(repo, ["docs/sample/a.md"], "Main change")
    git(repo, "merge", "--no-ff", "work/other", "-m", "Merge parents")
    merge = git(repo, "rev-parse", "HEAD").decode().strip()
    with pytest.raises(ProjectError) as required:
        detail_view(history_workspace, merge)
    assert required.value.code == "history_parent_required" and required.value.status == 409
    default = detail_view(history_workspace, merge, main)
    assert default.commit.parent_oids == [main, other] and default.parent_oid == main
    assert not default.source_changed
    alternate = detail_view(history_workspace, merge, other)
    assert alternate.source_changed and alternate.before is not None
    assert alternate.before.metadata["title"] == "가상 문서"
    with pytest.raises(ProjectError) as problem:
        detail_view(history_workspace, merge, root)
    assert problem.value.code == "history_invalid_parent" and problem.value.status == 409
    # A reachable second-parent commit may be explicitly opened but is not in the first-parent list.
    assert detail_view(history_workspace, other).commit.commit_oid == other
    assert other not in {entry.commit.commit_oid for entry in list_view(history_workspace).items}


def test_dirty_files_staging_refs_and_pending_state_remain_byte_identical(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    (repo / "docs/sample/a.md").write_bytes(source(title="Uncommitted edit"))
    (repo / "user.txt").write_text("user staged original")
    git(repo, "add", "--", "user.txt")
    history_workspace.state.mkdir(mode=0o700)
    journal = history_workspace.state / "storage.json"
    journal.write_bytes(b'{"pending":"opaque fixture"}')
    journal.chmod(0o600)
    paths = [repo / "docs/sample/a.md", repo / "user.txt", repo / ".git/index", journal]
    preserved = {path: path.read_bytes() for path in paths}
    refs = git(repo, "show-ref")
    status = git(repo, "status", "--porcelain=v1", "-z")
    page = list_view(history_workspace)
    detail = detail_view(history_workspace, page.items[0].commit.commit_oid)
    assert detail.after is not None and detail.after.metadata["title"] == "가상 문서"
    assert {path: path.read_bytes() for path in paths} == preserved
    assert git(repo, "show-ref") == refs and git(repo, "status", "--porcelain=v1", "-z") == status
    assert sorted(path.name for path in history_workspace.state.iterdir()) == ["storage.json"]


def test_foreign_git_environment_and_external_diff_textconv_are_not_used(
    history_workspace: WorkspaceStorage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = history_workspace.repo
    marker = tmp_path / "external-was-run"
    evil = tmp_path / "evil-diff"
    evil.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 0\n")
    evil.chmod(0o700)
    git(repo, "config", "diff.external", str(evil))
    git(repo, "config", "diff.evil.command", str(evil))
    git(repo, "config", "diff.evil.textconv", str(evil))
    git(repo, "config", "filter.evil.clean", str(evil))
    # Attribute installation is committed before declaring filters, since fixture commits may run clean filters.
    (repo / ".gitattributes").write_text("docs/** diff=evil\n")
    commit(repo, [".gitattributes"], "External config fixture")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "not-this-repo"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    monkeypatch.setenv("GIT_EXTERNAL_DIFF", str(evil))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(tmp_path))
    page = list_view(history_workspace)
    assert page.items and detail_view(history_workspace, page.items[0].commit.commit_oid).raw_diff
    assert not marker.exists()


@pytest.mark.parametrize("bad", ["HEAD", "HEAD~1", "-h", "a" * 39, "A" * 40, "a" * 40 + ":docs/a.md"])
def test_untrusted_refs_and_options_are_rejected_before_git(history_workspace: WorkspaceStorage, bad: str) -> None:
    with pytest.raises(ProjectError) as problem:
        HistoryGitReader(history_workspace).detail_document("doc_one", bad, bad)
    assert problem.value.code == "history_invalid_commit" and problem.value.status == 400


def test_unreachable_other_branch_commit_is_not_project_head_history(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    git(repo, "switch", "-c", "work/unmerged")
    (repo / "docs/sample/a.md").write_bytes(source(title="Other private branch"))
    outside = commit(repo, ["docs/sample/a.md"], "Unmerged source")
    git(repo, "switch", "work/history")
    with pytest.raises(ProjectError) as problem:
        detail_view(history_workspace, outside)
    assert problem.value.code == "history_invalid_commit" and problem.value.status == 404


def test_stale_head_and_concurrent_head_change_are_conflicts(
    history_workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = history_workspace.repo
    original = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "docs/sample/a.md").write_bytes(source(title="New HEAD"))
    commit(repo, ["docs/sample/a.md"], "New HEAD")
    with pytest.raises(ProjectError) as stale:
        list_view(history_workspace, head_oid=original)
    assert stale.value.code == "history_head_changed"
    reader = HistoryGitReader(history_workspace)
    original_snapshot = reader._snapshot
    fired = False

    def changed(oid: str | None):
        nonlocal fired
        snapshot = original_snapshot(oid)
        if not fired:
            fired = True
            (repo / "notes.txt").write_text("Concurrent commit")
            commit(repo, ["notes.txt"], "Concurrent commit")
        return snapshot

    monkeypatch.setattr(reader, "_snapshot", changed)
    with pytest.raises(ProjectError) as concurrent:
        reader.list_document("doc_one")
    assert concurrent.value.code == "history_head_changed" and concurrent.value.status == 409


@pytest.mark.parametrize("change", ["head", "deadline"])
def test_publication_rechecks_head_and_shared_budget_after_read_projection(
    history_workspace: WorkspaceStorage, change: str,
) -> None:
    reader = HistoryGitReader(history_workspace)
    page = reader.list_document("doc_one")
    reader.check_publication(page["head_oid"])
    if change == "head":
        (history_workspace.repo / "notes.txt").write_text("Post-projection external change")
        commit(history_workspace.repo, ["notes.txt"], "Post-projection HEAD")
    else:
        reader._deadline = time.monotonic() - 1
    with pytest.raises(ProjectError) as problem:
        reader.check_publication(page["head_oid"])
    assert problem.value.code == ("history_head_changed" if change == "head" else "history_budget")
    assert problem.value.status == (409 if change == "head" else 413)


@pytest.mark.parametrize("fault", ["duplicate_document", "duplicate_block", "invalid_utf8", "symlink", "newline_path", "tab_path"])
def test_unsafe_ambiguous_historical_tree_is_rejected(history_workspace: WorkspaceStorage, fault: str) -> None:
    repo = history_workspace.repo
    path = "docs/sample/b.md"
    if fault == "duplicate_document":
        (repo / path).write_bytes(source(blocks=[]))
    elif fault == "duplicate_block":
        (repo / path).write_bytes(source("doc_two"))
    elif fault == "invalid_utf8":
        (repo / path).write_bytes(source("doc_two", blocks=[]) + b"\xff")
    elif fault == "symlink":
        (repo / path).unlink()
        (repo / path).symlink_to("../../../external.md")
    else:
        path = "docs/sample/malicious\nname.md" if fault == "newline_path" else "docs/sample/malicious\tname.md"
        (repo / path).write_bytes(source("doc_bad", blocks=[]))
    commit(repo, [path], "Malformed historical fixture")
    with pytest.raises(ProjectError) as problem:
        list_view(history_workspace)
    expected = "history_ambiguous_id" if fault.startswith("duplicate") else "history_invalid_document"
    assert problem.value.code == expected


def test_large_blob_and_command_output_and_time_have_explicit_bounded_errors(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    (repo / "docs/sample/b.md").write_bytes(source("doc_two", blocks=[]) + b"x" * (256 * 1024))
    commit(repo, ["docs/sample/b.md"], "Oversized document")
    with pytest.raises(ProjectError) as blob:
        list_view(history_workspace)
    assert blob.value.code == "history_budget" and blob.value.status == 413
    with pytest.raises(ProjectError) as output:
        HistoryGitReader(history_workspace)._git("rev-parse", "HEAD", limit=8)
    assert output.value.code == "history_budget" and output.value.status == 413
    reader = HistoryGitReader(history_workspace)
    reader._deadline = time.monotonic() - 1
    with pytest.raises(ProjectError) as deadline:
        reader.list_document("doc_one")
    assert deadline.value.code == "history_budget" and deadline.value.status == 413


@pytest.mark.parametrize("kind", ["tree_paths", "request_bytes"])
def test_tree_and_cumulative_request_budgets_are_checked_before_partial_results(
    history_workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    if kind == "tree_paths":
        monkeypatch.setattr(history_module, "MAX_DOCUMENT_PATHS", 1)
    else:
        monkeypatch.setattr(history_module, "MAX_REQUEST_OBJECT_BYTES", 16)
    with pytest.raises(ProjectError) as problem:
        list_view(history_workspace)
    assert problem.value.code == "history_budget" and problem.value.status == 413


def test_running_git_process_timeout_is_bounded_and_reaped(
    history_workspace: WorkspaceStorage, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    directory = tmp_path / "slow-command"
    directory.mkdir()
    command = directory / "git"
    command.write_text("#!/bin/sh\nexec /bin/sleep 5\n")
    command.chmod(0o700)
    monkeypatch.setenv("PATH", str(directory))
    reader = HistoryGitReader(history_workspace)
    reader._deadline = time.monotonic() + 0.05
    started = time.monotonic()
    with pytest.raises(ProjectError) as problem:
        reader._git("rev-parse", "HEAD", limit=256)
    assert problem.value.code == "history_budget" and problem.value.status == 413
    assert time.monotonic() - started < 2


def test_invalid_commit_message_encoding_is_not_lossily_replaced(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    tree = git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    raw = (f"tree {tree}\nparent {head}\nauthor Fixture <fixture@example.invalid> 1700000000 +0000\n"
           "committer Fixture <fixture@example.invalid> 1700000000 +0000\n\n").encode() + b"bad \xff message\n"
    bad = git(repo, "hash-object", "-t", "commit", "-w", "--stdin", data=raw).decode().strip()
    git(repo, "update-ref", "HEAD", bad, head)
    with pytest.raises(ProjectError) as problem:
        list_view(history_workspace)
    assert problem.value.code == "history_invalid_commit" and problem.value.status == 422


def test_oversized_commit_is_rejected_by_object_size_without_truncated_message(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    tree = git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    raw = (f"tree {tree}\nparent {head}\nauthor Fixture <fixture@example.invalid> 1700000000 +0000\n"
           "committer Fixture <fixture@example.invalid> 1700000000 +0000\n\n").encode() + b"x" * 65537
    bad = git(repo, "hash-object", "-t", "commit", "-w", "--stdin", data=raw).decode().strip()
    git(repo, "update-ref", "HEAD", bad, head)
    with pytest.raises(ProjectError) as problem:
        list_view(history_workspace)
    assert problem.value.code == "history_budget" and problem.value.status == 413


def test_unknown_document_is_absent_without_mapping_current_path(history_workspace: WorkspaceStorage) -> None:
    reader = HistoryGitReader(history_workspace)
    assert reader.list_document("doc_missing")["items"] == []
    head = git(history_workspace.repo, "rev-parse", "HEAD").decode().strip()
    with pytest.raises(ProjectError) as problem:
        HistoryGitReader(history_workspace).detail_document("doc_missing", head, head)
    assert problem.value.code == "history_document_not_found" and problem.value.status == 404


def test_shallow_boundary_never_fakes_absent_parent_or_fetches(history_workspace: WorkspaceStorage) -> None:
    repo = history_workspace.repo
    (repo / "docs/sample/a.md").write_bytes(source(title="Shallow last title"))
    head = commit(repo, ["docs/sample/a.md"], "Shallow tip")
    # A local shallow boundary may still have old objects in its object store.
    # They are not a reachable comparison history and must not be silently read.
    boundary = repo / ".git/shallow"
    boundary.write_text(head + "\n")
    preserved = boundary.read_bytes()
    for action in (lambda: list_view(history_workspace), lambda: detail_view(history_workspace, head)):
        with pytest.raises(ProjectError) as problem:
            action()
        assert problem.value.code == "history_shallow_boundary" and problem.value.status == 409
    assert boundary.read_bytes() == preserved


def test_unborn_repository_has_empty_history_without_creating_commit_or_state(tmp_path: Path) -> None:
    repo = tmp_path / "empty"
    repo.mkdir()
    git(repo, "init", "--initial-branch=work/empty", "--template=")
    storage = WorkspaceStorage(repo, tmp_path / "state")
    page = list_view(storage)
    assert page.head_oid is None and not page.items and not page.has_more and page.scanned_commits == 0
    assert not storage.state.exists()


def test_full_sha256_object_ids_are_preserved_in_supported_git_repository(tmp_path: Path) -> None:
    repo = tmp_path / "sha256"
    repo.mkdir()
    git(repo, "init", "--initial-branch=work/history", "--object-format=sha256", "--template=")
    git(repo, "config", "user.name", "SHA256 Fixture")
    git(repo, "config", "user.email", "sha256@example.invalid")
    (repo / "docs/sample").mkdir(parents=True)
    (repo / "docs/sample/a.md").write_bytes(source())
    root = commit(repo, ["docs/sample/a.md"], "SHA256 source")
    storage = WorkspaceStorage(repo, tmp_path / "state")
    page = list_view(storage)
    assert page.head_oid == root and len(root) == 64
    detail = detail_view(storage, root)
    assert detail.after is not None and len(detail.after.blob_oid) == 64
    assert detail.after.source.encode() == source()
