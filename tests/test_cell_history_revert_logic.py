"""Source-first cell undo: typed equality, current bytes, stale proof and caps."""

from __future__ import annotations

import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from cell_history_revert_logic_fixture import (
    ABSENT, COLUMN, COMMIT, PARENT, PROJECT, ROW, SCHEMA_PATH, SHARD_PATH, SHEET,
    actual, envelope, history, schema, schema_with_formula_integer, shard,
)
from gdp import cell_history_revert_logic as logic
from gdp.cell_history_revert_contracts import CellHistoryRevertUnavailable
from gdp.cell_history_revert_logic import (
    CellHistoryRevertUnavailableError, changes_for, materialized, prepare_fingerprint, preview_for, verify_current,
)
from gdp.contracts import canonical_json, row_shard
from gdp.project_config import ProjectError
from gdp.sheet_codec import parse_rows, parse_schema


def test_changeset_binds_schema_and_whole_current_row_to_exact_one_cell_patch() -> None:
    value = envelope()
    change = changes_for(value)
    assert [read.kind for read in change.read_set] == ["schema", "row"]
    assert [read.digest for read in change.read_set] == [value.schema_digest, value.row_digest]
    assert change.read_set[1].row_id == ROW and change.read_set[1].column_id == COLUMN
    assert len(change.operations) == 1 and change.operations[0].op == "patch_cells"
    patch = change.operations[0]
    assert patch.sheet_id == SHEET and len(patch.cells) == 1
    assert patch.cells[0].row_id == ROW and patch.cells[0].column_id == COLUMN and patch.cells[0].value == "old"
    assert patch.expected_schema_digest == value.schema_digest and patch.cells[0].expected_row_digest == value.row_digest
    assert COMMIT in change.summary and PARENT in change.summary and ROW in change.summary and COLUMN in change.summary
    assert len(change.summary) < 500


@pytest.mark.parametrize("kind,before,after", [
    ("text", "001", "010"), ("text", None, ""), ("text", "", None),
    ("text", '따옴표 "와\\경로\n원문', "수치 150; 보스 제외 미정"),
    ("integer", 1, 2), ("integer", -9007199254740991, 9007199254740991),
    ("boolean", False, True), ("decimal", "1.00", "2.10"),
    ("enum", "old", "new"), ("ref", "doc_old", "doc_new"), ("asset_ref", "asset_old", "asset_new"),
])
def test_supported_scalar_types_restore_exact_original_type_and_value(kind: str, before: object, after: object) -> None:
    value = envelope(shard(before), shard(after), before_schema=schema(kind=kind))
    result = materialized(value)
    rows = parse_rows(result[SHARD_PATH], parse_schema(schema(kind=kind)).schema, row_shard(ROW))
    restored = rows[ROW].row.values[COLUMN]
    assert type(restored) is type(before) and restored == before
    assert result == {SHARD_PATH: shard(before)}


def test_newer_other_cell_and_schema_metadata_are_preserved_byte_for_byte() -> None:
    current = shard("new", "별도 저장된 최신 다른 셀 002")
    current_schema = schema(title="현재 새 제목", description="현재 예외와 설명 003")
    value = envelope(current=current, current_schema=current_schema)
    preview = preview_for(value, actual(value))
    projected = materialized(value)[SHARD_PATH]
    assert projected == shard("old", "별도 저장된 최신 다른 셀 002")
    assert preview.current_schema_source.encode() == current_schema
    assert projected[:preview.value_start] == current[:preview.value_start]
    replacement_end = preview.value_start + len(canonical_json(preview.after.value))
    assert projected[replacement_end:] == current[preview.value_end:]
    assert preview.title == "현재 새 제목"


def _same_shard_row() -> str:
    return next("row_neighbor_" + str(index) for index in range(10000)
                if row_shard("row_neighbor_" + str(index)) == row_shard(ROW))


def test_other_row_in_same_shard_keeps_all_bytes_and_unknown_past_format_is_not_copied() -> None:
    neighbor = _same_shard_row()
    other = {neighbor: {"row_id": neighbor, "status": "approved", "values": {COLUMN: "다른 행 001", "col_other": "현재 002"}}}
    current = shard("new", rows=other)
    before = shard("old").replace(b"\n", b"\r\n")
    value = envelope(before=before, current=current)
    assert materialized(value) == {SHARD_PATH: shard("old", rows=other)}
    assert current.count(b"\n") == materialized(value)[SHARD_PATH].count(b"\n") == 2


