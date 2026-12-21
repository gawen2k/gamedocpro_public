"""Closed selection, immutable typed review and actual byte-budget contracts."""

from __future__ import annotations

import hashlib

import pytest
from pydantic import ValidationError

from cell_history_revert_logic_fixture import COLUMN, HEAD, PARENT, PROJECT, ROW, SHEET, actual, envelope, schema_with_formula_integer
from gdp.cell_history_revert_contracts import (
    CellHistoryRevertCheckpoint, CellHistoryRevertDecisionInput, CellHistoryRevertEnvelope,
    CellHistoryRevertLimits, CellHistoryRevertPrepareInput, CellHistoryRevertPrepareResponse,
    CellHistoryRevertPreview, CellHistoryRevertUnavailable, CellHistoryRevertView,
)
from gdp.cell_history_revert_logic import preview_for
from gdp.sheet_codec import parse_schema


def _view() -> dict:
    value = envelope()
    preview = preview_for(value, actual(value))
    return {"id": "crevert_" + "a" * 32, "project_id": PROJECT, "sheet_id": SHEET, "row_id": ROW,
            "column_id": COLUMN, "request_id": value.input.request_id, "preview_digest": preview.digest,
            "revision": 1, "status": "ready", "freshness": "current", "created_at": "2026-10-15T00:00:00Z",
            "preview": preview.model_dump(mode="json")}


@pytest.mark.parametrize("extra", [{"value": "invented"}, {"change_set": {}}, {"path": "other"},
                                   {"provider": "codex"}, {"force": True}, {"parent_oid": PARENT}])
def test_prepare_rejects_client_values_paths_parent_and_execution_authority(extra: dict) -> None:
    value = envelope().input.model_dump(mode="json")
    with pytest.raises(ValidationError):
        CellHistoryRevertPrepareInput.model_validate({**value, **extra})


@pytest.mark.parametrize("field,bad", [("row_id", "col_wrong"), ("column_id", "row_wrong"),
                                       ("request_id", "op_wrong"), ("head_oid", "HEAD"),
                                       ("commit_oid", "--output=outside"), ("expected_row_digest", "f" * 40)])
def test_prepare_requires_fixed_ids_full_git_objects_and_expected_digests(field: str, bad: str) -> None:
    with pytest.raises(ValidationError):
        CellHistoryRevertPrepareInput.model_validate({**envelope().input.model_dump(mode="json"), field: bad})


def test_decision_only_accepts_request_and_review_digest() -> None:
    payload = {"request_id": "req_apply", "expected_preview_digest": "a" * 64}
    assert CellHistoryRevertDecisionInput.model_validate(payload).request_id == "req_apply"
    with pytest.raises(ValidationError):
        CellHistoryRevertDecisionInput.model_validate({**payload, "value": "old"})


@pytest.mark.parametrize("field,bad", [("current_shard_source", "invented\n"), ("schema_source_digest", "f" * 64),
                                       ("row_digest", "f" * 64), ("shard_path", "sheets/sheet_other/rows/00.jsonl")])
def test_envelope_binds_current_full_sources_owner_and_semantic_row(field: str, bad: str) -> None:
    with pytest.raises((ValidationError, ValueError)):
        CellHistoryRevertEnvelope.model_validate({**envelope().model_dump(mode="json"), field: bad})


@pytest.mark.parametrize("field", ["current_shard_source", "projected_shard_source", "current_schema_source",
                                  "schema_source_digest", "shard_source_digest", "projected_shard_digest",
                                  "row_digest", "value_start", "value_end", "current_cell", "after"])
def test_preview_cannot_forge_an_unrelated_edit_or_typed_value(field: str) -> None:
    value = envelope()
    raw = preview_for(value, actual(value)).model_dump(mode="json")
    if field.endswith("_source"):
        raw[field] += " "
    elif field.endswith("_digest"):
        raw[field] = "f" * 64
    elif field in {"value_start", "value_end"}:
        raw[field] += 1
    else:
        raw[field]["value"] = "invented"
    with pytest.raises((ValidationError, ValueError)):
        CellHistoryRevertPreview.model_validate(raw)


def test_preview_exposes_exact_scalar_span_and_deterministic_no_provider_execution() -> None:
    raw = _view()
    result = CellHistoryRevertView.model_validate(raw)
    preview = result.preview
    source = preview.current_shard_source.encode()
    assert source[preview.value_start:preview.value_end] == b'"new"'
    assert preview.projected_shard_source.encode() == source[:preview.value_start] + b'"old"' + source[preview.value_end:]
    assert result.execution.provider == "none" and result.execution.model_invoked is False
    assert CellHistoryRevertPrepareResponse.model_validate(result.model_dump(mode="json")).root == result


