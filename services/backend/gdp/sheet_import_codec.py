"""Bounded CSV records and verified GameDocPro bundles; never infer cell types."""
from __future__ import annotations

import csv
import hashlib
import io
import stat
import struct
import time
import zipfile
from dataclasses import dataclass, field

from gdp.sheet_codec import load_json, parse_schema
from gdp.sheet_export_contracts import SheetExportLimits, SheetExportManifest, SheetExportProfile
from gdp.sheet_import_contracts import ImportIssueCode, SheetImportIssue, SheetImportSourceKind
from gdp.sheet_import_source import MAX_TEXT_BYTES, MAX_ZIP_BYTES

MAX_ROWS = 10000
MAX_COLUMNS = 256
MAX_CELLS = 100000
TIMEOUT_SECONDS = 20
# One fixed process-wide technical ceiling. Per-request byte/row/cell bounds
# below remain authoritative; concurrent requests never race a set/restore.
csv.field_size_limit(MAX_TEXT_BYTES)


@dataclass
class ParsedImport:
    headers: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    row_lines: list[int] = field(default_factory=list)
    manifest: SheetExportManifest | None = None
    errors: list[SheetImportIssue] = field(default_factory=list)
    complete: bool = True
    error_count: int = 0

    def issue(self, code: ImportIssueCode, row: int | None = None, column: int | None = None) -> None:
        self.error_count += 1
        if len(self.errors) < 100:
            self.errors.append(SheetImportIssue(code=code, row_number=row, column_position=column))


class _BudgetExceeded(ValueError):
    pass


