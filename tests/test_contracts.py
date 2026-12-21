"""Exchange schema and fixture invariants, separate from write authorization."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from uuid import UUID

import pytest
from gdp.contracts import (
    SCHEMA_MODELS,
    Asset,
    ChangeSet,
    Column,
    DocumentMetadata,
    ReadSetEntry,
    Reference,
    SheetRow,
    SheetSchema,
    canonical_json,
    export_schemas,
    json_digest,
    new_id,
    row_shard,
    validate_cell,
    validate_row,
)
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ValidationError

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def test_exported_schemas_are_current_valid_and_forbid_extra_fields() -> None:
    for name, expected in export_schemas().items():
        stored = json.loads((ROOT / "schemas" / f"{name}.schema.json").read_text())
        assert stored.pop("$schema") == "https://json-schema.org/draft/2020-12/schema"
        assert stored == expected
        Draft202012Validator.check_schema(expected)
        assert expected["additionalProperties"] is False


def test_document_schema_validates_actual_front_matter() -> None:
    from gdp.codec import parse_document

    parsed = parse_document((EXAMPLES / "documents/reference.md").read_bytes())
    DocumentMetadata.model_validate(parsed.metadata)
    Draft202012Validator(DocumentMetadata.model_json_schema()).validate(parsed.metadata)


def test_document_optional_capture_preserves_legacy_dump_and_validates_kind() -> None:
    from gdp.codec import parse_document

    source = (EXAMPLES / "documents/reference.md").read_bytes()
    parsed = parse_document(source)
    legacy = DocumentMetadata.model_validate(parsed.metadata)
    assert legacy.model_dump() == parsed.metadata
    assert "source_capture_id" not in legacy.model_dump()
    assert parsed.to_bytes() == source
    linked = DocumentMetadata.model_validate({**parsed.metadata, "source_capture_id": "capture_example"})
    assert linked.model_dump()["source_capture_id"] == "capture_example"
    idea_source = (EXAMPLES / "documents/captured-idea.md").read_bytes()
    idea = parse_document(idea_source)
    assert idea.metadata["status"] == "idea" and idea.metadata["source_capture_id"] == "capture_example"
    assert idea.to_bytes() == idea_source
    with pytest.raises(ValidationError, match="capture"):
        DocumentMetadata.model_validate({**parsed.metadata, "source_capture_id": "doc_example"})


def test_sheet_rows_are_canonical_in_correct_shards_and_typed() -> None:
    schema = SheetSchema.model_validate_json(
        (EXAMPLES / "sheets/sheet_monsters/schema.json").read_bytes()
    )
    observed: set[str] = set()
    for path in (EXAMPLES / "sheets/sheet_monsters/rows").glob("*.jsonl"):
        source = path.read_bytes()
        assert source.endswith(b"\n")
        rows = [SheetRow.model_validate_json(line) for line in source.splitlines()]
        assert [row.row_id for row in rows] == sorted(row.row_id for row in rows)
        for line, row in zip(source.splitlines(), rows, strict=True):
            assert row_shard(row.row_id) == path.stem
            assert row.row_id not in observed
            observed.add(row.row_id)
            assert line == canonical_json(json.loads(line))
            validate_row(schema, row)
    assert len(observed) == 3


def test_asset_blob_matches_hash_size_and_user_description() -> None:
    asset = Asset.model_validate_json((EXAMPLES / "assets/meta/asset_reference.json").read_bytes())
    blob = (
        EXAMPLES
        / "assets/blobs"
        / asset.blob.sha256[:2]
        / f"{asset.blob.sha256}.{asset.blob.extension}"
    ).read_bytes()
    assert hashlib.sha256(blob).hexdigest() == asset.blob.sha256
    assert len(blob) == asset.blob.size_bytes
    assert blob.startswith(b"\x89PNG\r\n\x1a\n")
    # Legacy attachment provenance stays plain metadata after ADR 0111 removed planning records.
    assert asset.source_capture_id == "capture_example"
    assert "숲 입구 분위기의 자리표시자" in asset.description


def test_valid_exchange_fixtures_and_invalid_fixtures() -> None:
    ChangeSet.model_validate_json((EXAMPLES / "valid/change-set.json").read_bytes())
    all_operations = ChangeSet.model_validate_json(
        (EXAMPLES / "valid/change-set-all-operations.json").read_bytes()
    )
    assert len(all_operations.operations) == 15
    invalid_models: list[tuple[str, type[BaseModel]]] = [
        ("change-set-extra", ChangeSet),
        ("row-float", SheetRow),
    ]
    for name, model in invalid_models:
        with pytest.raises(ValidationError):
            model.model_validate_json((EXAMPLES / "invalid" / f"{name}.json").read_bytes())


def test_operations_have_closed_discriminated_schemas() -> None:
    # Document merge and split operations were removed with their proposals (ADR 0111).
    schema = ChangeSet.model_json_schema()
    mapping = schema["properties"]["operations"]["items"]["discriminator"]["mapping"]
    assert set(mapping) == {
        "create_document",
        "replace_block",
        "insert_block",
        "move_blocks",
        "patch_metadata",
        "archive_resource",
        "create_sheet",
        "insert_rows",
        "patch_cells",
        "archive_rows",
        "update_sheet_schema",
        "replace_media_reference",
        "set_media_layout",
        "update_asset_description",
        "upsert_view",
        "update_settings",
    }
    assert all(
        schema["$defs"][ref.rsplit("/", 1)[-1]]["additionalProperties"] is False
        for ref in mapping.values()
    )
    assert "command" not in json.dumps(schema)


@pytest.mark.parametrize("value", ["120", True, 1.5, 9007199254740992, -1])
def test_integer_rejects_coercion_and_invalid_range(value: object) -> None:
    column = Column.model_validate(
        {
            "id": "col_hp",
            "label": "체력",
            "kind": "integer",
            "description": "",
            "nullable": False,
            "editable": True,
            "constraints": {"minimum": 0},
        }
    )
    with pytest.raises(ValueError):
        # Values arrive through JSON validation; this intentionally probes bad runtime types.
        validate_cell(column, value)  # type: ignore[arg-type]


def test_null_empty_string_leading_zero_and_decimal_are_distinct() -> None:
    schema = SheetSchema.model_validate_json(
        (EXAMPLES / "sheets/sheet_monsters/schema.json").read_bytes()
    )
    columns = {column.id: column for column in schema.columns}
    for value in ["", "001"]:
        validate_cell(columns["col_code"], value)
    with pytest.raises(ValueError):
        validate_cell(columns["col_code"], None)
    for decimal_value in [None, "0.10", "12345678901234567890.12"]:
        validate_cell(columns["col_drop_rate"], decimal_value)
    for value in ["0.1", "01.10", "1e-2", "-0.00", "NaN"]:
        with pytest.raises(ValueError):
            validate_cell(columns["col_drop_rate"], value)
    with pytest.raises(ValueError):
        validate_cell(columns["col_is_boss"], "false")


def test_unknown_missing_columns_and_stored_formula_are_rejected() -> None:
    schema = SheetSchema.model_validate_json(
        (EXAMPLES / "sheets/sheet_monsters/schema.json").read_bytes()
    )
    with pytest.raises(ValueError, match="unknown"):
        validate_row(schema, SheetRow(row_id="row_a", status="draft", values={"col_unknown": 12}))
    with pytest.raises(ValueError, match="missing"):
        validate_row(schema, SheetRow(row_id="row_a", status="draft", values={}))
    with pytest.raises(ValidationError, match="read-only"):
        Column.model_validate(
            {
                "id": "col_formula",
                "label": "계산",
                "kind": "formula",
                "description": "",
                "nullable": True,
                "editable": True,
                "formula": {"op": "literal", "value": 1},
            }
        )


def test_strict_extra_forbid_rejects_unsafe_read_entries() -> None:
    payload = json.loads((EXAMPLES / "valid/change-set.json").read_text())
    payload["shell"] = "no execution"
    with pytest.raises(ValidationError):
        ChangeSet.model_validate(payload)
    with pytest.raises(ValidationError):
        ReadSetEntry(resource_id="doc_a", digest="mtime:123")
    with pytest.raises(ValidationError):
        Reference(resource_id="doc_a", digest="a" * 64, label="fake cell", column_id="col_x")


def test_app_ids_are_uuid_based_and_hashes_are_order_independent() -> None:
    first, second = new_id("row"), new_id("row")
    assert first != second
    assert UUID(first.removeprefix("row_")).version == 4
    assert json_digest({"a": 1, "b": "한글"}) == json_digest({"b": "한글", "a": 1})
    with pytest.raises(ValueError):
        new_id("../bad")
    assert set(SCHEMA_MODELS) == set(export_schemas())