def test_preview_cannot_publish_a_valid_original_schema_outside_exact_browser_number_support() -> None:
    value = envelope()
    raw = preview_for(value, actual(value)).model_dump(mode="json")
    source = schema_with_formula_integer(9007199254740993)
    raw.update(current_schema_source=source.decode(), schema_digest=parse_schema(source).digest,
               schema_source_digest=hashlib.sha256(source).hexdigest())
    with pytest.raises(ValidationError):
        CellHistoryRevertPreview.model_validate(raw)


def test_changed_cell_is_read_only_comparison_and_other_reasons_cannot_include_values() -> None:
    side = lambda value: {"present": True, "value": value, "column_kind": "text", "column_label": "현재 값"}
    raw = {"project_id": PROJECT, "sheet_id": SHEET, "row_id": ROW, "column_id": COLUMN, "reason": "changed_cell",
           "historical_before": side("old"), "historical_after": side("new"), "current_cell": side("later")}
    value = CellHistoryRevertUnavailable.model_validate(raw)
    assert not value.available and value.current_cell.value == "later"
    assert CellHistoryRevertPrepareResponse.model_validate(value.model_dump(mode="json")).root == value
    for field in ("historical_before", "historical_after", "current_cell"):
        with pytest.raises(ValidationError):
            CellHistoryRevertUnavailable.model_validate({**raw, field: None})
    with pytest.raises(ValidationError):
        CellHistoryRevertUnavailable.model_validate({**raw, "reason": "unsupported_target"})
    with pytest.raises(ValidationError):
        CellHistoryRevertUnavailable.model_validate({**raw, "current_cell": side("new")})


def test_conflict_scalar_limit_measures_utf8_bytes_not_characters() -> None:
    side = lambda value: {"present": True, "value": value, "column_kind": "text", "column_label": "값"}
    with pytest.raises(ValidationError):
        CellHistoryRevertUnavailable.model_validate({"project_id": PROJECT, "sheet_id": SHEET, "row_id": ROW,
            "column_id": COLUMN, "reason": "changed_cell", "historical_before": side("old"),
            "historical_after": side("new"), "current_cell": side("한" * 22000)})


def test_checkpoint_requires_exact_sorted_schema_and_selected_shard_and_review_digests() -> None:
    raw = _view()
    preview = raw["preview"]
    files = sorted([{"path": preview["schema_path"], "digest": preview["schema_source_digest"]},
                    {"path": preview["shard_path"], "digest": preview["shard_source_digest"]}], key=lambda item: item["path"])
    checkpoint = {"initial_head_oid": HEAD, "commit_oid": "d" * 40, "sheet_id": SHEET,
                  "files": files, "verified_at": "2026-10-15T00:00:01Z"}
    assert CellHistoryRevertCheckpoint.model_validate(checkpoint).committed is True
    assert CellHistoryRevertView.model_validate({**raw, "checkpoint_status": "recorded", "checkpoint": checkpoint}).checkpoint is not None
    for corrupted in (files[::-1], [files[0], files[0]], [{**files[0], "digest": "f" * 64}, files[1]]):
        with pytest.raises((ValidationError, ValueError)):
            CellHistoryRevertView.model_validate({**raw, "checkpoint_status": "recorded", "checkpoint": {**checkpoint, "files": corrupted}})


def test_applied_view_needs_only_a_saved_receipt_not_a_checkpoint() -> None:
    receipt = {"operation_id": "op_" + "a" * 32, "generation": 3, "saved": True, "committed": False,
               "synced": False, "commit_oid": None}
    view = CellHistoryRevertView.model_validate({**_view(), "status": "applied", "freshness": "historical",
                                                 "finished_at": "2026-10-15T00:00:02Z", "receipt": receipt})
    assert view.checkpoint is None and view.checkpoint_status == "not_started" and not view.receipt.committed


@pytest.mark.parametrize("bad", [{"status": "applied"}, {"status": "discarded"},
                                 {"checkpoint_status": "recorded"}, {"preview_digest": "f" * 64},
                                 {"sheet_id": "sheet_other"}, {"column_id": "col_other"}])
def test_view_cannot_claim_publication_without_matching_proof_and_receipt(bad: dict) -> None:
    with pytest.raises(ValidationError):
        CellHistoryRevertView.model_validate({**_view(), **bad})


def test_all_limits_are_closed_and_no_future_force_or_remote_authority_is_added() -> None:
    limits = CellHistoryRevertLimits()
    assert limits.max_jobs == 32 and limits.max_actions == 32
    assert limits.max_record_bytes == 33554432 and limits.max_total_record_bytes == 268435456
    assert limits.max_public_bytes == 4194304 and limits.max_schema_bytes == 262144
    assert limits.max_shard_bytes == 1048576 and limits.max_cell_bytes == 65536 and limits.max_diff_bytes == 262144
    with pytest.raises(ValidationError):
        CellHistoryRevertLimits.model_validate({**limits.model_dump(), "max_cell_bytes": 65537})
