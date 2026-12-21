"""Pure exact scalar transport, source manifest and two-entry ZIP checks."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from types import SimpleNamespace
from typing import cast

import pytest
from pydantic import ValidationError

from gdp.sheet_codec import parse_schema
from gdp.sheet_export_bundle import build_bundle, encode_scalar
from gdp.sheet_export_contracts import SheetExportManifest, SheetExportStorage
from gdp.sheet_export_snapshot import ExportBudget, ExportRow, SheetExportSnapshot
from gdp.project_config import ProjectError

from sheet_history_fixture import originals, row_data, schema_data


def snapshot(*, schema=None, rows=None) -> SheetExportSnapshot:
    values = rows if rows is not None else [row_data(), row_data("row_two", note=None)]
    path, _, source, shards = originals(schema, values)
    return cast(SheetExportSnapshot, SimpleNamespace(
        sheet_id="sheet_history", schema=parse_schema(source), sources={path: source, **{p: raw for p, (_, raw) in shards.items()}},
        rows=[ExportRow(item["row_id"], item["status"], item["values"]) for item in sorted(values, key=lambda item: item["row_id"])],
        budget=ExportBudget(), storage_view=SheetExportStorage(journal="uninitialized", generation=None,
            pending_count=None, saved=None, committed=None)))


@pytest.mark.parametrize("value,kind,encoded", [
    (None, "text", "\\N"), ("", "text", "'"), ("\\N", "text", "'\\N"), ("'original", "text", "''original"),
    ("001", "text", "'001"), ("=SUM(A1)", "text", "'=SUM(A1)"), ("+1", "text", "'+1"), ("-1", "text", "'-1"),
    ("@SUM(A1)", "text", "'@SUM(A1)"), ("\tcommand", "text", "'\tcommand"), ("\r\n본문", "text", "'\r\n본문"),
    ("0.10", "decimal", "'0.10"), ("-1.20", "decimal", "'-1.20"), (False, "boolean", "false"), (True, "boolean", "true"),
    (0, "integer", "0"), (-1, "integer", "-1"), (999999999999999, "integer", "999999999999999"),
    (1000000000000000, "integer", "'1000000000000000"), (9007199254740991, "integer", "'9007199254740991"),
    (-9007199254740991, "integer", "'-9007199254740991"), ("doc_example", "ref", "'doc_example"),
    ("asset_example", "asset_ref", "'asset_example"), ("enum value", "enum", "'enum value"),
])
def test_scalar_transport_is_exact_and_type_directed(value, kind, encoded) -> None:
    assert encode_scalar(value, kind) == encoded


@pytest.mark.parametrize("format", ["csv", "tsv"])
def test_bundle_has_exact_two_files_utf8_bom_crlf_and_reversible_columns(format) -> None:
    schema = schema_data()
    schema["columns"][0]["label"] = "=duplicated"
    schema["columns"][1]["label"] = "=duplicated"
    schema["columns"][2]["label"] = ""
    first, last = row_data("row_z", hp=9007199254740991, note='쉼표, 탭\t따옴표"\r\n다음'), row_data("row_a", hp=-1, note=None)
    last["status"] = "archived"
    source = snapshot(schema=schema, rows=[first, last])
    result = build_bundle(source, "proj_export", format)
    assert result.sha256 == hashlib.sha256(result.body).hexdigest()
    with zipfile.ZipFile(io.BytesIO(result.body)) as archive:
        assert archive.namelist() == ["data." + format, "manifest.json"]
        data = archive.read("data." + format)
        manifest = SheetExportManifest.model_validate_json(archive.read("manifest.json"))
    assert data.startswith(b"\xef\xbb\xbf") and data.endswith(b"\r\n")
    parsed = list(csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), delimiter="," if format == "csv" else "\t"))
    assert parsed[0] == ["'row_id", "'status", "'=duplicated", "'=duplicated", "'", "'비율", "'보스"]
    assert parsed[1][:2] == ["'row_a", "'archived"] and parsed[2][:2] == ["'row_z", "'draft"]
    assert parsed[1][4] == "\\N" and parsed[2][3] == "'9007199254740991" and parsed[2][4][1:] == first["values"]["col_note"]
    assert manifest.schema_source.encode() == source.sources["sheets/sheet_history/schema.json"]
    assert manifest.data_sha256 == hashlib.sha256(data).hexdigest()
    assert manifest.profile.encoding == "utf-8" and manifest.profile.bom and len(manifest.profile.null_token) == 2
    assert [column.position for column in manifest.columns] == [2, 3, 4, 5, 6]
    assert [column.column_id for column in manifest.columns] == [column["id"] for column in schema["columns"]]


def test_valid_large_formula_integer_is_preserved_only_in_raw_schema_source() -> None:
    schema = schema_data()
    schema["columns"].insert(1, {"id": "col_formula", "label": "계산", "kind": "formula", "description": "미계산",
        "nullable": True, "editable": False, "formula": {"op": "literal", "value": 9007199254740993}})
    result = build_bundle(snapshot(schema=schema), "proj_export", "csv")
    assert "9007199254740993" in result.manifest.schema_source and result.manifest.formula_columns_excluded == 1
    assert all(column.column_id != "col_formula" for column in result.manifest.columns)
    assert [column.schema_position for column in result.manifest.columns] == [0, 2, 3, 4, 5]


def test_empty_sheet_still_has_headers_and_manifest() -> None:
    result = build_bundle(snapshot(rows=[]), "proj_export", "csv")
    assert result.manifest.row_count == 0 and result.manifest.storage_mode == "local"
    with zipfile.ZipFile(io.BytesIO(result.body)) as archive:
        assert len(list(csv.reader(io.StringIO(archive.read("data.csv").decode("utf-8-sig"))))) == 1


@pytest.mark.parametrize("field,value", [("schema_sha256", "0" * 64), ("schema_source", "changed"),
    ("source_digest", "0" * 64), ("delimiter", "\t"), ("internal_path", "/private")])
def test_manifest_rejects_wrong_source_proofs_format_or_unknown_fields(field, value) -> None:
    result = build_bundle(snapshot(), "proj_export", "csv")
    raw = result.manifest.model_dump(mode="json")
    raw[field] = value
    with pytest.raises(ValidationError):
        SheetExportManifest.model_validate(raw)


@pytest.mark.parametrize("change", [{"journal": "initialized"}, {"saved": True}, {"generation": 2 ** 53}])
def test_uninitialized_storage_cannot_claim_saved_or_unsafe_generation(change) -> None:
    with pytest.raises(ValidationError):
        SheetExportStorage.model_validate({"journal": "uninitialized", "generation": None, "pending_count": None,
                                          "saved": None, "committed": None, **change})


@pytest.mark.parametrize("limit", ["max_data_bytes", "max_manifest_bytes", "max_zip_bytes"])
def test_bundle_output_limits_reject_a_complete_download(monkeypatch: pytest.MonkeyPatch, limit: str) -> None:
    from gdp.sheet_export_bundle import LIMITS

    monkeypatch.setattr("gdp.sheet_export_bundle.LIMITS", LIMITS.model_copy(update={limit: 64}))
    with pytest.raises(ProjectError) as problem:
        build_bundle(snapshot(), "proj_export", "csv")
    assert problem.value.code == "sheet_export_budget" and problem.value.status == 413
