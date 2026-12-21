"""Closed undo inputs and byte-exact immutable review/lifecycle proofs."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from block_history_revert_fixture import contract_record
from gdp.block_history_revert_contracts import (
    BLOCK_HISTORY_REVERT_SCHEMAS,
    BlockHistoryRevertDecisionInput, BlockHistoryRevertEnvelope, BlockHistoryRevertPrepareInput,
    BlockHistoryRevertPrepareResponse, BlockHistoryRevertUnavailable, BlockHistoryRevertView,
)

ROOT = Path(__file__).resolve().parents[1]


def test_stored_closed_undo_schemas_and_nonsecret_examples_match_models() -> None:
    for name, model in BLOCK_HISTORY_REVERT_SCHEMAS.items():
        stored = json.loads((ROOT / "schemas" / f"{name}.schema.json").read_bytes())
        assert stored.pop("$schema") == "https://json-schema.org/draft/2020-12/schema"
        assert stored == model.model_json_schema()
        Draft202012Validator.check_schema(stored)
    for filename, schema in (("prepare", "block-history-revert-prepare"),
                             ("decision", "block-history-revert-decision"),
                             ("unavailable", "block-history-revert-prepare-result")):
        example = json.loads((ROOT / "examples/block-history-revert" / f"{filename}.json").read_bytes())
        model = BLOCK_HISTORY_REVERT_SCHEMAS[schema]
        model.model_validate(example)
        Draft202012Validator(model.model_json_schema()).validate(example)


def test_prepare_block_id_is_bounded_for_complete_permanent_git_evidence() -> None:
    value = contract_record()["envelope"]["input"]
    value["block_id"] = "blk_" + "x" * 125
    with pytest.raises(ValidationError):
        BlockHistoryRevertPrepareInput.model_validate(value)


def test_revert_review_proves_historical_body_and_full_current_original_preservation() -> None:
    raw = contract_record()
    view = BlockHistoryRevertView.model_validate(raw["view"])
    envelope = BlockHistoryRevertEnvelope.model_validate(raw["envelope"])
    assert view.preview.before == envelope.history.after.blocks[0].body
    assert view.preview.after == envelope.history.before.blocks[0].body
    assert "다른 블록 777" in view.preview.current_source and "다른 블록 777" in view.preview.projected_source
    assert view.preview.changed_files == view.preview.changed_resources == 1 and not view.execution.model_invoked
    assert BlockHistoryRevertPrepareResponse(view).model_dump(mode="json")["available"] is True


@pytest.mark.parametrize("field", ["body", "change_set", "operations", "parent_oid", "provider", "raw_path", "permission", "current_source"])
def test_revert_prepare_rejects_caller_mutation_or_historical_authority_expansion(field: str) -> None:
    value = contract_record()["envelope"]["input"]
    value[field] = "caller does not own this authority"
    with pytest.raises(ValidationError):
        BlockHistoryRevertPrepareInput.model_validate(value)


@pytest.mark.parametrize("field", ["body", "change_set", "current_digest", "commit_oid", "action", "checkpoint", "receipt"])
def test_revert_decision_accepts_only_request_and_approved_preview_digest(field: str) -> None:
    value = {"request_id": "req_decision", "expected_preview_digest": "a" * 64, field: "caller value"}
    with pytest.raises(ValidationError):
        BlockHistoryRevertDecisionInput.model_validate(value)


@pytest.mark.parametrize("change", ["source", "path", "owner", "block", "digest", "head", "history_project"])
def test_revert_envelope_refuses_mismatched_current_and_historical_fixed_proofs(change: str) -> None:
    value = contract_record()["envelope"]
    if change == "source":
        value["current_source"] += "outside the approved raw source"
    elif change == "path":
        value["current_path"] = "docs/../secret.md"
    elif change == "owner":
        value["document_id"] = "doc_other"
    elif change == "block":
        value["current_block"]["block_id"] = "blk_other"
    elif change == "digest":
        value["input"]["expected_document_digest"] = "f" * 64
    elif change == "head":
        value["input"]["head_oid"] = "f" * 40
    else:
        value["history"]["project_id"] = "proj_other"
    with pytest.raises(ValidationError):
        BlockHistoryRevertEnvelope.model_validate(value)


@pytest.mark.parametrize("change", ["source_outside", "projection", "target_owner", "preview_digest", "fake_receipt", "checkpoint", "finish", "terminal_without_receipt"])
def test_revert_view_refuses_unproven_body_scope_or_fake_saved_states(change: str) -> None:
    value = contract_record()["view"]
    if change == "source_outside":
        value["preview"]["current_source"] = value["preview"]["current_source"].replace("777", "778")
    elif change == "projection":
        value["preview"]["projected_source"] += "extra body"
    elif change == "target_owner":
        value["preview"]["current_block"]["document_id"] = "doc_other"
    elif change == "preview_digest":
        value["preview_digest"] = "f" * 64
    elif change == "fake_receipt":
        value["receipt"] = {"operation_id": "op_fake", "generation": 1, "saved": True, "committed": False}
    elif change == "checkpoint":
        value["checkpoint_status"] = "recorded"
    elif change == "finish":
        value["status"] = "discarded"
    else:
        value.update(status="applied", freshness="historical", finished_at="2026-10-15T03:00:00Z")
    with pytest.raises(ValidationError):
        BlockHistoryRevertView.model_validate(value)


def test_unavailable_owner_result_contains_only_verified_same_project_location() -> None:
    result = BlockHistoryRevertUnavailable(project_id="proj_revert", document_id="doc_history", block_id="blk_history",
        reason="moved_owner", current_location={"project_id": "proj_revert", "document_id": "doc_current", "block_id": "blk_history",
            "title": "현재 소유 문서", "path": "docs/current/doc_current.md"})
    wire = BlockHistoryRevertPrepareResponse(result).model_dump(mode="json")
    assert wire["available"] is False and "source" not in str(wire)
    forged = copy.deepcopy(wire)
    forged["current_location"]["project_id"] = "proj_other"
    with pytest.raises(ValidationError):
        BlockHistoryRevertUnavailable.model_validate(forged)