@pytest.mark.parametrize("current", [shard("later"), shard(None), shard("")])
def test_later_target_value_is_read_only_conflict_with_old_applied_and_current_values(current: bytes) -> None:
    value = envelope(current=current)
    with pytest.raises(CellHistoryRevertUnavailableError) as error:
        materialized(value)
    failure = error.value
    assert failure.reason == "changed_cell"
    assert failure.historical_before.value == "old" and failure.historical_after.value == "new"
    parsed = parse_rows(current, parse_schema(schema()).schema, row_shard(ROW))[ROW]
    assert canonical_json(failure.current_cell.value) == canonical_json(parsed.row.values[COLUMN])
    unavailable = CellHistoryRevertUnavailable(project_id=PROJECT, sheet_id=SHEET, row_id=ROW, column_id=COLUMN,
        reason=failure.reason, historical_before=failure.historical_before, historical_after=failure.historical_after,
        current_cell=failure.current_cell)
    assert unavailable.available is False


def test_absence_and_explicit_null_are_distinct_and_never_insert_or_delete_a_cell() -> None:
    without_column = schema(columns=[parse_schema(schema()).raw["columns"][1]])
    cases = [(shard(ABSENT), shard(None), without_column, schema()),
             (shard(None), shard(ABSENT), schema(), without_column)]
    for before, after, before_schema, after_schema in cases:
        with pytest.raises(CellHistoryRevertUnavailableError) as error:
            materialized(envelope(before, after, current=shard(None), current_schema=schema(),
                                  before_schema=before_schema, after_schema=after_schema))
        assert error.value.reason == "unsupported_change"
    # Current originals require each stored column. A missing key is invalid,
    # rather than an alternative spelling of nullable None.
    with pytest.raises(ValueError, match="missing column"):
        parse_rows(shard(ABSENT), parse_schema(schema()).schema, row_shard(ROW))


@pytest.mark.parametrize("parents", [[], [PARENT, "d" * 40]])
def test_root_and_merge_commits_cannot_acquire_single_parent_undo_authority(parents: list[str]) -> None:
    value = envelope(history_value=history(parents=parents))
    with pytest.raises(CellHistoryRevertUnavailableError) as error:
        materialized(value)
    assert error.value.reason == "unsupported_commit"


def test_historical_boolean_integer_type_change_cannot_be_mistaken_for_equal_values() -> None:
    value = envelope(shard(1), shard(True), before_schema=schema(kind="integer"), after_schema=schema(kind="boolean"))
    with pytest.raises(CellHistoryRevertUnavailableError) as error:
        materialized(value)
    assert error.value.reason == "unsupported_change"


@pytest.mark.parametrize("fault", ["past_constraints", "current_constraints", "past_readonly", "current_readonly",
                                   "archived_row", "current_archived_row", "archived_sheet", "current_archived_sheet", "no_change", "formula"])
def test_unsupported_target_structure_lifecycle_and_constraints_have_explicit_reasons(fault: str) -> None:
    kwargs: dict = {}
    if fault == "past_constraints":
        kwargs = {"before_schema": schema(column={"constraints": {"unique": False}}),
                  "after_schema": schema(column={"constraints": {"unique": True}})}
    elif fault == "current_constraints":
        kwargs = {"current_schema": schema(column={"constraints": {"unique": True}})}
    elif fault == "past_readonly":
        kwargs = {"before_schema": schema(column={"editable": False})}
    elif fault == "current_readonly":
        kwargs = {"current_schema": schema(column={"editable": False})}
    elif fault == "archived_row":
        kwargs = {"before": shard("old", status="archived")}
    elif fault == "current_archived_row":
        kwargs = {"current": shard("new", status="archived")}
    elif fault == "archived_sheet":
        kwargs = {"before_schema": schema(status="archived")}
    elif fault == "current_archived_sheet":
        kwargs = {"current_schema": schema(status="archived")}
    elif fault == "no_change":
        kwargs = {"before": shard("new")}
    else:
        kwargs = {"before": shard(ABSENT), "applied": shard(ABSENT), "before_schema": schema(kind="formula")}
    with pytest.raises(CellHistoryRevertUnavailableError) as error:
        materialized(envelope(**kwargs))
    assert error.value.reason in {"unsupported_change", "unsupported_target", "no_change"}


