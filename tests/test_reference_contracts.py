"""Closed reference query contracts, exported schemas and example locations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from gdp.codec import parse_document
from gdp.reference_contracts import (
    REFERENCE_KIND_ORDER,
    REFERENCE_SCHEMAS,
    ReferenceItem,
    ReferenceQueryInput,
    ReferenceQueryResult,
    ReferenceTarget,
)
from gdp.sheet_codec import parse_rows, parse_schema

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples/references"


def load(name: str) -> dict[str, Any]:
    value = json.loads((EXAMPLES / name).read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def test_exported_schemas_are_current_closed_and_validate_examples() -> None:
    for name, model in REFERENCE_SCHEMAS.items():
        exported = json.loads((ROOT / "schemas" / f"{name}.schema.json").read_text(encoding="utf-8"))
        assert exported == {"$schema": "https://json-schema.org/draft/2020-12/schema", **model.model_json_schema()}
        assert exported["additionalProperties"] is False
    for fixture, name, model in (
        ("query-sheet-incoming.json", "reference-query", ReferenceQueryInput),
        ("query-cell-exact.json", "reference-query", ReferenceQueryInput),
        ("query-result-sheet.json", "reference-query-result", ReferenceQueryResult),
    ):
        value = load(fixture)
        model.model_validate(value)
        exported = json.loads((ROOT / "schemas" / f"{name}.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator(exported).validate(value)


def test_examples_point_at_actual_example_originals() -> None:
    document = parse_document((ROOT / "examples/documents/reference.md").read_bytes())
    schema = parse_schema((ROOT / "examples/sheets/sheet_monsters/schema.json").read_bytes())
    rows: dict[str, Any] = {}
    for source in (ROOT / "examples/sheets/sheet_monsters/rows").glob("*.jsonl"):
        rows.update(parse_rows(source.read_bytes(), schema.schema, source.stem))
    cell = ReferenceQueryInput.model_validate(load("query-cell-exact.json")).target
    assert cell.resource_id == schema.schema.id and cell.row_id in rows
    assert cell.column_id in {column.id for column in schema.schema.columns}
    result = ReferenceQueryResult.model_validate(load("query-result-sheet.json"))
    assert result.target.observed_digest == schema.digest
    blocks = {block.id: block for block in document.blocks}
    embed = result.items[0]
    assert embed.kind == "embed_sheet" and embed.source.block_id in blocks
    assert blocks[embed.source.block_id].attrs["sheet"] == schema.schema.id
    assert embed.source.observed_digest == blocks[embed.source.block_id].digest
    related = result.items[1]
    assert related.source.observed_digest == document.digest
    assert schema.schema.id in document.metadata["related_ids"]  # type: ignore[operator]


def test_kind_order_is_the_closed_set_in_the_specified_order() -> None:
    assert REFERENCE_KIND_ORDER == ("embed_media", "embed_sheet", "embed_view", "link", "cell_ref", "related", "view_of")


@pytest.mark.parametrize("target", [
    {"target_kind": "doc", "resource_id": "sheet_monsters"},
    {"target_kind": "block", "resource_id": "doc_example"},
    {"target_kind": "block", "resource_id": "doc_example", "block_id": "row_goblin"},
    {"target_kind": "doc", "resource_id": "doc_example", "block_id": "blk_overview"},
    {"target_kind": "row", "resource_id": "sheet_monsters"},
    {"target_kind": "row", "resource_id": "sheet_monsters", "row_id": "row_goblin", "column_id": "col_hp"},
    {"target_kind": "cell", "resource_id": "sheet_monsters", "row_id": "row_goblin"},
    {"target_kind": "sheet", "resource_id": "sheet_monsters", "observed_digest": "0" * 64},
    {"target_kind": "asset", "resource_id": "asset reference"},
    {"target_kind": "page", "resource_id": "doc_example"},
])
def test_target_shape_follows_search_location_rules_without_digest(target: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ReferenceTarget.model_validate(target)


@pytest.mark.parametrize("change", [
    {"kinds": []},
    {"kinds": ["link", "link"]},
    {"kinds": ["link", "supports"]},
    {"limit": 0},
    {"limit": 101},
    {"limit": "50"},
    {"cursor": ""},
    {"cursor": "x" * 4097},
    {"direction": "both"},
    {"scope": "deep"},
    {"archive": "all"},
    {"path": "docs/general/doc_example.md"},
])
def test_query_input_is_closed_and_bounded(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ReferenceQueryInput.model_validate({**load("query-sheet-incoming.json"), **change})


def test_query_defaults() -> None:
    value = ReferenceQueryInput.model_validate({"target": {"target_kind": "doc", "resource_id": "doc_example"}})
    assert (value.direction, value.scope, value.kinds, value.archive, value.limit, value.cursor) == (
        "incoming", "contained", None, "current_first", 50, None)


def item(**change: Any) -> dict[str, Any]:
    return {**load("query-result-sheet.json")["items"][0], **change}


@pytest.mark.parametrize("change", [
    {"target": None},
    {"target_state": "missing"},
    {"count": 0},
    {"excerpt": "x" * 201},
    {"source_group": "archived"},
    {"source_status": "archived"},
    {"target_id": "not an id"},
])
def test_item_target_state_count_and_group_are_consistent(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ReferenceItem.model_validate(item(**change))


def test_missing_target_has_no_location_but_keeps_the_written_id() -> None:
    value = ReferenceItem.model_validate(item(target=None, target_state="missing", target_id="doc_gone"))
    assert value.target is None and value.target_id == "doc_gone"


def test_source_without_current_digest_is_rejected() -> None:
    source = {**load("query-result-sheet.json")["items"][0]["source"], "observed_digest": None}
    with pytest.raises(ValidationError):
        ReferenceItem.model_validate(item(source=source))


@pytest.mark.parametrize("change", [
    {"returned_count": 1},
    {"total_count": 1},
    {"current_count": 0},
    {"has_more": True},
    {"next_cursor": "abc"},
    {"counts_by_kind": {"supports": 1}},
    {"counts_by_kind": {"link": -1}},
    {"generation": -1},
])
def test_result_counts_and_continuation_are_explicit(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ReferenceQueryResult.model_validate({**load("query-result-sheet.json"), **change})


def test_result_with_more_pages_requires_cursor_and_allows_group_counts_beyond_filter() -> None:
    value = load("query-result-sheet.json")
    value.update({"items": value["items"][:1], "returned_count": 1, "total_count": 2, "current_count": 2,
                  "archived_count": 3, "has_more": True, "next_cursor": "eyJ2IjoxfQ"})
    ReferenceQueryResult.model_validate(value)
