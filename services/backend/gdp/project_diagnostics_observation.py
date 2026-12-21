"""Bounded, nonrecovering local observations. No writable cache or storage open."""
from __future__ import annotations

import hashlib
import os
import platform
import re
import sqlite3
import stat
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from gdp.codec import parse_document
from gdp.contracts import Asset, Id, View, json_digest, require_prefix
from gdp.history_git import HistoryGitReader
from gdp.project_config import ProjectError, safe_path
from gdp.project_diagnostics_contracts import (
    DiagnosticCoverage, DiagnosticsCache, DiagnosticsGit, DiagnosticsRuntime, DiagnosticsSource,
    DiagnosticsSourceIssue, DiagnosticsStorage,
)
from gdp.search_cache_support import APPLICATION_ID, USER_VERSION
from gdp.search_index import INDEX_VERSION, fts5_available
from gdp.sheet_codec import load_json, parse_rows, parse_schema
from gdp.storage import WorkspaceStorage

MAX_ORIGINAL_BYTES = 128 * 1024 * 1024
MAX_PATHS = 20000
MAX_JOURNAL_BYTES = 64 * 1024 * 1024
MAX_SAFE_INTEGER = 9007199254740991
REQUEST_TIMEOUT_SECONDS = 20
_ID = TypeAdapter(Id)


class ReadBudget:
    def __init__(self) -> None:
        self.deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
        self.bytes = 0
        self.paths = 0

    def __call__(self, size: int = 0) -> None:
        self.reserve(size)
        self.bytes += size

    def reserve(self, size: int = 0) -> None:
        if size < 0 or self.bytes + size > MAX_ORIGINAL_BYTES or time.monotonic() >= self.deadline:
            raise ProjectError("diagnostics_budget", "진단의 크기·시간 한도를 넘었습니다.", 413)

    def path(self) -> None:
        self.paths += 1
        self()
        if self.paths > MAX_PATHS:
            raise ProjectError("diagnostics_budget", "진단의 경로 수 한도를 넘었습니다.", 413)


def _stamp(path: Path, *, private: bool = False) -> tuple[int, int, int, int, int] | None:
    safe_path(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ProjectError("diagnostics_file", "일반 파일만 진단할 수 있습니다.", 409)
    if private and os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.geteuid()):
        raise ProjectError("diagnostics_file", "전용 상태 파일의 권한을 확인해 주세요.", 409)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _read(path: Path, budget: ReadBudget, *, limit: int) -> bytes | None:
    before = _stamp(path)
    if before is None:
        return None
    if before[2] > limit:
        raise ProjectError("diagnostics_budget", "진단 파일 크기 한도를 넘었습니다.", 413)
    budget.reserve(before[2])
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        info = os.fstat(descriptor)
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != before:
            raise ProjectError("diagnostics_changed", "진단 중 파일이 바뀌었습니다.", 409)
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            raw = handle.read(limit + 1)
    finally:
        os.close(descriptor)
    budget(len(raw))
    if len(raw) != before[2] or _stamp(path) != before:
        raise ProjectError("diagnostics_changed", "진단 중 파일이 바뀌었습니다.", 409)
    return raw


@contextmanager
def readonly_scope(storage: WorkspaceStorage, budget: ReadBudget) -> Iterator[None]:
    """Use the in-process coordinator without creating a state directory/lock file.

    Cross-process writers are detected by journal/index/source identity checks.
    The normal locked/read_batch paths create files and must not be called here.
    """
    remaining = max(0.0, budget.deadline - time.monotonic())
    if not storage._lock.mutex.acquire(timeout=remaining):
        raise ProjectError("diagnostics_budget", "저장 상태를 기다리는 시간 한도를 넘었습니다.", 413)
    context = storage._read_context
    fields = ("readonly", "depth", "document_limit", "read_budget")
    previous = {name: getattr(context, name, None) for name in fields}
    context.readonly, context.depth = True, 1
    # Preserve the normal codec's 8 MiB document contract.
    context.document_limit, context.read_budget = 8 * 1024 * 1024, budget
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                if hasattr(context, name):
                    delattr(context, name)
            else:
                setattr(context, name, value)
        storage._lock.mutex.release()


def coverage(scope: str, codes: list[str] | None = None) -> DiagnosticCoverage:
    return DiagnosticCoverage.model_validate({"complete": not codes, "scope": scope, "codes": codes or []})