@pytest.mark.parametrize("formatting", ["crlf", "spacing", "missing_lf"])
def test_noncanonical_current_shard_is_preserved_and_explicitly_unsupported(formatting: str) -> None:
    source = shard("new")
    if formatting == "crlf":
        source = source.replace(b"\n", b"\r\n")
    elif formatting == "spacing":
        source = (json.dumps(json.loads(source), ensure_ascii=False) + "\n").encode()
    else:
        source = source.rstrip(b"\n")
    value = envelope(current=source)
    with pytest.raises(CellHistoryRevertUnavailableError) as error:
        materialized(value)
    assert error.value.reason == "unsupported_target" and value.current_shard_source.encode() == source


def test_current_label_and_description_can_change_without_changing_scalar_meaning() -> None:
    value = envelope(current_schema=schema(column={"label": "현재 새 이름", "description": "더 자세한 현재 설명"}))
    preview = preview_for(value, actual(value))
    assert preview.current_cell.column_label == "현재 새 이름" and preview.after.value == "old"


@pytest.mark.parametrize("number", [9007199254740992, 9007199254740993, -9007199254740992, -9007199254740993])
def test_valid_original_current_formula_unsafe_integer_is_explicitly_outside_cell_display_support(number: int, monkeypatch) -> None:
    source = schema_with_formula_integer(number)
    # The original codec remains unchanged and preserves the exact large int.
    assert parse_schema(source).raw["columns"][-1]["formula"]["value"] == number
    value = envelope(current_schema=source)
    for action in (lambda: materialized(value),
                   lambda: logic.envelope_for(PROJECT, SHEET, value.input, value.history, _index(value, monkeypatch))):
        with pytest.raises(CellHistoryRevertUnavailableError) as error:
            action()
        assert error.value.reason == "unsupported_target"
        assert "정확한 JSON 표시" in error.value.message
    assert value.current_schema_source.encode() == source


@pytest.mark.parametrize("number", [-9007199254740991, 9007199254740991])
def test_current_formula_safe_integer_boundaries_keep_exact_source_and_supported_review(number: int) -> None:
    source = schema_with_formula_integer(number)
    value = envelope(current_schema=source)
    preview = preview_for(value, actual(value))
    assert preview.current_schema_source.encode() == source
    assert preview.after.value == "old" and materialized(value) == {SHARD_PATH: shard("old")}


@pytest.mark.parametrize("number", [-9007199254740993, 9007199254740993])
def test_current_shard_checks_other_stored_integer_cells_before_publishing_any_review(number: int) -> None:
    columns = parse_schema(schema()).raw["columns"]
    columns[1]["kind"] = "integer"
    current_schema = schema(columns=columns)
    value = envelope(current=shard("new", 1), current_schema=current_schema)
    invalid = shard("new", number)
    with pytest.raises(ValueError, match="JavaScript-safe integer"):
        parse_rows(invalid, parse_schema(current_schema).schema, row_shard(ROW))
    # Even a copied stored envelope cannot bypass full-shard original parsing.
    forged = value.model_copy(update={"current_shard_source": invalid.decode()})
    with pytest.raises(ProjectError) as error:
        materialized(forged)
    assert error.value.code == "cell_history_revert_evidence"
    assert value.current_shard_source.encode() == shard("new", 1)


def test_current_large_numeric_text_in_another_cell_remains_exact_and_supported() -> None:
    text = "900719925474099312345678900000001"
    value = envelope(current=shard("new", text))
    preview = preview_for(value, actual(value))
    assert preview.projected_shard_source.encode() == shard("old", text)
    assert json.loads(preview.projected_shard_source)["values"]["col_other"] == text


