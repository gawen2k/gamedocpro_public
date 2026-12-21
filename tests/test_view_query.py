"""Saved view criteria, sheet rows and page cursors share one original snapshot."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from gdp.contracts import SheetSchema, View, row_shard
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_codec import pretty_json
from gdp.sheet_query import SheetQueryInput, query_sheet, rows_by_id
from gdp.view_query import ViewQueryInput, query_view, validated_view_query
from test_sheet_query import engine, git  # noqa: F401

pytestmark = pytest.mark.integration


def write_view(engine: MutationEngine, view_id: str = "view_items", **updates: Any) -> dict[str, Any]:
    raw = {"id": view_id, "sheet_id": "sheet_items", "title": "가상 저장 보기",
           "filter": None, "sort": [], "visible_columns": [], **updates}
    root = engine.storage.repo / "views"
    root.mkdir(exist_ok=True)
    (root / f"{view_id}.json").write_bytes(pretty_json(raw))
    return raw


def ask(engine: MutationEngine, view_id: str = "view_items", **payload: Any) -> Any:
    return query_view(engine, view_id, ViewQueryInput.model_validate(payload))


def test_saved_legacy_filter_order_and_selected_columns_use_original_rows(engine: MutationEngine) -> None:
    definition = write_view(engine, filter={"op": "and", "children": [
        {"op": "gte", "column_id": "col_hp", "value": 100},
        {"op": "eq", "column_id": "col_boss", "value": False},
    ]}, sort=[{"column_id": "col_rate", "direction": "desc"}],
        visible_columns=["col_name", "col_hp"])
    before = {path.relative_to(engine.storage.repo).as_posix(): path.read_bytes()
              for folder in ("sheets", "views") for path in (engine.storage.repo / folder).rglob("*") if path.is_file()}
    head = git(engine.storage.repo, "rev-parse", "HEAD")
    (engine.storage.repo / "user.txt").write_text("Preserve user staging\n")
    git(engine.storage.repo, "add", "--", "user.txt")
    staging = git(engine.storage.repo, "diff", "--cached", "--binary")
    result = ask(engine)
    assert result.view.model_dump(mode="json") == definition
    assert result.view_id == "view_items" and len(result.view_digest) == 64
    assert result.query.columns == ["col_name", "col_hp"]
    assert [row.row_id for row in result.query.rows] == ["row_a", "row_c"]
    assert result.query.matched_count == 2 and result.query.total_count == 4 and result.query.archived_count == 1
    assert result.query.rows[0].digest == rows_by_id(engine, "sheet_items", ["row_a"])[0].digest
    assert result.query.rows[0].values == {"col_name": "가나다", "col_hp": 120}
    assert before == {path.relative_to(engine.storage.repo).as_posix(): path.read_bytes()
                     for folder in ("sheets", "views") for path in (engine.storage.repo / folder).rglob("*") if path.is_file()}
    assert git(engine.storage.repo, "rev-parse", "HEAD") == head
    assert git(engine.storage.repo, "diff", "--cached", "--binary") == staging
    assert engine.storage.status()["generation"] == 0 and engine.storage.status()["pending_count"] == 0


def test_empty_visible_columns_means_all_columns_in_schema_order(engine: MutationEngine) -> None:
    write_view(engine)
    result = ask(engine)
    assert result.view.visible_columns == []
    assert result.query.columns == ["col_name", "col_hp", "col_rate", "col_boss", "col_kind"]
    assert result.query.rows[0].values["col_rate"] == "10.00"


@pytest.mark.parametrize("override", [
    {"where": None}, {"order_by": []}, {"columns": ["col_hp"]},
    {"include_archived": True}, {"aggregate": []}, {"offset": 0},
    {"sheet_id": "sheet_other"}, {"view_id": "view_other"},
])
def test_saved_query_accepts_only_pagination_and_expected_versions(override: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ViewQueryInput.model_validate(override)


@pytest.mark.parametrize("value", [0, 1001, True, "100"])
def test_saved_page_limits_remain_strict(value: object) -> None:
    with pytest.raises(ValidationError):
        ViewQueryInput.model_validate({"limit": value})


def test_saved_page_cursor_is_stable_and_bound_to_view_identity(engine: MutationEngine) -> None:
    write_view(engine, sort=[{"column_id": "col_rate", "direction": "asc"}])
    write_view(engine, "view_same", sort=[{"column_id": "col_rate", "direction": "asc"}])
    first = ask(engine, limit=1)
    second = ask(engine, limit=1, cursor=first.query.next_cursor,
                 expected_view_digest=first.view_digest, expected_schema_digest=first.query.schema_digest)
    third = ask(engine, limit=1, cursor=second.query.next_cursor)
    assert [first.query.rows[0].row_id, second.query.rows[0].row_id, third.query.rows[0].row_id] == ["row_b", "row_a", "row_c"]
    assert first.query.manifest_digest == second.query.manifest_digest
    assert first.query.query_digest == second.query.query_digest
    assert third.query.next_cursor is None
    with pytest.raises(ProjectError) as wrong_view:
        ask(engine, "view_same", limit=1, cursor=first.query.next_cursor)
    assert wrong_view.value.code == "query_cursor" and wrong_view.value.status == 422
    with pytest.raises(ProjectError) as wrong_size:
        ask(engine, limit=2, cursor=first.query.next_cursor)
    assert wrong_size.value.code == "query_cursor"


def test_plain_sheet_and_saved_view_cursors_cannot_mix(engine: MutationEngine) -> None:
    write_view(engine)
    plain = query_sheet(engine, "sheet_items", SheetQueryInput(limit=1))
    saved = ask(engine, limit=1)
    with pytest.raises(ProjectError) as into_view:
        ask(engine, limit=1, cursor=plain.next_cursor)
    assert into_view.value.code == "query_cursor"
    with pytest.raises(ProjectError) as into_plain:
        query_sheet(engine, "sheet_items", SheetQueryInput(limit=1, cursor=saved.query.next_cursor))
    assert into_plain.value.code == "query_cursor"


def test_stale_expected_view_and_schema_versions_are_rejected(engine: MutationEngine) -> None:
    write_view(engine)
    with pytest.raises(ProjectError) as view:
        ask(engine, expected_view_digest="0" * 64)
    assert view.value.code == "stale_view" and view.value.status == 412
    with pytest.raises(ProjectError) as schema:
        ask(engine, expected_schema_digest="0" * 64)
    assert schema.value.code == "stale_digest" and schema.value.status == 412


@pytest.mark.parametrize("update", [
    {"title": "바뀐 제목"},
    {"filter": {"op": "eq", "column_id": "col_hp", "value": 120}},
    {"sort": [{"column_id": "col_hp", "direction": "desc"}]},
    {"visible_columns": ["col_hp"]},
])
def test_cursor_rejects_changed_saved_definition_before_query_hash_mismatch(engine: MutationEngine, update: dict[str, Any]) -> None:
    original = write_view(engine)
    first = ask(engine, limit=1)
    write_view(engine, **{**original, **update})
    with pytest.raises(ProjectError) as stale:
        ask(engine, limit=1, cursor=first.query.next_cursor)
    assert stale.value.code == "stale_view" and stale.value.status == 412
    assert engine.storage.status()["generation"] == 0


def test_saved_definition_raw_bytes_are_part_of_cursor_version(engine: MutationEngine) -> None:
    write_view(engine)
    first = ask(engine, limit=1)
    path = engine.storage.repo / "views/view_items.json"
    original = json.loads(path.read_bytes())
    path.write_bytes(b"\n" + path.read_bytes())
    assert json.loads(path.read_bytes()) == original
    with pytest.raises(ProjectError) as stale:
        ask(engine, limit=1, cursor=first.query.next_cursor)
    assert stale.value.code == "stale_view" and stale.value.status == 412


def test_saved_cursor_also_rejects_external_row_and_schema_byte_changes(engine: MutationEngine) -> None:
    write_view(engine)
    first = ask(engine, limit=1)
    path = engine.storage.repo / f"sheets/sheet_items/rows/{row_shard('row_b')}.jsonl"
    path.write_bytes(path.read_bytes().replace(b'"col_hp":3', b'"col_hp":4'))
    with pytest.raises(ProjectError) as row:
        ask(engine, limit=1, cursor=first.query.next_cursor)
    assert row.value.code == "stale_cursor" and row.value.status == 412
    first = ask(engine, limit=1)
    path = engine.storage.repo / "sheets/sheet_items/schema.json"
    path.write_bytes(b"\n" + path.read_bytes())
    with pytest.raises(ProjectError) as schema:
        ask(engine, limit=1, cursor=first.query.next_cursor)
    assert schema.value.code == "stale_cursor" and schema.value.status == 412


def test_view_query_resolves_index_once_and_rejects_external_edit_during_query(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.sheet_query as module

    write_view(engine)
    original_index = engine._index
    count = 0

    def counted() -> Any:
        nonlocal count
        count += 1
        return original_index()

    monkeypatch.setattr(engine, "_index", counted)
    assert ask(engine).query.returned_count == 3
    assert count == 1
    original_display = module._row_display

    def external_edit(*arguments: Any, **keywords: Any) -> Any:
        result = original_display(*arguments, **keywords)
        path = engine.storage.repo / "views/view_items.json"
        path.write_bytes(path.read_bytes() + b"\n")
        return result

    monkeypatch.setattr(module, "_row_display", external_edit)
    with pytest.raises(ProjectError) as stale:
        ask(engine)
    assert stale.value.status == 412


def test_view_predicates_use_comparison_semantics_instead_of_cell_edit_constraints(engine: MutationEngine) -> None:
    raw_schema = json.loads(json.dumps(engine.sheet_schema("sheet_items")["schema"]))
    raw_schema["columns"][1]["constraints"] = {"minimum": 0, "maximum": 1000}
    schema = SheetSchema.model_validate(raw_schema)
    for value in (-1, 1001):
        view = View.model_validate({"id": "view_bounds", "sheet_id": schema.id, "title": "범위 밖 비교",
                                   "filter": {"op": "eq", "column_id": "col_hp", "value": value},
                                   "sort": [], "visible_columns": []})
        parsed = validated_view_query(view, schema)
        assert parsed.where is not None and parsed.where.model_dump()["value"] == value
    view = View.model_validate({"id": "view_enum", "sheet_id": schema.id, "title": "목록 밖 비교",
                               "filter": {"op": "eq", "column_id": "col_kind", "value": "missing"},
                               "sort": [], "visible_columns": []})
    assert validated_view_query(view, schema).where is not None


@pytest.mark.parametrize("updates", [
    {"id": "doc_wrong"}, {"sheet_id": "sheet_wrong"},
    {"visible_columns": ["col_missing"]}, {"visible_columns": ["col_hp", "col_hp"]},
    {"sort": [{"column_id": "col_missing", "direction": "asc"}]},
    {"sort": [{"column_id": "col_hp", "direction": "asc"}] * 2},
    {"filter": {"op": "eq", "column_id": "col_hp", "value": "120"}},
    {"filter": {"op": "lt", "column_id": "col_boss", "value": True}},
    {"filter": {"op": "contains", "column_id": "col_hp", "value": 1}},
])
def test_invalid_saved_query_metadata_has_explicit_domain_errors(engine: MutationEngine, updates: dict[str, Any]) -> None:
    definition = {"id": "view_invalid", "sheet_id": "sheet_items", "title": "오류",
                  "filter": None, "sort": [], "visible_columns": [], **updates}
    with pytest.raises(ProjectError) as caught:
        validated_view_query(View.model_validate(definition), engine._index().schemas["sheet_items"].schema)
    assert caught.value.status == 422


def test_missing_views_and_wrong_resource_kinds_are_not_resolved(engine: MutationEngine) -> None:
    with pytest.raises(ProjectError) as missing:
        ask(engine, "view_missing")
    assert missing.value.status == 404
    with pytest.raises(ProjectError) as wrong:
        ask(engine, "sheet_items")
    assert wrong.value.status == 422


def test_saved_ref_filter_checks_id_kind_but_does_not_require_target_existence(engine: MutationEngine) -> None:
    metadata = json.loads(json.dumps(engine.sheet_schema("sheet_items")["schema"]))
    metadata["columns"].append({"id": "col_ref", "label": "참조", "kind": "ref",
                               "description": "fixture", "nullable": True, "editable": True,
                               "constraints": {"ref_kind": "row"}})
    schema = SheetSchema.model_validate(metadata)
    raw = {"id": "view_ref", "sheet_id": schema.id, "title": "고정 ID 비교", "sort": [],
           "visible_columns": [], "filter": {"op": "eq", "column_id": "col_ref", "value": "row_missing"}}
    assert validated_view_query(View.model_validate(raw), schema).where is not None
    raw["filter"]["value"] = "doc_wrong_kind"
    with pytest.raises(ProjectError) as wrong:
        validated_view_query(View.model_validate(raw), schema)
    assert wrong.value.code == "query_type"


def test_saved_filter_depth_and_total_nodes_reuse_query_limits(engine: MutationEngine) -> None:
    schema = engine._index().schemas["sheet_items"].schema
    predicate = {"op": "eq", "column_id": "col_hp", "value": 1}
    deep: dict[str, Any] = predicate
    for _ in range(34):
        deep = {"op": "and", "children": [deep]}
    wide = {"op": "and", "children": [{"op": "or", "children": [predicate] * 64}] * 9}
    for tree in (deep, wide):
        view = View.model_validate({"id": "view_limits", "sheet_id": schema.id, "title": "한계",
                                   "filter": tree, "sort": [], "visible_columns": []})
        with pytest.raises(ProjectError) as limited:
            validated_view_query(view, schema)
        assert limited.value.code == "view_query" and limited.value.status == 422
