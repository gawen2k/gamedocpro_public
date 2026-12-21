"""Single-cell inverse saves (never committed by the feature), preserved originals and exact ACK recovery."""

from __future__ import annotations

import json
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from git_commit_helpers import commit_pending
from cell_history_revert_fixture import COLUMN, NOTE, ROW, SCHEMA_PATH, SHARD_PATH, SHEET, cell_case, decision, snapshot
from gdp.cell_history_revert_contracts import CellHistoryRevertUnavailable
from gdp.cell_history_revert_service import CellHistoryRevertService
from gdp.contracts import row_shard
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_codec import parse_rows, parse_schema
from gdp.storage import WorkspaceStorage, digest
from test_mutation import changes, git

pytestmark = pytest.mark.integration


def edit(case, value, column=NOTE):
    schema = parse_schema(case.sources[SCHEMA_PATH])
    row = parse_rows(case.sources[SHARD_PATH], schema.schema, row_shard(ROW))[ROW]
    return case.engine.apply(changes({"op": "patch_cells", "sheet_id": SHEET, "expected_schema_digest": schema.digest,
        "cells": [{"row_id": ROW, "column_id": column, "expected_row_digest": row.digest, "value": value}]}),
        idempotency_key="edit-" + str(value))


def test_prepare_get_request_lookup_and_discard_never_publish_saved_pending_sources(cell_case):
    edit(cell_case, "새로운 다른 셀 888")
    before = snapshot(cell_case)
    with patch.object(cell_case.engine.storage, "commit_selected", side_effect=AssertionError("review commit forbidden")), patch.object(
            cell_case.engine.storage, "recover", side_effect=AssertionError("review recovery forbidden")):
        view = cell_case.prepare()
        service = cell_case.service
        assert service.get(view.id) == view
        assert service.by_request(SHEET, view.request_id) == view
        assert service.discard(view.id, decision(view), key="discard-cell").status == "discarded"
    assert snapshot(cell_case) == before


def pending_ids(case):
    return [entry["operation_id"] for entry in case.engine.storage._load()["pending"]]


def test_cell_apply_saves_one_exact_inverse_and_never_commits(cell_case):
    edit_result = edit(cell_case, "새로운 다른 셀 888")
    before, sources = snapshot(cell_case), cell_case.sources
    view = cell_case.prepare()
    payload = decision(view)
    storage = cell_case.engine.storage
    with patch.object(storage, "commit_selected", side_effect=AssertionError("cell undo must not commit")):
        result = cell_case.service.apply(view.id, payload, key="apply-one-cell")
    assert result.status == "applied" and result.receipt.saved and not result.receipt.committed
    assert result.receipt.commit_oid is None and result.checkpoint is None and result.checkpoint_status == "not_started"
    assert git(storage.repo, "rev-parse", "HEAD") == before["head"]
    assert pending_ids(cell_case) == [edit_result["operation_id"], result.receipt.operation_id]
    inverse = storage._load()["pending"][-1]
    assert sorted(inverse["files"]) == [SHARD_PATH] and inverse["expected"][SHARD_PATH] == digest(sources[SHARD_PATH])
    assert all(proof in inverse["message"] for proof in (cell_case.commit_oid, view.preview.parent_oid, ROW, COLUMN))
    assert snapshot(cell_case)["index"] == before["index"]
    assert all(snapshot(cell_case)["originals"][path] == raw for path, raw in before["originals"].items() if path != SHARD_PATH)
    schema = parse_schema(sources[SCHEMA_PATH])
    row = parse_rows(cell_case.sources[SHARD_PATH], schema.schema, row_shard(ROW))[ROW]
    assert row.row.values == {COLUMN: 100, NOTE: "새로운 다른 셀 888"}
    changed = {item["path"] for item in storage.working_changes()["files"]}
    assert SHARD_PATH in changed
    after = snapshot(cell_case)
    assert cell_case.service.apply(view.id, payload, key="apply-one-cell").receipt == result.receipt
    assert snapshot(cell_case) == after
    # The user commits on the 변경 사항 screen; the same request then reports the commit.
    commit = commit_pending(storage)["operations"][-1]["commit_oid"]
    assert storage.read_at_commit(commit, SHARD_PATH) == cell_case.sources[SHARD_PATH]
    replay = cell_case.service.apply(view.id, payload, key="apply-one-cell")
    assert replay.receipt.committed and replay.receipt.commit_oid == commit
    assert replay.receipt.operation_id == result.receipt.operation_id
    assert cell_case.service.get(view.id).receipt == replay.receipt