@pytest.mark.parametrize("fault", ["historical_blob", "historical_claim", "historical_rows", "current_cell", "source_digest", "expected_row"])
def test_stored_evidence_is_reparsed_from_full_raw_sources_instead_of_trusting_copied_models(fault: str) -> None:
    value = envelope()
    if fault == "historical_blob":
        version = value.history.before
        version = version.model_copy(update={"schema_file": version.schema_file.model_copy(update={"blob_oid": "f" * 40})})
        value = value.model_copy(update={"history": value.history.model_copy(update={"before": version})})
    elif fault == "historical_claim":
        value = value.model_copy(update={"history": value.history.model_copy(update={"cell_changes": []})})
    elif fault == "historical_rows":
        version = value.history.before
        version = version.model_copy(update={"rows": [version.rows[0].model_copy(update={"values": {COLUMN: "invented"}})]})
        value = value.model_copy(update={"history": value.history.model_copy(update={"before": version})})
    elif fault == "current_cell":
        value = value.model_copy(update={"current_cell": value.current_cell.model_copy(update={"value": "invented"})})
    elif fault == "source_digest":
        value = value.model_copy(update={"shard_source_digest": "f" * 64})
    else:
        value = value.model_copy(update={"input": value.input.model_copy(update={"expected_row_digest": "f" * 64})})
    with pytest.raises(ProjectError) as error:
        materialized(value)
    assert error.value.code == "cell_history_revert_evidence"


@pytest.mark.parametrize("field,bad", [("changed_paths", [SCHEMA_PATH, SHARD_PATH]), ("resource_ids", ["sheet_other"]),
                                       ("diffs", []), ("id_map", {ROW: "row_invented"}), ("warnings", ["silently changed"]),
                                       ("generation", True)])
def test_preview_requires_the_actual_single_cell_mutation_projection(field: str, bad: object) -> None:
    value = envelope()
    proof = actual(value)
    proof[field] = bad
    with pytest.raises(ProjectError) as error:
        preview_for(value, proof)
    assert error.value.code == "cell_history_revert_preview"


def test_preview_rejects_a_forged_extra_cell_even_when_target_value_is_correct() -> None:
    value = envelope()
    proof = actual(value)
    proof["change_set"]["operations"][0]["cells"].append({"row_id": ROW, "column_id": "col_other", "value": "overwrite",
                                                        "expected_row_digest": value.row_digest})
    with pytest.raises(ProjectError) as error:
        preview_for(value, proof)
    assert error.value.code == "cell_history_revert_preview"


def test_unrelated_project_generation_does_not_invalidate_the_two_file_cell_review() -> None:
    value = envelope()
    before = actual(value)
    after = {**before, "generation": before["generation"] + 1}
    assert preview_for(value, before) == preview_for(value, after)
    assert before["generation"] == 1 and after["generation"] == 2


def _index(value, monkeypatch, *, current_schema: bytes | None = None, current_shard: bytes | None = None):
    schema_raw = current_schema if current_schema is not None else value.current_schema_source.encode()
    shard_raw = current_shard if current_shard is not None else value.current_shard_source.encode()
    parsed = parse_schema(schema_raw)
    rows = parse_rows(shard_raw, parsed.schema, row_shard(ROW))
    files = {SCHEMA_PATH: schema_raw, SHARD_PATH: shard_raw}
    resources = {SHEET: SimpleNamespace(kind="sheet", path=SCHEMA_PATH),
                 ROW: SimpleNamespace(kind="row", path=SHARD_PATH),
                 COLUMN: SimpleNamespace(kind="col", path=SCHEMA_PATH, raw={"sheet_id": SHEET})}
    index = SimpleNamespace(storage=object(), schemas={SHEET: parsed}, rows={SHEET: rows}, files=files,
                            resources=resources, row_sheets={ROW: SHEET})
    monkeypatch.setattr(logic, "_bounded_file", lambda storage, path, limit: files[path])
    return index


@pytest.mark.parametrize("fault", ["schema_semantic", "schema_format", "same_row_other_cell", "neighbor_same_shard"])
def test_review_invalidates_on_schema_row_or_whole_selected_shard_changes(fault: str, monkeypatch) -> None:
    value = envelope()
    schema_raw, shard_raw = None, None
    if fault == "schema_semantic":
        schema_raw = schema(title="새 제목")
    elif fault == "schema_format":
        schema_raw = value.current_schema_source.encode() + b" "
    elif fault == "same_row_other_cell":
        shard_raw = shard("new", "준비 뒤 변경한 다른 셀")
    else:
        neighbor = _same_shard_row()
        shard_raw = shard("new", rows={neighbor: {"row_id": neighbor, "status": "draft",
                                                 "values": {COLUMN: "추가된 이웃 행", "col_other": "보존"}}})
    index = _index(value, monkeypatch, current_schema=schema_raw, current_shard=shard_raw)
    with pytest.raises(ProjectError) as error:
        verify_current(value, index)
    assert error.value.code == "cell_history_revert_stale_source" and error.value.status == 412


