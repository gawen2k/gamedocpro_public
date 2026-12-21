"""Authenticated operational records bind original bytes, preview and decisions."""

from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from block_history_revert_fixture import contract_record
from gdp.block_history_revert_store import BlockHistoryRevertStore
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage


@pytest.fixture
def revert_store(tmp_path: Path) -> BlockHistoryRevertStore:
    state = tmp_path / "private"
    state.mkdir(mode=0o700)
    # Store unit tests use no Git/DB/processes. Actual history and mutation
    # publication are covered by the service's temporary Git integrations.
    storage = cast(WorkspaceStorage, SimpleNamespace(state=state, repo=tmp_path / "untouched-originals"))
    return BlockHistoryRevertStore(storage, "proj_revert")


def test_signed_store_round_trips_exact_review_and_original_request(revert_store: BlockHistoryRevertStore) -> None:
    raw = contract_record()
    revert_store.write(raw)
    restored = revert_store.read(raw["view"]["id"])
    assert restored == raw
    key = "prepare-history-revert-key"
    revert_store.remember(key, raw["view"]["request_id"], raw["fingerprint"], raw["view"]["id"])
    assert revert_store.replay(key, raw["view"]["request_id"], raw["fingerprint"]) == raw["view"]["id"]
    assert not revert_store.storage.repo.exists()


def test_modified_unsigned_bytes_do_not_rewrite_originals(revert_store: BlockHistoryRevertStore) -> None:
    raw = contract_record()
    revert_store.write(raw)
    path = revert_store.path(raw["view"]["id"])
    source = path.read_bytes()
    path.write_bytes(source.replace("체력 110".encode(), "체력 120".encode()))
    with pytest.raises(ProjectError):
        revert_store.read(raw["view"]["id"])
    assert not revert_store.storage.repo.exists()


@pytest.mark.parametrize("field", ["change_set", "prepared_document", "view_owner", "history_source", "history_blob", "original_request", "action", "preview", "source_digest", "engine_target"])
def test_valid_signature_does_not_excuse_wrong_source_or_action_crosslinks(revert_store: BlockHistoryRevertStore, field: str) -> None:
    raw = contract_record()
    if field == "change_set":
        raw["change_set"]["operations"][0]["body"] = "caller text"
    elif field == "prepared_document":
        raw[field] = raw[field].replace("777", "778")
    elif field == "view_owner":
        raw["view"]["project_id"] = "proj_other"
    elif field == "history_source":
        raw["envelope"]["history"]["before"]["source"] += "additional old text"
    elif field == "history_blob":
        raw["envelope"]["history"]["before"]["blob_oid"] = "f" * 40
    elif field == "original_request":
        raw["envelope"]["input"]["request_id"] = "req_other"
    elif field == "action":
        raw["actions"] = {"req_forged": {"fingerprint": "f" * 64, "key_hash": "f" * 64}}
    elif field == "preview":
        raw["view"]["preview"]["digest"] = raw["view"]["preview_digest"] = "f" * 64
    elif field == "source_digest":
        raw["envelope"]["source_digest"] = "f" * 64
    else:
        raw["engine_preview"]["changed_paths"] = ["docs/combat/doc_other.md"]
    revert_store._write(revert_store.path(raw["view"]["id"]), raw, 8 * 1024 * 1024)
    with pytest.raises(ProjectError):
        revert_store.read(raw["view"]["id"])


def test_same_key_or_request_cannot_claim_changed_prepare_body(revert_store: BlockHistoryRevertStore) -> None:
    raw = contract_record()
    revert_store.write(raw)
    key = "prepare-history-revert-key"
    revert_store.remember(key, raw["view"]["request_id"], raw["fingerprint"], raw["view"]["id"])
    with pytest.raises(ProjectError) as error:
        revert_store.replay(key, raw["view"]["request_id"], "f" * 64)
    assert error.value.code == "idempotency_conflict"


def test_ledger_ack_loss_recovers_original_signed_generation_claim(revert_store: BlockHistoryRevertStore) -> None:
    raw = contract_record()
    revert_store.write(raw)
    assert revert_store.replay("prepare-history-revert-key", raw["view"]["request_id"], raw["fingerprint"]) == raw["view"]["id"]


def test_valid_ledger_cannot_transplant_a_ticket_to_another_generation(revert_store: BlockHistoryRevertStore) -> None:
    raw = contract_record()
    revert_store.write(raw)
    ledger = {"entries": {raw["key_hash"]: {"request_id": "req_other", "fingerprint": raw["fingerprint"], "job_id": raw["view"]["id"]}}}
    revert_store._write(revert_store.root / "requests.json", ledger, 1024 * 1024)
    with pytest.raises(ProjectError):
        revert_store.replay("prepare-history-revert-key", "req_other", raw["fingerprint"])


def test_foreign_project_key_cannot_authenticate_undo_record(revert_store: BlockHistoryRevertStore, tmp_path: Path) -> None:
    raw = contract_record()
    revert_store.write(raw)
    foreign_state = tmp_path / "foreign-state"
    foreign_state.mkdir(mode=0o700)
    foreign = BlockHistoryRevertStore(cast(WorkspaceStorage, SimpleNamespace(state=foreign_state)), "proj_foreign")
    foreign.directory()
    foreign._key_path().write_bytes(revert_store._key_path().read_bytes())
    foreign._key_path().chmod(0o600)
    foreign.path(raw["view"]["id"]).write_bytes(revert_store.path(raw["view"]["id"]).read_bytes())
    foreign.path(raw["view"]["id"]).chmod(0o600)
    with pytest.raises(ProjectError):
        foreign.read(raw["view"]["id"])