def _counter(value: Any) -> int:
    if type(value) is not int or not 0 <= value <= MAX_SAFE_INTEGER:
        raise ValueError("invalid counter")
    return value


class ProjectDiagnosticsObserver:
    def __init__(self, storage: WorkspaceStorage) -> None:
        self.storage = storage
        self.budget = ReadBudget()
        self.git_reader = HistoryGitReader(storage)
        self.git_reader._deadline = self.budget.deadline
        self.git_state: dict[str, Any] | None = None
        self.journal_stamp: tuple[int, int, int, int, int] | None = None
        self.index_path: Path | None = None
        self.index_stamp: tuple[int, int, int, int, int] | None = None
        self.source_stamps: dict[str, tuple[int, int, int, int, int] | None] = {}
        self.tracked_stamps: dict[str, tuple[int, int, int, int, int] | None] = {}
        self.source_paths: set[str] = set()
        self.manifest: str | None = None
        self.cache_identity: tuple[Path, tuple[int, int, int, int, int] | None,
                                   list[tuple[int, int, int, int, int] | None]] | None = None

    def git(self) -> DiagnosticsGit:
        try:
            reader = self.git_reader
            head = reader.pin_head()
            branch_raw, branch_status = reader._git("symbolic-ref", "--quiet", "HEAD", limit=4096, allowed=(0, 1))
            ref = branch_raw.strip().decode("utf-8") if not branch_status else None
            if ref is not None and (not ref.startswith("refs/heads/") or any(ord(char) < 32 for char in ref)):
                raise ValueError("invalid branch")
            path_raw, _ = reader._git("rev-parse", "--git-path", "index", limit=8192)
            index_path = Path(os.fsdecode(path_raw.rstrip(b"\n")))
            self.index_path = safe_path(index_path if index_path.is_absolute() else self.storage.repo / index_path)
            self.index_stamp = _stamp(self.index_path)
            index = _read(self.index_path, self.budget, limit=MAX_ORIGINAL_BYTES)
            self.git_state = {"head": head, "branch": ref,
                              "index": hashlib.sha256(index).hexdigest() if index is not None else None}
            # --name-only never reads or returns remote URL values.
            remote, _ = reader._git("config", "--local", "--no-includes", "--name-only", "--get-regexp",
                                    r"^remote\..*\.url$", limit=65536, allowed=(0, 1))
            first, second = self._tracked_changes(head)
            if len(first | second) > MAX_PATHS:
                raise ProjectError("diagnostics_budget", "Git 경로 수 한도를 넘었습니다.", 413)
            reader.check_publication(head)
            if _stamp(self.index_path) != self.index_stamp:
                raise ProjectError("diagnostics_changed", "진단 중 Git index가 바뀌었습니다.", 409)
            return DiagnosticsGit(status="ready", coverage=coverage("local_tracked_git"), head_oid=head,
                                  branch=ref.removeprefix("refs/heads/") if ref else None, detached=ref is None,
                                  remote_configured=bool(remote), tracked_changed_count=len(first | second),
                                  staged_count=len(first), unstaged_count=len(second))
        except (ProjectError, OSError, ValueError, UnicodeError) as error:
            code = "budget_exceeded" if isinstance(error, ProjectError) and error.status == 413 else "git_unavailable"
            return DiagnosticsGit(status="unavailable", coverage=coverage("local_tracked_git", [code]), head_oid=None,
                                  branch=None, detached=None, remote_configured=None, tracked_changed_count=None,
                                  staged_count=None, unstaged_count=None)

    def _tracked_changes(self, head: str | None) -> tuple[set[bytes], set[bytes]]:
        # Even `git diff --name-only` may invoke clean/process filters while
        # comparing the worktree. Compare raw object IDs and files ourselves.
        tree: dict[bytes, tuple[bytes, bytes]] = {}
        index: dict[bytes, tuple[bytes, bytes]] = {}
        unmerged: set[bytes] = set()
        if head is not None:
            raw, _ = self.git_reader._git("ls-tree", "-rz", "--full-tree", head, limit=4 * 1024 * 1024)
            for record in raw.split(b"\0"):
                if record:
                    metadata, path = record.split(b"\t", 1)
                    mode, kind, oid = metadata.split()
                    if kind != b"blob":
                        raise ValueError("unsupported tracked object")
                    tree[path] = mode, oid
                    if len(tree) > MAX_PATHS:
                        raise ProjectError("diagnostics_budget", "Git 경로 수 한도를 넘었습니다.", 413)
        raw, _ = self.git_reader._git("ls-files", "--stage", "-z", limit=4 * 1024 * 1024)
        for record in raw.split(b"\0"):
            if record:
                metadata, path = record.split(b"\t", 1)
                mode, oid, stage = metadata.split()
                index[path] = mode, oid
                if stage != b"0":
                    unmerged.add(path)
                if len(index) > MAX_PATHS:
                    raise ProjectError("diagnostics_budget", "Git 경로 수 한도를 넘었습니다.", 413)
        all_paths = set(tree) | set(index)
        if len(all_paths) > MAX_PATHS:
            raise ProjectError("diagnostics_budget", "Git 경로 수 한도를 넘었습니다.", 413)
        staged = {path for path in all_paths if tree.get(path) != index.get(path)} | unmerged
        unstaged = set(unmerged)
        for path, (mode, oid) in index.items():
            self.budget()
            if mode not in {b"100644", b"100755"}:
                # Linked or nested repository entries are outside the app's
                # regular-original contract; never traverse their targets.
                raise ValueError("unsupported tracked mode")
            if not self._matches_index(path, oid, mode):
                unstaged.add(path)
        return staged, unstaged

    def _matches_index(self, encoded: bytes, oid: bytes, mode: bytes) -> bool:
        relative = os.fsdecode(encoded)
        parts = Path(relative).parts
        if Path(relative).is_absolute() or ".." in parts or ".git" in parts:
            raise ValueError("unsafe tracked path")
        path = safe_path(self.storage.repo / relative)
        before = _stamp(path)
        self.tracked_stamps[relative] = before
        if before is None:
            return False
        self.budget.reserve(before[2])
        git_hash = hashlib.new("sha1" if len(oid) == 40 else "sha256")
        git_hash.update(f"blob {before[2]}\0".encode())
        raw_hash = hashlib.sha256()
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        count = 0
        try:
            info = os.fstat(descriptor)
            if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) != before:
                raise ValueError("tracked file changed")
            if os.name != "nt" and bool(info.st_mode & 0o111) != (mode == b"100755"):
                return False
            with os.fdopen(descriptor, "rb", closefd=False) as handle:
                while chunk := handle.read(min(1024 * 1024, before[2] - count + 1)):
                    self.budget(len(chunk))
                    count += len(chunk)
                    if count > before[2]:
                        raise ValueError("tracked file grew")
                    git_hash.update(chunk)
                    raw_hash.update(chunk)
        finally:
            os.close(descriptor)
        if count != before[2] or _stamp(path) != before:
            raise ValueError("tracked file changed")
        if git_hash.hexdigest().encode() == oid:
            return True
        if relative.startswith("assets/blobs/"):
            size_raw, _ = self.git_reader._git("cat-file", "-s", oid.decode("ascii"), limit=32)
            size = int(size_raw.strip())
            if size <= 1024:
                pointer, _ = self.git_reader._git("cat-file", "blob", oid.decode("ascii"), limit=1024)
                matched = re.fullmatch(rb"version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize ([0-9]{1,16})\n", pointer)
                if matched:
                    return raw_hash.hexdigest().encode() == matched[1] and count == int(matched[2])
        return False

    def journal(self) -> DiagnosticsStorage:
        empty = dict(generation=None, pending_count=None, saved=None, committed=None, recovery_required=None,
                     reconciliation_required=None, pending_conflict_count=None)
        try:
            self.journal_stamp = _stamp(self.storage._journal, private=True)
            if self.journal_stamp is None:
                return DiagnosticsStorage(status="limited", coverage=coverage("journal_and_pending_paths", ["uninitialized"]),
                                          journal="uninitialized", **empty)
            raw = _read(self.storage._journal, self.budget, limit=MAX_JOURNAL_BYTES)
            state = load_json(raw)
            if (not isinstance(state, dict) or state.get("version") != 1 or state.get("repo") != str(self.storage.repo)
                    or not isinstance(state.get("baseline"), dict) or not isinstance(state.get("managed"), dict)
                    or not isinstance(state.get("pending"), list) or not isinstance(state.get("initial_dirty"), list)
                    or state.get("problem") not in {None, "recovery_required", "reconciliation_required"}):
                raise ValueError("invalid journal")
            generation = _counter(state["generation"])
            baseline = state["baseline"]
            if (set(baseline) != {"head", "branch", "index"} or not isinstance(baseline["head"], str)
                    or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", baseline["head"])
                    or not isinstance(baseline["branch"], str)
                    or baseline["index"] is not None and (not isinstance(baseline["index"], str)
                        or not re.fullmatch(r"[0-9a-f]{64}", baseline["index"]))):
                raise ValueError("invalid baseline")
            pending_paths: set[str] = set()
            saved = True
            for entry in state["pending"]:
                self.budget()
                if (not isinstance(entry, dict) or type(entry.get("saved")) is not bool
                        or not isinstance(entry.get("files"), dict) or not isinstance(entry.get("expected"), dict)
                        or set(entry["files"]) != set(entry["expected"])):
                    raise ValueError("invalid pending")
                _counter(entry["generation"])
                for name in ("operation_id", "request_id", "key", "fingerprint"):
                    self.storage._text(entry[name])
                if not isinstance(entry.get("message"), str) or not entry["message"].strip() or "\0" in entry["message"]:
                    raise ValueError("invalid pending message")
                self.storage._decode(entry)
                for path, expected in entry["expected"].items():
                    self.storage._path(path)
                    if expected is not None and (not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)):
                        raise ValueError("invalid expected digest")
                saved = saved and entry["saved"]
                pending_paths.update(entry["files"])
                if len(pending_paths) > MAX_PATHS:
                    raise ProjectError("diagnostics_budget", "저장 대기 경로 수 한도를 넘었습니다.", 413)
            if len(state["managed"]) > MAX_PATHS:
                raise ProjectError("diagnostics_budget", "관리 경로 수 한도를 넘었습니다.", 413)
            for path, expected in state["managed"].items():
                self.budget()
                self.storage._path(path)
                if expected is not None and (not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)):
                    raise ValueError("invalid managed digest")
            conflicts = 0
            for path in pending_paths:
                self.storage._path(path)
                if path in state["managed"]:
                    expected = state["managed"][path]
                    if expected is not None and (not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)):
                        raise ValueError("invalid managed digest")
                    if self.storage._file_digest(path) != expected:
                        conflicts += 1
            if _stamp(self.storage._journal) != self.journal_stamp:
                raise ValueError("journal changed")
            recovery = state["problem"] == "recovery_required" or not saved or bool(conflicts)
            reconcile = state["problem"] == "reconciliation_required" or self.git_state is None or self.git_state != baseline
            codes = (["pending_recovery"] if recovery else []) + (["reconciliation_required"] if reconcile else [])
            if conflicts:
                codes.append("pending_conflict")
            return DiagnosticsStorage(status="limited" if codes else "ready", coverage=coverage("journal_and_pending_paths", codes),
                                      journal="initialized", generation=generation, pending_count=len(state["pending"]), saved=saved,
                                      committed=not state["pending"], recovery_required=recovery,
                                      reconciliation_required=reconcile, pending_conflict_count=conflicts)
        except (ProjectError, OSError, ValueError, TypeError, KeyError, RecursionError) as error:
            code = "budget_exceeded" if isinstance(error, ProjectError) and error.status == 413 else "journal_invalid"
            return DiagnosticsStorage(status="unavailable", coverage=coverage("journal_and_pending_paths", [code]),
                                      journal="unavailable", **empty)

    def _paths(self) -> Iterator[str]:
        scanned = 0
        # Planning records under captures/ and conversations/ are no longer originals (ADR 0111).
        for root in ("docs", "sheets", "assets/meta", "views", "settings", "redirects"):
            base = safe_path(self.storage.repo / root)
            if not base.exists():
                continue
            pending = [base]
            while pending:
                parent = pending.pop()
                with os.scandir(parent) as entries:
                    for entry in entries:
                        scanned += 1
                        self.budget()
                        if scanned > MAX_PATHS:
                            raise ProjectError("diagnostics_budget", "진단의 경로 수 한도를 넘었습니다.", 413)
                        path = safe_path(Path(entry.path))
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(path)
                        elif (root == "docs" and entry.name.endswith(".md")
                              or root == "sheets" and (entry.name == "schema.json" or entry.name.endswith(".jsonl"))
                              or root not in {"docs", "sheets"} and entry.name.endswith(".json")):
                            yield path.relative_to(self.storage.repo).as_posix()

    def source(self) -> DiagnosticsSource:
        count = {"document_count": 0, "sheet_count": 0, "asset_count": 0}
        issues: list[DiagnosticsSourceIssue] = []
        errors = 0
        valid = 0
        start_bytes = self.budget.bytes
        manifest_sources: list[dict[str, str]] = []
        schemas: dict[str, Any] = {}
        row_sources: list[tuple[str, bytes]] = []
        ids: set[str] = set()
        codes: list[str] = []

        def issue(path: str, code: str = "source_invalid") -> None:
            nonlocal errors
            errors += 1
            if len(issues) < 100 and len(path) <= 4096 and not any(ord(char) < 32 for char in path) and "\\" not in path:
                issues.append(DiagnosticsSourceIssue.model_validate({"path": path, "code": code}))

        try:
            for path in self._paths():
                self.source_paths.add(path)
                self.budget()
                try:
                    self.source_stamps[path] = _stamp(self.storage.repo / path)
                    raw = _read(self.storage.repo / path, self.budget,
                                limit=8 * 1024 * 1024 if path.startswith("docs/") and path.endswith(".md") else MAX_ORIGINAL_BYTES)
                    if raw is None:
                        raise ValueError("missing source")
                    if path.startswith(("docs/", "sheets/", "assets/meta/", "views/")):
                        manifest_sources.append({"path": path, "digest": hashlib.sha256(raw).hexdigest()})
                    resource_id: str | None = None
                    if path.startswith("docs/") and path.endswith(".md"):
                        document = parse_document(raw, allow_tables=True)
                        if not document.metadata:
                            raise ValueError("invalid document")
                        resource_id = str(document.metadata["id"])
                        for block in document.blocks:
                            if block.id:
                                if block.id in ids:
                                    raise ValueError("duplicate block")
                                ids.add(block.id)
                        count["document_count"] += 1
                    elif path.startswith("sheets/") and path.endswith("schema.json"):
                        record = parse_schema(raw)
                        resource_id = record.schema.id
                        if path != f"sheets/{resource_id}/schema.json":
                            raise ValueError("invalid schema path")
                        schemas[resource_id] = record.schema
                        for column in record.schema.columns:
                            if column.id in ids:
                                raise ValueError("duplicate column")
                            ids.add(column.id)
                        count["sheet_count"] += 1
                    elif path.startswith("sheets/") and path.endswith(".jsonl"):
                        row_sources.append((path, raw))
                        continue
                    else:
                        data = load_json(raw)
                        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
                            raise ValueError("invalid JSON original")
                        resource_id = data["id"]
                        if path.startswith("assets/meta/"):
                            Asset.model_validate(data)
                            count["asset_count"] += 1
                        elif path.startswith("views/"):
                            View.model_validate(data)
                        elif path.startswith("settings/"):
                            _ID.validate_python(resource_id)
                            require_prefix(resource_id, "settings")
                        elif path.startswith("redirects/"):
                            from gdp.resource_index import _Redirect

                            redirect = _Redirect.model_validate(data)
                            if path != f"redirects/{redirect.id}.json":
                                raise ValueError("invalid redirect layout")
                    if resource_id is not None:
                        if resource_id in ids:
                            raise ValueError("duplicate resource")
                        ids.add(resource_id)
                    valid += 1
                except (ProjectError, OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError) as error:
                    if isinstance(error, ProjectError) and error.status == 413:
                        issue(path, "source_limit")
                        raise
                    issue(path, "source_changed" if isinstance(error, ProjectError) and error.status == 412 else "source_invalid")
            for path, raw in row_sources:
                self.budget()
                try:
                    parts = path.split("/")
                    if len(parts) != 4 or parts[2] != "rows" or parts[1] not in schemas:
                        raise ValueError("invalid row path")
                    rows = parse_rows(raw, schemas[parts[1]], Path(path).stem)
                    for row_id in rows:
                        if row_id in ids:
                            raise ValueError("duplicate row")
                        ids.add(row_id)
                    valid += 1
                except (ProjectError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
                    issue(path)
            if errors:
                codes.append("source_invalid")
            else:
                self.manifest = json_digest({"index_version": INDEX_VERSION, "sources": sorted(manifest_sources, key=lambda item: item["path"])})
        except (ProjectError, OSError, ValueError) as error:
            codes.append("budget_exceeded" if time.monotonic() >= self.budget.deadline else
                         "source_limit" if isinstance(error, ProjectError) and error.status == 413 else "source_invalid")
        return DiagnosticsSource(status="limited" if codes else "ready", coverage=coverage("original_metadata", codes),
                                 validated_files=valid, diagnostic_count=errors, bytes_read=self.budget.bytes - start_bytes,
                                 issues=issues, issues_truncated=errors > len(issues), **count)

    def cache(self, generation: int | None) -> DiagnosticsCache:
        values: dict[str, Any] = {"generation": None, "indexed_count": None, "source_generation": generation}
        root = self.storage.state / "search-cache"
        path = root / "index.sqlite3"
        try:
            self.budget()
            sides = [path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm")]
            before = _stamp(path, private=True)
            side_before = [_stamp(item) for item in sides]
            self.cache_identity = path, before, side_before
            if any(item is not None for item in side_before):
                return DiagnosticsCache(status="limited", coverage=coverage("cache_metadata", ["cache_sidecars"]), state="sidecars", **values)
            if before is None:
                return DiagnosticsCache(status="limited", coverage=coverage("cache_metadata", ["cache_missing"]), state="missing", **values)
            connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=0)
            try:
                connection.execute("PRAGMA query_only=ON")
                connection.execute("PRAGMA trusted_schema=OFF")
                connection.set_progress_handler(lambda: int(time.monotonic() >= self.budget.deadline), 100)
                rows = connection.execute("SELECT substr(key,1,128),substr(value,1,256) FROM metadata LIMIT 7").fetchall()
                metadata = dict(rows)
                identity = json_digest({"repo": str(self.storage.repo), "state": str(self.storage.state)})
                if (len(rows) != 5 or set(metadata) != {"version", "identity", "manifest", "indexed_count", "generation"}
                        or metadata["version"] != INDEX_VERSION or metadata["identity"] != identity
                        or not re.fullmatch(r"[0-9a-f]{64}", metadata["manifest"])
                        or not re.fullmatch(r"[0-9]{1,16}", metadata["generation"])
                        or not re.fullmatch(r"[0-9]{1,16}", metadata["indexed_count"])):
                    raise ValueError("invalid cache metadata")
                if (connection.execute("PRAGMA user_version").fetchone()[0] != USER_VERSION
                        or connection.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID):
                    raise ValueError("invalid cache header")
                indexed = _counter(int(metadata["indexed_count"]))
                observed_generation = _counter(int(metadata["generation"]))
                connection.execute("SELECT entry_id,key,owner_id,context_id,kind,column_id,fields,fingerprint,norm FROM entries LIMIT 0")
                connection.execute("SELECT context_id,key,owner_id,resource_id,title,module,status,digest,digest_scope,block_id,row_id FROM contexts LIMIT 0")
                connection.execute("SELECT owner_id,path,digest,dependency,entry_count,text_bytes,posting_count FROM owners LIMIT 0")
                connection.execute("SELECT norm FROM entries_fts LIMIT 0")
                connection.execute("SELECT gram,entry_id FROM postings LIMIT 0")
                if (connection.execute("SELECT count(*) FROM entries").fetchone()[0] != indexed
                        or connection.execute("SELECT count(*) FROM entries_fts").fetchone()[0] != indexed
                        or connection.execute("SELECT count(*) FROM entries_fts_docsize").fetchone()[0] != indexed):
                    raise ValueError("inconsistent cache counts")
                values.update(generation=observed_generation, indexed_count=indexed)
            finally:
                connection.close()
            if _stamp(path) != before or [_stamp(item) for item in sides] != side_before:
                return DiagnosticsCache(status="limited", coverage=coverage("cache_metadata", ["cache_changed"]), state="changed", **values)
            self.budget()
            if self.manifest is None or generation is None:
                return DiagnosticsCache(status="limited", coverage=coverage("cache_metadata", ["freshness_unknown"]), state="unknown", **values)
            fresh = self.manifest == metadata["manifest"] and values["generation"] == generation
            return DiagnosticsCache(status="ready" if fresh else "limited",
                                    coverage=coverage("cache_metadata", [] if fresh else ["cache_stale"]),
                                    state="current" if fresh else "stale", **values)
        except (ProjectError, OSError, ValueError, TypeError, sqlite3.Error) as error:
            if (time.monotonic() >= self.budget.deadline
                    or isinstance(error, ProjectError) and error.status == 413
                    or isinstance(error, sqlite3.Error) and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT):
                return DiagnosticsCache(status="limited", coverage=coverage("cache_metadata", ["budget_exceeded"]), state="unknown", **values)
            return DiagnosticsCache(status="unavailable", coverage=coverage("cache_metadata", ["cache_invalid"]), state="invalid", **values)

    def runtime(self) -> DiagnosticsRuntime:
        def git_version(*args: str, pattern: str) -> str | None:
            try:
                raw, _ = self.git_reader._git(*args, limit=256, allowed=(0, 1, 128))
                text = raw.strip().decode("ascii")
                return text if re.fullmatch(pattern, text) else None
            except (ProjectError, UnicodeError):
                return None

        git = git_version("--version", pattern=r"git version [0-9][0-9A-Za-z.+_-]{0,100}")
        lfs = self._lfs_version()
        return DiagnosticsRuntime(status="limited", coverage=coverage("registered_runtime", ["runtime_unverified"]),
                                  app_version=version("gdp"), python_version=platform.python_version(),
                                  sqlite_version=sqlite3.sqlite_version, sqlite_fts5=fts5_available(), git_version=git,
                                  lfs_version=lfs, registered_providers=[])

    def _lfs_version(self) -> str | None:
        # Invoke the fixed executable directly. `git lfs` could dispatch a
        # repository-controlled alias.lfs shell command on some installations.
        remaining = self.budget.deadline - time.monotonic()
        if remaining <= 0:
            return None
        output = bytearray()
        try:
            child = subprocess.Popen(["git-lfs", "version"], cwd=self.storage.repo,
                env=self.storage._git_environment(), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError:
            return None
        assert child.stdout is not None

        def read() -> None:
            assert child.stdout is not None
            try:
                while chunk := child.stdout.read(257):
                    output.extend(chunk[:max(0, 257 - len(output))])
                    if len(output) > 256:
                        child.kill()
                        break
            finally:
                child.stdout.close()

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        try:
            status = child.wait(timeout=min(2.0, remaining))
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
            return None
        finally:
            reader.join(timeout=1)
        try:
            text = output.strip().decode("ascii")
        except UnicodeError:
            return None
        pattern = r"git-lfs/[0-9][0-9A-Za-z.+_-]{0,80}(?: \([A-Za-z0-9.; /_-]{1,100}\))?"
        return text if status == 0 and len(output) <= 256 and re.fullmatch(pattern, text) else None

    def final_check(self, git: DiagnosticsGit, source: DiagnosticsSource, storage: DiagnosticsStorage,
                    cache: DiagnosticsCache | None = None) -> None:
        try:
            if git.coverage.complete:
                self.git_reader.check_publication(git.head_oid)
                branch, branch_status = self.git_reader._git("symbolic-ref", "--quiet", "HEAD", limit=4096, allowed=(0, 1))
                if self.git_state is None or (branch.strip().decode("utf-8") if not branch_status else None) != self.git_state["branch"]:
                    raise ValueError("branch changed")
                if self.index_path is not None and _stamp(self.index_path) != self.index_stamp:
                    raise ValueError("index changed")
                if any(_stamp(self.storage.repo / path) != stamp for path, stamp in self.tracked_stamps.items()):
                    raise ValueError("tracked worktree changed")
        except (ProjectError, ValueError, OSError):
            git.status, git.coverage = "limited", coverage("local_tracked_git", ["git_changed"])
            if storage.journal == "initialized":
                storage.status, storage.coverage = "limited", coverage("journal_and_pending_paths", ["reconciliation_required"])
                storage.reconciliation_required = True
        try:
            if _stamp(self.storage._journal) != self.journal_stamp:
                raise ValueError("journal changed")
        except (ProjectError, ValueError, OSError):
            storage.status, storage.coverage = "limited", coverage("journal_and_pending_paths", ["journal_invalid"])
        try:
            if (any(_stamp(self.storage.repo / path) != stamp for path, stamp in self.source_stamps.items())
                    or source.coverage.complete and set(self._paths()) != self.source_paths):
                raise ValueError("source changed")
        except (ProjectError, ValueError, OSError):
            source.status, source.coverage = "limited", coverage("original_metadata", ["source_changed"])
        if cache is not None and self.cache_identity is not None:
            path, before, sides = self.cache_identity
            try:
                if (_stamp(path) != before or [_stamp(path.with_name(path.name + suffix))
                    for suffix in ("-journal", "-wal", "-shm")] != sides):
                    raise ValueError("cache changed")
            except (ProjectError, ValueError, OSError):
                cache.status, cache.coverage, cache.state = "limited", coverage("cache_metadata", ["cache_changed"]), "changed"