def _check(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise _BudgetExceeded()


def _delimited(raw: bytes, delimiter: str, has_header: bool, deadline: float, *, fixed: int = 0) -> ParsedImport:
    result = ParsedImport()
    if len(raw) > MAX_TEXT_BYTES:
        result.issue("file_limit")
        result.complete = False
        return result
    _check(deadline)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        result.issue("invalid_utf8")
        result.complete = False
        return result
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
    try:
        width: int | None = None
        cells = 0
        for record in reader:
            _check(deadline)
            line = reader.line_num
            if width is None:
                width = len(record)
                if width == 0:
                    result.issue("empty_file", line)
                if width > MAX_COLUMNS + fixed:
                    result.issue("column_limit", line)
                    result.complete = False
                    return result
                if has_header:
                    result.headers = record
                    continue
                # i18n-ignore: default column names are written into the imported sheet
                result.headers = [f"열 {position + 1}" for position in range(width)]
            if len(record) > MAX_COLUMNS + fixed:
                result.issue("column_limit", line)
                result.complete = False
                return result
            if len(record) != width:
                result.issue("row_width", line, min(len(record), width, MAX_COLUMNS + fixed - 1))
            cells += max(0, len(record) - fixed)
            if len(result.rows) >= MAX_ROWS:
                result.issue("row_limit", line)
                result.complete = False
                return result
            if cells > MAX_CELLS:
                result.issue("cell_limit", line)
                result.complete = False
                return result
            result.rows.append(record)
            result.row_lines.append(line)
        if width is None:
            result.issue("empty_file")
        _check(deadline)
    except csv.Error:
        result.issue("invalid_csv", reader.line_num or None)
        result.complete = False
    return result


def _zip_end(raw: bytes) -> int:
    # Preflight before ZipFile constructs one object per central-directory
    # entry. A tiny two-file limit must also bound malicious directory counts.
    end = raw.rfind(b"PK\x05\x06", max(0, len(raw) - 65557))
    if end < 0 or end + 22 > len(raw):
        raise ValueError("end")
    _, disk, directory_disk, disk_count, count, size, offset, comment = struct.unpack_from("<4s4H2LH", raw, end)
    if (disk or directory_disk or disk_count != 2 or count != 2 or end + 22 + comment != len(raw)
            or offset + size != end or offset > len(raw) or size > len(raw)
            or b"PK\x06\x07" == raw[max(0, end - 20):max(0, end - 16)]):
        raise ValueError("directory")
    cursor = offset
    for _ in range(2):
        if cursor + 46 > end or raw[cursor:cursor + 4] != b"PK\x01\x02":
            raise ValueError("central entry")
        name_size, extra_size, comment_size, entry_disk = struct.unpack_from("<4H", raw, cursor + 28)
        if entry_disk:
            raise ValueError("central disk")
        extra_start = cursor + 46 + name_size
        extra = raw[extra_start:extra_start + extra_size]
        if len(extra) != extra_size:
            raise ValueError("central extra")
        while extra:
            if len(extra) < 4:
                raise ValueError("central extra")
            tag, length = struct.unpack_from("<HH", extra)
            if tag == 1 or len(extra) < 4 + length:
                raise ValueError("central zip64")
            extra = extra[4 + length:]
        cursor += 46 + name_size + extra_size + comment_size
    if cursor != end:
        raise ValueError("central count")
    return offset


def _zip_files(raw: bytes, deadline: float) -> tuple[bytes, bytes, str]:
    directory_offset = _zip_end(raw)
    with zipfile.ZipFile(io.BytesIO(raw), "r", allowZip64=False) as archive:
        infos = archive.infolist()
        names = [info.filename for info in infos]
        if len(infos) != 2 or set(names) not in ({"data.csv", "manifest.json"}, {"data.tsv", "manifest.json"}):
            raise ValueError("entries")
        if len(set(names)) != 2:
            raise ValueError("entries")
        cursor = total = 0
        for info in sorted(infos, key=lambda value: value.header_offset):
            _check(deadline)
            mode = stat.S_IFMT(info.external_attr >> 16)
            if (info.orig_filename != info.filename or info.flag_bits & ~0x800
                    or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}
                    or mode not in {0, stat.S_IFREG} or info.is_dir()
                    or info.file_size > MAX_TEXT_BYTES or info.compress_size > MAX_ZIP_BYTES):
                raise ValueError("unsafe entry")
            if info.header_offset != cursor or cursor + 30 > directory_offset:
                raise ValueError("overlap")
            header = struct.unpack_from("<4s5H3L2H", raw, cursor)
            signature, _, flags, compression, _, _, crc, compressed, size, name_size, extra_size = header
            name_end = cursor + 30 + name_size
            content_start = name_end + extra_size
            cursor = content_start + info.compress_size
            if (signature != b"PK\x03\x04" or flags != info.flag_bits or compression != info.compress_type
                    or crc != info.CRC or compressed != info.compress_size or size != info.file_size
                    or raw[info.header_offset + 30:name_end] != info.filename.encode("ascii")
                    or cursor > directory_offset):
                raise ValueError("local entry")
            # ZIP64 cannot be needed by this bounded transport, even if an
            # adversarial extra field attempts to override small header sizes.
            extra = raw[name_end:content_start]
            while extra:
                if len(extra) < 4:
                    raise ValueError("extra")
                tag, length = struct.unpack_from("<HH", extra)
                if tag == 1 or len(extra) < 4 + length:
                    raise ValueError("zip64")
                extra = extra[4 + length:]
            total += info.file_size
        if cursor != directory_offset or total > MAX_ZIP_BYTES:
            raise ValueError("payload")
        contents: dict[str, bytes] = {}
        for info in infos:
            output = bytearray()
            with archive.open(info) as handle:
                while chunk := handle.read(1024 * 1024):
                    _check(deadline)
                    if len(output) + len(chunk) > MAX_TEXT_BYTES:
                        raise ValueError("size")
                    output.extend(chunk)
            if len(output) != info.file_size:
                raise ValueError("size")
            contents[info.filename] = bytes(output)
        data_name = "data.csv" if "data.csv" in contents else "data.tsv"
        return contents[data_name], contents["manifest.json"], data_name


