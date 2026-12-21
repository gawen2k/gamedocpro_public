"""Exact 8MiB document/absence source proofs for document import (ADR 0111).

Imports save like a manual edit and never commit. ``validate_checkpoint_plan``
only reads legacy jobs whose apply intent still holds an old checkpoint plan.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import PurePosixPath
from typing import Any

from pydantic import TypeAdapter

from gdp.block_history_revert_checkpoint import (
    MAX_CHECKPOINT_OPERATIONS, MAX_PLAN_BYTES, _blob_oid, _tree_file,
    readonly_batch as _readonly_batch,
)
from gdp.codec import parse_document
from gdp.contracts import Id, require_prefix
from gdp.document_export_snapshot import DocumentExportSnapshot
from gdp.document_names import carries_issued_id
from gdp.history_git import HistoryGitReader
from gdp.project_config import ProjectError
from gdp.project_diagnostics_observation import ReadBudget, _read
from gdp.storage import WorkspaceStorage, digest

MAX_DOCUMENT_BYTES = 8 * 1024 * 1024
MAX_READ_BYTES = 1024 * 1024 * 1024
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_ENTRY_FIELDS = {"operation_id", "request_id", "key", "fingerprint", "generation", "files"}
_ID = TypeAdapter(Id)


def _conflict() -> ProjectError:
    return ProjectError("document_import_checkpoint_changed", "검토 후 문서 원문·목록·Git 또는 저장 대기 작업이 바뀌었습니다.", 409)


class _ImportReadBudget(ReadBudget):
    def reserve(self, size: int = 0) -> None:
        if size < 0 or self.bytes + size > MAX_READ_BYTES or time.monotonic() >= self.deadline:
            raise ProjectError("document_import_checkpoint_budget", "문서 가져오기 검증의 원문 크기·시간 한도를 넘었습니다.", 413)


class _CatalogBudget(ReadBudget):
    """Each catalog remains 128MiB; repeated proofs share one request budget."""
    def __init__(self, parent: ReadBudget) -> None:
        super().__init__()
        self.parent, self.deadline = parent, parent.deadline

    def reserve(self, size: int = 0) -> None:
        super().reserve(size)
        self.parent.reserve(size)

    def __call__(self, size: int = 0) -> None:
        super().__call__(size)
        self.parent(size)


@contextmanager
def readonly_batch(storage: WorkspaceStorage, *, allow_recovery: bool = False) -> Iterator[None]:
    context = storage._read_context
    previous = getattr(context, "read_budget", None)
    context.read_budget = previous or _ImportReadBudget()
    try:
        with _readonly_batch(storage, allow_recovery=allow_recovery):
            context.document_limit = MAX_DOCUMENT_BYTES
            yield
    finally:
        if previous is None:
            delattr(context, "read_budget")
        else:
            context.read_budget = previous


def _source(document_id: str, path: str, source: bytes | None) -> None:
    try:
        _ID.validate_python(document_id)
        require_prefix(document_id, "doc")
        parsed_path = PurePosixPath(path)
        if (not isinstance(path, str) or parsed_path.as_posix() != path or len(path.encode()) > 4096
                or len(parsed_path.parts) < 2 or parsed_path.parts[0] != "docs" or parsed_path.suffix != ".md"
                or any(part in {".", ".."} for part in parsed_path.parts) or "\\" in path
                or any(ord(char) < 32 or ord(char) == 127 for char in path)):
            raise ValueError("canonical document path required")
        if source is None:
            if not carries_issued_id(path, document_id):
                raise ValueError("new document path must use the issued ID")
            return
        if not isinstance(source, bytes):
            raise ValueError("raw bytes or absence required")
        if len(source) > MAX_DOCUMENT_BYTES:
            raise ProjectError("document_import_checkpoint_budget", "문서 원문이8MiB 검증 한도를 넘었습니다.", 413)
        if parse_document(source, allow_tables=True).metadata.get("id") != document_id:
            raise ValueError("exact document owner required")
    except ProjectError:
        raise
    except (TypeError, ValueError, UnicodeError, RecursionError) as error:
        raise ProjectError("document_import_invalid_checkpoint", "문서 원문·고정 ID·원본 경로의 증거가 올바르지 않습니다.", 409) from error


def _same_source(storage: WorkspaceStorage, document_id: str, path: str, source: bytes | None) -> bool:
    _source(document_id, path, source)
    budget = getattr(storage._read_context, "read_budget", None) or _ImportReadBudget()
    observation = DocumentExportSnapshot(storage, document_id)
    observation.budget = _CatalogBudget(budget)
    observation.journal.budget = observation.budget
    try:
        try:
            observation.read()
        except ProjectError as error:
            if source is not None or error.code != "document_export_not_found":
                raise
        if source is None:
            matches = observation.path is None and _read(storage._path(path), budget, limit=MAX_DOCUMENT_BYTES) is None
        else:
            matches = observation.path == path and observation.body == source
        observation.final_check()
        return matches
    except ProjectError as error:
        if error.status == 413:
            raise ProjectError("document_import_checkpoint_budget", "문서 목록·원문의 검증 크기·시간 한도를 넘었습니다.", 413) from error
        if error.code == "document_export_not_found":
            return False
        raise _conflict() from error
    except (OSError, TypeError, ValueError, UnicodeError) as error:
        raise _conflict() from error


def validate_checkpoint_plan(plan: Mapping[str, Any], *, expected_head_oid: str, document_id: str,
                             path: str, source: bytes | None) -> None:
    _source(document_id, path, source)
    try:
        if (set(plan) != {"initial_head_oid", "document_id", "path", "digest", "baseline", "generation", "pending"}
                or not _OID.fullmatch(expected_head_oid) or plan["initial_head_oid"] != expected_head_oid
                or plan["document_id"] != document_id or plan["path"] != path or plan["digest"] != digest(source)):
            raise ValueError("exact source binding required")
        baseline = plan["baseline"]
        if (not isinstance(baseline, dict) or set(baseline) != {"head", "branch", "index"}
                or baseline["head"] != expected_head_oid or not isinstance(baseline["branch"], str)
                or not baseline["branch"].startswith("refs/heads/")
                or any(ord(char) < 32 for char in baseline["branch"])
                or baseline["index"] is not None and not _DIGEST.fullmatch(baseline["index"])
                or type(plan["generation"]) is not int or plan["generation"] < 0
                or not isinstance(plan["pending"], list) or len(plan["pending"]) > MAX_CHECKPOINT_OPERATIONS):
            raise ValueError("invalid queue baseline")
        operations: set[str] = set()
        for entry in plan["pending"]:
            if (not isinstance(entry, dict) or set(entry) != _ENTRY_FIELDS
                    or type(entry["generation"]) is not int or not 0 <= entry["generation"] <= plan["generation"]
                    or not isinstance(entry["files"], dict) or not entry["files"] or len(entry["files"]) > 8192):
                raise ValueError("invalid queue entry")
            for name in ("operation_id", "request_id", "key", "fingerprint"):
                WorkspaceStorage._text(entry[name])
            if entry["operation_id"] in operations:
                raise ValueError("duplicate queue operation")
            operations.add(entry["operation_id"])
            for relative, oid in entry["files"].items():
                if not isinstance(relative, str) or not relative or oid is not None and not _OID.fullmatch(oid):
                    raise ValueError("invalid queued file")
        size = len(json.dumps(plan, ensure_ascii=False, separators=(",", ":")).encode())
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ProjectError("document_import_invalid_checkpoint", "문서 원문과 체크포인트 계획이 다릅니다.", 409) from error
    if size > MAX_PLAN_BYTES:
        raise ProjectError("document_import_checkpoint_budget", "저장 대기 작업의 검증 계획이 한도를 넘었습니다.", 413)


def _reader(storage: WorkspaceStorage) -> HistoryGitReader:
    reader = HistoryGitReader(storage)
    budget = getattr(storage._read_context, "read_budget", None)
    if budget is not None:
        reader._deadline = budget.deadline
    return reader


def require_current_source(storage: WorkspaceStorage, *, document_id: str, path: str, source: bytes | None) -> str | None:
    """Read-only proof that the saved document (or its absence) is the reviewed original.

    ADR 0111: the import is an ordinary saved change and never commits. The
    current bytes are the latest queued snapshot of the path or, without one,
    the HEAD blob; uncommitted saves of this or other files are allowed.
    """
    _source(document_id, path, source)
    with readonly_batch(storage):
        state = storage._load()
        if storage._git_state() != state["baseline"]:
            raise _conflict()
        if path in state["initial_dirty"]:
            raise ProjectError("external_changes", "앱 관리 전 수정·staging된 문서는 가져오기로 변경할 수 없습니다.", 409)
        if not _same_source(storage, document_id, path, source):
            raise _conflict()
        reader = _reader(storage)
        head = reader.pin_head()
        queued = [entry for entry in state["pending"] if path in entry["files"]]
        if queued:
            current = digest(storage._decode(queued[-1])[path]) == digest(source)
        else:
            current = head is not None and _tree_file(reader, head, path) == _blob_oid(source, len(head))
        if not current or path in storage._external(state):
            raise ProjectError("external_changes", "현재 문서 원문은 저장 snapshot이나 실제 Git 원문과 다릅니다.", 409)
        reader.check_publication(head)
        return head
