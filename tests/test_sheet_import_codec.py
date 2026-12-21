"""Exact ordinary strings and independently checked own-export ZIP sources."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import stat
import struct
import warnings
import zipfile
from unittest.mock import patch

import pytest

from gdp.sheet_export_bundle import build_bundle
from gdp.sheet_import_codec import parse_source

from sheet_history_fixture import row_data, schema_data
from test_sheet_export_bundle import snapshot


@pytest.mark.parametrize("kind,delimiter,bom", [("csv", ",", ""), ("csv", ",", "\ufeff"), ("tsv", "\t", "\ufeff")])
def test_ordinary_records_keep_duplicate_headers_and_every_text_token(kind, delimiter, bom) -> None:
    sink = io.StringIO(newline="")
    writer = csv.writer(sink, delimiter=delimiter, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    headers = ["중복", "중복", "", "원문", "수", "소수", "bool", "따옴표"]
    values = ["001", "", "\\N", " leading \r\n다음\n끝 ", "9007199254740991", "0.10", "true", "'원문"]
    writer.writerow(headers)
    writer.writerow(values)
    result = parse_source((bom + sink.getvalue()).encode(), kind)
    assert result.complete and not result.errors and result.error_count == 0
    assert result.headers == headers and result.rows == [values] and result.row_lines == [4]
    assert result.manifest is None and all(type(value) is str for value in result.rows[0])


def test_no_header_keeps_first_record_and_position_labels() -> None:
    result = parse_source(b"001,true\n002,false", "csv", False)
    assert result.headers == ["열 1", "열 2"] and result.rows == [["001", "true"], ["002", "false"]]
    assert result.row_lines == [1, 2] and not result.errors


@pytest.mark.parametrize("raw,code", [(b"", "empty_file"), (b"\xef\xbb\xbf", "empty_file"),
    (b"\xff", "invalid_utf8"), (b'a\n"unterminated', "invalid_csv"), (b'a\n"a"x\n', "invalid_csv")])
def test_invalid_sources_have_safe_errors_without_guessing_or_repair(raw, code) -> None:
    result = parse_source(raw, "csv")
    assert [error.code for error in result.errors] == [code]
    assert result.error_count == 1


def test_header_only_is_a_complete_empty_table_and_large_cell_restores_csv_global_limit() -> None:
    assert parse_source(b"a,b\r\n", "csv").rows == []
    previous = csv.field_size_limit()
    value = "한" * 200000
    result = parse_source(("a\r\n" + value).encode(), "csv")
    assert result.rows == [[value]] and not result.errors and csv.field_size_limit() == previous


def test_all_ragged_rows_are_counted_but_public_errors_are_bounded() -> None:
    result = parse_source(b"a,b\n" + b"only-one\n" * 105, "csv")
    assert result.complete and len(result.rows) == 105 and len(result.errors) == 100 and result.error_count == 105
    assert result.errors[0].row_number == 2 and result.errors[-1].row_number == 101
    assert result.errors[0].column_position == 1


@pytest.mark.parametrize("boundary,raw,code", [
    ("file", b"a\n12345", "file_limit"),
    ("rows", b"a\n1\n2\n3\n", "row_limit"),
    ("columns", b"a,b,c\n1,2,3\n", "column_limit"),
    ("cells", b"a,b\n1,2\n3,4\n", "cell_limit"),
])
def test_limits_mark_incomplete_instead_of_silently_dropping_input(boundary, raw, code) -> None:
    target, value = {"file": ("MAX_TEXT_BYTES", 4), "rows": ("MAX_ROWS", 2),
                     "columns": ("MAX_COLUMNS", 2), "cells": ("MAX_CELLS", 3)}[boundary]
    with patch("gdp.sheet_import_codec." + target, value):
        result = parse_source(raw, "csv")
    assert not result.complete and result.errors[-1].code == code


def bundle(format="csv", *, schema=None, rows=None) -> bytes:
    return build_bundle(snapshot(schema=schema, rows=rows), "proj_export", format).body


def parts(raw: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def archive(entries: list[tuple[str | zipfile.ZipInfo, bytes]], *, compression=zipfile.ZIP_STORED) -> bytes:
    output = io.BytesIO()
    with warnings.catch_warnings(), zipfile.ZipFile(output, "w", compression=compression, allowZip64=False) as target:
        warnings.simplefilter("ignore", UserWarning)
        for name, content in entries:
            target.writestr(name, content)
    return output.getvalue()


def changed_manifest(raw: bytes, change) -> bytes:
    entries = parts(raw)
    value = json.loads(entries["manifest.json"])
    change(value)
    entries["manifest.json"] = json.dumps(value, ensure_ascii=False).encode()
    return archive(list(entries.items()))


@pytest.mark.parametrize("format", ["csv", "tsv"])
def test_real_export_bundle_keeps_ids_archived_null_transport_and_large_formula_raw(format) -> None:
    schema = schema_data()
    schema["columns"][0]["label"] = schema["columns"][1]["label"] = "중복"
    schema["columns"].insert(1, {"id": "col_formula", "label": "계산", "kind": "formula", "description": "원문",
        "nullable": True, "editable": False, "formula": {"op": "literal", "value": 9007199254740993}})
    archived = row_data("row_a", hp=9007199254740991, note=None)
    archived["status"] = "archived"
    raw = bundle(format, schema=schema, rows=[archived, row_data("row_z", note="'001\r\n\\N")])
    result = parse_source(raw, "parkd_zip", project_id="proj_export")
    assert result.complete and not result.errors and result.manifest is not None
    assert result.rows[0][0:2] == ["'row_a", "'archived"] and "\\N" in result.rows[0]
    assert "'9007199254740991" in result.rows[0] and "''001\r\n\\N" in result.rows[1]
    assert result.headers[2:4] == ["'중복", "'중복"]
    assert "9007199254740993" in result.manifest.schema_source
    assert result.manifest.schema_source.encode() == snapshot(schema=schema).sources["sheets/sheet_history/schema.json"]


@pytest.mark.parametrize("project", [None, "proj_other"])
def test_own_bundle_requires_current_project_scope(project) -> None:
    result = parse_source(bundle(), "parkd_zip", project_id=project)
    assert [issue.code for issue in result.errors] == ["source_scope"] and result.rows == []


def test_empty_export_and_deflated_bounded_container_are_valid() -> None:
    raw = bundle(rows=[])
    result = parse_source(raw, "parkd_zip", project_id="proj_export")
    assert result.rows == [] and result.complete and not result.errors
    compressed = archive(list(parts(bundle()).items()), compression=zipfile.ZIP_DEFLATED)
    assert not parse_source(compressed, "parkd_zip", project_id="proj_export").errors


@pytest.mark.parametrize("fault", ["hash", "schema", "unknown", "profile", "missing_profile", "columns", "count", "source_digest", "duplicate_json"])
def test_manifest_or_data_tampering_is_rejected(fault) -> None:
    raw = bundle()
    if fault == "hash":
        entries = parts(raw)
        entries["data.csv"] = entries["data.csv"].replace(b"row_", b"rowX", 1)
        raw = archive(list(entries.items()))
    elif fault == "duplicate_json":
        entries = parts(raw)
        entries["manifest.json"] = b'{"format_version":1,' + entries["manifest.json"].lstrip()[1:]
        raw = archive(list(entries.items()))
    else:
        changes = {
            "schema": lambda value: value.update(schema_source=value["schema_source"] + " "),
            "unknown": lambda value: value.update(caller_path="/private"),
            "profile": lambda value: value["profile"].update(text_prefix=""),
            "missing_profile": lambda value: value.pop("profile"),
            "columns": lambda value: value["columns"][0].update(label="changed"),
            "count": lambda value: value.update(row_count=0),
            "source_digest": lambda value: value.update(source_digest="0" * 64),
        }
        raw = changed_manifest(raw, changes[fault])
    result = parse_source(raw, "parkd_zip", project_id="proj_export")
    assert result.errors and result.errors[0].code in {"zip_hash", "zip_manifest"}


@pytest.mark.parametrize("fault", ["extra", "duplicate", "path", "backslash", "symlink", "encrypted", "central_count", "prefix", "trailing", "overlap", "bomb", "zip64"])
def test_malicious_zip_structure_is_rejected_before_extracting(fault) -> None:
    entries = list(parts(bundle()).items())
    if fault == "extra":
        entries.append(("extra", b"x"))
    elif fault == "duplicate":
        entries[1] = (entries[0][0], entries[1][1])
    elif fault in {"path", "backslash"}:
        entries[0] = (("../data.csv" if fault == "path" else "folder\\data.csv"), entries[0][1])
    elif fault == "symlink":
        info = zipfile.ZipInfo("data.csv")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o600) << 16
        entries[0] = (info, b"/private")
    raw = bytearray(archive(entries))
    if fault == "encrypted":
        struct.pack_into("<H", raw, 6, 1)
    elif fault == "central_count":
        end = raw.rfind(b"PK\x05\x06")
        struct.pack_into("<H", raw, end + 10, 65535)
    elif fault == "prefix":
        raw = bytearray(b"hidden" + raw)
    elif fault == "trailing":
        raw.extend(b"hidden")
    elif fault == "overlap":
        first = raw.find(b"PK\x01\x02")
        second = raw.find(b"PK\x01\x02", first + 4)
        struct.pack_into("<L", raw, second + 42, 0)
    elif fault == "bomb":
        central = raw.find(b"PK\x01\x02")
        struct.pack_into("<L", raw, central + 24, 33 * 1024 * 1024)
    elif fault == "zip64":
        end = raw.rfind(b"PK\x05\x06")
        struct.pack_into("<L", raw, end + 16, 0xffffffff)
    result = parse_source(bytes(raw), "parkd_zip", project_id="proj_export")
    assert result.errors and result.errors[0].code == "zip_invalid" and not result.complete


@pytest.mark.parametrize("change", ["bom", "crlf", "quote"])
def test_forged_hash_does_not_allow_a_different_transport_profile(change) -> None:
    entries = parts(bundle())
    data = entries["data.csv"]
    if change == "bom":
        data = data[3:]
    elif change == "crlf":
        data = data.replace(b"\r\n", b"\n")
    else:
        data = data.replace(b'"\'row_id"', b"'row_id", 1)
    entries["data.csv"] = data
    manifest = json.loads(entries["manifest.json"])
    manifest["data_sha256"] = hashlib.sha256(data).hexdigest()
    entries["manifest.json"] = json.dumps(manifest).encode()
    result = parse_source(archive(list(entries.items())), "parkd_zip", project_id="proj_export")
    assert result.errors[-1].code == "zip_manifest"


@pytest.mark.parametrize("kind", ["csv", "parkd_zip"])
def test_expired_budget_returns_incomplete_safe_issue(kind) -> None:
    raw = b"a\n1" if kind == "csv" else bundle()
    with patch("gdp.sheet_import_codec.TIMEOUT_SECONDS", 0):
        result = parse_source(raw, kind, project_id="proj_export")
    assert not result.complete and [error.code for error in result.errors] == ["operation_size"]
