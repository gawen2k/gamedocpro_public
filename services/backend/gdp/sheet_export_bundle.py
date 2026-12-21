"""Pure reversible text transport and an in-memory two-file ZIP."""
from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from dataclasses import dataclass

from gdp.contracts import json_digest
from gdp.projects import utc_now
from gdp.sheet_export_contracts import ExportFormat, SheetExportColumn, SheetExportManifest, SheetExportSourceFile
from gdp.sheet_export_snapshot import LIMITS, ExportBudget, SheetExportSnapshot, fail


def encode_scalar(value: str | int | bool | None, kind: str) -> str:
    if value is None:
        return "\\N"
    if kind == "boolean":
        return "true" if value is True else "false"
    if kind == "integer":
        text = str(value)
        return text if len(text.removeprefix("-")) <= 15 else "'" + text
    return "'" + str(value)


class _DataWriter:
    def __init__(self, budget: ExportBudget) -> None:
        self.budget = budget
        self.data = bytearray(b"\xef\xbb\xbf")

    def write(self, value: str) -> int:
        self.budget.check()
        raw = value.encode("utf-8")
        if len(self.data) + len(raw) > LIMITS.max_data_bytes:
            fail("budget", "CSV/TSV 파일의 크기가 내보내기 한도를 넘었습니다.", 413)
        self.data.extend(raw)
        return len(value)


@dataclass(frozen=True)
class SheetExportBundle:
    body: bytes
    sha256: str
    manifest: SheetExportManifest


def build_bundle(snapshot: SheetExportSnapshot, project_id: str,
                 format: ExportFormat) -> SheetExportBundle:
    assert snapshot.schema is not None and snapshot.storage_view is not None
    schema = snapshot.schema
    columns = [SheetExportColumn(position=position + 2, schema_position=schema_position,
               column_id=column.id, label=column.label, kind=column.kind)
               for position, (schema_position, column) in enumerate(
                   (item for item in enumerate(schema.schema.columns) if item[1].kind != "formula"))]
    sink = _DataWriter(snapshot.budget)
    delimiter = "," if format == "csv" else "\t"
    writer = csv.writer(sink, delimiter=delimiter, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(["'row_id", "'status", *("'" + column.label for column in columns)])
    for row in snapshot.rows:
        snapshot.budget.check()
        writer.writerow(["'" + row.row_id, "'" + row.status,
                         *(encode_scalar(row.values[column.column_id], column.kind) for column in columns)])
    data = bytes(sink.data)
    schema_path = f"sheets/{snapshot.sheet_id}/schema.json"
    schema_source = snapshot.sources[schema_path]
    source_files = [SheetExportSourceFile(path=path, sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw))
                    for path, raw in sorted(snapshot.sources.items())]
    manifest = SheetExportManifest.model_validate({
        "project_id": project_id, "sheet_id": snapshot.sheet_id, "observed_at": utc_now(),
        "storage_mode": "local", "storage": snapshot.storage_view.model_dump(mode="json"),
        "format": format, "data_file": "data." + format, "delimiter": delimiter,
        "data_sha256": hashlib.sha256(data).hexdigest(), "schema_source": schema_source.decode("utf-8"),
        "schema_sha256": hashlib.sha256(schema_source).hexdigest(),
        "source_files": [item.model_dump(mode="json") for item in source_files],
        "source_digest": json_digest({"sheet_id": snapshot.sheet_id, "source_files": [item.model_dump(mode="json") for item in source_files]}),
        "columns": [column.model_dump(mode="json") for column in columns], "row_count": len(snapshot.rows),
        "column_count": len(columns), "formula_columns_excluded": len(schema.schema.columns) - len(columns),
    })
    raw_manifest = manifest.model_dump_json(indent=2).encode("utf-8")
    if len(raw_manifest) > LIMITS.max_manifest_bytes:
        fail("budget", "매핑 manifest의 크기가 내보내기 한도를 넘었습니다.", 413)
    snapshot.budget.check()
    # ZIP_STORED keeps CPU bounded and avoids disk/temp-file publication.
    # The two bounded entries imply at most 64 MiB plus small ZIP headers;
    # check the exact completed archive before any response is published.
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
        for name, raw in (("data." + format, data), ("manifest.json", raw_manifest)):
            snapshot.budget.check()
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o600 << 16
            archive.writestr(info, raw)
    body = buffer.getvalue()
    if len(body) > LIMITS.max_zip_bytes:
        fail("budget", "ZIP 파일의 크기가 내보내기 한도를 넘었습니다.", 413)
    snapshot.budget.check()
    return SheetExportBundle(body, hashlib.sha256(body).hexdigest(), manifest)
