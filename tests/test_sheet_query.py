"""Typed queries over isolated JSONL originals, with real temporary Git state."""

from __future__ import annotations

import base64
import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from gdp.contracts import row_shard
from gdp.git_snapshot import GitAuthor
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_codec import pretty_json, serialize_rows
from gdp.sheet_query import SheetQueryInput, query_sheet, rows_by_id
from gdp.storage import WorkspaceStorage

pytestmark = pytest.mark.integration


def git(repo: Path, *arguments: str) -> str:
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *arguments], cwd=repo,
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def column(column_id: str, kind: str, **extra: Any) -> dict[str, Any]:
    return {"id": column_id, "label": column_id, "kind": kind, "description": "fixture",
            "nullable": True, "editable": kind != "formula", **extra}


def schema(columns: list[dict[str, Any]], sheet_id: str = "sheet_items") -> dict[str, Any]:
    return {"format_version": 1, "id": sheet_id, "title": "가상 시트", "module": "general",
            "status": "draft", "description": "isolated query fixture", "tags": [],
            "aliases": [], "related_ids": [], "columns": columns}


def write_sheet(repo: Path, metadata: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    root = repo / "sheets" / metadata["id"]
    (root / "rows").mkdir(parents=True, exist_ok=True)
    (root / "schema.json").write_bytes(pretty_json(metadata))
    for path in (root / "rows").glob("*.jsonl"):
        path.unlink()
    buckets: dict[str, dict[str, dict[str, Any]]] = {}
    for row in rows:
        buckets.setdefault(row_shard(row["row_id"]), {})[row["row_id"]] = row
    for bucket, records in buckets.items():
        content = serialize_rows(records)
        assert content is not None
        (root / "rows" / f"{bucket}.jsonl").write_bytes(content)


@pytest.fixture
def engine(tmp_path: Path) -> MutationEngine:
    repo = tmp_path / "repo"
    repo.mkdir()
    columns = [
        column("col_name", "text"), column("col_hp", "integer"),
        column("col_rate", "decimal", constraints={"scale": 2, "rounding": "half_even"}),
        column("col_boss", "boolean"),
        column("col_kind", "enum", constraints={"enum_values": ["normal", "boss"]}),
    ]
    values = [
        ("row_a", "가나다", 120, "10.00", False, "normal", "draft"),
        ("row_b", "가나다 보스", 3, "2.00", True, "boss", "draft"),
        ("row_c", "다라마", 120, None, False, "normal", "review"),
        ("row_d", "보관", None, "100.00", False, "normal", "archived"),
    ]
    rows = [{"row_id": row_id, "status": status,
             "values": {"col_name": name, "col_hp": hp, "col_rate": rate,
                        "col_boss": boss, "col_kind": kind}}
            for row_id, name, hp, rate, boss, kind, status in values]
    write_sheet(repo, schema(columns), rows)
    git(repo, "init", "-q", "-b", "design")
    git(repo, "config", "user.name", "Query Fixture")
    git(repo, "config", "user.email", "query@example.invalid")
    git(repo, "add", "--", "sheets")
    git(repo, "commit", "-qm", "Initial query originals")
    return MutationEngine(WorkspaceStorage(
        repo, tmp_path / "state", author=GitAuthor("Query Fixture", "query@example.invalid"),
    ))


def ask(engine: MutationEngine, **payload: Any) -> Any:
    return query_sheet(engine, "sheet_items", SheetQueryInput.model_validate(payload))


def alter_schema(engine: MutationEngine, *columns: dict[str, Any]) -> None:
    path = engine.storage.repo / "sheets/sheet_items/schema.json"
    metadata = json.loads(path.read_bytes())
    metadata["columns"].extend(columns)
    path.write_bytes(pretty_json(metadata))


def literal(value: str | int | bool | None) -> dict[str, Any]:
    return {"op": "literal", "value": value}


def reference(column_id: str) -> dict[str, Any]:
    return {"op": "column", "column_id": column_id}


def formula(column_id: str, operation: str, *arguments: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return column(column_id, "formula", formula={"op": operation, "args": list(arguments)}, **extra)


def test_numeric_sort_archived_counts_and_source_staging_preservation(engine: MutationEngine) -> None:
    before = {path.relative_to(engine.storage.repo).as_posix(): path.read_bytes()
              for path in (engine.storage.repo / "sheets").rglob("*") if path.is_file()}
    head = git(engine.storage.repo, "rev-parse", "HEAD")
    (engine.storage.repo / "notes.txt").write_text("User staging\n")
    git(engine.storage.repo, "add", "--", "notes.txt")
    staging = git(engine.storage.repo, "diff", "--cached", "--binary")
    result = ask(engine, order_by=[{"column_id": "col_rate", "direction": "asc"}], limit=2)
    assert [row.row_id for row in result.rows] == ["row_b", "row_a"]
    assert result.rows[0].values["col_rate"] == "2.00"
    assert (result.total_count, result.archived_count, result.matched_count, result.returned_count) == (4, 1, 3, 2)
    assert result.next_cursor and result.offset == 0 and result.generation == 0
    descending = ask(engine, order_by=[{"column_id": "col_rate", "direction": "desc"}])
    assert [row.row_id for row in descending.rows] == ["row_a", "row_b", "row_c"]
    assert git(engine.storage.repo, "rev-parse", "HEAD") == head
    assert git(engine.storage.repo, "diff", "--cached", "--binary") == staging
    assert before == {path.relative_to(engine.storage.repo).as_posix(): path.read_bytes()
                      for path in (engine.storage.repo / "sheets").rglob("*") if path.is_file()}
    assert engine.storage.status()["pending_count"] == 0


def test_multi_condition_filters_and_equal_sort_row_id_tie_breaker(engine: MutationEngine) -> None:
    result = ask(engine, where={"op": "all", "children": [
        {"op": "gte", "column_id": "col_hp", "value": 100},
        {"op": "eq", "column_id": "col_boss", "value": False},
    ]}, order_by=[{"column_id": "col_hp", "direction": "desc"}])
    assert [row.row_id for row in result.rows] == ["row_a", "row_c"]
    assert result.matched_count == 2
    membership = ask(engine, where={"op": "in", "column_id": "col_kind", "values": ["boss"]})
    assert [row.row_id for row in membership.rows] == ["row_b"]
    contains = ask(engine, where={"op": "contains", "column_id": "col_name", "value": "가나다"})
    assert [row.row_id for row in contains.rows] == ["row_a", "row_b"]
    legacy = ask(engine, where={"op": "or", "children": [
        {"op": "eq", "column_id": "col_hp", "value": 3},
        {"op": "is_null", "column_id": "col_rate"},
    ]})
    assert [row.row_id for row in legacy.rows] == ["row_b", "row_c"]


def test_null_empty_and_boolean_are_not_interchangeable(engine: MutationEngine) -> None:
    nullable = ask(engine, where={"op": "is_null", "column_id": "col_rate"})
    assert [row.row_id for row in nullable.rows] == ["row_c"]
    non_null = ask(engine, where={"op": "is_null", "column_id": "col_rate", "value": False})
    assert [row.row_id for row in non_null.rows] == ["row_a", "row_b"]
    assert ask(engine, where={"op": "eq", "column_id": "col_name", "value": ""}).matched_count == 0
    assert ask(engine, where={"op": "eq", "column_id": "col_hp", "value": None}).matched_count == 0
    assert ask(engine, include_archived=True, where={"op": "eq", "column_id": "col_hp", "value": None}).matched_count == 1


@pytest.mark.parametrize("where", [
    {"op": "eq", "column_id": "col_hp", "value": "120"},
    {"op": "eq", "column_id": "col_hp", "value": True},
    {"op": "eq", "column_id": "col_boss", "value": 1},
    {"op": "eq", "column_id": "col_rate", "value": "2"},
    {"op": "eq", "column_id": "col_rate", "value": "2.000"},
    {"op": "eq", "column_id": "col_rate", "value": "-0.00"},
    {"op": "contains", "column_id": "col_hp", "value": 2},
    {"op": "lt", "column_id": "col_boss", "value": True},
    {"op": "lt", "column_id": "col_rate", "value": None},
    {"op": "eq", "column_id": "col_missing", "value": 1},
])
def test_invalid_typed_conditions_rejected_even_for_no_matching_rows(engine: MutationEngine, where: dict[str, Any]) -> None:
    with pytest.raises(ProjectError) as caught:
        ask(engine, where=where)
    assert caught.value.status == 422


@pytest.mark.parametrize("payload", [
    {"limit": 0}, {"limit": 1001}, {"limit": True},
    {"where": {"op": "eval", "column_id": "col_hp", "value": "1"}},
    {"where": {"op": "in", "column_id": "col_hp", "values": [3], "value": 3}},
    {"where": {"op": "eq", "column_id": "col_hp"}},
    {"where": {"op": "eq", "column_id": "col_hp", "value": 1.5}},
    {"columns": ["col_name", "col_name"]},
    {"order_by": [{"column_id": "col_hp", "direction": "asc"}, {"column_id": "col_hp", "direction": "desc"}]},
    {"raw_sql": "DROP TABLE rows"},
])
def test_query_contract_is_strict(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SheetQueryInput.model_validate(payload)


def test_filter_depth_and_total_node_limits_are_bounded() -> None:
    node: dict[str, Any] = {"op": "eq", "column_id": "col_hp", "value": 1}
    for _ in range(34):
        node = {"op": "all", "children": [node]}
    with pytest.raises(ValidationError, match="depth or node"):
        SheetQueryInput.model_validate({"where": node})
    leaf = {"op": "eq", "column_id": "col_hp", "value": 1}
    wide = {"op": "all", "children": [{"op": "any", "children": [copy.deepcopy(leaf) for _ in range(64)]} for _ in range(9)]}
    with pytest.raises(ValidationError, match="depth or node"):
        SheetQueryInput.model_validate({"where": wide})


def test_cursor_matches_exact_query_manifest_and_decimal_page_order(engine: MutationEngine) -> None:
    payload = {"limit": 1, "order_by": [{"column_id": "col_rate", "direction": "asc"}]}
    first = ask(engine, **payload)
    second = ask(engine, **payload, cursor=first.next_cursor, expected_schema_digest=first.schema_digest)
    third = ask(engine, **payload, cursor=second.next_cursor)
    assert [first.rows[0].row_id, second.rows[0].row_id, third.rows[0].row_id] == ["row_b", "row_a", "row_c"]
    assert [first.offset, second.offset, third.offset] == [0, 1, 2]
    assert third.next_cursor is None
    assert first.query_digest == second.query_digest and first.manifest_digest == second.manifest_digest
    with pytest.raises(ProjectError) as different:
        ask(engine, cursor=first.next_cursor, limit=2)
    assert different.value.code == "query_cursor"
    with pytest.raises(ProjectError) as stale:
        ask(engine, expected_schema_digest="0" * 64)
    assert stale.value.status == 412


def test_external_row_edit_without_generation_change_invalidates_cursor(engine: MutationEngine) -> None:
    first = ask(engine, limit=1)
    path = engine.storage.repo / f"sheets/sheet_items/rows/{row_shard('row_b')}.jsonl"
    source = path.read_bytes()
    path.write_bytes(source.replace(b'"col_hp":3', b'"col_hp":4'))
    with pytest.raises(ProjectError) as caught:
        ask(engine, limit=1, cursor=first.next_cursor)
    assert caught.value.code == "stale_cursor" and caught.value.status == 412
    assert engine.storage.status()["generation"] == 0


@pytest.mark.parametrize("cursor", ["not@@base64", "W10", "bnVsbA", "e30", "ZmFsc2U"])
def test_malformed_cursors_return_domain_error(engine: MutationEngine, cursor: str) -> None:
    with pytest.raises(ProjectError) as caught:
        ask(engine, cursor=cursor)
    assert caught.value.code == "query_cursor"


def test_recursive_cursor_json_returns_domain_error(engine: MutationEngine) -> None:
    malicious = b"[" * 1100 + b"0" + b"]" * 1100
    cursor = base64.urlsafe_b64encode(malicious).decode().rstrip("=")
    with pytest.raises(ProjectError) as caught:
        ask(engine, cursor=cursor)
    assert caught.value.code == "query_cursor"


def test_returned_column_selection_and_direct_row_lookup_preserve_digest(engine: MutationEngine) -> None:
    row = rows_by_id(engine, "sheet_items", ["row_d"])[0]
    assert row.status == "archived" and row.row_id == "row_d"
    result = ask(engine, columns=["col_name"], include_archived=True,
                 where={"op": "is_null", "column_id": "col_hp"})
    assert result.rows[0].digest == row.digest
    assert result.columns == ["col_name"] and result.rows[0].values == {"col_name": "보관"}
    with pytest.raises(ProjectError) as missing:
        rows_by_id(engine, "sheet_items", ["row_missing"])
    assert missing.value.status == 404
    with pytest.raises(ProjectError):
        rows_by_id(engine, "sheet_items", ["row_a", "row_a"])


def test_exact_numeric_aggregate_uses_all_matched_rows_not_page(engine: MutationEngine) -> None:
    result = ask(engine, limit=1, aggregate=[
        {"op": "count", "alias": "rows"},
        {"op": "count", "column_id": "col_rate", "alias": "non_null"},
        {"op": "sum", "column_id": "col_hp", "alias": "hp"},
        {"op": "sum", "column_id": "col_rate", "alias": "rates"},
        {"op": "min", "column_id": "col_rate", "alias": "lowest"},
        {"op": "max", "column_id": "col_rate", "alias": "highest"},
        {"op": "avg", "column_id": "col_rate", "alias": "mean"},
    ])
    assert result.returned_count == 1 and result.matched_count == 3
    assert result.aggregates == {"rows": 3, "non_null": 2, "hp": 243, "rates": "12.00",
                                 "lowest": "2.00", "highest": "10.00", "mean": "6"}
    assert ask(engine, where={"op": "eq", "column_id": "col_hp", "value": -1},
               aggregate=[{"op": "sum", "column_id": "col_rate", "alias": "nothing"}]).aggregates == {"nothing": None}


def test_unsupported_aggregate_precision_is_explicit(engine: MutationEngine) -> None:
    # (120 + 3 + 120) / 3 = 81 is exact, so add an uneven value first.
    path = engine.storage.repo / f"sheets/sheet_items/rows/{row_shard('row_b')}.jsonl"
    path.write_bytes(path.read_bytes().replace(b'"col_hp":3', b'"col_hp":4'))
    with pytest.raises(ProjectError) as caught:
        ask(engine, aggregate=[{"op": "avg", "column_id": "col_hp", "alias": "mean"}])
    assert caught.value.code == "query_precision"


def test_formula_exact_decimal_arithmetic_rounding_coalesce_and_comparison(engine: MutationEngine) -> None:
    alter_schema(engine,
        formula("col_add", "add", reference("col_rate"), literal("0.10")),
        formula("col_sub", "subtract", reference("col_hp"), literal(3)),
        formula("col_mul", "multiply", literal("0.10"), literal("0.20")),
        formula("col_div", "divide", literal(1), literal(2)),
        formula("col_min", "min", reference("col_hp"), literal(4)),
        formula("col_max", "max", reference("col_hp"), literal(4)),
        formula("col_round", "round", {"op": "divide", "args": [literal(1), literal(3)]}, literal(2)),
        formula("col_coalesce", "coalesce", reference("col_rate"), literal("2.50")),
        formula("col_compare", "gte", reference("col_hp"), literal(100)),
        formula("col_scaled", "divide", literal(1), literal(3),
                constraints={"scale": 2, "rounding": "half_up"}),
    )
    result = ask(engine)
    values = result.rows[0].values
    assert values["col_add"] == "10.1"
    assert values["col_sub"] == "117" and values["col_mul"] == "0.02"
    assert values["col_div"] == "0.5" and values["col_min"] == "4" and values["col_max"] == "120"
    assert values["col_round"] == "0.33" and values["col_scaled"] == "0.33"
    assert values["col_compare"] is True
    assert result.rows[2].values["col_coalesce"] == "2.50"
    # row_c's null formula is an explicit query judgement failure, not silently filtered out.
    with pytest.raises(ProjectError) as filtered:
        ask(engine, where={"op": "gte", "column_id": "col_add", "value": "3.00"})
    assert filtered.value.code == "formula_null"


def test_formula_failure_cells_are_not_fabricated_values(engine: MutationEngine) -> None:
    alter_schema(engine,
        formula("col_zero", "divide", literal(1), literal(0)),
        formula("col_nonterminating", "divide", literal(1), literal(3)),
        formula("col_null", "add", literal(None), literal(2)),
        formula("col_missing", "add", reference("col_unknown"), literal(2)),
        formula("col_cycle_a", "add", reference("col_cycle_b"), literal(1)),
        formula("col_cycle_b", "add", reference("col_cycle_a"), literal(1)),
        formula("col_arity", "subtract", literal(1)),
    )
    row = ask(engine).rows[0]
    assert row.errors["col_zero"].code == "formula_divide_by_zero"
    assert row.errors["col_nonterminating"].code == "formula_precision"
    assert row.errors["col_null"].code == "formula_null"
    assert row.errors["col_missing"].code == "formula_reference"
    assert row.errors["col_cycle_a"].code == "formula_cycle"
    assert row.errors["col_cycle_b"].code == "formula_cycle"
    assert row.errors["col_arity"].code == "formula_arity"
    assert set(row.errors).isdisjoint(row.values)
    with pytest.raises(ProjectError) as sorted_error:
        ask(engine, order_by=[{"column_id": "col_zero", "direction": "asc"}])
    assert sorted_error.value.code == "formula_divide_by_zero"


def test_cross_sheet_lookup_is_id_based_and_cursor_covers_lookup_dependencies(engine: MutationEngine) -> None:
    target = schema([column("col_price", "decimal", constraints={"scale": 2, "rounding": "half_even"})], "sheet_prices")
    write_sheet(engine.storage.repo, target, [{"row_id": "row_price", "status": "draft", "values": {"col_price": "7.50"}}])
    alter_schema(engine,
        formula("col_lookup", "lookup", literal("row_price"), literal("col_price")),
        formula("col_lookup3", "lookup", literal("sheet_prices"), literal("row_price"), literal("col_price")),
        formula("col_lookup_missing", "lookup", literal("row_missing"), literal("col_price")),
    )
    first = ask(engine, limit=1)
    assert first.rows[0].values["col_lookup"] == "7.5"
    assert first.rows[0].values["col_lookup3"] == "7.5"
    assert first.rows[0].errors["col_lookup_missing"].code == "formula_reference"
    assert rows_by_id(engine, "sheet_items", ["row_b"])[0].values["col_lookup"] == "7.5"
    with pytest.raises(ProjectError) as wrong_sheet:
        rows_by_id(engine, "sheet_items", ["row_price"])
    assert wrong_sheet.value.status == 404
    path = engine.storage.repo / f"sheets/sheet_prices/rows/{row_shard('row_price')}.jsonl"
    path.write_bytes(path.read_bytes().replace(b'7.50', b'8.50'))
    with pytest.raises(ProjectError) as stale:
        ask(engine, limit=1, cursor=first.next_cursor)
    assert stale.value.code == "stale_cursor"


def test_decimal_sort_never_uses_binary_float_or_lexicographic_order(engine: MutationEngine) -> None:
    metadata = schema([column("col_exact", "decimal", constraints={"scale": 2, "rounding": "half_even"})])
    amounts = ["9007199254740993.01", "9007199254740993.00", "100.00", "2.00", "-1.00"]
    rows = [{"row_id": f"row_{index}", "status": "draft", "values": {"col_exact": amount}}
            for index, amount in enumerate(amounts)]
    write_sheet(engine.storage.repo, metadata, rows)
    result = ask(engine, order_by=[{"column_id": "col_exact", "direction": "asc"}],
                 aggregate=[{"op": "sum", "column_id": "col_exact", "alias": "sum"}])
    assert [row.values["col_exact"] for row in result.rows] == ["-1.00", "2.00", "100.00", "9007199254740993.00", "9007199254740993.01"]
    assert result.aggregates["sum"] == "18014398509482087.01"


def test_original_decimals_beyond_formula_precision_are_still_sorted_exactly(engine: MutationEngine) -> None:
    metadata = schema([column("col_exact", "decimal", constraints={"scale": 2, "rounding": "half_even"})])
    lower = "1" + "0" * 300 + ".00"
    higher = "1" + "0" * 300 + ".01"
    write_sheet(engine.storage.repo, metadata, [
        {"row_id": "row_high", "status": "draft", "values": {"col_exact": higher}},
        {"row_id": "row_low", "status": "draft", "values": {"col_exact": lower}},
    ])
    result = ask(engine, order_by=[{"column_id": "col_exact", "direction": "asc"}],
                 where={"op": "gte", "column_id": "col_exact", "value": lower})
    assert [row.row_id for row in result.rows] == ["row_low", "row_high"]
    assert [row.values["col_exact"] for row in result.rows] == [lower, higher]
    alter_schema(engine, formula("col_calc", "add", reference("col_exact"), literal(1)))
    assert ask(engine).rows[0].errors["col_calc"].code == "formula_precision"


def test_cursor_includes_raw_schema_and_shard_bytes_even_when_semantics_unchanged(engine: MutationEngine) -> None:
    first = ask(engine, limit=1)
    path = engine.storage.repo / "sheets/sheet_items/schema.json"
    path.write_bytes(b"\n" + path.read_bytes())
    assert engine.resource("sheet_items")["digest"] == first.schema_digest
    with pytest.raises(ProjectError) as schema_changed:
        ask(engine, limit=1, cursor=first.next_cursor)
    assert schema_changed.value.code == "stale_cursor"
    first = ask(engine, limit=1)
    path = engine.storage.repo / f"sheets/sheet_items/rows/{row_shard('row_a')}.jsonl"
    lines = [json.loads(line) for line in path.read_bytes().splitlines()]
    path.write_text("".join(json.dumps(line, ensure_ascii=False, separators=(", ", ": ")) + "\n" for line in lines))
    with pytest.raises(ProjectError) as row_changed:
        ask(engine, limit=1, cursor=first.next_cursor)
    assert row_changed.value.code == "stale_cursor"


def test_unconsulted_sheet_does_not_invalidate_query_cursor(engine: MutationEngine) -> None:
    metadata = schema([column("col_unused", "integer")], "sheet_unused")
    write_sheet(engine.storage.repo, metadata, [{"row_id": "row_unused", "status": "draft", "values": {"col_unused": 1}}])
    first = ask(engine, limit=1)
    path = engine.storage.repo / f"sheets/sheet_unused/rows/{row_shard('row_unused')}.jsonl"
    path.write_bytes(path.read_bytes().replace(b'"col_unused":1', b'"col_unused":2'))
    second = ask(engine, limit=1, cursor=first.next_cursor)
    assert second.rows[0].row_id == "row_b"
    assert second.manifest_digest == first.manifest_digest


def test_lookup_dependencies_are_stable_between_pages_with_different_target_rows(engine: MutationEngine) -> None:
    write_sheet(engine.storage.repo, schema([
        column("col_target", "ref", constraints={"ref_kind": "row"}),
        formula("col_lookup", "lookup", reference("col_target"), literal("col_price")),
    ]), [
        {"row_id": "row_a", "status": "draft", "values": {"col_target": "row_price_a"}},
        {"row_id": "row_b", "status": "draft", "values": {"col_target": "row_price_b"}},
    ])
    write_sheet(engine.storage.repo, schema([column("col_price", "integer")], "sheet_prices"), [
        {"row_id": "row_price_a", "status": "draft", "values": {"col_price": 10}},
        {"row_id": "row_price_b", "status": "draft", "values": {"col_price": 20}},
    ])
    first = ask(engine, limit=1)
    second = ask(engine, limit=1, cursor=first.next_cursor)
    assert first.rows[0].values["col_lookup"] == 10
    assert second.rows[0].values["col_lookup"] == 20
    assert first.manifest_digest == second.manifest_digest
    path = engine.storage.repo / f"sheets/sheet_prices/rows/{row_shard('row_price_b')}.jsonl"
    path.write_bytes(path.read_bytes().replace(b'"col_price":20', b'"col_price":21'))
    with pytest.raises(ProjectError) as stale:
        ask(engine, limit=1, cursor=first.next_cursor)
    assert stale.value.code == "stale_cursor"


def test_query_complexity_and_response_size_fail_explicitly(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.sheet_query as module

    monkeypatch.setattr(module, "_MAX_STEPS", 2)
    with pytest.raises(ProjectError) as too_complex:
        ask(engine)
    assert too_complex.value.code == "query_complexity"
    monkeypatch.setattr(module, "_MAX_STEPS", 5_000_000)
    monkeypatch.setattr(module, "_MAX_RESULT_BYTES", 100)
    with pytest.raises(ProjectError) as too_large:
        ask(engine)
    assert too_large.value.code == "query_result_size"
