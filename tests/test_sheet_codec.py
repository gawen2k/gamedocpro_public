"""Source preservation and strict decoding of canonical sheet shards."""

from __future__ import annotations

import json
from typing import Any

import pytest
from gdp.contracts import SheetSchema, canonical_json, json_digest, row_shard
from gdp.sheet_codec import parse_rows, parse_schema, serialize_rows


def schema_data() -> dict[str, Any]:
    return {
        "format_version": 1,
        "id": "sheet_codec",
        "title": "시트 원본 시험",
        "module": "combat",
        "status": "draft",
        "description": "실제 사용자 기획이 아닌 fixture",
        "tags": [],
        "aliases": [],
        "related_ids": [],
        "columns": [
            {"id": "col_code", "label": "코드", "kind": "text",
             "description": "선행 0", "nullable": False, "editable": True},
            {"id": "col_note", "label": "메모", "kind": "text",
             "description": "빈 문자열 또는 null", "nullable": True, "editable": True},
            {"id": "col_hp", "label": "체력", "kind": "integer",
             "description": "정수", "nullable": False, "editable": True},
            {"id": "col_rate", "label": "비율", "kind": "decimal",
             "description": "고정 소수", "nullable": True, "editable": True,
             "constraints": {"scale": 2, "rounding": "half_even"}},
            {"id": "col_target", "label": "참조", "kind": "ref",
             "description": "문서 ID", "nullable": True, "editable": True,
             "constraints": {"ref_kind": "doc"}},
        ],
    }


def schema() -> SheetSchema:
    return SheetSchema.model_validate(schema_data())


def row(row_id: str = "row_codec") -> dict[str, Any]:
    return {
        "row_id": row_id,
        "status": "draft",
        "values": {
            "col_code": "001", "col_note": "", "col_hp": 100,
            "col_rate": "0.10", "col_target": None,
        },
    }


def encoded(value: dict[str, Any]) -> bytes:
    return canonical_json(value) + b"\n"


def same_shard_ids() -> tuple[str, str]:
    first = "row_0000"
    expected = row_shard(first)
    for number in range(1, 10_000):
        candidate = f"row_{number:04d}"
        if row_shard(candidate) == expected:
            return first, candidate
    raise AssertionError("could not construct two deterministic rows in one shard")


def test_schema_keeps_original_bytes_and_digests_raw_fields_without_defaults() -> None:
    raw = schema_data()
    source = (json.dumps(raw, ensure_ascii=False, indent=4) + "\r\n").encode()
    record = parse_schema(source)
    assert record.source == source
    assert record.raw == raw
    assert "constraints" not in record.raw["columns"][0]
    assert record.schema.columns[0].constraints.unique is False
    assert record.digest == json_digest(raw)
    differently_formatted = json.dumps(raw, ensure_ascii=False, sort_keys=True).encode()
    assert parse_schema(differently_formatted).digest == record.digest


def test_duplicate_json_properties_in_schema_and_nested_row_values_are_rejected() -> None:
    source = json.dumps(schema_data(), ensure_ascii=False).encode()
    source = source.replace(b'"format_version": 1', b'"format_version": 1, "format_version": 1')
    with pytest.raises(ValueError, match="duplicate JSON key"):
        parse_schema(source)
    raw = row()
    duplicate_value = encoded(raw).replace(
        b'"col_code":"001"', b'"col_code":"001","col_code":"002"'
    )
    with pytest.raises(ValueError, match="duplicate JSON key"):
        parse_rows(duplicate_value, schema(), row_shard(raw["row_id"]))


def test_row_scalar_types_null_empty_string_leading_zero_and_decimal_are_preserved() -> None:
    raw = row()
    source = encoded(raw)
    record = parse_rows(source, schema(), row_shard(raw["row_id"]))[raw["row_id"]]
    assert record.raw == raw
    assert record.row.values == raw["values"]
    assert record.row.values["col_code"] == "001"
    assert record.row.values["col_note"] == ""
    assert record.row.values["col_rate"] == "0.10"
    assert record.row.values["col_target"] is None
    assert type(record.row.values["col_hp"]) is int
    assert record.digest == json_digest(raw)
    assert serialize_rows({raw["row_id"]: record.raw}) == source


def test_duplicate_row_identity_is_rejected() -> None:
    raw = row()
    with pytest.raises(ValueError, match="duplicate row ID"):
        parse_rows(encoded(raw) * 2, schema(), row_shard(raw["row_id"]))


def test_wrong_shard_and_wrong_row_id_kind_are_rejected() -> None:
    raw = row()
    wrong_shard = "00" if row_shard(raw["row_id"]) != "00" else "01"
    with pytest.raises(ValueError, match="wrong shard"):
        parse_rows(encoded(raw), schema(), wrong_shard)
    raw["row_id"] = "doc_wrong_kind"
    with pytest.raises(ValueError, match="expected row ID"):
        parse_rows(encoded(raw), schema(), row_shard(raw["row_id"]))


def test_rows_out_of_id_order_are_rejected_instead_of_silently_sorted() -> None:
    first, second = same_shard_ids()
    with pytest.raises(ValueError, match="sorted by row ID"):
        parse_rows(encoded(row(second)) + encoded(row(first)), schema(), row_shard(first))


def test_invalid_integer_decimal_reference_and_missing_columns_are_not_coerced() -> None:
    cases = [
        ("col_hp", True), ("col_hp", "100"), ("col_hp", 1.5),
        ("col_rate", 0.1), ("col_rate", "0.1"), ("col_rate", "01.20"),
        ("col_target", "row_wrong_kind"),
    ]
    for column, value in cases:
        raw = row()
        raw["values"][column] = value
        with pytest.raises(ValueError):
            parse_rows(encoded(raw), schema(), row_shard(raw["row_id"]))
    missing = row()
    del missing["values"]["col_hp"]
    with pytest.raises(ValueError, match="missing column"):
        parse_rows(encoded(missing), schema(), row_shard(missing["row_id"]))


def test_blank_lines_invalid_utf8_and_non_finite_values_are_rejected() -> None:
    raw = row()
    for source in (encoded(raw) + b"\n", b"\xff", encoded(raw).replace(b'"col_hp":100', b'"col_hp":NaN')):
        with pytest.raises(ValueError):
            parse_rows(source, schema(), row_shard(raw["row_id"]))


def test_shard_serialization_is_deterministic_with_final_lf_and_escaped_cell_newlines() -> None:
    first, second = same_shard_ids()
    a = row(first)
    b = row(second)
    b["values"]["col_note"] = "한글\n두 번째 줄"
    source = serialize_rows({second: b, first: a})
    assert source is not None
    assert source.endswith(b"\n")
    assert len(source.splitlines()) == 2
    assert b"\\n" in source
    assert source.splitlines()[0] == canonical_json(a)
    records = parse_rows(source, schema(), row_shard(first))
    assert list(records) == [first, second]
    assert records[second].row.values["col_note"] == "한글\n두 번째 줄"
    assert serialize_rows({first: a, second: b}) == source
    assert serialize_rows({}) is None
