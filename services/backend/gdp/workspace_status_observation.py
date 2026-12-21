"""Read-only status from existing journal, Git and authenticated job records."""
from __future__ import annotations

import os
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from gdp.contracts import json_digest
from gdp.project_config import ProjectError, safe_path
from gdp.project_diagnostics_observation import ProjectDiagnosticsObserver, ReadBudget, _stamp, readonly_scope
from gdp.question_store import MAX_RECORD_BYTES, QuestionStore
from gdp.storage import WorkspaceStorage
from gdp.workspace_events import BROKER
from gdp.workspace_status_contracts import WorkspaceJobStatus, WorkspaceStatusSnapshot

MAX_PATHS = 20000
MAX_JOBS = 512
MAX_JOB_BYTES = 128 * 1024 * 1024
_CACHE_LOCK = threading.RLock()
_CACHE: OrderedDict[tuple[str, str, str], tuple[str, dict[str, Any]]] = OrderedDict()


class _StatusDiagnostics(ProjectDiagnosticsObserver):
    def _tracked_changes(self, head: str | None) -> tuple[set[bytes], set[bytes]]:
        first, second = super()._tracked_changes(head)
        self.changed_paths = first | second
        return first, second


def _stores(storage: WorkspaceStorage, project_id: str) -> list[QuestionStore]:
    """Job record families shown in the status. Question and proposal jobs were removed by ADR 0111;
    their old records stay on disk unread."""
    from gdp.sheet_schema_review_store import SheetSchemaReviewStore

    return [SheetSchemaReviewStore(storage, project_id)]


def _inventory(storage: WorkspaceStorage, budget: ReadBudget) -> dict[str, tuple[int, int, int, int, int] | None]:
    result: dict[str, tuple[int, int, int, int, int] | None] = {}
    visited = 0
    for name in ("docs", "sheets", "assets", "views", "settings", "redirects", "summaries", "indexes", "catalog"):
        root = safe_path(storage.repo / name)
        if not root.exists():
            continue
        pending = [root]
        while pending:
            budget()
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    visited += 1
                    budget()
                    if visited > MAX_PATHS:
                        raise ProjectError("workspace_status_budget", "프로젝트 상태의 경로 수 한도를 넘었습니다.", 413)
                    path = safe_path(Path(entry.path))
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    else:
                        result[path.relative_to(storage.repo).as_posix()] = _stamp(path)
    for name in ("project.yaml", "project.json"):
        path = safe_path(storage.repo / name)
        if path.exists():
            result[name] = _stamp(path)
    return result


def _tracked_inventory(storage: WorkspaceStorage, observer: ProjectDiagnosticsObserver,
                       budget: ReadBudget) -> dict[str, tuple[int, int, int, int, int] | None]:
    raw, _ = observer.git_reader._git("ls-files", "-z", limit=4 * 1024 * 1024)
    names = set(raw.split(b"\0")) - {b""}
    if len(names) > MAX_PATHS:
        raise ProjectError("workspace_status_budget", "Git 상태의 경로 수 한도를 넘었습니다.", 413)
    result = {}
    for name in sorted(names):
        budget()
        relative = os.fsdecode(name)
        result[relative] = _stamp(safe_path(storage.repo / relative))
    return result


