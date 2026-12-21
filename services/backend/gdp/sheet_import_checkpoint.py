"""Complete sheet catalogs, missing new paths and current-original proofs.

All current shards and all planned new paths are fixed together for one import.
Imports and column reviews no longer commit a Git checkpoint (ADR 0111): the
reviewed originals are proven to be the current saved bytes and the change is
saved like any manual edit. ``validate_checkpoint_plan`` only reads the plans of
records written before that change.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from gdp.block_history_revert_checkpoint import (
    MAX_CHECKPOINT_OPERATIONS, MAX_PLAN_BYTES, _blob_oid, _tree_file,
    readonly_batch as _readonly_batch,
)
from gdp.contracts import require_prefix
from gdp.history_git import HistoryGitReader
from gdp.project_config import ProjectError, safe_path
from gdp.project_diagnostics_observation import ReadBudget, _read
from gdp.sheet_codec import parse_rows, parse_schema
from gdp.sheet_history_projection import validate_sheet_path
from gdp.storage import WorkspaceStorage, digest

MAX_SCHEMA_BYTES = MAX_SHARD_BYTES = 8 * 1024 * 1024
MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_PATHS = 257

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_ENTRY_FIELDS = {"operation_id", "request_id", "key", "fingerprint", "generation", "files"}


@contextmanager
def readonly_batch(storage: WorkspaceStorage, *, allow_recovery: bool = False) -> Iterator[None]:
    # Multiple bounded rereads must not reduce the allowed 32MiB source size.
    context = storage._read_context
    previous = getattr(context, "read_budget", None)
    context.read_budget = previous or ReadBudget()
    try:
        with _readonly_batch(storage, allow_recovery=allow_recovery):
            context.document_limit = 8 * 1024 * 1024
            yield
    finally:
        if previous is None:
            delattr(context, "read_budget")
        else:
            context.read_budget = previous


def _conflict() -> ProjectError:
    return ProjectError("sheet_import_checkpoint_changed", "검토 후 시트 원문·Git 또는 저장 대기 작업이 바뀌었습니다.", 409)


def source_files(sheet_id: str, sources: Mapping[str, bytes | None]) -> list[dict[str, Any]]:
    """Validate all selected originals; None proves a planned file is absent."""
    try:
        require_prefix(sheet_id, "sheet")
        schema_path = f"sheets/{sheet_id}/schema.json"
        if not isinstance(sources, Mapping) or not 1 <= len(sources) <= MAX_PATHS or schema_path not in sources:
            raise ValueError("a complete selected sheet is required")
        if any(value is not None and not isinstance(value, bytes) for value in sources.values()):
            raise ValueError("raw source bytes or absence required")
        total = sum(len(value) for value in sources.values() if value is not None)
        if total > MAX_SOURCE_BYTES or any(value is not None and len(value) > MAX_SHARD_BYTES for value in sources.values()):
            raise ProjectError("sheet_import_checkpoint_budget", "시트 원문이 가져오기 검증 한도를 넘었습니다.", 413)
        for path in sources:
            validate_sheet_path(path, sheet_id, schema=path == schema_path)
        schema_raw = sources[schema_path]
        if schema_raw is None:
            if any(value is not None for value in sources.values()):
                raise ValueError("new sheet paths must all be absent")
        else:
            parsed = parse_schema(schema_raw)
            if parsed.schema.id != sheet_id:
                raise ValueError("fixed sheet identity differs")
            if len(parsed.schema.columns) > 256:
                raise ProjectError("sheet_import_checkpoint_budget", "시트 열 수가 가져오기 검증 한도를 넘었습니다.", 413)
            rows = cells = 0
            for path, raw in sources.items():
                if path == schema_path or raw is None:
                    continue
                loaded = parse_rows(raw, parsed.schema, path.rsplit("/", 1)[1][:-6])
                rows += len(loaded)
                cells += sum(len(row.row.values) for row in loaded.values())
                if rows > 10000 or cells > 100000:
                    raise ProjectError("sheet_import_checkpoint_budget", "시트의 행·열·셀 수가 가져오기 검증 한도를 넘었습니다.", 413)
        return [{"path": path, "digest": digest(value)} for path, value in sorted(sources.items())]
    except ProjectError:
        raise
    except (TypeError, ValueError, UnicodeError, RecursionError) as error:
        raise ProjectError("sheet_import_invalid_checkpoint", "시트 전체 원문과 새 파일의 부재 증거를 확인할 수 없습니다.", 409) from error


def _inventory(storage: WorkspaceStorage, sheet_id: str) -> set[str]:
    base = safe_path(storage.repo / "sheets" / sheet_id)
    result: set[str] = set()
    if not base.exists():
        return result
    with os.scandir(base) as entries:
        for entry in entries:
            storage._read_context.read_budget(0)
            path = safe_path(base / entry.name)
            if entry.name == "schema.json":
                result.add(path.relative_to(storage.repo).as_posix())
            elif entry.name == "rows":
                with os.scandir(path) as rows:
                    for item in rows:
                        storage._read_context.read_budget(0)
                        relative = safe_path(path / item.name).relative_to(storage.repo).as_posix()
                        validate_sheet_path(relative, sheet_id)
                        result.add(relative)
                        if len(result) > MAX_PATHS:
                            raise ProjectError("sheet_import_checkpoint_budget", "시트 분할 파일 수가 검증 한도를 넘었습니다.", 413)
            else:
                raise _conflict()
    return result


def _same_sources(storage: WorkspaceStorage, sheet_id: str, sources: Mapping[str, bytes | None]) -> bool:
    try:
        expected = {path for path, value in sources.items() if value is not None}
        before = _inventory(storage, sheet_id)
        if before != expected:
            return False
        if any(_read(storage._path(path), storage._read_context.read_budget,
                     limit=MAX_SHARD_BYTES) != value for path, value in sources.items()):
            return False
        return _inventory(storage, sheet_id) == before
    except (OSError, ValueError) as error:
        raise _conflict() from error


def validate_checkpoint_plan(plan: Mapping[str, Any], *, expected_head_oid: str, sheet_id: str,
                             sources: Mapping[str, bytes | None]) -> None:
    try:
        files = source_files(sheet_id, sources)
        if (set(plan) != {"initial_head_oid", "sheet_id", "files", "baseline", "generation", "pending"}
                or not _OID.fullmatch(expected_head_oid) or plan["initial_head_oid"] != expected_head_oid
                or plan["sheet_id"] != sheet_id or plan["files"] != files):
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
            for path, oid in entry["files"].items():
                if not isinstance(path, str) or not path or oid is not None and not _OID.fullmatch(oid):
                    raise ValueError("invalid queued file")
        size = len(json.dumps(plan, ensure_ascii=False, separators=(",", ":")).encode())
    except ProjectError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ProjectError("sheet_import_invalid_checkpoint", "시트 검토 원문과 체크포인트 계획이 다릅니다.", 409) from error
    if size > MAX_PLAN_BYTES:
        raise ProjectError("sheet_import_checkpoint_budget", "저장 대기 작업의 검증 계획이 한도를 넘었습니다.", 413)


def require_current_sources(storage: WorkspaceStorage, *, sheet_id: str, sources: Mapping[str, bytes | None],
                            expected_head_oid: str | None = None) -> None:
    """Prove the reviewed originals are exactly the current saved sheet (ADR 0111).

    Nothing is committed. An original may be recorded in HEAD or be a saved but
    uncommitted queue snapshot; the import then becomes one more ordinary saved
    operation whose diff against HEAD the user reviews and commits. Unrelated
    pending saves are neither read as originals nor committed.
    ``expected_head_oid`` additionally pins the reviewed HEAD.
    """
    with readonly_batch(storage):
        source_files(sheet_id, sources)
        state = storage._load()
        if state["problem"] or storage._git_state() != state["baseline"]:
            raise _conflict()
        head = state["baseline"]["head"]
        if head is None or expected_head_oid is not None and head != expected_head_oid:
            raise _conflict()
        if set(sources).intersection(state["initial_dirty"]):
            raise ProjectError("external_changes", "앱 관리 전 수정·staging된 시트 원문은 가져오기로 변경할 수 없습니다.", 409)
        if not _same_sources(storage, sheet_id, sources):
            raise _conflict()
        reader = HistoryGitReader(storage)
        reader.pin_head(head)
        budget = getattr(storage._read_context, "read_budget", None)
        for path, source in sources.items():
            final_blob = _tree_file(reader, head, path)
            for entry in state["pending"]:
                if path in entry["files"]:
                    final_blob = _blob_oid(storage._decode(entry)[path], len(head), budget=budget)
            if final_blob != _blob_oid(source, len(head)):
                raise ProjectError("external_changes", "현재 시트 원문은 저장 snapshot이나 실제 Git 원문과 다릅니다.", 409)
        reader.check_publication(head)
