"""Authenticated private state still requires full source and decision proof."""

from __future__ import annotations

from copy import deepcopy
from unittest.mock import patch

import pytest

from cell_history_revert_fixture import SHARD_PATH, cell_case, decision, snapshot
from gdp.cell_history_revert_contracts import CellHistoryRevertEnvelope, CellHistoryRevertPrepareInput
from gdp.cell_history_revert_logic import preview_for
from gdp.cell_history_revert_store import CellHistoryRevertStore
from gdp.project_config import ProjectError

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("tamper", ["project", "sheet", "cell", "prepared", "mutation", "preview", "action", "intent"])
def test_signed_cell_record_revalidates_projection_scope_and_decisions(cell_case, tamper):
    view = cell_case.prepare()
    store = cell_case.service.store
    raw = store.read(view.id)
    if tamper == "project": raw["view"]["project_id"] = "proj_other"
    elif tamper == "sheet": raw["view"]["sheet_id"] = "sheet_other"
    elif tamper == "cell": raw["view"]["column_id"] = "col_foreign"
    elif tamper == "prepared": raw["prepared_documents"][SHARD_PATH] += " "
    elif tamper == "mutation": raw["change_set"]["operations"][0]["cells"][0]["value"] = 999
    elif tamper == "preview": raw["view"]["preview"]["title"] = "forged view title"
    elif tamper == "action": raw["actions"]["req_other"] = {"key_hash": "0" * 64, "fingerprint": "f" * 64}
    else: raw["apply_intent"] = {"request_id": "req_other", "key": "forged", "fingerprint": "0" * 64, "checkpoint_plan": {}}
    store.write(raw)  # valid HMAC, deliberately invalid operational evidence
    before = snapshot(cell_case)
    with pytest.raises(ProjectError):
        store.read(view.id)
    assert snapshot(cell_case) == before


def test_actual_git_metadata_is_rechecked_even_after_private_record_is_resigned(cell_case):
    view = cell_case.prepare()
    store = cell_case.service.store
    raw = store.read(view.id)
    raw["envelope"]["history"]["commit"]["author_name"] = "valid signature, false Git author"
    projected = preview_for(CellHistoryRevertEnvelope.model_validate(raw["envelope"]), raw["engine_preview"])
    raw["view"]["preview"] = projected.model_dump(mode="json")
    raw["view"]["preview_digest"] = projected.digest
    store.write(raw)
    assert store.read(view.id)["envelope"]["history"]["commit"]["author_name"].startswith("valid signature")
    before = snapshot(cell_case)
    with pytest.raises(ProjectError) as error:
        cell_case.service.get(view.id)
    assert error.value.code == "cell_history_revert_history_changed" and snapshot(cell_case) == before


@pytest.mark.parametrize("budget", ["MAX_RECORD_BYTES", "MAX_TOTAL_RECORD_BYTES"])
def test_actual_signed_json_size_and_pool_budget_fail_before_publication(cell_case, budget):
    view = cell_case.prepare()
    store = cell_case.service.store
    raw, before = store.read(view.id), snapshot(cell_case)
    path_before = store.path(view.id).read_bytes()
    with patch("gdp.cell_history_revert_store." + budget, 100):
        with pytest.raises(ProjectError) as error:
            store.write(raw)
    assert error.value.status == 413 and store.path(view.id).read_bytes() == path_before and snapshot(cell_case) == before


def test_cell_private_job_count_is_bounded_without_changing_any_original(cell_case):
    first = cell_case.prepare()
    before = snapshot(cell_case)
    with patch("gdp.cell_history_revert_store.MAX_JOBS", 1):
        with pytest.raises(ProjectError) as error:
            cell_case.service.prepare(cell_case.sheet_id, cell_case.payload(), key="another-cell-prepare")
    assert error.value.status == 413 and cell_case.service.get(first.id).status == "ready"
    assert snapshot(cell_case) == before


def test_cell_private_project_binding_and_signature_are_not_authority(cell_case):
    view = cell_case.prepare()
    with pytest.raises(ProjectError):
        CellHistoryRevertStore(cell_case.engine.storage, "proj_other").read(view.id)
    path = cell_case.service.store.path(view.id)
    path.write_bytes(path.read_bytes().replace(b'"signature": "', b'"signature": "0', 1))
    before = snapshot(cell_case)
    with pytest.raises(ProjectError):
        cell_case.service.get(view.id)
    assert snapshot(cell_case) == before


def test_cell_request_ledger_rejects_foreign_id_and_changed_exact_body(cell_case):
    view = cell_case.prepare()
    service = cell_case.service
    original = service.store.read(view.id)["envelope"]["input"]
    same = CellHistoryRevertPrepareInput.model_validate(original)
    assert service.prepare(cell_case.sheet_id, same, key="cell-prepare-key").id == view.id
    changed = same.model_copy(update={"column_id": "col_note"})
    before = snapshot(cell_case)
    with pytest.raises(ProjectError):
        service.prepare(cell_case.sheet_id, changed, key="cell-prepare-key")
    assert snapshot(cell_case) == before
    ledger = deepcopy(service.store.ledger())
    next(iter(ledger["entries"].values()))["job_id"] = "crevert_bad"
    service.store._write(service.store.root / "requests.json", ledger, 1024 * 1024)
    with pytest.raises(ProjectError):
        service.store.ledger()


@pytest.mark.parametrize("action", ["prepare", "apply", "discard"])
def test_same_request_and_body_cannot_change_its_original_idempotency_key(cell_case, action):
    service, view = cell_case.service, cell_case.prepare()
    if action == "prepare":
        body = CellHistoryRevertPrepareInput.model_validate(service.store.read(view.id)["envelope"]["input"])
    else:
        body = decision(view)
        getattr(service, action)(view.id, body, key="first-decision-key")
    before = snapshot(cell_case)
    ledger = (service.store.root / "requests.json").read_bytes()
    with pytest.raises(ProjectError) as error:
        if action == "prepare": service.prepare(cell_case.sheet_id, body, key="different-original-key")
        else: getattr(service, action)(view.id, body, key="different-original-key")
    assert error.value.code == "idempotency_conflict" and snapshot(cell_case) == before
    assert (service.store.root / "requests.json").read_bytes() == ledger
