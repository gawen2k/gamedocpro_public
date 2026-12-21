"""Actual temporary Git/current-index/Mutation Engine body-undo integration."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import pytest
from git_commit_helpers import commit_pending

from block_history_revert_logic_fixture import PROJECT, source
from gdp.block_history_revert_checkpoint import readonly_batch
from gdp.block_history_revert_contracts import BlockHistoryRevertPrepareInput
from gdp.block_history_revert_logic import (
    BlockHistoryRevertUnavailableError, _bounded_source, changes_for, envelope_for,
    materialized, preview_for, verify_current,
)
from gdp.codec import parse_document
from gdp.history_contracts import DocumentHistoryDetail
from gdp.history_git import HistoryGitReader
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.storage import WorkspaceStorage
from test_history_git import commit, git

pytestmark = pytest.mark.integration
PATH = "docs/sample/a.md"


@dataclass
class Fixture:
    repo: Path
    storage: WorkspaceStorage
    engine: MutationEngine
    root: str
    changed: str
    before: bytes
    applied: bytes


def fixture(tmp_path: Path, before: bytes | None = None, applied: bytes | None = None) -> Fixture:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=work/revert", "--template=")
    git(repo, "config", "user.name", "Undo Fixture")
    git(repo, "config", "user.email", "undo@example.invalid")
    (repo / "docs/sample").mkdir(parents=True)
    before = before if before is not None else source("원래 체력 120 보스 제외 001\n")
    applied = applied if applied is not None else source("적용 체력 150 보스 제외 001\n")
    (repo / PATH).write_bytes(before)
    (repo / "docs/sample/b.md").write_bytes(source("", document_id="doc_two", blocks=[("blk_two", "다른 문서 원문 777\n")]))
    root = commit(repo, [PATH, "docs/sample/b.md"], "Original body")
    (repo / PATH).write_bytes(applied)
    changed = commit(repo, [PATH], "Changed body")
    storage = WorkspaceStorage(repo, tmp_path / "state")
    storage.recover()  # Establish fixture baseline before any simulated current user work.
    return Fixture(repo, storage, MutationEngine(storage), root, changed, before, applied)


def historical(value: Fixture, selected: str | None = None, parent: str | None = None) -> DocumentHistoryDetail:
    head = git(value.repo, "rev-parse", "HEAD").decode().strip()
    payload = HistoryGitReader(value.storage).detail_document("doc_one", head, selected or value.changed, parent)
    return DocumentHistoryDetail.model_validate({"project_id": PROJECT, **payload})


def prepare(value: Fixture, *, digest: str | None = None, history: DocumentHistoryDetail | None = None):
    historic = history if history is not None else historical(value)
    with readonly_batch(value.storage):
        index = ResourceIndex(value.storage)
        resource = index.get("doc_one", "doc")
        request = BlockHistoryRevertPrepareInput(request_id="req_undo_fixture", head_oid=historic.head_oid,
            commit_oid=historic.commit.commit_oid, block_id="blk_one", expected_document_digest=digest or resource.digest)
        envelope = envelope_for(PROJECT, "doc_one", request, historic, index)
        preview = preview_for(envelope, value.engine.preview(changes_for(envelope), originals=index))
        return envelope, preview


def test_actual_preview_and_apply_add_new_snapshot_with_only_selected_original_body(tmp_path: Path) -> None:
    value = fixture(tmp_path)
    (value.repo / "user.txt").write_text("User staging survives body undo\n")
    git(value.repo, "add", "--", "user.txt")
    # The fixture coordinator captures the user's existing staging unchanged.
    value.storage = WorkspaceStorage(value.repo, tmp_path / "staged-state")
    value.storage.recover()
    value.engine = MutationEngine(value.storage)
    index_bytes = (value.repo / ".git/index").read_bytes()
    original_head = git(value.repo, "rev-parse", "HEAD").decode().strip()
    raw_before = (value.repo / PATH).read_bytes()
    journal = (value.storage.state / "storage.json").read_bytes()
    envelope, preview = prepare(value)
    assert (value.repo / PATH).read_bytes() == raw_before and git(value.repo, "rev-parse", "HEAD").decode().strip() == original_head
    assert (value.repo / ".git/index").read_bytes() == index_bytes
    assert (value.storage.state / "storage.json").read_bytes() == journal
    assert preview.before == "적용 체력 150 보스 제외 001\n" and preview.after == "원래 체력 120 보스 제외 001\n"
    assert materialized(envelope) == value.before
    applied = value.engine.apply(changes_for(envelope), idempotency_key="undo-effect-fixture")
    assert applied["saved"] and not applied["committed"]
    assert (value.repo / PATH).read_bytes() == value.before
    operation = commit_pending(value.storage)["operations"][0]
    undo = operation["commit_oid"]
    assert undo not in {value.root, value.changed}
    assert git(value.repo, "rev-parse", undo + "^").decode().strip() == value.changed
    assert git(value.repo, "show", value.changed + ":" + PATH) == value.applied
    assert git(value.repo, "show", undo + ":" + PATH) == value.before
    message = git(value.repo, "show", "-s", "--format=%B", undo).decode()
    assert value.changed in message and value.root in message and "blk_one" in message
    assert (value.repo / ".git/index").read_bytes() == index_bytes
    assert "user.txt".encode() not in git(value.repo, "ls-tree", "-r", "--name-only", undo)


def test_past_actual_path_and_new_current_filename_are_separately_resolved_by_fixed_id(tmp_path: Path) -> None:
    value = fixture(tmp_path)
    new_path = "docs/new/doc_one-renamed.md"
    (value.repo / new_path).parent.mkdir()
    (value.repo / PATH).rename(value.repo / new_path)
    commit(value.repo, [PATH, new_path], "Later filename and folder move")
    # The fixture explicitly replaces its clean baseline after a fixture Git move.
    value.storage = WorkspaceStorage(value.repo, tmp_path / "renamed-state")
    value.storage.recover()
    value.engine = MutationEngine(value.storage)
    envelope, preview = prepare(value)
    assert envelope.history.after.path == PATH and envelope.current_path == new_path
    assert preview.path == new_path
    applied = value.engine.apply(changes_for(envelope), idempotency_key="renamed-current-undo")
    assert applied["changed_paths"] == [new_path]
    assert (value.repo / new_path).read_bytes() == value.before and not (value.repo / PATH).exists()


def test_current_managed_other_block_edit_remains_in_preview_and_actual_result(tmp_path: Path) -> None:
    value = fixture(tmp_path)
    current = value.engine.document("doc_one")
    other = next(block for block in current["blocks"] if block["id"] == "blk_other")
    change = {"format_version": 1, "change_set_id": "changeset_other", "request_id": "req_other",
        "summary": "Independent other block", "reason": None, "read_set": [], "warnings": [],
        "operations": [{"op": "replace_block", "resource_id": "doc_one", "block_id": "blk_other",
                        "expected_digest": other["digest"], "body": "나중에 저장한 다른 블록 777\n"}]}
    value.engine.apply(change, idempotency_key="other-current-save")
    envelope, preview = prepare(value)
    assert "나중에 저장한 다른 블록 777" in preview.current_source
    assert "나중에 저장한 다른 블록 777" in preview.projected_source
    value.engine.apply(changes_for(envelope), idempotency_key="undo-with-other-current")
    result = (value.repo / PATH).read_bytes()
    assert "원래 체력 120" in result.decode() and "나중에 저장한 다른 블록 777" in result.decode()


def test_changed_current_body_is_unavailable_even_with_correct_whole_document_digest(tmp_path: Path) -> None:
    value = fixture(tmp_path)
    current = value.engine.document("doc_one")
    target = next(block for block in current["blocks"] if block["id"] == "blk_one")
    value.engine.apply({"format_version": 1, "change_set_id": "changeset_later", "request_id": "req_later",
        "summary": "Later selected body", "reason": None, "read_set": [], "warnings": [],
        "operations": [{"op": "replace_block", "resource_id": "doc_one", "block_id": "blk_one",
                        "expected_digest": target["digest"], "body": "그 후 수정한 체력 999\n"}]}, idempotency_key="later-current-save")
    with pytest.raises(BlockHistoryRevertUnavailableError) as error:
        prepare(value)
    assert error.value.reason == "changed_block"
    assert "체력 999" in (value.repo / PATH).read_text()


def test_moved_current_owner_reports_only_verified_location_and_never_copies_body(tmp_path: Path) -> None:
    value = fixture(tmp_path)
    first, second = value.engine.document("doc_one"), value.engine.document("doc_two")
    value.engine.apply({"format_version": 1, "change_set_id": "changeset_move", "request_id": "req_move",
        "summary": "Move selected fixed block", "reason": None, "warnings": [],
        "read_set": [{"resource_id": "doc_one", "kind": "resource", "digest": first["digest"]},
                     {"resource_id": "doc_two", "kind": "resource", "digest": second["digest"]}],
        "operations": [{"op": "move_blocks", "source_id": "doc_one", "target_id": "doc_two",
                        "block_ids": ["blk_one"], "after_block_id": "blk_two"}]}, idempotency_key="move-before-undo")
    before = {path: path.read_bytes() for path in (value.repo / "docs/sample").glob("*.md")}
    with pytest.raises(BlockHistoryRevertUnavailableError) as error:
        prepare(value)
    assert error.value.reason == "moved_owner" and error.value.current_location is not None
    location = error.value.current_location.model_dump(mode="json")
    assert location == {"project_id": PROJECT, "document_id": "doc_two", "block_id": "blk_one",
                        "title": "현재 제목", "path": "docs/sample/b.md"}
    assert "body" not in location and "href" not in location
    assert {path: path.read_bytes() for path in before} == before


def test_current_expected_document_digest_and_post_review_source_changes_conflict(tmp_path: Path) -> None:
    value = fixture(tmp_path)
    with pytest.raises(ProjectError) as stale:
        prepare(value, digest="f" * 64)
    assert stale.value.code == "block_history_revert_stale_document" and stale.value.status == 412
    envelope, _ = prepare(value)
    current = value.engine.document("doc_one")
    value.engine.apply({"format_version": 1, "change_set_id": "changeset_metadata", "request_id": "req_metadata",
        "summary": "Later title", "reason": None, "read_set": [], "warnings": [],
        "operations": [{"op": "patch_metadata", "resource_id": "doc_one", "expected_digest": current["digest"],
                        "patch": {"title": "다른 저장 제목"}}]}, idempotency_key="metadata-after-review")
    with readonly_batch(value.storage):
        fresh = ResourceIndex(value.storage)
        with pytest.raises(ProjectError) as changed:
            verify_current(envelope, fresh)
    assert changed.value.code == "block_history_revert_stale_document" and changed.value.status == 412


def test_actual_crlf_normalized_digest_does_not_grant_raw_body_undo(tmp_path: Path) -> None:
    value = fixture(tmp_path, source("원래 체력 120\n", newline="\r\n"), source("적용 체력 150\n", newline="\r\n"))
    # An explicit clean fixture commit changes newline bytes after the selected historical commit.
    (value.repo / PATH).write_bytes(value.applied.replace(b"\r\n", b"\n"))
    commit(value.repo, [PATH], "Later newline-only edit")
    value.storage = WorkspaceStorage(value.repo, tmp_path / "newline-state")
    value.storage.recover()
    value.engine = MutationEngine(value.storage)
    with pytest.raises(BlockHistoryRevertUnavailableError) as error:
        prepare(value)
    assert error.value.reason == "changed_block"


def test_root_and_real_merge_commit_never_offer_body_revert(tmp_path: Path) -> None:
    value = fixture(tmp_path)
    with pytest.raises(BlockHistoryRevertUnavailableError) as root:
        prepare(value, history=historical(value, value.root))
    assert root.value.reason == "unsupported_commit"
    git(value.repo, "switch", "-c", "work/side")
    (value.repo / "side.txt").write_text("side")
    side = commit(value.repo, ["side.txt"], "Other branch")
    git(value.repo, "switch", "work/revert")
    (value.repo / "main.txt").write_text("main")
    main = commit(value.repo, ["main.txt"], "Main branch")
    git(value.repo, "merge", "--no-ff", "work/side", "-m", "Actual merge")
    merged = git(value.repo, "rev-parse", "HEAD").decode().strip()
    value.storage = WorkspaceStorage(value.repo, tmp_path / "merge-state")
    value.storage.recover()
    value.engine = MutationEngine(value.storage)
    with pytest.raises(BlockHistoryRevertUnavailableError) as merge:
        prepare(value, history=historical(value, merged, main))
    assert merge.value.reason == "unsupported_commit" and side != main


def test_actual_historical_body_and_reorder_in_one_commit_is_unsupported(tmp_path: Path) -> None:
    before = source("원래 본문\n")
    after = source("", blocks=[("blk_other", "선택 밖 원문 001\n"), ("blk_one", "적용 본문\n")])
    value = fixture(tmp_path, before, after)
    with pytest.raises(BlockHistoryRevertUnavailableError) as error:
        prepare(value)
    assert error.value.reason == "unsupported_change"


@pytest.mark.parametrize("fault", ["unkeyed", "invalid_utf8", "duplicate_block", "symlink"])
def test_invalid_current_tree_cannot_hide_identity_or_grant_body_copy(tmp_path: Path, fault: str) -> None:
    value = fixture(tmp_path)
    path = value.repo / "docs/sample/b.md"
    if fault == "unkeyed":
        path.write_bytes(b"unkeyed external source\n")
    elif fault == "invalid_utf8":
        path.write_bytes(b"\xff invalid\n")
    elif fault == "duplicate_block":
        path.write_bytes(source("duplicated", document_id="doc_two", blocks=[("blk_one", "duplicated\n")]))
    else:
        path.unlink()
        path.symlink_to("outside.md")
    # Capture the real historical detail before current corruption is observed.
    historic = historical(value)
    with pytest.raises(ProjectError):
        prepare(value, history=historic)
    assert (value.repo / PATH).read_bytes() == value.applied


def test_current_source_descriptor_rechecks_index_cache_and_enforces_read_cap(tmp_path: Path) -> None:
    value = fixture(tmp_path)
    with readonly_batch(value.storage):
        index = ResourceIndex(value.storage)
        assert _bounded_source(index, PATH) == value.applied
        (value.repo / PATH).write_bytes(value.applied + b"x" * 262144)
        with pytest.raises(ProjectError) as error:
            _bounded_source(index, PATH)
    assert error.value.code == "block_history_revert_budget" and error.value.status == 413
