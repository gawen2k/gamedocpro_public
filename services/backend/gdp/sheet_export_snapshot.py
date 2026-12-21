"""A selected sheet's bounded source snapshot, without recovery or Git commands."""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter

from gdp.contracts import Id, canonical_json, require_prefix
from gdp.project_config import ProjectError, safe_path
from gdp.project_diagnostics_observation import ReadBudget, _read, _stamp
from gdp.sheet_codec import SchemaRecord, parse_rows, parse_schema
from gdp.saved_export import SavedExportJournal
from gdp.sheet_export_contracts import SheetExportLimits, SheetExportStorage
from gdp.sheet_history_projection import validate_sheet_path
from gdp.storage import WorkspaceStorage

LIMITS = SheetExportLimits()
_SHARD = re.compile(r"[0-9a-f]{2}\.jsonl\Z")
_ID = TypeAdapter(Id)


def fail(code: str, message: str, status: int = 422) -> None:
    raise ProjectError("sheet_export_" + code, message, status)


class ExportBudget(ReadBudget):
    def reserve(self, size: int = 0) -> None:
        if size < 0 or self.bytes + size > LIMITS.max_original_bytes or time.monotonic() >= self.deadline:
            fail("budget", "시트 내보내기의 원문 크기·시간 한도를 넘었습니다.", 413)

    def check(self) -> None:
        self.reserve()


@dataclass(frozen=True)
class ExportRow:
    row_id: str
    status: str
    values: dict[str, Any]


class SheetExportSnapshot:
    def __init__(self, storage: WorkspaceStorage, sheet_id: str) -> None:
        try:
            _ID.validate_python(sheet_id)
            require_prefix(sheet_id, "sheet")
            validate_sheet_path(f"sheets/{sheet_id}/schema.json", sheet_id, schema=True)
        except (ValueError, TypeError):
            fail("invalid_source", "고정 시트 ID를 지정해 주세요.")
        self.storage, self.sheet_id = storage, sheet_id
        self.budget = ExportBudget()
        self.journal = SavedExportJournal(storage, self.budget, error_prefix="sheet_export")
        self.schema: SchemaRecord | None = None
        self.sources: dict[str, bytes] = {}
        self.stamps: dict[str, Any] = {}
        self.inventory: list[str] = []
        self.rows: list[ExportRow] = []
        self.journal_stamp: Any = None
        self.storage_view: SheetExportStorage | None = None

    def _inventory(self) -> list[str]:
        path = safe_path(self.storage.repo / f"sheets/{self.sheet_id}/rows")
        if not path.exists():
            return []
        result = []
        visited = 0
        with os.scandir(path) as entries:
            for entry in entries:
                self.budget.check()
                visited += 1
                if visited > 1024:
                    fail("budget", "선택한 시트 폴더의 파일 수가 내보내기 한도를 넘었습니다.", 413)
                safe_path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    fail("invalid_source", "시트 행 폴더에는 canonical shard 파일이 필요합니다.")
                if entry.name.endswith(".jsonl"):
                    if not _SHARD.fullmatch(entry.name):
                        fail("invalid_source", "시트 행 shard 이름을 확인해 주세요.")
                    result.append(f"sheets/{self.sheet_id}/rows/{entry.name}")
                    if len(result) > LIMITS.max_shards:
                        fail("budget", "시트 shard 수가 내보내기 한도를 넘었습니다.", 413)
        return sorted(result)

    def read(self) -> SheetExportSnapshot:
        try:
            self.storage_view = self._journal()
            self.inventory = self._inventory()
            schema_path = f"sheets/{self.sheet_id}/schema.json"
            for path in [schema_path, *self.inventory]:
                self.budget.check()
                self.stamps[path] = _stamp(self.storage.repo / path)
                raw = _read(self.storage.repo / path, self.budget, limit=LIMITS.max_file_bytes)
                if raw is None:
                    fail("invalid_source", "선택한 시트의 저장 원본이 없습니다.", 404)
                self.sources[path] = raw
            self.schema = parse_schema(self.sources[schema_path])
            if self.schema.schema.id != self.sheet_id:
                fail("invalid_source", "시트 ID와 원본 폴더가 다릅니다.")
            if len(self.schema.schema.columns) > LIMITS.max_columns:
                fail("budget", "시트 열 수가 내보내기 한도를 넘었습니다.", 413)
            row_ids: set[str] = set()
            cells = 0
            unique = {column.id: set() for column in self.schema.schema.columns
                      if column.kind != "formula" and column.constraints.unique}
            for path in self.inventory:
                self.budget.check()
                records = parse_rows(self.sources[path], self.schema.schema, path.rsplit("/", 1)[-1][:-6])
                for row_id, record in records.items():
                    self.budget.check()
                    if row_id in row_ids:
                        fail("invalid_source", "선택한 시트에 중복 행 ID가 있습니다.")
                    row_ids.add(row_id)
                    cells += len(record.row.values)
                    if len(row_ids) > LIMITS.max_rows or cells > LIMITS.max_stored_cells:
                        fail("budget", "시트 행·저장 셀 수가 내보내기 한도를 넘었습니다.", 413)
                    for column_id, seen in unique.items():
                        value = record.row.values[column_id]
                        if value is not None:
                            encoded = canonical_json(value)
                            if encoded in seen:
                                fail("invalid_source", "시트 unique 열에 중복 값이 있습니다.")
                            seen.add(encoded)
                    self.rows.append(ExportRow(row_id, record.row.status, record.row.values))
            self.rows.sort(key=lambda row: row.row_id)
            self._check_pending()
            self.budget.check()
            return self
        except ProjectError as error:
            if error.code.startswith("sheet_export_"):
                raise
            fail("budget" if error.status == 413 else "invalid_source",
                 "시트 원문을 제한 안에서 안전하게 읽지 못했습니다.", 413 if error.status == 413 else 422)
        except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            fail("invalid_source", "선택한 시트의 schema·행 원본을 확인해 주세요.")
        raise AssertionError("unreachable")

    def _journal(self) -> SheetExportStorage:
        state = self.journal.read()
        self.journal_stamp = self.journal.stamp
        return SheetExportStorage.model_validate(state.as_dict())

    def _check_pending(self) -> None:
        prefix = f"sheets/{self.sheet_id}/"
        self.journal.verify_sources(self.sources, owns=lambda path: path.startswith(prefix))

    def final_check(self) -> None:
        self.budget.check()
        self.journal.final_check()
        try:
            if (self._inventory() != self.inventory
                    or any(_stamp(self.storage.repo / path) != stamp for path, stamp in self.stamps.items())):
                fail("source_changed", "내보내기 중 시트 원문·저장 상태가 바뀌었습니다. 다시 시도해 주세요.", 409)
        except ProjectError as error:
            if error.code.startswith("sheet_export_"):
                raise
            fail("source_changed", "내보내기 중 시트 원문 경로가 바뀌었습니다.", 409)
        except OSError:
            fail("source_changed", "내보내기 중 시트 원문 경로가 바뀌었습니다.", 409)
        self.journal.final_check()
        self.budget.check()
