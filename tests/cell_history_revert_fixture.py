"""Actual isolated Git, sheet originals and stable cell undo test cases."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from git_commit_helpers import commit_pending
from gdp.cell_history_revert_checkpoint import readonly_batch
from gdp.cell_history_revert_contracts import CellHistoryRevertDecisionInput, CellHistoryRevertPrepareInput, CellHistoryRevertView
from gdp.cell_history_revert_service import CellHistoryRevertService
from gdp.contracts import new_id, row_shard
from gdp.mutation import MutationEngine
from gdp.sheet_codec import parse_rows, parse_schema, pretty_json, serialize_rows
from gdp.storage import WorkspaceStorage
from test_mutation import changes, git

PROJECT = "proj_cellrevert"
SHEET = "sheet_cellrevert"
ROW = "row_cellrevert"
COLUMN = "col_target"
NOTE = "col_note"
SCHEMA_PATH = f"sheets/{SHEET}/schema.json"
SHARD_PATH = f"sheets/{SHEET}/rows/{row_shard(ROW)}.jsonl"


def schema_source() -> bytes:
    return pretty_json({"format_version": 1, "id": SHEET, "title": "셀 취소 기획", "module": "general",
        "status": "draft", "description": "임시 fixture 원문", "tags": [], "aliases": [], "related_ids": [],
        "columns": [{"id": COLUMN, "label": "체력", "description": "", "kind": "integer", "nullable": True, "editable": True},
            {"id": NOTE, "label": "예외", "description": "", "kind": "text", "nullable": False, "editable": True}]})


def row_source(value: Any = 100, note: str = "야간 제외, 다른 셀 777 보존") -> bytes:
    sibling = next(f"row_sibling{number}" for number in range(10000) if row_shard(f"row_sibling{number}") == row_shard(ROW))
    return serialize_rows({ROW: {"row_id": ROW, "status": "draft", "values": {COLUMN: value, NOTE: note}},
        sibling: {"row_id": sibling, "status": "draft", "values": {COLUMN: 999, NOTE: "다른 행 원문 보존"}}})


@dataclass
class CellRevertCase:
    engine: MutationEngine
    commit_oid: str
    original_shard: bytes
    applied_shard: bytes
    project_id: str = PROJECT
    sheet_id: str = SHEET
    row_id: str = ROW
    column_id: str = COLUMN

    @property
    def service(self) -> CellHistoryRevertService:
        return CellHistoryRevertService(self.engine, self.project_id)

    @property
    def sources(self) -> dict[str, bytes]:
        return {path: (self.engine.storage.repo / path).read_bytes() for path in (SCHEMA_PATH, SHARD_PATH)}

    def payload(self, *, request_id: str | None = None) -> CellHistoryRevertPrepareInput:
        schema = parse_schema(self.sources[SCHEMA_PATH])
        row = parse_rows(self.sources[SHARD_PATH], schema.schema, row_shard(ROW))[ROW]
        return CellHistoryRevertPrepareInput(request_id=request_id or new_id("req"),
            head_oid=git(self.engine.storage.repo, "rev-parse", "HEAD"), commit_oid=self.commit_oid,
            row_id=ROW, column_id=COLUMN, expected_schema_digest=schema.digest, expected_row_digest=row.digest)

    def prepare(self, *, key: str = "cell-prepare-key") -> CellHistoryRevertView:
        result = self.service.prepare(SHEET, self.payload(), key=key)
        assert isinstance(result, CellHistoryRevertView), result
        return result


def make_cell_case(tmp_path: Path, *, staging: bool = False) -> CellRevertCase:
    repo = tmp_path / "originals"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "work/cell-fixture", "--template=")
    git(repo, "config", "user.name", "Fixture planner")
    git(repo, "config", "user.email", "planner@example.invalid")
    (repo / SCHEMA_PATH).parent.mkdir(parents=True)
    (repo / SHARD_PATH).parent.mkdir()
    (repo / SCHEMA_PATH).write_bytes(schema_source())
    before = row_source()
    (repo / SHARD_PATH).write_bytes(before)
    other = next(f"row_elsewhere{number}" for number in range(256) if row_shard(f"row_elsewhere{number}") != row_shard(ROW))
    (repo / f"sheets/{SHEET}/rows/{row_shard(other)}.jsonl").write_bytes(serialize_rows({other: {
        "row_id": other, "status": "draft", "values": {COLUMN: 555, NOTE: "다른 shard 보존"}}}))
    git(repo, "add", "--", "sheets")
    git(repo, "commit", "-qm", "원문 시트 기록")
    if staging:
        (repo / "user.txt").write_bytes(b"user staged source\n")
        git(repo, "add", "--", "user.txt")
    engine = MutationEngine(WorkspaceStorage(repo, tmp_path / "private-state"))
    schema = parse_schema(schema_source())
    row = parse_rows(before, schema.schema, row_shard(ROW))[ROW]
    result = engine.apply(changes({"op": "patch_cells", "sheet_id": SHEET, "expected_schema_digest": schema.digest,
        "cells": [{"row_id": ROW, "column_id": COLUMN, "expected_row_digest": row.digest, "value": 120}]}),
        idempotency_key="historic-cell-edit")
    assert result["saved"]
    commit_pending(engine.storage)
    head = git(repo, "rev-parse", "HEAD")
    with readonly_batch(engine.storage):
        engine._index()
    return CellRevertCase(engine, head, before, (repo / SHARD_PATH).read_bytes())


@pytest.fixture
def cell_case(tmp_path: Path) -> CellRevertCase:
    return make_cell_case(tmp_path)


def decision(view: CellHistoryRevertView, request_id: str | None = None) -> CellHistoryRevertDecisionInput:
    return CellHistoryRevertDecisionInput(request_id=request_id or new_id("req"), expected_preview_digest=view.preview_digest)


def snapshot(case: CellRevertCase) -> dict[str, Any]:
    repo, state = case.engine.storage.repo, case.engine.storage.state
    return {"head": git(repo, "rev-parse", "HEAD"), "index": (repo / ".git/index").read_bytes(),
        "originals": {path.relative_to(repo).as_posix(): path.read_bytes() for path in repo.rglob("*")
                      if path.is_file() and ".git" not in path.relative_to(repo).parts},
        "journal": (state / "storage.json").read_bytes() if (state / "storage.json").exists() else None}