def _bundle(raw: bytes, deadline: float, project_id: str | None) -> ParsedImport:
    result = ParsedImport()
    if len(raw) > MAX_ZIP_BYTES:
        result.issue("file_limit")
        result.complete = False
        return result
    try:
        data, raw_manifest, data_name = _zip_files(raw, deadline)
    except _BudgetExceeded:
        raise
    except (ValueError, OSError, EOFError, RuntimeError, struct.error, zipfile.BadZipFile, NotImplementedError):
        result.issue("zip_invalid")
        result.complete = False
        return result
    _check(deadline)
    try:
        value = load_json(raw_manifest)
        if (not isinstance(value, dict) or set(value) != set(SheetExportManifest.model_fields)
                or value.get("profile") != SheetExportProfile().model_dump(mode="json")
                or value.get("limits") != SheetExportLimits().model_dump(mode="json")):
            raise ValueError("closed manifest")
        manifest = SheetExportManifest.model_validate(value)
        schema = parse_schema(manifest.schema_source.encode("utf-8")).schema
        stored = [(position, column) for position, column in enumerate(schema.columns) if column.kind != "formula"]
        if (schema.id != manifest.sheet_id or len(schema.columns) > MAX_COLUMNS or manifest.data_file != data_name
                or len(stored) != len(manifest.columns)
                or manifest.formula_columns_excluded != len(schema.columns) - len(stored)):
            raise ValueError("schema")
        for (position, column), mapping in zip(stored, manifest.columns, strict=True):
            if (position, column.id, column.label, column.kind) != (
                    mapping.schema_position, mapping.column_id, mapping.label, mapping.kind):
                raise ValueError("column")
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        result.issue("zip_manifest")
        result.complete = False
        return result
    result.manifest = manifest
    if project_id is None or manifest.project_id != project_id:
        result.issue("source_scope")
        return result
    if hashlib.sha256(data).hexdigest() != manifest.data_sha256:
        result.issue("zip_hash")
        return result
    _check(deadline)
    parsed = _delimited(data, manifest.delimiter, True, deadline, fixed=2)
    parsed.manifest = manifest
    expected_headers = ["'row_id", "'status", *("'" + item.label for item in manifest.columns)]
    if (not data.startswith(b"\xef\xbb\xbf") or parsed.headers != expected_headers
            or len(parsed.rows) != manifest.row_count
            or any(len(row) != len(expected_headers) for row in parsed.rows)):
        parsed.issue("zip_manifest")
    if parsed.complete and not parsed.errors:
        # Accept only the declared reversible profile, including BOM/quoting
        # and CRLF. This is validation, not the preserved source representation.
        sink = io.StringIO(newline="")
        writer = csv.writer(sink, delimiter=manifest.delimiter, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
        writer.writerow(parsed.headers)
        for row in parsed.rows:
            _check(deadline)
            writer.writerow(row)
        if b"\xef\xbb\xbf" + sink.getvalue().encode("utf-8") != data:
            parsed.issue("zip_manifest")
    return parsed


def parse_source(raw: bytes, kind: SheetImportSourceKind, has_header: bool = True, *, project_id: str | None = None) -> ParsedImport:
    """Interpret already-preserved bytes; strings remain exact transport strings.

    A physical CSV record end line is retained for every data row and error.
    A bounded sample of errors is separate from the complete error count. A
    truncated/failed scan is never represented as a complete valid import.
    """
    deadline = time.monotonic() + TIMEOUT_SECONDS
    try:
        if type(raw) is not bytes or type(has_header) is not bool or kind not in {"csv", "tsv", "parkd_zip"}:
            result = ParsedImport(complete=False)
            result.issue("unsupported_mode")
            return result
        if kind == "parkd_zip":
            result = _bundle(raw, deadline, project_id)
        else:
            result = _delimited(raw, "," if kind == "csv" else "\t", has_header, deadline)
        _check(deadline)
        return result
    except _BudgetExceeded:
        result = ParsedImport(complete=False)
        result.issue("operation_size")
        return result