def test_unrelated_pending_user_save_stays_uncommitted_and_joint_user_commit_resolves(cell_case):
    service, view = cell_case.service, cell_case.prepare()
    storage = cell_case.engine.storage
    storage.save({"settings/settings_new.json": b'{"id":"settings_new","note":"keep 888"}\n'},
        {"settings/settings_new.json": None}, operation_id="op_unrelated", request_id="req_unrelated",
        idempotency_key="unrelated-before-decision", fingerprint="b" * 64, message="unrelated saved original")
    before = snapshot(cell_case)
    current = service.get(view.id)
    assert current.status == "ready" and current.preview_digest == view.preview_digest
    payload = decision(view)
    result = service.apply(view.id, payload, key="apply-scoped-after-unrelated")
    assert result.receipt.saved and not result.receipt.committed
    assert git(storage.repo, "rev-parse", "HEAD") == before["head"]
    assert pending_ids(cell_case) == ["op_unrelated", result.receipt.operation_id]
    assert git(storage.repo, "ls-tree", "--name-only", "HEAD", "settings/") == ""
    assert (storage.repo / "settings/settings_new.json").read_bytes() == before["originals"]["settings/settings_new.json"]
    # One user commit of both saves (a multi-operation commit) still resolves the receipt.
    summary = commit_pending(storage, "사용자 커밋", per_operation=False)
    assert {item["operation_id"] for item in summary["operations"]} == {"op_unrelated", result.receipt.operation_id}
    replay = service.apply(view.id, payload, key="apply-scoped-after-unrelated")
    assert replay.receipt.committed and replay.receipt.commit_oid == summary["operations"][0]["commit_oid"]


def test_cell_changed_since_historical_commit_has_typed_comparison_and_no_force_authority(cell_case):
    edit(cell_case, 130, COLUMN)
    before = snapshot(cell_case)
    result = cell_case.service.prepare(SHEET, cell_case.payload(), key="changed-cell-prepare")
    assert isinstance(result, CellHistoryRevertUnavailable) and result.reason == "changed_cell"
    assert [side.value for side in (result.historical_before, result.historical_after, result.current_cell)] == [100, 120, 130]
    assert snapshot(cell_case) == before


@pytest.mark.parametrize("change", ["cell", "other_cell", "schema_raw", "shard_raw", "head"])
def test_prepared_cell_review_refuses_any_later_bound_source_change(cell_case, change):
    view = cell_case.prepare()
    if change in {"cell", "other_cell"}:
        edit(cell_case, 130 if change == "cell" else "후속 다른 셀", COLUMN if change == "cell" else NOTE)
    elif change == "head":
        git(cell_case.engine.storage.repo, "commit", "--allow-empty", "-qm", "external Git head")
    else:
        path = SCHEMA_PATH if change == "schema_raw" else SHARD_PATH
        (cell_case.engine.storage.repo / path).write_bytes(cell_case.sources[path] + b" ")
    before = snapshot(cell_case)
    with pytest.raises(ProjectError) as error:
        cell_case.service.apply(view.id, decision(view), key="stale-cell-apply")
    assert error.value.status in {409, 412, 422} and snapshot(cell_case) == before


def test_saved_mutation_ack_loss_is_reconciled_before_stale_current_row_checks(cell_case):
    service, view = cell_case.service, cell_case.prepare()
    payload, write = decision(view), service.store.write
    def lose_ack(raw):
        if raw["view"]["status"] == "applied":
            raise OSError("saved inverse ACK lost")
        write(raw)
    with patch.object(service.store, "write", side_effect=lose_ack):
        with pytest.raises(OSError):
            service.apply(view.id, payload, key="saved-cell-lost-ack")
    before = snapshot(cell_case)
    current = service.get(view.id)
    assert current.status == "applied" and current.receipt.saved and not current.receipt.committed
    assert snapshot(cell_case) == before
    replay = service.apply(view.id, payload, key="saved-cell-lost-ack")
    assert not replay.receipt.committed and replay.receipt.operation_id == current.receipt.operation_id
    assert snapshot(cell_case) == before


@pytest.mark.parametrize("published", [False, True])
def test_unsaved_cell_get_never_recovers_or_claims_applied_same_key_restart_can_resume(cell_case, published):
    service, view = cell_case.service, cell_case.prepare()
    payload, replace = decision(view), cell_case.engine.storage._replace_file
    def fail(path, source):
        if published:
            replace(path, source)
        raise OSError("interrupted original publication")
    with patch.object(cell_case.engine.storage, "_replace_file", side_effect=fail):
        with pytest.raises(OSError):
            service.apply(view.id, payload, key="unsaved-cell-key")
    before = snapshot(cell_case)
    current = service.get(view.id)
    assert current.status == "ready" and current.receipt is None and current.error.code == "cell_history_revert_recovery_required"
    assert snapshot(cell_case) == before
    restarted = CellHistoryRevertService(MutationEngine(WorkspaceStorage(cell_case.engine.storage.repo, cell_case.engine.storage.state)), cell_case.project_id)
    with pytest.raises(ProjectError):
        restarted.discard(view.id, decision(view), key="unsaved-cell-discard")
    result = restarted.apply(view.id, payload, key="unsaved-cell-key")
    assert result.status == "applied" and result.receipt.saved and not result.receipt.committed
    assert git(cell_case.engine.storage.repo, "rev-parse", "HEAD") == before["head"]


