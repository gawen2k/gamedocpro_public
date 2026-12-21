"""Bounded two-file sheet proof for a cell undo review.

A cell undo no longer commits anything (ADR 0111): the inverse is an ordinary
saved, uncommitted operation and the user commits it on the 변경 사항 screen.
``validate_checkpoint_plan`` remains only so that apply intents stored by the
earlier checkpoint flow stay readable; new intents carry no plan.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from gdp.block_history_revert_checkpoint import (
    MAX_CHECKPOINT_OPERATIONS, MAX_PLAN_BYTES, readonly_batch as _readonly_batch,
)
from gdp.project_config import ProjectError
from gdp.sheet_codec import parse_rows, parse_schema
from gdp.sheet_history_projection import MAX_SCHEMA_BYTES, MAX_SHARD_BYTES, validate_sheet_path
from gdp.storage import WorkspaceStorage, digest

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_ENTRY_FIELDS = {"operation_id", "request_id", "key", "fingerprint", "generation", "files"}


@contextmanager
def readonly_batch(storage: WorkspaceStorage, *, allow_recovery: bool = False) -> Iterator[None]:
    # A sheet review may inspect unrelated document metadata through the
    # common index. Keep its ordinary file ceiling, rather than imposing the
    # single-block review's 256KiB document-specific ceiling on this project.
    # The shared 32MiB/20s read budget and all no-publication guards remain.
    with _readonly_batch(storage, allow_recovery=allow_recovery):
        previous = storage._read_context.document_limit
        storage._read_context.document_limit = 16 * 1024 * 1024
        try:
            yield
        finally:
            storage._read_context.document_limit = previous


def source_files(sheet_id: str, sources: Mapping[str, bytes]) -> list[dict[str, str]]:
    """Validate the selected complete schema and exactly one sibling shard."""
    try:
        schema_path = f"sheets/{sheet_id}/schema.json"
        if not isinstance(sources, Mapping) or len(sources) != 2 or schema_path not in sources:
            raise ValueError("two selected originals required")
        shard_path = next(path for path in sources if path != schema_path)
        validate_sheet_path(schema_path, sheet_id, schema=True)
        validate_sheet_path(shard_path, sheet_id)
        if not shard_path.endswith(".jsonl") or any(not isinstance(value, bytes) for value in sources.values()):
            raise ValueError("sheet schema and shard bytes required")
        if len(sources[schema_path]) > MAX_SCHEMA_BYTES or len(sources[shard_path]) > MAX_SHARD_BYTES:
            raise ProjectError("cell_history_revert_checkpoint_budget", "현재 시트 원문이 검토 크기 한도를 넘었습니다.", 413)
        schema = parse_schema(sources[schema_path])
        if schema.schema.id != sheet_id:
            raise ValueError("fixed sheet identity differs")
        parse_rows(sources[shard_path], schema.schema, shard_path.rsplit("/", 1)[1][:-6])
        return [{"path": path, "digest": digest(value)} for path, value in sorted(sources.items())]
    except ProjectError:
        raise
    except (TypeError, ValueError, StopIteration, UnicodeError, RecursionError) as error:
        raise ProjectError("cell_history_revert_invalid_checkpoint", "시트 schema·선택 shard의 전체 원문 증거를 확인할 수 없습니다.", 409) from error


def validate_checkpoint_plan(plan: Mapping[str, Any], *, expected_head_oid: str, sheet_id: str,
                             sources: Mapping[str, bytes]) -> None:
    """Validate a checkpoint plan stored by the earlier flow (read compatibility only)."""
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
        raise ProjectError("cell_history_revert_invalid_checkpoint", "시트 검토 원문과 체크포인트 계획이 다릅니다.", 409) from error
    if size > MAX_PLAN_BYTES:
        raise ProjectError("cell_history_revert_checkpoint_budget", "저장 대기 작업의 검증 계획이 한도를 넘었습니다.", 413)
