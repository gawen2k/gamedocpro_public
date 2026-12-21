"""Unique valid document ownership and exact bounded current Markdown bytes."""
from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from gdp.codec import parse_document
from gdp.contracts import Id, require_prefix
from gdp.project_config import ProjectError, safe_path
from gdp.project_diagnostics_observation import ReadBudget, _read, _stamp
from gdp.saved_export import SavedExportJournal, SavedExportState
from gdp.storage import WorkspaceStorage

MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_CATALOG_BYTES = 128 * 1024 * 1024
MAX_PATHS = 20000
REQUEST_TIMEOUT_SECONDS = 20
_ID = TypeAdapter(Id)


def fail(code: str, message: str, status: int = 422) -> None:
    raise ProjectError("document_export_" + code, message, status)


class DocumentExportBudget(ReadBudget):
    def __init__(self) -> None:
        super().__init__()
        self.deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS

    def reserve(self, size: int = 0) -> None:
        if size < 0 or self.bytes + size > MAX_CATALOG_BYTES or time.monotonic() >= self.deadline:
            fail("budget", "문서 내보내기의 원문 크기·시간 한도를 넘었습니다.", 413)


class DocumentExportSnapshot:
    def __init__(self, storage: WorkspaceStorage, document_id: str) -> None:
        try:
            _ID.validate_python(document_id)
            require_prefix(document_id, "doc")
        except (ValueError, TypeError):
            fail("invalid_source", "고정 문서 ID를 지정해 주세요.")
        self.storage, self.document_id = storage, document_id
        self.budget = DocumentExportBudget()
        self.journal = SavedExportJournal(storage, self.budget, error_prefix="document_export")
        self.state: SavedExportState | None = None
        self.inventory: list[str] = []
        self.stamps: dict[str, Any] = {}
        self.path: str | None = None
        self.body: bytes | None = None

    def _inventory(self) -> list[str]:
        base = safe_path(self.storage.repo / "docs")
        if not base.exists():
            return []
        result: list[str] = []
        pending = [base]
        visited = 0
        while pending:
            parent = pending.pop()
            with os.scandir(parent) as entries:
                for entry in entries:
                    self.budget(0)
                    visited += 1
                    if visited > MAX_PATHS:
                        fail("budget", "문서 목록의 경로 수가 내보내기 한도를 넘었습니다.", 413)
                    path = safe_path(Path(entry.path))
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif entry.name.endswith(".md"):
                        relative = path.relative_to(self.storage.repo).as_posix()
                        if (len(relative.encode("utf-8")) > 4096 or "\\" in relative
                                or any(ord(char) < 32 or ord(char) == 127 for char in relative)):
                            fail("invalid_source", "문서 원본 경로를 안전하게 확인하지 못했습니다.")
                        result.append(relative)
        return sorted(result)

    def read(self) -> DocumentExportSnapshot:
        try:
            self.budget(0)
            self.state = self.journal.read()
            self.inventory = self._inventory()
            for path in self.inventory:
                self.budget(0)
                self.stamps[path] = _stamp(self.storage.repo / path)
                raw = _read(self.storage.repo / path, self.budget, limit=MAX_FILE_BYTES)
                if raw is None:
                    fail("source_changed", "문서 목록을 읽는 중 원본이 바뀌었습니다.", 409)
                try:
                    document = parse_document(raw, allow_tables=True)
                except (ValueError, UnicodeError):
                    # Like ResourceIndex, malformed metadata/encoding is not
                    # a resource owner. A bounded read still covered its bytes.
                    continue
                self.budget(0)
                if not document.metadata:
                    continue
                document_id = str(document.metadata["id"])
                if document_id == self.document_id:
                    if self.path is not None:
                        fail("duplicate_id", "선택한 유효 문서 ID가 여러 원본에 중복되어 있습니다.", 409)
                    self.path, self.body = path, raw
            if self.path is None or self.body is None:
                fail("not_found", "유효한 저장 원본에서 문서를 찾지 못했습니다.", 404)
            self.journal.verify_sources({self.path: self.body}, owns=lambda path: path == self.path)
            self.budget(0)
            return self
        except ProjectError as error:
            if error.code.startswith("document_export_"):
                raise
            fail("budget" if error.status == 413 else "invalid_source", "문서 원본을 제한 안에서 안전하게 읽지 못했습니다.",
                 413 if error.status == 413 else 422)
        except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            fail("invalid_source", "문서 원본 목록과 형식을 안전하게 확인하지 못했습니다.")
        raise AssertionError("unreachable")

    def final_check(self) -> None:
        self.budget(0)
        self.journal.final_check()
        try:
            if (self._inventory() != self.inventory
                    or any(_stamp(self.storage.repo / path) != stamp for path, stamp in self.stamps.items())):
                fail("source_changed", "내보내기 중 문서 원문·목록이 바뀌었습니다. 다시 시도해 주세요.", 409)
        except ProjectError as error:
            if error.code.startswith("document_export_"):
                raise
            fail("source_changed", "내보내기 중 문서 원본 경로가 바뀌었습니다.", 409)
        except OSError:
            fail("source_changed", "내보내기 중 문서 원본 경로가 바뀌었습니다.", 409)
        self.journal.final_check()
        self.budget(0)
