"""Read-only review scopes and receipt lookup for one-block history undo.

An undo is an ordinary saved operation (ADR 0111): it never commits, and the
user commits it with any other saved change on the 변경 사항 screen. Older
records may still carry a recorded checkpoint plan; ``validate_checkpoint_plan``
keeps those readable. The Git helpers below are shared with the import and cell
undo checkpoints.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from gdp.blob_files import CHUNK_SIZE, FileSnapshot, regular_file
from gdp.codec import parse_document
from gdp.history_git import HistoryGitReader
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage, digest, expected_trailers, trailer_groups

MAX_PLAN_BYTES = 1024 * 1024
MAX_CHECKPOINT_OPERATIONS = 128
MAX_REVIEW_ORIGINAL_BYTES = 32 * 1024 * 1024
REVIEW_TIMEOUT_SECONDS = 20
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_ENTRY_FIELDS = {"operation_id", "request_id", "key", "fingerprint", "generation", "files"}


def _conflict() -> ProjectError:
    return ProjectError("history_revert_checkpoint_changed", "검토 후 저장 대기 작업이나 Git 이력이 바뀌었습니다. 원문을 다시 확인해 주세요.", 409)


class _ReadBudget:
    def __init__(self) -> None:
        self.deadline = time.monotonic() + REVIEW_TIMEOUT_SECONDS
        self.bytes = 0

    def __call__(self, size: int) -> None:
        self.bytes += size
        if self.bytes > MAX_REVIEW_ORIGINAL_BYTES or time.monotonic() > self.deadline:
            raise ProjectError("history_revert_read_budget", "현재 원문·저장 대기 snapshot의 검증 크기·시간 한도를 넘었습니다.", 413)


@contextmanager
def readonly_batch(storage: WorkspaceStorage, *, allow_recovery: bool = False) -> Iterator[None]:
    """Lock one generation without recovery, initialization, publication or pop.

    The permissive scope is only for receipt inspection on an interrupted job.
    It reports recovery flags rather than completing any partially saved file.
    State and original write guards are thread-local; other threads retain their
    ordinary storage behavior after acquiring the same project lock.
    """
    with storage.locked():
        context = storage._read_context
        names = ("depth", "readonly", "document_limit", "receipt_lookup", "read_budget")
        previous = {name: getattr(context, name, None) for name in names}
        context.readonly = True
        context.document_limit = 262144
        context.read_budget = previous["read_budget"] or _ReadBudget()
        context.receipt_lookup = lambda key, request, fingerprint: _readonly_lookup(storage, key, request, fingerprint)
        try:
            state = storage._load()
            context.read_budget(0)
            if not allow_recovery:
                status = storage._status(state)
                if state["problem"] or not status["saved"] or status["recovery_required"]:
                    raise ProjectError("recovery_required", "저장 복구 상태를 먼저 확인해 주세요. 검토에서는 원본을 변경하지 않습니다.", 409)
                if status["reconciliation_required"]:
                    raise ProjectError("reconciliation_required", "외부 Git 변경을 먼저 확인해 주세요. 검토에서는 원본을 변경하지 않습니다.", 409)
            context.depth = (previous["depth"] or 0) + 1
            yield
            context.read_budget(0)
        finally:
            for name, value in previous.items():
                if value is None:
                    try:
                        delattr(context, name)
                    except AttributeError:
                        pass
                else:
                    setattr(context, name, value)


def _trailers(message: str) -> list[dict[str, str]]:
    """Receipt groups of the final paragraph (one per operation; ADR 0111).

    M1 appends its canonical receipt as the final paragraph. Earlier Reason
    text may itself quote another operation, and is not receipt authority.
    """
    return trailer_groups(message)


def _readonly_lookup(storage: WorkspaceStorage, key: str, request: str, fingerprint: str) -> dict[str, Any] | None:
    key_hash = hashlib.sha256(key.encode()).hexdigest()
    state = storage._load()
    pending = None
    for entry in [*state["pending"], *storage._noop.values()]:
        if entry["key"] == key_hash or entry["request_id"] == request:
            if (entry["key"], entry["request_id"], entry["fingerprint"]) != (key_hash, request, fingerprint):
                raise ProjectError("idempotency_conflict", "이미 처리한 요청 식별자를 다른 내용에 사용할 수 없습니다.", 409)
            pending = entry
            break
    reader = HistoryGitReader(storage)
    head = reader.pin_head()
    if head is not None:
        raw, _ = reader._git("log", "--format=%H%x00%B%x00", head, limit=2 * 1024 * 1024)
        records = raw.split(b"\0")
        for offset in range(0, len(records) - 1, 2):
            oid = reader._oid(records[offset].strip().decode("ascii"))
            matching = [group for group in _trailers(records[offset + 1].decode("utf-8", "replace"))
                        if group.get("ParkD-Idempotency-Key") == key_hash or group.get("Request-ID") == request]
            if not matching:
                continue
            trailers = matching[0]
            if (trailers.get("ParkD-Idempotency-Key"), trailers.get("Request-ID"), trailers.get("ParkD-Fingerprint")) != (key_hash, request, fingerprint):
                raise ProjectError("idempotency_conflict", "Git 영수증의 요청 식별자와 본문이 다릅니다.", 409)
            try:
                generation = int(trailers["ParkD-Generation"])
                operation = trailers["Operation-ID"]
                if generation < 0 or (pending is not None and pending["operation_id"] != operation):
                    raise ValueError("invalid receipt")
            except (KeyError, ValueError) as error:
                raise ProjectError("recovery_required", "Git 요청 영수증을 확인해야 합니다.", 409) from error
            paths, _ = reader._git("diff-tree", "--no-ext-diff", "--no-textconv", "--no-commit-id", "--name-only", "-r", "-z", oid, limit=1024 * 1024)
            reader.check_publication(head)
            return {"operation_id": operation, "request_id": request, "generation": generation,
                    "saved": True, "committed": True, "commit_oid": oid,
                    "changed_paths": sorted(path.decode("utf-8", "surrogateescape") for path in paths.split(b"\0") if path)}
    reader.check_publication(head)
    if pending is None:
        return None
    result = storage._result(pending)
    if not pending["files"]:
        result["committed"] = True
    return result


def _blob_oid(content: bytes | FileSnapshot | None, oid_length: int, *, budget: Callable[[int], None] | None = None) -> str | None:
    if content is None:
        return None
    if isinstance(content, FileSnapshot) and content.storage_mode == "lfs":
        if budget is not None:
            budget(content.size)
        content = ("version https://git-lfs.github.com/spec/v1\n"
                   f"oid sha256:{content.sha256}\nsize {content.size}\n").encode()
    size = content.size if isinstance(content, FileSnapshot) else len(content)
    if budget is not None:
        budget(size)
    hasher = hashlib.new("sha1" if oid_length == 40 else "sha256")
    hasher.update(f"blob {size}\0".encode())
    if isinstance(content, FileSnapshot):
        with regular_file(content.path, private=True) as handle:
            if os.fstat(handle.fileno()).st_size != size:
                raise ProjectError("recovery_required", "저장 대기 snapshot의 실제 크기가 다릅니다.", 409)
            raw_digest = hashlib.sha256()
            count = 0
            while chunk := handle.read(CHUNK_SIZE):
                count += len(chunk)
                if count > size:
                    raise ProjectError("recovery_required", "저장 대기 snapshot의 크기가 검증 중 바뀌었습니다.", 409)
                hasher.update(chunk)
                raw_digest.update(chunk)
                if budget is not None:
                    budget(0)
            if count != size or raw_digest.hexdigest() != content.sha256:
                raise ProjectError("recovery_required", "저장 대기 snapshot의 실제 원문이 digest와 다릅니다.", 409)
    else:
        hasher.update(content)
    return hasher.hexdigest()


def _pending_entry(storage: WorkspaceStorage, entry: dict[str, Any], oid_length: int) -> dict[str, Any]:
    return {**{name: entry[name] for name in _ENTRY_FIELDS - {"files"}},
            "files": {path: _blob_oid(content, oid_length, budget=getattr(storage._read_context, "read_budget", None))
                      for path, content in storage._decode(entry).items()}}


def validate_checkpoint_plan(plan: Mapping[str, Any], *, expected_head_oid: str, document_id: str, path: str, source: bytes) -> None:
    try:
        if (set(plan) != {"initial_head_oid", "document_id", "path", "digest", "baseline", "generation", "pending"}
                or not _OID.fullmatch(expected_head_oid) or plan["initial_head_oid"] != expected_head_oid
                or plan["document_id"] != document_id or plan["path"] != path or plan["digest"] != digest(source)
                or len(source) > 262144 or parse_document(source).metadata.get("id") != document_id):
            raise ValueError("invalid binding")
        HistoryGitReader._document_path(path.encode("utf-8"))
        baseline = plan["baseline"]
        if (not isinstance(baseline, dict) or set(baseline) != {"head", "branch", "index"}
                or baseline["head"] != expected_head_oid or not isinstance(baseline["branch"], str)
                or not baseline["branch"].startswith("refs/heads/")
                or any(ord(char) < 32 for char in baseline["branch"])
                or (baseline["index"] is not None and not _DIGEST.fullmatch(baseline["index"]))
                or type(plan["generation"]) is not int or plan["generation"] < 0
                or not isinstance(plan["pending"], list) or len(plan["pending"]) > MAX_CHECKPOINT_OPERATIONS):
            raise ValueError("invalid checkpoint plan")
        operations = set()
        for entry in plan["pending"]:
            if (not isinstance(entry, dict) or set(entry) != _ENTRY_FIELDS
                    or type(entry["generation"]) is not int or not 0 <= entry["generation"] <= plan["generation"]
                    or not isinstance(entry["files"], dict) or not entry["files"] or len(entry["files"]) > 8192):
                raise ValueError("invalid pending operation")
            for name in ("operation_id", "request_id", "key", "fingerprint"):
                WorkspaceStorage._text(entry[name])
            if entry["operation_id"] in operations:
                raise ValueError("duplicate planned operation")
            operations.add(entry["operation_id"])
            for relative, oid in entry["files"].items():
                if not isinstance(relative, str) or not relative or (oid is not None and not _OID.fullmatch(oid)):
                    raise ValueError("invalid planned file")
        serialized_bytes = len(json.dumps(plan, ensure_ascii=False, separators=(",", ":")).encode())
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ProjectError("history_revert_invalid_checkpoint", "검토 원문과 체크포인트 계획이 다릅니다.", 409) from error
    if serialized_bytes > MAX_PLAN_BYTES:
        raise ProjectError("history_revert_checkpoint_budget", "현재 저장 대기 작업이 체크포인트 검증 한도를 넘었습니다.", 413)


def require_current_source(storage: WorkspaceStorage, *, path: str, source: bytes) -> None:
    """Inside a read-only batch: the saved document is still the reviewed source.

    Uncommitted saves of this or other files are allowed. The undo was computed
    from committed history against the current saved source, and its mutation
    carries that source digest as the expected digest.
    """
    state = storage._load()
    if storage.read_file(path) != source:
        raise _conflict()
    if path in state["initial_dirty"]:
        raise ProjectError("external_changes", "앱이 관리하기 전에 수정·staging된 문서는 취소할 수 없습니다.", 409)
    head = state["baseline"]["head"]
    if head is None:
        raise _conflict()
    # The saved source is the recorded HEAD file overlaid with queued saves of
    # this path; anything else was changed outside the app.
    final = _tree_file(HistoryGitReader(storage), head, path)
    budget = getattr(storage._read_context, "read_budget", None)
    for entry in state["pending"]:
        if path in entry["files"]:
            final = _blob_oid(storage._decode(entry)[path], len(head), budget=budget)
    if final != _blob_oid(source, len(head)):
        raise ProjectError("external_changes", "현재 원문은 저장된 변경이나 Git 원문과 다릅니다. 앱 밖의 수정을 먼저 확인해 주세요.", 409)


def _tree_file(reader: HistoryGitReader, oid: str, path: str) -> str | None:
    raw, _ = reader._git("ls-tree", "-z", oid, "--", path, limit=8192)
    if not raw:
        return None
    header, delimiter, encoded_path = raw.rstrip(b"\0").partition(b"\t")
    if not delimiter or encoded_path.decode("utf-8") != path:
        raise _conflict()
    mode, kind, blob = header.split(b" ")
    if mode not in {b"100644", b"100755"} or kind != b"blob":
        raise _conflict()
    return reader._oid(blob.decode("ascii"))


def _own_chain(reader: HistoryGitReader, plan: Mapping[str, Any], head: str) -> list[str]:
    initial = plan["initial_head_oid"]
    if head == initial:
        return []
    reader._reachable(initial, head)
    raw, _ = reader._git("rev-list", "--first-parent", f"--max-count={len(plan['pending']) + 1}", head, f"^{initial}", "--", limit=16384)
    commits = [reader._oid(line.decode("ascii")) for line in reversed(raw.splitlines())]
    if len(commits) > len(plan["pending"]):
        raise _conflict()
    parent = initial
    for oid, entry in zip(commits, plan["pending"], strict=False):
        commit = reader._commit(oid)
        if commit["parent_oids"] != [parent] or _trailers(commit["message"]) != [expected_trailers(entry)]:
            raise _conflict()
        changed, _ = reader._git("diff-tree", "--no-ext-diff", "--no-textconv", "--no-commit-id", "--name-only", "-r", "-z", oid, limit=1024 * 1024)
        if not {value.decode("utf-8") for value in changed.split(b"\0") if value}.issubset(entry["files"]):
            raise _conflict()
        for path, blob in entry["files"].items():
            reader.storage._path(path)
            if _tree_file(reader, oid, path) != blob:
                raise _conflict()
        parent = oid
    return commits
