"""Small explicit sheet originals; no model, database or Git process involved."""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

from gdp.contracts import canonical_json, row_shard
from gdp.sheet_history_projection import sheet_change, sheet_version


def schema_data(sheet_id: str = "sheet_history") -> dict[str, Any]:
    return {
        "format_version": 1, "id": sheet_id, "title": "가상 전투 수치", "module": "combat",
        "status": "draft", "description": "이력 검증 fixture, 사용자 기획 아님", "tags": [], "aliases": [], "related_ids": [],
        "columns": [
            {"id": "col_code", "label": "코드", "kind": "text", "description": "선행 0 보존", "nullable": False, "editable": True},
            {"id": "col_hp", "label": "체력", "kind": "integer", "description": "정수", "nullable": False, "editable": True},
            {"id": "col_note", "label": "메모", "kind": "text", "description": "빈 값과 null", "nullable": True, "editable": True},
            {"id": "col_rate", "label": "비율", "kind": "decimal", "description": "정확한 소수", "nullable": False, "editable": True,
             "constraints": {"scale": 2, "rounding": "half_even"}},
            {"id": "col_boss", "label": "보스", "kind": "boolean", "description": "정확한 bool", "nullable": False, "editable": True},
        ],
    }


def row_data(row_id: str = "row_one", *, hp: int = 100, note: str | None = "") -> dict[str, Any]:
    return {"row_id": row_id, "status": "draft", "values": {
        "col_code": "001", "col_hp": hp, "col_note": note, "col_rate": "0.10", "col_boss": False,
    }}


def blob_oid(source: bytes, *, sha256: bool = False) -> str:
    content = b"blob " + str(len(source)).encode() + b"\0" + source
    return (hashlib.sha256(content) if sha256 else hashlib.sha1(content)).hexdigest()


def originals(
    schema: dict[str, Any] | None = None, rows: list[dict[str, Any]] | None = None,
) -> tuple[str, str, bytes, dict[str, tuple[str, bytes]]]:
    schema = copy.deepcopy(schema if schema is not None else schema_data())
    rows = copy.deepcopy(rows if rows is not None else [row_data(), row_data("row_two", hp=200, note=None)])
    path = f"sheets/{schema['id']}/schema.json"
    source = (json.dumps(schema, ensure_ascii=False, indent=2) + "\n").encode()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row_shard(row["row_id"]), []).append(row)
    shards = {}
    for shard, values in grouped.items():
        raw = b"".join(canonical_json(row) + b"\n" for row in sorted(values, key=lambda row: row["row_id"]))
        shards[f"sheets/{schema['id']}/rows/{shard}.jsonl"] = (blob_oid(raw), raw)
    return path, blob_oid(source), source, shards


def version(schema: dict[str, Any] | None = None, rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return sheet_version(*originals(schema, rows))


def commit(*, root: bool = False) -> dict[str, Any]:
    return {"commit_oid": "2" * 40, "parent_oids": [] if root else ["1" * 40],
            "author_name": "Fixture planner", "author_email": "fixture@example.test", "authored_at": "2026-10-15T01:00:00Z",
            "committer_name": "ParkD", "committed_at": "2026-10-15T01:01:00Z",
            "message": "체력 수정\n\n조건과 예외는 보존.\n", "subject": "체력 수정"}


def detail(*, root: bool = False) -> dict[str, Any]:
    before, after = (None if root else version()), version(rows=[row_data(hp=110), row_data("row_two", hp=200, note=None)])
    return {"project_id": "proj_history", "sheet_id": "sheet_history", "head_oid": "2" * 40,
            "commit": commit(root=root), "parent_oid": None if root else "1" * 40,
            **sheet_change("sheet_history", before, after), "raw_diff": "diff --git a/selected.jsonl b/selected.jsonl\n-100\n+110\n", "shallow": False}


def listing(*, unborn: bool = False) -> dict[str, Any]:
    return {"project_id": "proj_history", "sheet_id": "sheet_history", "head_oid": None if unborn else "2" * 40,
            "items": [] if unborn else [{"commit": commit(), "before_path": "sheets/sheet_history/schema.json",
                "after_path": "sheets/sheet_history/schema.json", "source_changed": True, "path_changed": False}],
            "offset": 0, "limit": 20, "scanned_commits": 0 if unborn else 1, "next_offset": None, "has_more": False, "shallow": False}