class WorkspaceStatusObserver:
    def __init__(self, storage: WorkspaceStorage, project_id: str) -> None:
        self.storage, self.project_id = storage, project_id

    def _job_inventory(self, budget: ReadBudget) -> list[tuple[QuestionStore, Path, tuple[int, int, int, int, int] | None]]:
        result = []
        for store in _stores(self.storage, self.project_id):
            root = safe_path(store.root)
            if not root.exists():
                continue
            with os.scandir(root) as entries:
                scanned = 0
                for entry in entries:
                    budget()
                    scanned += 1
                    if scanned > 2048:
                        raise ProjectError("workspace_status_jobs", "작업 목록의 관측 한도를 넘었습니다.", 413)
                    if not entry.name.endswith(".json") or entry.name == "requests.json":
                        continue
                    path = safe_path(Path(entry.path))
                    # The purpose-owned path validator also excludes signed
                    # ledgers/actions that are not actual jobs.
                    try:
                        if store.path(path.stem) != path:
                            continue
                    except ProjectError:
                        continue
                    result.append((store, path, _stamp(path, private=True)))
                    if len(result) > MAX_JOBS:
                        raise ProjectError("workspace_status_jobs", "전체 작업 수의 관측 한도를 넘었습니다.", 413)
        return sorted(result, key=lambda entry: (entry[0].root.name, entry[1].name))

    def read(self, *, authorize: Callable[[], None]) -> WorkspaceStatusSnapshot:
        authorize()
        budget = ReadBudget()
        issues: list[str] = []
        try:
            with readonly_scope(self.storage, budget):
                observer = _StatusDiagnostics(self.storage)
                observer.changed_paths: set[bytes] = set()
                observer.budget = budget
                observer.git_reader._deadline = budget.deadline
                head = observer.git_reader.pin_head()
                branch, _ = observer.git_reader._git("symbolic-ref", "--quiet", "HEAD", limit=4096, allowed=(0, 1))
                sources: dict[str, tuple[int, int, int, int, int] | None] | None
                try:
                    sources = _inventory(self.storage, budget)
                except (OSError, ProjectError, ValueError):
                    sources = None
                    issues.append("source_inventory_unavailable")
                tracked_files = None
                try:
                    tracked_files = _tracked_inventory(self.storage, observer, budget)
                except (OSError, ProjectError, ValueError):
                    issues.append("git_inventory_unavailable")
                jobs: list[tuple[QuestionStore, Path, tuple[int, int, int, int, int] | None]] = []
                try:
                    jobs = self._job_inventory(budget)
                except (OSError, ProjectError, ValueError):
                    issues.append("jobs_inventory_unavailable")
                journal_stamp = _stamp(self.storage._journal, private=True)
                index_path, _ = observer.git_reader._git("rev-parse", "--git-path", "index", limit=8192)
                index = Path(os.fsdecode(index_path.rstrip(b"\n")))
                index = safe_path(index if index.is_absolute() else self.storage.repo / index)
                index_stamp = _stamp(index)
                keys = {str(store._key_path()): _stamp(store._key_path(), private=True) for store, _, _ in jobs}
                job_markers = [(store.root.name, path.name, stamp) for store, path, stamp in jobs]

                def final_check() -> None:
                    if (_stamp(self.storage._journal, private=True) != journal_stamp
                            or _stamp(index) != index_stamp
                            or any(_stamp(Path(path), private=True) != stamp for path, stamp in keys.items())
                            or sources is not None and _inventory(self.storage, budget) != sources
                            or tracked_files is not None and _tracked_inventory(self.storage, observer, budget) != tracked_files
                            or [(store.root.name, path.name, stamp) for store, path, stamp in self._job_inventory(budget)] != job_markers):
                        raise ProjectError("workspace_status_changed", "상태 관측 중 변경되었습니다. 다시 확인해 주세요.", 409)
                    observer.git_reader.check_publication(head)
                    current_branch, _ = observer.git_reader._git("symbolic-ref", "--quiet", "HEAD", limit=4096, allowed=(0, 1))
                    if current_branch != branch:
                        raise ProjectError("workspace_status_changed", "상태 관측 중 Git 브랜치가 바뀌었습니다.", 409)

                marker = json_digest({
                    "head": head, "branch": branch.decode("utf-8"), "index": index_stamp, "keys": keys,
                    "journal": journal_stamp, "sources": sources, "tracked": tracked_files,
                    "jobs": [(store.root.name, path.name, stamp) for store, path, stamp in jobs],
                    "issues": issues,
                })
                key = BROKER.key(self.storage, self.project_id)
                with _CACHE_LOCK:
                    previous = _CACHE.get(key)
                    if not issues and previous is not None and previous[0] == marker:
                        final_check()
                        return BROKER.observe(self.storage, self.project_id, previous[1])
                git = observer.git()
                state = observer.journal()
                summaries: list[dict[str, Any]] = []
                job_bytes = 0
                for store, path, stamp in jobs:
                    budget()
                    if stamp is None or stamp[2] > MAX_RECORD_BYTES or job_bytes + stamp[2] > MAX_JOB_BYTES:
                        issues.append("job_read_budget")
                        break
                    job_bytes += stamp[2]
                    try:
                        raw = store._read(path, MAX_RECORD_BYTES)
                        view = raw.get("view")
                        if not isinstance(view, dict) or view.get("id") != path.stem:
                            raise ValueError("job identity")
                        job = WorkspaceJobStatus.model_validate({
                            "id": view["id"], "kind": store.root.name, "request_id": view["request_id"],
                            "revision": view["revision"],
                            "status": view["status"], "operation_id": view.get("operation_id"),
                        })
                        if _stamp(path, private=True) != stamp:
                            raise ValueError("job changed")
                        summaries.append(job.model_dump(mode="json"))
                    except (OSError, ProjectError, ValueError, TypeError, KeyError):
                        issues.append("job_record_unavailable")
                if not git.coverage.complete:
                    issues.append("git_unavailable")
                if not state.coverage.complete and state.journal != "uninitialized":
                    issues.append("storage_limited")
                external: bool | None = None
                source_manifest = json_digest(sources) if sources is not None else None
                if sources is not None and tracked_files is not None and git.coverage.complete:
                    try:
                        tracked = set(tracked_files)
                        if state.journal == "initialized":
                            raw_state = self.storage._load()  # readonly scope: never initializes or recovers
                            managed = raw_state["managed"]
                            changed = [os.fsdecode(path) for path in observer.changed_paths]
                            external = any(path not in managed or self.storage._file_digest(path) != managed[path]
                                           for path in changed)
                            external = external or bool(set(sources) - tracked - set(managed))
                        else:
                            external = bool(git.unstaged_count or git.staged_count or set(sources) - tracked)
                    except (OSError, ProjectError, ValueError, KeyError):
                        issues.append("external_change_unavailable")
                final_check()
                data = {"storage": state.model_dump(mode="json"), "git": git.model_dump(mode="json"),
                        "jobs": summaries, "source_manifest": source_manifest, "external_change": external,
                        "issues": sorted(set(issues))[:64], "synced": False}
                with _CACHE_LOCK:
                    _CACHE[key] = marker, data
                    _CACHE.move_to_end(key)
                    while len(_CACHE) > 128:
                        _CACHE.popitem(last=False)
                return BROKER.observe(self.storage, self.project_id, data)
        finally:
            authorize()