def test_verified_current_owner_and_original_bytes_recreate_same_envelope_without_writes(monkeypatch) -> None:
    value = envelope(current=shard("new", "준비 전 최신 값"))
    index = _index(value, monkeypatch)
    assert logic.envelope_for(PROJECT, SHEET, value.input, value.history, index) == value
    assert verify_current(value, index) is None
    index.resources[COLUMN].raw["sheet_id"] = "sheet_other"
    with pytest.raises(ProjectError) as error:
        logic.envelope_for(PROJECT, SHEET, value.input, value.history, index)
    assert error.value.code == "cell_history_revert_evidence"


def test_preparation_rejects_a_different_project_or_sheet_before_current_reads() -> None:
    value = envelope()
    with pytest.raises(ProjectError) as error:
        logic.envelope_for("proj_other", SHEET, value.input, value.history, object())
    assert error.value.code == "cell_history_revert_scope"


@pytest.mark.parametrize("kind", ["scalar_utf8", "current_schema", "current_shard", "diff"])
def test_budgets_reject_complete_values_sources_and_diff_without_partial_results(kind: str) -> None:
    if kind == "scalar_utf8":
        value = envelope(before=shard("한" * 22000))
        action = lambda: materialized(value)
    elif kind == "current_schema":
        value = envelope().model_copy(update={"current_schema_source": "한" * 90000})
        action = lambda: materialized(value)
    elif kind == "current_shard":
        value = envelope().model_copy(update={"current_shard_source": "한" * 350000})
        action = lambda: materialized(value)
    else:
        value = envelope(current=shard("new", "x" * 140000))
        action = lambda: preview_for(value, actual(value))
    with pytest.raises(ProjectError) as error:
        action()
    assert error.value.code == "cell_history_revert_budget" and error.value.status == 413


def test_actual_public_serialized_utf8_cap_is_enforced_before_returning_review(monkeypatch) -> None:
    value = envelope(current=shard("new", "현재 다른 셀" * 400))
    monkeypatch.setattr(logic, "MAX_PUBLIC_BYTES", 10000)
    with pytest.raises(ProjectError) as error:
        preview_for(value, actual(value))
    assert error.value.code == "cell_history_revert_budget" and error.value.status == 413


def test_direct_original_reread_reserves_shared_byte_budget_and_rechecks_deadline(tmp_path) -> None:
    source = shard("new")
    path = tmp_path / "selected.jsonl"
    path.write_bytes(source)
    calls = []
    storage = SimpleNamespace(_path=lambda relative: path, _parent=lambda relative: nullcontext(None),
                              _read_context=SimpleNamespace(read_budget=lambda size: calls.append(size)))
    assert logic._bounded_file(storage, SHARD_PATH, 1048576) == source
    assert calls == [len(source), 0]


def test_shared_budget_rejects_direct_reread_before_any_file_payload_is_read(tmp_path, monkeypatch) -> None:
    path = tmp_path / "selected.jsonl"
    source = shard("new")
    path.write_bytes(source)
    def reject(size):
        assert size == len(source)
        raise ProjectError("history_revert_checkpoint_budget", "shared read budget exceeded", 413)
    storage = SimpleNamespace(_path=lambda relative: path, _parent=lambda relative: nullcontext(None),
                              _read_context=SimpleNamespace(read_budget=reject))
    monkeypatch.setattr(logic.os, "fdopen", lambda *args, **kwargs: pytest.fail("payload read before budget reservation"))
    with pytest.raises(ProjectError) as error:
        logic._bounded_file(storage, SHARD_PATH, 1048576)
    assert error.value.status == 413


def test_fingerprint_is_stable_but_binds_project_sheet_fixed_cell_and_expected_versions() -> None:
    value = envelope()
    base = prepare_fingerprint(PROJECT, SHEET, value.input)
    assert base == prepare_fingerprint(PROJECT, SHEET, value.input)
    assert base != prepare_fingerprint("proj_other", SHEET, value.input)
    assert base != prepare_fingerprint(PROJECT, "sheet_other", value.input)
    assert base != prepare_fingerprint(PROJECT, SHEET, value.input.model_copy(update={"expected_row_digest": "f" * 64}))
    assert changes_for(value).change_set_id.endswith(base[:32])
