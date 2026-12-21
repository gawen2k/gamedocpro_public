"""Pure, bounded projections of one sheet's immutable Git source files.

No current workspace, formula evaluation, reference lookup or publication occurs
here. Every snapshot is parsed against its own original schema.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from gdp.contracts import canonical_json, json_digest
from gdp.project_config import ProjectError
from gdp.sheet_codec import load_json, parse_rows, parse_schema

MAX_SCHEMA_BYTES = 262144
MAX_SHARD_BYTES = 1048576
MAX_VERSION_BYTES = 4194304
MAX_SHARDS = 256
MAX_ROWS = 2000
MAX_COLUMNS = 256
MAX_CELLS = 20000
MAX_CELL_CHANGES = 20000
MAX_RAW_DIFF_BYTES = 1048576
MAX_PUBLIC_BYTES = 16777216
MAX_SAFE_INTEGER = 9007199254740991
_SHEET_ID = re.compile(r"sheet_[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_SHARD = re.compile(r"[0-9a-f]{2}\Z")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def _fail(code: str, message: str, status: int = 422) -> None:
    raise ProjectError(code, message, status)


def validate_sheet_path(path: str, sheet_id: str | None = None, *, schema: bool = False) -> None:
    if (not isinstance(path, str) or len(path.encode("utf-8")) > 4096
            or any(ord(character) < 32 or ord(character) == 127 for character in path)
            or "\\" in path):
        raise ValueError("historical sheet path is not a safe UTF-8 path")
    parts = path.split("/")
    if len(parts) not in {3, 4} or parts[0] != "sheets" or not _SHEET_ID.fullmatch(parts[1]):
        raise ValueError("historical sheet path requires the fixed sheet ID directory")
    if sheet_id is not None and parts[1] != sheet_id:
        raise ValueError("historical sheet source belongs to another sheet")
    if len(parts) == 3:
        if parts[2] != "schema.json":
            raise ValueError("historical schema requires schema.json")
    elif schema or parts[2] != "rows" or not parts[3].endswith(".jsonl") or not _SHARD.fullmatch(parts[3][:-6]):
        raise ValueError("historical rows require the fixed two-digit shard")


def source_file(path: str, blob_oid: str, source: bytes) -> dict[str, Any]:
    """Bind exact original UTF-8 bytes to both their raw digest and Git blob."""
    try:
        validate_sheet_path(path)
        if not isinstance(source, bytes) or not isinstance(blob_oid, str) or not _OID.fullmatch(blob_oid):
            raise ValueError("invalid historical Git blob input")
        if len(source) > MAX_SHARD_BYTES:
            _fail("sheet_history_budget", "과거 시트 파일이 조회 크기 한도를 넘었습니다.", 413)
        raw = b"blob " + str(len(source)).encode("ascii") + b"\0" + source
        actual = (hashlib.sha1(raw) if len(blob_oid) == 40 else hashlib.sha256(raw)).hexdigest()
        if actual != blob_oid:
            raise ValueError("historical Git blob differs from the original bytes")
        text = source.decode("utf-8")
    except ProjectError:
        raise
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ProjectError("sheet_history_invalid_source", "과거 시트의 경로·Git 원문 증거를 확인할 수 없습니다.", 422) from error
    return {"path": path, "blob_oid": blob_oid, "digest": hashlib.sha256(source).hexdigest(), "source": text}


def _supported_schema_numbers(source: bytes) -> None:
    # FormulaLiteral's original contract permits exact Python integers beyond
    # JavaScript's safe range. They remain valid originals, but this JSON view
    # cannot expose their numeric projections without losing precision.
    pending = [load_json(source)]
    while pending:
        value = pending.pop()
        if type(value) is int and not -MAX_SAFE_INTEGER <= value <= MAX_SAFE_INTEGER:
            _fail("sheet_history_unsupported_number",
                "과거 시트의 정수가 이력 화면의 정확한 숫자 표시 지원 범위를 벗어났습니다. 원본과 Git은 보존됩니다.")
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


def sheet_version(
    schema_path: str, schema_blob_oid: str, schema_source: bytes,
    shards: dict[str, tuple[str, bytes]],
) -> dict[str, Any]:
    """Read a complete selected sheet, rejecting ambiguity and partial reads."""
    if len(schema_source) > MAX_SCHEMA_BYTES or len(shards) > MAX_SHARDS:
        _fail("sheet_history_budget", "과거 시트 스키마·분할 파일 수가 조회 한도를 넘었습니다.", 413)
    if len(schema_source) + sum(len(source) for _, source in shards.values()) > MAX_VERSION_BYTES:
        _fail("sheet_history_budget", "과거 시트 전체 원문이 조회 크기 한도를 넘었습니다.", 413)
    try:
        _supported_schema_numbers(schema_source)
        parsed = parse_schema(schema_source)
        identity = parsed.schema.id
        validate_sheet_path(schema_path, identity, schema=True)
        if len(parsed.schema.columns) > MAX_COLUMNS:
            _fail("sheet_history_budget", "과거 시트의 열 수가 조회 한도를 넘었습니다.", 413)
        schema_file = source_file(schema_path, schema_blob_oid, schema_source)
        columns = [{"column_id": definition["id"], "position": position,
                    "definition": definition, "digest": json_digest(definition)}
                   for position, definition in enumerate(parsed.raw["columns"])]
        files: list[dict[str, Any]] = []
        rows: dict[str, dict[str, Any]] = {}
        stored_cells = 0
        unique: dict[str, set[bytes]] = {
            column.id: set() for column in parsed.schema.columns if column.constraints.unique and column.kind != "formula"
        }
        for path in sorted(shards):
            validate_sheet_path(path, identity)
            if "/rows/" not in path:
                raise ValueError("a shard cannot replace the schema file")
            oid, source = shards[path]
            file = source_file(path, oid, source)
            shard = path.rsplit("/", 1)[1][:-6]
            records = parse_rows(source, parsed.schema, shard)
            for row_id, record in records.items():
                if row_id in rows:
                    _fail("sheet_history_ambiguous_id", "과거 시트에 중복 행 ID가 있습니다.", 409)
                if len(rows) >= MAX_ROWS:
                    _fail("sheet_history_budget", "과거 시트의 행 수가 조회 한도를 넘었습니다.", 413)
                stored_cells += len(record.row.values)
                if stored_cells > MAX_CELLS:
                    _fail("sheet_history_budget", "과거 시트의 저장 셀 수가 조회 한도를 넘었습니다.", 413)
                for column_id, seen in unique.items():
                    value = record.row.values[column_id]
                    if value is not None:
                        encoded = canonical_json(value)
                        if encoded in seen:
                            _fail("sheet_history_invalid_sheet", "과거 시트의 unique 열에 중복 값이 있습니다.")
                        seen.add(encoded)
                rows[row_id] = {"row_id": row_id, "shard": shard, "status": record.row.status,
                                "values": record.row.values, "digest": record.digest}
            files.append(file)
    except ProjectError:
        raise
    except (ValueError, UnicodeError, RecursionError, TypeError, KeyError) as error:
        raise ProjectError("sheet_history_invalid_sheet", "과거 시트 스키마·행 원문이 지원하는 형식과 다릅니다.", 422) from error
    manifest = [{"path": file["path"], "digest": file["digest"]} for file in [schema_file, *files]]
    return {"sheet_id": identity, "path": schema_path,
            "digest": json_digest({"sheet_id": identity, "files": sorted(manifest, key=lambda file: file["path"])}),
            "schema_digest": parsed.digest, "schema_file": schema_file, "shards": files,
            "metadata": {key: value for key, value in parsed.raw.items() if key != "columns"},
            "columns": columns, "rows": [rows[row_id] for row_id in sorted(rows)]}


def _same(left: Any, right: Any) -> bool:
    # Python considers True == 1; original JSON scalar types remain distinct.
    return canonical_json(left) == canonical_json(right)


def _cell_side(row: dict[str, Any] | None, column: dict[str, Any] | None) -> dict[str, Any]:
    definition = column["definition"] if column is not None else None
    present = row is not None and column is not None and column["column_id"] in row["values"]
    return {"present": present, "value": row["values"][column["column_id"]] if present else None,
            "column_kind": definition["kind"] if definition else None,
            "column_label": definition["label"] if definition else None}


def sheet_change(sheet_id: str, before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any]:
    """Compare fixed IDs, separately from row positions or visible grid order."""
    if not _SHEET_ID.fullmatch(sheet_id) or any(version["sheet_id"] != sheet_id for version in (before, after) if version is not None):
        _fail("sheet_history_invalid_sheet", "선택한 시트 ID와 과거 버전의 소유자가 다릅니다.")
    old_metadata, new_metadata = (before["metadata"] if before else {}), (after["metadata"] if after else {})
    metadata_changes = [{"field": field, "before_present": field in old_metadata, "after_present": field in new_metadata,
                         "before": old_metadata.get(field), "after": new_metadata.get(field)}
                        for field in sorted(old_metadata.keys() | new_metadata.keys())
                        if field not in old_metadata or field not in new_metadata or not _same(old_metadata[field], new_metadata[field])]
    old_columns = {column["column_id"]: column for column in before["columns"]} if before else {}
    new_columns = {column["column_id"]: column for column in after["columns"]} if after else {}
    common = old_columns.keys() & new_columns.keys()
    old_rank = {column["column_id"]: position for position, column in enumerate(column for column in before["columns"] if column["column_id"] in common)} if before else {}
    new_rank = {column["column_id"]: position for position, column in enumerate(column for column in after["columns"] if column["column_id"] in common)} if after else {}
    column_changes = []
    for column_id in sorted(old_columns.keys() | new_columns.keys()):
        previous, current = old_columns.get(column_id), new_columns.get(column_id)
        flags = []
        if previous is None:
            flags.append("added")
        elif current is None:
            flags.append("removed")
        else:
            if not _same(previous["definition"], current["definition"]):
                flags.append("definition")
            if previous["definition"]["kind"] != current["definition"]["kind"]:
                flags.append("kind")
            if old_rank[column_id] != new_rank[column_id]:
                flags.append("reordered")
        if flags:
            column_changes.append({"column_id": column_id, "changes": flags, "before": previous, "after": current})
    old_rows = {row["row_id"]: row for row in before["rows"]} if before else {}
    new_rows = {row["row_id"]: row for row in after["rows"]} if after else {}
    row_changes, cell_changes = [], []
    for row_id in sorted(old_rows.keys() | new_rows.keys()):
        previous, current = old_rows.get(row_id), new_rows.get(row_id)
        flags = ["added"] if previous is None else (["removed"] if current is None else (["status"] if previous["status"] != current["status"] else []))
        if flags:
            row_changes.append({"row_id": row_id, "changes": flags, "before": previous, "after": current})
        # Formula columns have no stored value and cannot create derived diffs.
        ids = (previous["values"].keys() if previous else set()) | (current["values"].keys() if current else set())
        for column_id in sorted(ids):
            old, new = _cell_side(previous, old_columns.get(column_id)), _cell_side(current, new_columns.get(column_id))
            changes = []
            if not old["present"] and new["present"]:
                changes.append("added")
            elif old["present"] and not new["present"]:
                changes.append("removed")
            elif old["present"] and not _same(old["value"], new["value"]):
                changes.append("value")
            if (old["column_kind"] is not None and new["column_kind"] is not None
                    and old["column_kind"] != new["column_kind"] and (old["present"] or new["present"])):
                changes.append("type")
            if changes:
                if len(cell_changes) >= MAX_CELL_CHANGES:
                    _fail("sheet_history_budget", "시트의 변경 셀 수가 조회 한도를 넘었습니다.", 413)
                cell_changes.append({"row_id": row_id, "column_id": column_id, "changes": changes, "before": old, "after": new})
    return {"before": before, "after": after, "metadata_changes": metadata_changes,
            "column_changes": column_changes, "row_changes": row_changes, "cell_changes": cell_changes,
            "source_changed": (before["digest"] if before else None) != (after["digest"] if after else None),
            "path_changed": (before["path"] if before else None) != (after["path"] if after else None)}
