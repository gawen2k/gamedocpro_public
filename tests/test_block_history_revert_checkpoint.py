"""No recovery during review; undo applies to the current saved original without committing (ADR 0111)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from git_commit_helpers import commit_pending
from gdp.block_history_revert_checkpoint import (
    MAX_REVIEW_ORIGINAL_BYTES, _pending_entry, readonly_batch, require_current_source, validate_checkpoint_plan,
)
from gdp.blob_files import FileSnapshot
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage, digest
from test_history_git import commit, git
from test_history_projection import source
from test_storage import capture_media, save_media

pytestmark = pytest.mark.integration
PATH = "docs/a.md"


@pytest.fixture
def workspace(tmp_path: Path) -> WorkspaceStorage:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=work/checkpoint", "--template=")
    git(repo, "config", "user.name", "Checkpoint Fixture")
    git(repo, "config", "user.email", "checkpoint@example.invalid")
    (repo / "docs").mkdir()
    (repo / PATH).write_bytes(source())
    (repo / "docs/b.md").write_bytes(source("doc_two", blocks=[]))
    commit(repo, [PATH, "docs/b.md"], "fixture")
    storage = WorkspaceStorage(repo, tmp_path / "state")
    storage.status()
    return storage


def save(storage: WorkspaceStorage, value: bytes, label: str, path: str = PATH) -> None:
    storage.save({path: value}, {path: digest(storage.read_file(path))}, operation_id=f"op_{label}",
                 request_id=f"req_{label}", idempotency_key=f"key_{label}", fingerprint=hashlib.sha256(value).hexdigest(),
                 message=f"save {label}")


def snapshot(storage: WorkspaceStorage) -> tuple[bytes, bytes, bytes, bytes]:
    return ((storage.repo / PATH).read_bytes(), git(storage.repo, "rev-parse", "HEAD"),
            (storage.repo / ".git/index").read_bytes(), storage._journal.read_bytes())


def legacy_plan(storage: WorkspaceStorage) -> dict[str, object]:
    """The checkpoint plan shape stored by undos applied before ADR 0111."""
    head = git(storage.repo, "rev-parse", "HEAD").decode().strip()
    with readonly_batch(storage):
        state = storage._load()
        return {"initial_head_oid": head, "document_id": "doc_one", "path": PATH,
                "digest": digest((storage.repo / PATH).read_bytes()), "baseline": dict(state["baseline"]),
                "generation": state["generation"],
                "pending": [_pending_entry(storage, entry, len(head)) for entry in state["pending"]]}


def current(storage: WorkspaceStorage, value: bytes | None = None) -> None:
    with readonly_batch(storage, allow_recovery=True):
        require_current_source(storage, path=PATH, source=(storage.repo / PATH).read_bytes() if value is None else value)


def test_read_scope_does_not_initialize_a_missing_journal(workspace: WorkspaceStorage) -> None:
    workspace._journal.unlink()
    with pytest.raises(ProjectError, match="먼저 문서") as failure:
        with readonly_batch(workspace):
            pass
    assert failure.value.code == "storage_uninitialized" and not workspace._journal.exists()
    assert not getattr(workspace._read_context, "readonly", False)
    assert workspace.status()["committed"]


def test_saved_queue_review_and_receipt_lookup_never_pop_or_commit(workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    updated = source(title="saved title")
    save(workspace, updated, "one")
    before = snapshot(workspace)
    monkeypatch.setattr(workspace, "_recover", lambda state: pytest.fail("read scope attempted recovery"))
    with readonly_batch(workspace):
        with workspace.read_batch():
            assert workspace.read_file(PATH) == updated
        status = workspace.status()
        receipt = workspace.lookup("key_one", "req_one", hashlib.sha256(updated).hexdigest())
    assert status["pending_count"] == 1 and receipt is not None and receipt["saved"] and not receipt["committed"]
    assert snapshot(workspace) == before


def test_normal_mutation_repeated_identity_trailers_remain_valid_receipts(workspace: WorkspaceStorage) -> None:
    updated = source(title="normal Mutation identity")
    fingerprint = hashlib.sha256(updated).hexdigest()
    workspace.save({PATH: updated}, {PATH: digest(workspace.read_file(PATH))},
        operation_id="op_repeated", request_id="req_repeated", idempotency_key="key_repeated", fingerprint=fingerprint,
        message="user change\n\nOperation-ID: op_repeated\nRequest-ID: req_repeated\nActor: user")
    commit_oid = commit_pending(workspace)["operations"][0]["commit_oid"]
    before = snapshot(workspace)
    with readonly_batch(workspace):
        receipt = workspace.lookup("key_repeated", "req_repeated", fingerprint)
    assert receipt is not None and receipt["committed"] and receipt["commit_oid"] == commit_oid
    assert snapshot(workspace) == before


def test_quoted_old_request_in_reason_cannot_replace_final_git_receipt(workspace: WorkspaceStorage) -> None:
    updated = source(title="reason quotes an old request")
    fingerprint = hashlib.sha256(updated).hexdigest()
    workspace.save({PATH: updated}, {PATH: digest(workspace.read_file(PATH))},
        operation_id="op_actual", request_id="req_actual", idempotency_key="key_actual", fingerprint=fingerprint,
        message="undo context\n\nOperation-ID: op_quoted\nRequest-ID: req_quoted\nReason: quoted evidence")
    commit_oid = commit_pending(workspace)["operations"][0]["commit_oid"]
    with readonly_batch(workspace):
        receipt = workspace.lookup("key_actual", "req_actual", fingerprint)
    assert receipt is not None and receipt["operation_id"] == "op_actual" and receipt["commit_oid"] == commit_oid


def test_unsaved_recovery_is_reported_without_replacing_originals(workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    original = workspace._replace_file
    monkeypatch.setattr(workspace, "_replace_file", lambda *args: (_ for _ in ()).throw(OSError("interrupted")))
    updated = source(title="not yet published")
    with pytest.raises(OSError):
        save(workspace, updated, "partial")
    monkeypatch.setattr(workspace, "_replace_file", original)
    before = snapshot(workspace)
    with pytest.raises(ProjectError) as failure:
        with readonly_batch(workspace):
            pass
    assert failure.value.code == "recovery_required"
    with readonly_batch(workspace, allow_recovery=True):
        assert not workspace.status()["saved"]
        receipt = workspace.lookup("key_partial", "req_partial", hashlib.sha256(updated).hexdigest())
        assert receipt is not None and not receipt["saved"]
        assert workspace.read_file(PATH) == before[0]
    assert snapshot(workspace) == before


@pytest.mark.parametrize("operation", ["commit", "recover", "save"])
def test_read_scope_refuses_storage_publication(workspace: WorkspaceStorage, operation: str) -> None:
    save(workspace, source(title="queued"), "queued")
    before = snapshot(workspace)
    with readonly_batch(workspace), pytest.raises(ProjectError) as failure:
        if operation == "save":
            save(workspace, source(title="forbidden"), "blocked")
        elif operation == "commit":
            workspace.commit_selected([PATH], "blocked", expected_generation=workspace._load()["generation"])
        else:
            workspace.recover()
    assert failure.value.code == "readonly_operation" and snapshot(workspace) == before


def test_current_document_budget_applies_to_nested_first_index_scan(workspace: WorkspaceStorage) -> None:
    from gdp.resource_index import ResourceIndex

    (workspace.repo / "docs/huge.md").write_bytes(b"x" * 262145)
    before = snapshot(workspace)
    with readonly_batch(workspace), pytest.raises(ProjectError) as failure:
        ResourceIndex(workspace)
    assert failure.value.code == "history_budget" and snapshot(workspace) == before


def test_legacy_checkpoint_plan_stays_valid_and_binds_raw_source(workspace: WorkspaceStorage) -> None:
    save(workspace, source(title="saved\r title"), "one")
    before = snapshot(workspace)
    value = legacy_plan(workspace)
    validate_checkpoint_plan(value, expected_head_oid=value["initial_head_oid"], document_id="doc_one", path=PATH, source=before[0])
    assert len(value["pending"]) == 1 and value["pending"][0]["files"][PATH]
    assert snapshot(workspace) == before
    tampered = {**value, "digest": "0" * 64}
    with pytest.raises(ProjectError) as failure:
        validate_checkpoint_plan(tampered, expected_head_oid=value["initial_head_oid"], document_id="doc_one", path=PATH, source=before[0])
    assert failure.value.code == "history_revert_invalid_checkpoint"


def test_current_source_guard_accepts_uncommitted_saves_without_committing(workspace: WorkspaceStorage) -> None:
    save(workspace, source("doc_two", title="unrelated user save", blocks=[]), "other", "docs/b.md")
    updated = source(title="current saved, not committed")
    save(workspace, updated, "one")
    before = snapshot(workspace)
    current(workspace, updated)
    assert snapshot(workspace) == before and workspace.status()["pending_count"] == 2
    with pytest.raises(ProjectError) as failure:
        current(workspace, source(title="reviewed older source"))
    assert failure.value.code == "history_revert_checkpoint_changed" and snapshot(workspace) == before


def test_unqueued_external_original_is_rejected_without_touching_the_queue(workspace: WorkspaceStorage) -> None:
    save(workspace, source("doc_two", title="other saved", blocks=[]), "other", "docs/b.md")
    external = source(title="external untracked save")
    (workspace.repo / PATH).write_bytes(external)
    before = snapshot(workspace)
    with pytest.raises(ProjectError) as failure:
        current(workspace, external)
    assert failure.value.code == "external_changes" and snapshot(workspace) == before


def test_preexisting_user_modification_is_not_an_undo_target(workspace: WorkspaceStorage) -> None:
    edited = source(title="user edited before app management")
    (workspace.repo / PATH).write_bytes(edited)
    git(workspace.repo, "add", PATH)
    workspace._journal.unlink()
    workspace.status()
    before = snapshot(workspace)
    with pytest.raises(ProjectError) as failure:
        current(workspace, edited)
    assert failure.value.code == "external_changes" and snapshot(workspace) == before


def test_unsaved_recovery_checks_authority_at_original_write(workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    original = workspace._replace_file
    monkeypatch.setattr(workspace, "_replace_file", lambda *args: (_ for _ in ()).throw(OSError("interrupted")))
    with pytest.raises(OSError):
        save(workspace, source(title="pending recovery"), "partial")
    monkeypatch.setattr(workspace, "_replace_file", original)
    before = snapshot(workspace)
    calls = 0

    def authorize() -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ProjectError("project_forbidden", "revoked before original publication", 403)

    with pytest.raises(ProjectError) as failure:
        workspace.recover(authorize=authorize)
    assert failure.value.status == 403 and calls == 2 and snapshot(workspace) == before


def test_receipt_only_scope_never_hashes_unrelated_queued_media_captures(workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    path, capture = capture_media(workspace, b"small current media", "review-no-media-hash")
    save_media(workspace, path, capture, "queued")
    before = snapshot(workspace)
    monkeypatch.setattr(FileSnapshot, "verify", lambda *args: pytest.fail("receipt GET verified unrelated media payload"))
    with readonly_batch(workspace, allow_recovery=True):
        assert workspace.read_file(PATH) == before[0]
        receipt = workspace.lookup("key_media_queued", "req_media_queued", "media-queued")
        assert receipt is not None and receipt["saved"] and not receipt["committed"]
    assert snapshot(workspace) == before


def test_oversized_pending_original_fails_before_stream_hash_or_publication(workspace: WorkspaceStorage) -> None:
    path, capture = capture_media(workspace, b"small media", "oversized-review")
    save_media(workspace, path, capture, "queued")
    with (workspace.repo / path).open("r+b") as handle:
        handle.truncate(MAX_REVIEW_ORIGINAL_BYTES + 1)
    before = snapshot(workspace)
    with pytest.raises(ProjectError) as failure:
        with readonly_batch(workspace):
            pass
    assert failure.value.code == "history_revert_read_budget" and failure.value.status == 413
    assert snapshot(workspace) == before and (workspace.repo / path).stat().st_size == MAX_REVIEW_ORIGINAL_BYTES + 1


def test_oversized_checkpoint_plan_retains_explicit_budget_error(workspace: WorkspaceStorage) -> None:
    value = legacy_plan(workspace)
    value["pending"] = [{"operation_id": "op_large_plan", "request_id": "req_large_plan", "key": "a" * 64,
        "fingerprint": "b" * 64, "generation": 0,
        "files": {"docs/" + "x" * 200 + str(i) + ".md": "c" * 40 for i in range(6000)}}]
    with pytest.raises(ProjectError) as failure:
        validate_checkpoint_plan(value, expected_head_oid=value["initial_head_oid"], document_id="doc_one", path=PATH, source=(workspace.repo / PATH).read_bytes())
    assert failure.value.code == "history_revert_checkpoint_budget" and failure.value.status == 413


@pytest.mark.parametrize("operation", ["read", "hash"])
def test_original_growing_after_stat_is_rejected_with_bounded_read(workspace: WorkspaceStorage, operation: str) -> None:
    relative = "settings/review.json"
    target = workspace.repo / relative
    target.parent.mkdir()
    target.write_bytes(b"{}")
    before = snapshot(workspace)
    with readonly_batch(workspace):
        budget = workspace._read_context.read_budget
        grown = False

        def reserve(size: int) -> None:
            nonlocal grown
            budget(size)
            if size and not grown:
                grown = True
                with target.open("r+b") as handle:
                    handle.truncate(MAX_REVIEW_ORIGINAL_BYTES + 1)

        workspace._read_context.read_budget = reserve
        with pytest.raises(ProjectError) as failure:
            if operation == "read":
                workspace.read_file(relative)
            else:
                workspace._file_digest(relative)
        assert failure.value.code == "revision_conflict" and failure.value.status == 412
    assert snapshot(workspace) == before