def test_unsaved_cell_resume_refuses_unknown_third_party_bytes(cell_case):
    service, view = cell_case.service, cell_case.prepare()
    payload = decision(view)
    with patch.object(cell_case.engine.storage, "_replace_file", side_effect=OSError("stop")):
        with pytest.raises(OSError): service.apply(view.id, payload, key="unsaved-cell-external")
    (cell_case.engine.storage.repo / SHARD_PATH).write_bytes(cell_case.applied_shard + b"external data\n")
    before = snapshot(cell_case)
    with pytest.raises(ProjectError):
        service.apply(view.id, payload, key="unsaved-cell-external")
    assert snapshot(cell_case) == before


@pytest.mark.parametrize("change", ["new_pending", "external_head", "already_committed"])
def test_saved_inverse_retry_never_commits_unrelated_new_queue_or_external_head(cell_case, change):
    service, view = cell_case.service, cell_case.prepare()
    payload, write = decision(view), service.store.write
    def lose_ack(raw):
        if raw["view"]["status"] == "applied": raise OSError("lost saved ACK")
        write(raw)
    with patch.object(service.store, "write", side_effect=lose_ack):
        with pytest.raises(OSError): service.apply(view.id, payload, key="saved-cell-boundary")
    if change == "new_pending":
        cell_case.engine.storage.save({"settings/settings_new.json": b'{"id":"settings_new"}\n'},
            {"settings/settings_new.json": None}, operation_id="op_new", request_id="req_new",
            idempotency_key="new-work", fingerprint="a" * 64, message="new work outside cell undo")
    elif change == "external_head":
        git(cell_case.engine.storage.repo, "commit", "--allow-empty", "-qm", "external after save")
    else:
        commit_pending(cell_case.engine.storage)  # the user commits on the 변경 사항 screen
    before = snapshot(cell_case)
    with patch.object(cell_case.engine.storage, "commit_selected", side_effect=AssertionError("retry must not commit")):
        result = service.apply(view.id, payload, key="saved-cell-boundary")
    assert result.receipt.saved and result.receipt.committed == (change == "already_committed")
    assert snapshot(cell_case) == before


def test_cell_apply_checks_current_authority_after_durable_intent_before_original(cell_case):
    revoked = []
    service, view = cell_case.service, cell_case.prepare()
    payload = decision(view)
    state_write = cell_case.engine.storage._write_state
    def persist(state):
        state_write(state)
        if any(not item["saved"] for item in state["pending"]): revoked.append(True)
    def authorize():
        if revoked: raise ProjectError("denied", "late authority loss", 403)
    with patch.object(cell_case.engine.storage, "_write_state", side_effect=persist), patch.object(
            cell_case.engine.storage, "_replace_file", side_effect=AssertionError("denied original must not publish")):
        with pytest.raises(ProjectError) as error:
            service.apply(view.id, payload, key="cell-late-revoke", authorize=authorize)
    assert error.value.status == 403 and cell_case.sources[SHARD_PATH] == cell_case.applied_shard
    assert not json.loads(cell_case.engine.storage._journal.read_bytes())["pending"][0]["saved"]


def test_growing_selected_shard_read_stays_bounded_and_never_publishes(cell_case):
    import gdp.cell_history_revert_logic as logic
    real_bound, real_fdopen = logic._bounded_file, logic.os.fdopen
    reads = []
    path = cell_case.engine.storage.repo / SHARD_PATH
    original = path.read_bytes()
    @contextmanager
    def growing(descriptor, *args, **kwargs):
        with real_fdopen(descriptor, *args, **kwargs) as handle:
            class BoundedReader:
                def read(self, size):
                    reads.append(size)
                    path.write_bytes(original + b" " * (1048577 - len(original)))
                    return handle.read(size)
            yield BoundedReader()
    def bounded(storage, relative, limit):
        if relative != SHARD_PATH: return real_bound(storage, relative, limit)
        with patch.object(logic.os, "fdopen", side_effect=growing):
            return real_bound(storage, relative, limit)
    before = snapshot(cell_case)
    with patch.object(logic, "_bounded_file", side_effect=bounded):
        with pytest.raises(ProjectError) as error:
            cell_case.prepare()
    assert error.value.status in {412, 413} and reads == [1048577]
    after = snapshot(cell_case)
    assert after["head"] == before["head"] and after["index"] == before["index"] and after["journal"] == before["journal"]
    assert after["originals"][SCHEMA_PATH] == before["originals"][SCHEMA_PATH]


def test_cell_review_does_not_impose_block_specific_limit_on_unrelated_document(cell_case):
    from block_history_revert_fixture import revert_source
    repo = cell_case.engine.storage.repo
    (repo / "docs/general").mkdir(parents=True)
    (repo / "docs/general/doc_large.md").write_bytes(revert_source("큰 다른 문서\n" * 30000, document_id="doc_large", block_id="blk_large"))
    git(repo, "add", "--", "docs")
    git(repo, "commit", "-qm", "existing large unrelated document")
    # This is the normal reopen reconciliation, outside the reviewed action.
    cell_case.engine = MutationEngine(WorkspaceStorage(repo, cell_case.engine.storage.state / "fresh"))
    cell_case.engine.storage.status()
    before = snapshot(cell_case)
    assert cell_case.prepare().status == "ready" and snapshot(cell_case) == before
