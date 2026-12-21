"""Actual temporary Git: explicit undo saved without committing (ADR 0111), exact replay and recovery."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from block_history_revert_fixture import RevertCase, blob_oid, snapshot
from git_commit_helpers import commit_pending
from block_history_revert_fixture import revert_case as revert_case
from gdp.block_history_revert_contracts import (
    BlockHistoryRevertDecisionInput, BlockHistoryRevertEnvelope, BlockHistoryRevertPrepareInput,
    BlockHistoryRevertUnavailable, BlockHistoryRevertView,
)
from gdp.block_history_revert_checkpoint import readonly_batch
from gdp.block_history_revert_logic import changes_for, materialized, preview_for
from gdp.block_history_revert_service import BlockHistoryRevertService
from gdp.block_history_revert_store import BlockHistoryRevertStore
from gdp.codec import parse_document
from gdp.contracts import new_id
from gdp.history_projection import document_change, document_version, snapshot_from_versions
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage
from test_mutation import changes, git

pytestmark = pytest.mark.integration


def decision(view: BlockHistoryRevertView, request_id: str | None = None) -> BlockHistoryRevertDecisionInput:
    return BlockHistoryRevertDecisionInput(request_id=request_id or new_id("req"), expected_preview_digest=view.preview_digest)


@pytest.mark.parametrize("action", ["get", "apply"])
def test_validly_signed_consistent_review_cannot_replace_actual_git_historical_value(revert_case: RevertCase, action: str) -> None:
    case = revert_case
    view = case.prepare()
    service = case.service
    raw = service.store.read(view.id)
    evidence = raw["envelope"]
    history = evidence["history"]
    old = history["before"]
    forged_source = old["source"].replace("체력 100", "체력 900").encode()
    forged = document_version(old["path"], blob_oid(forged_source), forged_source)
    comparison = document_change(case.document_id, snapshot_from_versions([forged]), snapshot_from_versions([history["after"]]))
    evidence["history"] = {**history, **comparison}
    envelope = BlockHistoryRevertEnvelope.model_validate(evidence)
    with readonly_batch(case.engine.storage):
        actual = case.engine.preview(changes_for(envelope), originals=case.engine._index())
    preview = preview_for(envelope, actual)
    raw.update(envelope=envelope.model_dump(mode="json"),
        change_set=changes_for(envelope).model_dump(mode="json", exclude_unset=True),
        prepared_document=materialized(envelope).decode(), engine_preview=actual)
    raw["view"].update(preview=preview.model_dump(mode="json"), preview_digest=preview.digest)
    # A valid operational signature and internally consistent source projections
    # cannot substitute for the historical commit's immutable actual Git tree.
    service.store._write(service.store.path(view.id), raw, 8 * 1024 * 1024)
    assert service.store.read(view.id)["prepared_document"] == materialized(envelope).decode()
    before = snapshot(case)
    if action == "get":
        with pytest.raises(ProjectError) as error:
            service.get(view.id)
        assert error.value.code == "history_revert_history_changed" and error.value.status == 409
    else:
        forged_view = BlockHistoryRevertView.model_validate(raw["view"])
        with pytest.raises(ProjectError) as error:
            service.apply(view.id, decision(forged_view), key="forged-history-apply-key")
        assert error.value.code == "history_revert_history_changed"
    assert snapshot(case) == before


@pytest.mark.parametrize("action", ["prepare", "get", "by_request", "apply", "discard"])
def test_late_authority_denial_overrides_private_record_error(revert_case: RevertCase, action: str) -> None:
    case = revert_case
    view = case.prepare()
    service = case.service
    revoked = False

    def check() -> None:
        if revoked:
            raise ProjectError("permission_revoked", "현재 접근 권한이 없습니다.", 403)

    def hidden_record(*args: Any, **kwargs: Any) -> Any:
        nonlocal revoked
        revoked = True
        raise ProjectError("private_fixture_missing", "비공개 내부 상태", 404)

    before = snapshot(case)
    with patch.object(service.store, "read", side_effect=hidden_record):
        with pytest.raises(ProjectError) as error:
            if action == "prepare":
                service.prepare(case.document_id, case.payload(), key="prepare-late-authority-key", authorize=check)
            elif action == "get":
                service.get(view.id, authorize=check)
            elif action == "by_request":
                service.by_request(case.document_id, view.request_id, authorize=check)
            else:
                getattr(service, action)(view.id, decision(view), key="decision-late-authority-key", authorize=check)
    assert error.value.status == 403 and error.value.code == "permission_revoked"
    assert snapshot(case) == before


def test_permission_revoked_after_durable_intent_prevents_first_original_publication(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    before = snapshot(case)
    original_write = case.engine.storage._write_state
    revoked = False

    def check() -> None:
        if revoked:
            raise ProjectError("permission_revoked", "현재 접근 권한이 없습니다.", 403)

    def write_intent(state: dict[str, Any]) -> None:
        nonlocal revoked
        original_write(state)
        if any(not entry["saved"] for entry in state["pending"]):
            revoked = True

    with patch.object(case.engine.storage, "_write_state", side_effect=write_intent):
        with pytest.raises(ProjectError) as error:
            case.service.apply(view.id, decision(view), key="revoked-before-publication-key", authorize=check)
    after = snapshot(case)
    assert revoked and error.value.status == 403
    assert {key: after[key] for key in ("originals", "head", "index")} == {key: before[key] for key in ("originals", "head", "index")}
    # A durable unsaved intent is recognized by GET, but only an explicit retry
    # may perform authorized recovery; inspection and shutdown remain inert.
    with patch.object(WorkspaceStorage, "recover") as recover, patch.object(WorkspaceStorage, "commit_selected") as flush:
        current = case.service.get(view.id)
        assert current.status == "ready" and current.receipt is None
        assert recover.call_count == flush.call_count == 0


def test_prepare_get_and_discard_never_change_original_head_index_or_existing_queue(revert_case: RevertCase) -> None:
    case = revert_case
    before = snapshot(case)
    with patch.object(WorkspaceStorage, "commit_selected") as flush, patch.object(WorkspaceStorage, "recover") as recover:
        view = case.prepare()
        reopened = case.service.get(view.id)
        discarded = case.service.discard(view.id, decision(view), key="discard-history-revert-key")
        assert view.preview == reopened.preview == discarded.preview and discarded.status == "discarded"
        assert flush.call_count == recover.call_count == 0
    assert snapshot(case) == before


def test_apply_saves_undo_uncommitted_and_the_user_commit_records_it(revert_case: RevertCase) -> None:
    case = revert_case
    before = snapshot(case)
    view = case.prepare()
    with patch.object(WorkspaceStorage, "commit_selected") as commit:
        result = case.service.apply(view.id, decision(view), key="apply-history-revert-key")
        assert commit.call_count == 0
    assert result.status == "applied" and result.receipt is not None and result.receipt.saved
    assert not result.receipt.committed and result.receipt.commit_oid is None and not result.receipt.synced
    assert result.checkpoint_status == "not_started" and result.checkpoint is None
    path = case.engine.storage.repo / view.preview.path
    assert path.read_bytes() == case.original_source
    assert git(case.engine.storage.repo, "rev-parse", "HEAD") == case.head_oid
    assert case.engine.storage.status()["pending_count"] == 1
    assert (case.engine.storage.repo / ".git/index").read_bytes() == before["index"]
    assert snapshot(case)["originals"]["docs/combat/doc_other.md"] == before["originals"]["docs/combat/doc_other.md"]
    commit_oid = commit_pending(case.engine.storage)["operations"][0]["commit_oid"]
    assert git(case.engine.storage.repo, "rev-parse", "HEAD^") == case.head_oid
    message = git(case.engine.storage.repo, "show", "-s", "--format=%B", commit_oid)
    assert "Operation-ID: " + result.receipt.operation_id in message
    assert git(case.engine.storage.repo, "show", f"{commit_oid}:{view.preview.path}").encode().rstrip() == case.original_source.rstrip()
    assert git(case.engine.storage.repo, "show", f"{case.commit_oid}:{view.preview.path}").encode().rstrip() == case.applied_source.rstrip()
    reopened = case.service.get(view.id)
    assert reopened.receipt is not None and reopened.receipt.committed and reopened.receipt.commit_oid == commit_oid


def test_same_apply_replay_returns_exact_receipt_after_restart_without_second_commit(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    payload = decision(view)
    first = case.service.apply(view.id, payload, key="apply-history-revert-key")
    after = snapshot(case)
    reopened = BlockHistoryRevertService(MutationEngine(WorkspaceStorage(case.engine.storage.repo, case.engine.storage.state)), case.project_id)
    second = reopened.apply(view.id, payload, key="apply-history-revert-key")
    assert second.receipt == first.receipt and snapshot(case) == after


def test_prepare_ack_loss_is_recovered_by_request_get_and_exact_generation_key(revert_case: RevertCase) -> None:
    case = revert_case
    service, payload = case.service, case.payload()
    with patch.object(service.store, "remember", side_effect=OSError("fixture lost ledger ACK")):
        with pytest.raises(OSError):
            service.prepare(case.document_id, payload, key="prepare-history-revert-key")
    recovered = case.service.by_request(case.document_id, payload.request_id)
    assert recovered.status == "ready"
    assert case.service.prepare(case.document_id, payload, key="prepare-history-revert-key").id == recovered.id
    assert snapshot(case)["head"] == case.head_oid


def test_duplicate_prepare_key_cannot_change_head_or_document_digest(revert_case: RevertCase) -> None:
    case = revert_case
    payload = case.payload()
    case.service.prepare(case.document_id, payload, key="prepare-history-revert-key")
    other = payload.model_copy(update={"expected_document_digest": "f" * 64})
    with pytest.raises(ProjectError) as error:
        case.service.prepare(case.document_id, other, key="prepare-history-revert-key")
    assert error.value.code == "idempotency_conflict"


@pytest.mark.parametrize("winner", ["apply", "discard"])
def test_apply_and_discard_have_one_durable_winner(revert_case: RevertCase, winner: str) -> None:
    case = revert_case
    view = case.prepare()
    first = getattr(case.service, winner)(view.id, decision(view), key=f"winner-{winner}-history-revert")
    before = snapshot(case)
    loser = "discard" if winner == "apply" else "apply"
    with pytest.raises(ProjectError) as error:
        getattr(case.service, loser)(view.id, decision(view), key=f"loser-{loser}-history-revert")
    assert error.value.status == 409 and snapshot(case) == before
    assert first.status == ("applied" if winner == "apply" else "discarded")


def test_stale_full_document_review_does_not_overwrite_unrelated_block_edit(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    document = case.engine.document(case.document_id)
    other = next(block for block in document["blocks"] if block["id"] == "blk_history_other")
    case.engine.apply(changes({"op": "replace_block", "resource_id": case.document_id, "block_id": other["id"],
        "expected_digest": other["digest"], "body": "사용자가 나중에 바꾼 다른 블록 778.\n"}), idempotency_key="later-other-block-save-key")
    before = snapshot(case)
    with pytest.raises(ProjectError):
        case.service.apply(view.id, decision(view), key="stale-history-revert-apply")
    assert snapshot(case) == before


def test_target_changed_after_historical_commit_is_closed_unavailable(revert_case: RevertCase) -> None:
    case = revert_case
    block = next(block for block in case.engine.document(case.document_id)["blocks"] if block["id"] == case.block_id)
    case.engine.apply(changes({"op": "replace_block", "resource_id": case.document_id, "block_id": case.block_id,
        "expected_digest": block["digest"], "body": "나중에 바뀐 대상 120.\n"}), idempotency_key="later-target-block-save-key")
    payload = case.payload().model_copy(update={"expected_document_digest": hashlib.sha256((case.engine.storage.repo / "docs/combat/doc_history.md").read_bytes()).hexdigest()})
    before = snapshot(case)
    value = case.service.prepare(case.document_id, payload, key="changed-target-prepare-key")
    assert isinstance(value, BlockHistoryRevertUnavailable) and value.reason == "changed_block"
    assert snapshot(case) == before


def test_target_moved_to_other_owner_is_unavailable_with_only_verified_location(revert_case: RevertCase) -> None:
    case = revert_case
    docs = [case.engine.resource(identity) for identity in (case.document_id, "doc_other")]
    moved = changes({"op": "move_blocks", "source_id": case.document_id, "target_id": "doc_other",
        "block_ids": [case.block_id], "after_block_id": "blk_other"},
        read_set=[{"resource_id": doc["id"], "kind": "resource", "digest": doc["digest"]} for doc in docs])
    case.engine.apply(moved, idempotency_key="move-historical-block-key")
    commit_pending(case.engine.storage)
    payload = case.payload().model_copy(update={"head_oid": git(case.engine.storage.repo, "rev-parse", "HEAD"),
        "expected_document_digest": case.engine.resource(case.document_id)["digest"]})
    before = snapshot(case)
    value = case.service.prepare(case.document_id, payload, key="moved-target-prepare-key")
    assert isinstance(value, BlockHistoryRevertUnavailable) and value.reason == "moved_owner"
    assert value.current_location is not None and value.current_location.document_id == "doc_other"
    assert "999" not in value.model_dump_json() and "110" not in value.model_dump_json()
    assert snapshot(case) == before


def test_pending_other_block_save_is_preserved_uncommitted_with_the_undo(revert_case: RevertCase) -> None:
    case = revert_case
    other = next(block for block in case.engine.document(case.document_id)["blocks"] if block["id"] == "blk_history_other")
    case.engine.apply(changes({"op": "replace_block", "resource_id": case.document_id, "block_id": other["id"],
        "expected_digest": other["digest"], "body": "아직 커밋 전인 다른 블록 778.\n"}), idempotency_key="pending-other-block-original")
    payload = case.payload().model_copy(update={"expected_document_digest": case.engine.resource(case.document_id)["digest"]})
    before = snapshot(case)
    view = case.service.prepare(case.document_id, payload, key="pending-original-prepare-key")
    assert isinstance(view, BlockHistoryRevertView) and snapshot(case) == before
    result = case.service.apply(view.id, decision(view), key="pending-original-apply-key")
    assert result.receipt is not None and result.receipt.saved and not result.receipt.committed and result.checkpoint is None
    repo = case.engine.storage.repo
    assert git(repo, "rev-parse", "HEAD") == case.head_oid
    raw = (repo / view.preview.path).read_text()
    assert "체력 100" in raw and "다른 블록 778" in raw
    assert case.engine.storage.status()["pending_count"] == 2


def test_unrelated_pending_user_save_is_not_committed_by_undo(revert_case: RevertCase) -> None:
    case = revert_case
    other = next(block for block in case.engine.document("doc_other")["blocks"] if block["id"] == "blk_other")
    case.engine.apply(changes({"op": "replace_block", "resource_id": "doc_other", "block_id": other["id"],
        "expected_digest": other["digest"], "body": "사용자가 아직 커밋하지 않은 다른 문서 555.\n"}), idempotency_key="unrelated-user-save")
    other_path = case.engine.storage.repo / case.engine.resource("doc_other")["path"]
    user_bytes = other_path.read_bytes()
    view = case.prepare()
    result = case.service.apply(view.id, decision(view), key="unrelated-pending-apply-key")
    assert result.receipt is not None and result.receipt.saved and not result.receipt.committed
    repo = case.engine.storage.repo
    assert git(repo, "rev-parse", "HEAD") == case.head_oid
    changes_now = {item["path"] for item in case.engine.storage.working_changes()["files"]}
    assert changes_now == {view.preview.path, case.engine.resource("doc_other")["path"]}
    assert other_path.read_bytes() == user_bytes and b"555" not in git(repo, "show", f"HEAD:{case.engine.resource('doc_other')['path']}").encode()


def test_retry_after_user_commit_returns_the_same_applied_undo(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    payload, key = decision(view), "retry-after-user-commit-key"
    saved = case.service.apply(view.id, payload, key=key)
    assert saved.receipt is not None and saved.receipt.saved and not saved.receipt.committed
    before = snapshot(case)
    with patch.object(case.engine.storage, "commit_selected") as flush:
        reopened = case.service.get(view.id)
        assert reopened.receipt == saved.receipt and flush.call_count == 0
    assert snapshot(case) == before
    commit_oid = commit_pending(case.engine.storage, "사용자 커밋")["operations"][0]["commit_oid"]
    finished = case.service.apply(view.id, payload, key=key)
    assert finished.status == "applied" and finished.receipt is not None and finished.receipt.committed
    assert finished.receipt.operation_id == saved.receipt.operation_id and finished.receipt.commit_oid == commit_oid
    assert git(case.engine.storage.repo, "rev-list", "--count", f"{case.head_oid}..HEAD") == "1"
    assert case.service.apply(view.id, payload, key=key).receipt == finished.receipt


def test_saved_mutation_ack_loss_recovers_real_receipt_before_stale_body_checks(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    payload, key, service = decision(view), "lost-saved-ack-apply-key", case.service
    original_write = service.store.write

    def lose_ack(raw: dict[str, Any]) -> None:
        if raw["view"]["status"] == "applied":
            raise OSError("fixture ACK lost after actual mutation")
        original_write(raw)

    with patch.object(service.store, "write", side_effect=lose_ack):
        with pytest.raises(OSError):
            service.apply(view.id, payload, key=key)
    assert (case.engine.storage.repo / view.preview.path).read_bytes() == case.original_source
    before = snapshot(case)
    recovered = case.service.get(view.id)
    assert recovered.receipt is not None and recovered.receipt.saved and not recovered.receipt.committed
    assert snapshot(case) == before
    result = case.service.apply(view.id, payload, key=key)
    assert result.receipt is not None and result.receipt.saved and not result.receipt.committed
    assert git(case.engine.storage.repo, "rev-parse", "HEAD") == case.head_oid


def test_exact_original_intent_only_retry_does_not_accept_a_new_decision_key(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    payload, key, service = decision(view), "intent-only-apply-key", case.service
    with patch.object(case.engine, "apply", side_effect=ProjectError("permission_revoked", "fixture stops after intent", 403)):
        with pytest.raises(ProjectError):
            service.apply(view.id, payload, key=key)
    staged = case.service.get(view.id)
    assert staged.status == "ready" and staged.checkpoint_status == "not_started" and staged.receipt is None
    with pytest.raises(ProjectError):
        case.service.apply(view.id, decision(view), key="different-intent-retry-key")
    receipt = case.service.apply(view.id, payload, key=key).receipt
    assert receipt is not None and receipt.saved and not receipt.committed


def test_unknown_original_is_not_guessed_during_get_or_same_key_recovery(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    path = case.engine.storage.repo / view.preview.path
    path.write_bytes(path.read_bytes() + b"external edit not in pending queue\n")
    before = snapshot(case)
    with pytest.raises(ProjectError):
        case.service.apply(view.id, decision(view), key="unknown-original-apply-key")
    assert snapshot(case) == before


def test_unsaved_mutation_get_never_claims_applied_or_recovers_and_same_key_can_resume(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    payload, key = decision(view), "interrupted-unsaved-undo-key"
    with patch.object(case.engine.storage, "_replace_file", side_effect=OSError("fixture interrupted original publication")):
        with pytest.raises(OSError):
            case.service.apply(view.id, payload, key=key)
    before = snapshot(case)
    with patch.object(case.engine.storage, "recover") as recover, patch.object(case.engine.storage, "commit_selected") as flush:
        value = case.service.get(view.id)
        assert value.status == "ready" and value.receipt is None and value.checkpoint_status == "not_started"
        assert value.error is not None and value.error.code == "history_revert_recovery_required"
        assert recover.call_count == flush.call_count == 0
    assert snapshot(case) == before
    result = case.service.apply(view.id, payload, key=key)
    assert result.receipt is not None and result.receipt.saved and not result.receipt.committed
    assert (case.engine.storage.repo / view.preview.path).read_bytes() == case.original_source
    assert git(case.engine.storage.repo, "rev-parse", "HEAD") == case.head_oid


def test_interrupted_original_already_projected_is_recognized_only_on_explicit_recovery(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    payload, key = decision(view), "after-replace-before-saved-flag-key"
    original = case.engine.storage._replace_file

    def write_then_interrupt(relative: str, value: Any) -> None:
        original(relative, value)
        raise OSError("fixture interrupted after original replace")

    with patch.object(case.engine.storage, "_replace_file", side_effect=write_then_interrupt):
        with pytest.raises(OSError):
            case.service.apply(view.id, payload, key=key)
    assert (case.engine.storage.repo / view.preview.path).read_bytes() == case.original_source
    before = snapshot(case)
    assert case.service.get(view.id).receipt is None
    assert snapshot(case) == before
    result = case.service.apply(view.id, payload, key=key)
    assert result.receipt is not None and result.receipt.saved and not result.receipt.committed


def test_unsaved_recovery_refuses_third_party_bytes_and_preserves_pending_state(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    payload, key = decision(view), "unsaved-third-party-edit-key"
    with patch.object(case.engine.storage, "_replace_file", side_effect=OSError("fixture original not yet published")):
        with pytest.raises(OSError):
            case.service.apply(view.id, payload, key=key)
    path = case.engine.storage.repo / view.preview.path
    path.write_bytes(path.read_bytes().replace(b"110", b"120"))
    before = snapshot(case)
    with pytest.raises(ProjectError):
        case.service.apply(view.id, payload, key=key)
    assert snapshot(case) == before


@pytest.mark.parametrize("stage", ["prepare", "get", "apply", "discard"])
def test_denied_before_operation_exposes_no_raw_review_or_writes(revert_case: RevertCase, stage: str) -> None:
    case = revert_case
    view = case.prepare()
    before = snapshot(case)

    def denied() -> None:
        raise ProjectError("permission_revoked", "fixture permission revoked", 403)

    with pytest.raises(ProjectError) as error:
        if stage == "prepare":
            case.service.prepare(case.document_id, case.payload(), key="denied-prepare-history-key", authorize=denied)
        elif stage == "get":
            case.service.get(view.id, authorize=denied)
        else:
            getattr(case.service, stage)(view.id, decision(view), key=f"denied-{stage}-history-key", authorize=denied)
    assert error.value.status == 403 and snapshot(case) == before


def test_request_lookup_is_bound_to_the_same_opened_document(revert_case: RevertCase) -> None:
    case = revert_case
    view = case.prepare()
    assert case.service.by_request(case.document_id, view.request_id).id == view.id
    with pytest.raises(ProjectError) as error:
        case.service.by_request("doc_other", view.request_id)
    assert error.value.status == 404
