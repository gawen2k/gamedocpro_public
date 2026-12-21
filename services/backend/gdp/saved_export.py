"""Small nonrecovering journal proof shared by saved-source downloads."""
from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from gdp.project_config import ProjectError
from gdp.project_diagnostics_observation import ReadBudget, _read, _stamp
from gdp.sheet_codec import load_json
from gdp.storage import WorkspaceStorage

_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


@dataclass(frozen=True)
class SavedExportState:
    journal: str
    generation: int | None
    pending_count: int | None
    saved: bool | None
    committed: bool | None

    @property
    def storage_state(self) -> str:
        return "uninitialized" if self.journal == "uninitialized" else "saved" if self.committed else "saved_pending"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class SavedExportJournal:
    def __init__(self, storage: WorkspaceStorage, budget: ReadBudget, *, error_prefix: str) -> None:
        self.storage, self.budget, self.error_prefix = storage, budget, error_prefix
        self.stamp: Any = None
        self.pending_paths: set[str] = set()
        self.managed: dict[str, str | None] = {}

    def fail(self, code: str, message: str, status: int = 409) -> None:
        raise ProjectError(self.error_prefix + "_" + code, message, status)

    def read(self) -> SavedExportState:
        try:
            self.stamp = _stamp(self.storage._journal, private=True)
            if self.stamp is None:
                return SavedExportState("uninitialized", None, None, None, None)
            journal_budget = ReadBudget()
            journal_budget.deadline = self.budget.deadline
            raw = _read(self.storage._journal, journal_budget, limit=64 * 1024 * 1024)
            state = load_json(raw)
            if (not isinstance(state, dict) or state.get("version") != 1 or state.get("repo") != str(self.storage.repo)
                    or type(state.get("generation")) is not int or not 0 <= state["generation"] <= 9007199254740991
                    or not isinstance(state.get("pending"), list) or not isinstance(state.get("managed"), dict)
                    or not isinstance(state.get("initial_dirty"), list) or not isinstance(state.get("baseline"), dict)):
                raise ValueError("invalid journal")
            baseline = state["baseline"]
            if (set(baseline) != {"head", "branch", "index"} or not isinstance(baseline["head"], str)
                    or not _OID.fullmatch(baseline["head"]) or not isinstance(baseline["branch"], str)
                    or baseline["index"] is not None and (not isinstance(baseline["index"], str)
                                                          or not _DIGEST.fullmatch(baseline["index"]))):
                raise ValueError("invalid baseline")
            if state.get("problem") not in {None, "recovery_required", "reconciliation_required"}:
                raise ValueError("invalid problem")
            if state.get("problem") is not None:
                self.fail("recovery_required", "저장 복구·Git 재조정 상태를 먼저 확인해 주세요.")
            if len(state["managed"]) > 20000 or len(state["initial_dirty"]) > 20000:
                self.fail("budget", "저장 상태의 경로 수가 내보내기 한도를 넘었습니다.", 413)
            for entry in state["pending"]:
                self.budget(0)
                if (not isinstance(entry, dict) or type(entry.get("saved")) is not bool
                        or type(entry.get("generation")) is not int or not 0 <= entry["generation"] <= state["generation"]
                        or not isinstance(entry.get("files"), dict) or not isinstance(entry.get("expected"), dict)
                        or set(entry["files"]) != set(entry["expected"])):
                    raise ValueError("invalid pending")
                for field in ("operation_id", "request_id", "key", "fingerprint"):
                    self.storage._text(entry[field])
                if not isinstance(entry.get("message"), str) or not entry["message"].strip() or "\0" in entry["message"]:
                    raise ValueError("invalid message")
                self.storage._decode(entry)
                for path, expected in entry["expected"].items():
                    self.storage._path(path)
                    if expected is not None and (not isinstance(expected, str) or not _DIGEST.fullmatch(expected)):
                        raise ValueError("invalid expected digest")
                if not entry["saved"]:
                    self.fail("recovery_required", "저장을 마치지 못한 작업이 있습니다. 원본은 변경하지 않았습니다.")
                self.pending_paths.update(entry["files"])
                if len(self.pending_paths) > 20000:
                    self.fail("budget", "저장 대기 경로 수가 내보내기 한도를 넘었습니다.", 413)
            for path, expected in state["managed"].items():
                self.budget(0)
                self.storage._path(path)
                if expected is not None and (not isinstance(expected, str) or not _DIGEST.fullmatch(expected)):
                    raise ValueError("invalid managed digest")
            self.managed = state["managed"]
            self.final_check()
            return SavedExportState("initialized", state["generation"], len(state["pending"]), True, not state["pending"])
        except ProjectError as error:
            if error.code.startswith(self.error_prefix + "_"):
                raise
            self.fail("storage_unavailable", "저장 상태를 안전하게 확인하지 못했습니다.")
        except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError):
            self.fail("storage_unavailable", "저장 저널을 확인해 주세요. 원본은 변경하지 않았습니다.")
        raise AssertionError("unreachable")

    def verify_sources(self, sources: Mapping[str, bytes], *, owns: Callable[[str], bool]) -> None:
        for path in self.pending_paths:
            self.budget(0)
            if not owns(path):
                continue
            if path not in self.managed:
                self.fail("storage_unavailable", "저장 대기 원문의 근거를 확인하지 못했습니다.")
            content = sources.get(path)
            if (hashlib.sha256(content).hexdigest() if content is not None else None) != self.managed[path]:
                self.fail("pending_conflict", "선택한 원문이 저장 대기 snapshot 이후 외부에서 바뀌었습니다.")
            if content is None and (self.storage.repo / path).exists():
                self.fail("pending_conflict", "선택한 원문의 저장 대기 경로를 확인해 주세요.")

    def final_check(self) -> None:
        self.budget(0)
        try:
            if _stamp(self.storage._journal, private=True) != self.stamp:
                self.fail("source_changed", "내보내기 중 저장 상태가 바뀌었습니다. 다시 시도해 주세요.")
        except (OSError, ProjectError) as error:
            if isinstance(error, ProjectError) and error.code.startswith(self.error_prefix + "_"):
                raise
            self.fail("source_changed", "내보내기 중 저장 상태의 경로가 바뀌었습니다.")
