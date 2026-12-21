"""Signed review/request identity, cold observation and physical rebinding."""
from __future__ import annotations

import copy
import hashlib
import os
import shutil

import pytest

from gdp.contracts import new_id
from gdp.project_config import ProjectError
from gdp.project_restore_binding import VerifiedProofIdentity
from gdp.sheet_schema_review_contracts import SheetSchemaReviewPrepareInput
from gdp.sheet_schema_review_store import SheetSchemaReviewStore
from gdp.storage import WorkspaceStorage
from test_sheet_schema_review_api import ready, schema_case, start, storage_for, tree
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration


def stored(api):
    _, _, _, _, payload = schema_case(api)
    key = new_id("req")
    value = ready(api, payload, key=key)
    store = SheetSchemaReviewStore(storage_for(api), api.project_id)
    return store, store.read(value["id"]), payload, key


def test_cold_store_reads_never_create_a_key_directory_or_journal(workspace_api):
    storage = storage_for(workspace_api)
    store = SheetSchemaReviewStore(storage, workspace_api.project_id)
    before = tree(storage.state)
    assert store.job_ids() == [] and store.ledger() == {"entries": {}}
    assert store.replay("cold-request-key-000", new_id("req"), "a" * 64) is None
    with pytest.raises(ProjectError) as missing:
        store.read("sreview_" + "0" * 32)
    assert missing.value.status == 404
    assert tree(storage.state) == before and not store.root.exists() and not store._key_path().exists()


@pytest.mark.parametrize("fault", ["hmac", "scope", "projection"])
def test_hmac_or_authenticated_fixed_scope_projection_damage_is_read_only_rejection(workspace_api, fault):
    store, raw, _, _ = stored(workspace_api)
    path = store.path(raw["view"]["id"])
    if fault == "hmac":
        source = path.read_bytes()
        assert b'"signature"' in source
        path.write_bytes(source.replace(b'"signature": "', b'"signature": "0', 1))
    else:
        damaged = copy.deepcopy(raw)
        if fault == "scope":
            damaged["scope"]["repo"] += "-foreign"
        else:
            schema_path = f"sheets/{raw['input']['sheet_id']}/schema.json"
            damaged["projected"][schema_path] += "\n"
        store._write(path, damaged, 160 * 1024 * 1024)
    before = tree(store.storage.state)
    with pytest.raises(ProjectError) as invalid:
        store.read(raw["view"]["id"])
    assert invalid.value.status == 409
    assert tree(store.storage.state) == before


def test_signed_ledger_cannot_reassign_an_original_request_to_another_valid_review(workspace_api):
    store, first, payload, key = stored(workspace_api)
    other = {**payload, "request_id": new_id("req"), "description": "두 번째 독립 검토"}
    second = ready(workspace_api, other)
    ledger = store.ledger()
    ledger["entries"][hashlib.sha256(key.encode()).hexdigest()]["job_id"] = second["id"]
    store._write(store.root / "requests.json", ledger, 1024 * 1024)
    before = tree(store.storage.state)
    with pytest.raises(ProjectError) as invalid:
        store.replay(key, payload["request_id"], first["fingerprint"])
    assert invalid.value.status == 409 and tree(store.storage.state) == before


def test_original_signed_job_recovers_lost_ledger_ack_without_rebinding_a_new_key(workspace_api):
    store, raw, payload, key = stored(workspace_api)
    (store.root / "requests.json").rename(store.root / "requests-before-ack.json.bak")
    before = tree(store.storage.state)
    assert store.replay(key, payload["request_id"], raw["fingerprint"]) == raw["view"]["id"]
    assert tree(store.storage.state) == before
    with pytest.raises(ProjectError) as changed:
        store.replay(new_id("req"), payload["request_id"], raw["fingerprint"])
    assert changed.value.status == 409 and tree(store.storage.state) == before


@pytest.mark.parametrize("limit", ["record", "total", "jobs"])
def test_record_total_and_job_capacity_preserve_existing_evidence(workspace_api, monkeypatch, limit):
    store, raw, payload, _ = stored(workspace_api)
    before = tree(store.storage.state)
    if limit == "jobs":
        monkeypatch.setattr("gdp.sheet_schema_review_store.MAX_JOBS", 1)
        response = start(workspace_api, {**payload, "request_id": new_id("req"), "description": "추가 검토 한도"})
        assert response.status_code == 413, response.text
    else:
        field = "MAX_RECORD_BYTES" if limit == "record" else "MAX_TOTAL_RECORD_BYTES"
        monkeypatch.setattr("gdp.sheet_schema_review_store." + field, 1)
        with pytest.raises(ProjectError) as capacity:
            store.write(raw)
        assert capacity.value.status == 413
    assert tree(store.storage.state) == before


def test_signed_publication_rechecks_source_fence_before_replacing_review(workspace_api, monkeypatch):
    store, raw, _, _ = stored(workspace_api)
    before = tree(store.storage.state)
    def fence():
        if any(store.root.glob("question-*")):
            raise ProjectError("local_project_transfer_stopped", "source stopped before replace", 409)
    monkeypatch.setattr(store.storage, "require_current_write", fence)
    with pytest.raises(ProjectError) as stopped:
        store.write(raw)
    assert stopped.value.code == "local_project_transfer_stopped"
    assert tree(store.storage.state) == before and not list(store.root.glob("question-*"))


def test_verified_portable_evidence_rebinds_only_the_saved_old_ticket(tmp_path, workspace_api):
    store, raw, payload, key = stored(workspace_api)
    target_repo, target_state = tmp_path / "received-repo", tmp_path / "received-state"
    target_repo.mkdir(); target_state.mkdir(mode=0o700)
    target_root = target_state / "sheet-schema-reviews"; target_root.mkdir(mode=0o700)
    for path in store.root.iterdir():
        if path.is_file():
            shutil.copy2(path, target_root / path.name)
    shutil.copy2(store._key_path(), target_state / "sheet-schema-review.key")
    identity = VerifiedProofIdentity(project_id=workspace_api.project_id,
        logical_repo=str(store.storage.repo), logical_state=str(store.storage.state), physical_repo=str(target_repo), physical_state=str(target_state),
        restore_id="restore_" + "3" * 32, stopped=True)
    received = SheetSchemaReviewStore(WorkspaceStorage(target_repo, target_state, proof_identity=identity), workspace_api.project_id)
    before = tree(target_state)
    assert received.read(raw["view"]["id"]) == raw
    parsed = SheetSchemaReviewPrepareInput.model_validate(payload)
    assert received.prepare_fingerprint(parsed) == raw["fingerprint"]
    assert received.replay(key, payload["request_id"], raw["fingerprint"]) == raw["view"]["id"]
    assert tree(target_state) == before
    new_request = SheetSchemaReviewPrepareInput.model_validate({**payload, "request_id": new_id("req")})
    assert received.prepare_fingerprint(new_request) != raw["fingerprint"]
    unbound = SheetSchemaReviewStore(WorkspaceStorage(target_repo, target_state), workspace_api.project_id)
    with pytest.raises(ProjectError) as foreign:
        unbound.read(raw["view"]["id"])
    assert foreign.value.status == 409 and tree(target_state) == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX private directory mode")
def test_read_never_repairs_an_insecure_private_directory(workspace_api):
    store, raw, _, _ = stored(workspace_api)
    store.root.chmod(0o755)
    before = tree(store.storage.state)
    with pytest.raises(ProjectError) as invalid:
        store.read(raw["view"]["id"])
    assert invalid.value.status == 409 and store.root.stat().st_mode & 0o777 == 0o755
    assert tree(store.storage.state) == before
