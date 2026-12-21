"""Strict sheet originals: semantic JSON digests and deterministic shard writes."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from gdp.contracts import (
    SheetRow,
    SheetSchema,
    canonical_json,
    json_digest,
    row_shard,
    validate_row,
)


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


def load_json(source: bytes) -> Any:
    """Reject duplicate properties, non-finite numbers and ambiguous encodings."""

    def invalid_constant(value: str) -> None:
        raise ValueError(f"non-finite JSON number: {value}")

    return json.loads(
        source.decode("utf-8"), object_pairs_hook=_object, parse_constant=invalid_constant
    )


def pretty_json(value: Any) -> bytes:
    return (
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")


@dataclass(frozen=True)
class SchemaRecord:
    schema: SheetSchema
    raw: dict[str, Any]
    source: bytes
    digest: str


@dataclass(frozen=True)
class RowRecord:
    row: SheetRow
    raw: dict[str, Any]
    digest: str


def parse_schema(source: bytes) -> SchemaRecord:
    raw = load_json(source)
    model = SheetSchema.model_validate(raw)
    return SchemaRecord(model, raw, source, json_digest(raw))


def parse_rows(source: bytes, schema: SheetSchema, shard: str) -> dict[str, RowRecord]:
    """Read only the documented shard layout; never repair an original implicitly."""
    result: dict[str, RowRecord] = {}
    last = ""
    for line in source.splitlines():
        if not line.strip():
            raise ValueError("blank JSONL row")
        raw = load_json(line)
        row = SheetRow.model_validate(raw)
        validate_row(schema, row)
        if row.row_id in result:
            raise ValueError("duplicate row ID")
        if row.row_id < last:
            raise ValueError("shard rows must be sorted by row ID")
        if row_shard(row.row_id) != shard:
            raise ValueError("row is stored in the wrong shard")
        result[row.row_id] = RowRecord(row, raw, json_digest(raw))
        last = row.row_id
    return result


def serialize_rows(rows: dict[str, dict[str, Any]]) -> bytes | None:
    if not rows:
        return None
    return b"".join(canonical_json(rows[key]) + b"\n" for key in sorted(rows))


def file_digest(source: bytes | None) -> str | None:
    return hashlib.sha256(source).hexdigest() if source is not None else None
