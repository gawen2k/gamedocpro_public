"""Explicit scalar and positional validation, independent from publication."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from gdp.contracts import Column, ColumnConstraints
from gdp.sheet_import_codec import parse_source
from gdp.sheet_import_contracts import SheetImportColumnMap, SheetImportPrepareInput
from gdp.sheet_import_logic import build_plan, scalar


def column(kind="text", nullable=False, **constraints):
    return Column(id="col_value", label="", kind=kind, description="", nullable=nullable, editable=True,
                  constraints=ColumnConstraints(**constraints))


@pytest.mark.parametrize("text", ["", "001", "9007199254740992", "'formula", "\\N", "=1+1", " 한글 ", "a\r\nb"])
def test_plain_text_has_no_automatic_null_numeric_or_transport_conversion(text):
    assert scalar(text, column(), SheetImportColumnMap(position=0)) == text


@pytest.mark.parametrize("kind,text,expected,constraints", [
    ("integer", "-12", -12, {}), ("integer", "9007199254740991", 9007199254740991, {}),
    ("boolean", "true", True, {}), ("boolean", "false", False, {}),
    ("decimal", "12.30", "12.30", {"scale": 2, "rounding": "half_even"}),
    ("enum", "A", "A", {"enum_values": ["A", "B"]}),
])
def test_explicit_types_preserve_exact_scalar_contract(kind, text, expected, constraints):
    value = scalar(text, column(kind, **constraints), SheetImportColumnMap(position=0))
    assert type(value) is type(expected) and value == expected


@pytest.mark.parametrize("kind,text,constraints", [
    ("integer", "001", {}), ("integer", "+1", {}), ("integer", "-0", {}), ("integer", "1.0", {}),
    ("integer", "9007199254740992", {}), ("integer", "1" * 200, {}), ("boolean", "TRUE", {}),
    ("decimal", "1.2", {"scale": 2, "rounding": "down"}), ("enum", "C", {"enum_values": ["A"]}),
])
def test_explicit_conversion_never_rounds_coerces_or_loses_digits(kind, text, constraints):
    with pytest.raises(ValueError):
        scalar(text, column(kind, **constraints), SheetImportColumnMap(position=0))


def test_null_requires_explicit_token_and_actual_nullable_column():
    mapping = SheetImportColumnMap(position=0, null_token="NULL")
    assert scalar("NULL", column(nullable=True), mapping) is None
    assert scalar("", column(nullable=True), mapping) == ""
    with pytest.raises(ValueError):
        scalar("NULL", column(), mapping)


@pytest.mark.parametrize("kind,text,expected", [("text", "''x", "'x"), ("text", "'\\N", "\\N"),
    ("text", "'", ""), ("text", "\\N", None), ("integer", "'9007199254740991", 9007199254740991),
    ("integer", "-12", -12), ("boolean", "false", False)])
def test_own_transport_is_reversed_once_and_reencoding_proves_exactness(kind, text, expected):
    assert scalar(text, column(kind, nullable=True), SheetImportColumnMap(position=0), own=True) == expected


@pytest.mark.parametrize("kind,text", [("text", "raw"), ("integer", "'12"), ("integer", "9007199254740991"),
    ("integer", "'001"), ("boolean", "'true")])
def test_noncanonical_own_transports_are_rejected(kind, text):
    with pytest.raises(ValueError):
        scalar(text, column(kind), SheetImportColumnMap(position=0), own=True)


def test_invalid_decimal_schema_returns_invalid_review_instead_of_short_zip_exception():
    payload = SheetImportPrepareInput(request_id="req_prepare", source_id="isource_" + "a"*32,
        expected_source_sha256="a"*64, mode="new", columns=[{"position": 0, "kind": "decimal"}])
    result = build_plan(payload, parse_source(b"x\n1\n", "csv"), SimpleNamespace(schemas={}),
        {"sheet_id": "sheet_new", "column_ids": ["col_new"], "row_ids": ["row_new"]}, request_id="req_prepare")
    assert result.error_count == 1 and result.errors[0].code == "schema_mismatch" and result.changes is None


def test_last_cell_errors_keep_exact_full_count_and_bounded_samples():
    raw = b"x\n" + b"bad\n" * 123
    payload = SheetImportPrepareInput(request_id="req_prepare", source_id="isource_"+"a"*32,
        expected_source_sha256="a"*64, mode="new", columns=[{"position": 0, "kind": "integer"}])
    result = build_plan(payload, parse_source(raw, "csv"), SimpleNamespace(schemas={}, rows={}, resources={}),
        {"sheet_id": "sheet_new", "column_ids": ["col_new"], "row_ids": [f"row_{i}" for i in range(123)]}, request_id="req_prepare")
    assert result.error_count == 123 and len(result.errors) == 100 and result.changes is None


def test_source_preview_measures_actual_json_escape_bytes_and_marks_truncation():
    import hashlib
    from gdp.sheet_import_api import source_preview
    from gdp.sheet_import_contracts import SheetImportSourceView
    raw = ((",".join(["header"] * 256) + "\n") + ((",".join(["\x00" * 256] * 256) + "\n") * 10)).encode()
    source = SheetImportSourceView(id="isource_"+"a"*32, project_id="proj_import", storage_mode="local",
        request_id="req_source", kind="csv", sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw), created_at="2026-10-15T00:00:00Z")
    view = source_preview(raw, source)
    assert len(view.model_dump_json().encode()) <= 1048576
    assert view.preview.samples_truncated and view.preview.row_count == 10 and view.preview.column_count == 256
