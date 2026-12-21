"""Durable deterministic imports: review, current-original proof, atomic save, receipt.

Applying saves the import like a manual edit and never commits (ADR 0111); the
user commits it on the 변경 사항 screen.
"""
from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

from gdp.cell_history_revert_service import current_authority
from gdp.contracts import json_digest
from gdp.history_git import HistoryGitReader
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.projects import utc_now
from gdp.decision_contracts import ProposalReceipt
from gdp.sheet_import_checkpoint import _same_sources, readonly_batch, require_current_sources, source_files
from gdp.sheet_import_codec import parse_source
from gdp.sheet_import_contracts import MAX_PUBLIC_BYTES, SheetImportDecisionInput, SheetImportPrepareInput, SheetImportView
from gdp.sheet_import_logic import build_plan
from gdp.sheet_import_source import SheetImportSourceStore
from gdp.sheet_import_store import SheetImportStore, action_fingerprint, binding, sources


def failure(code: str = "changed") -> ProjectError:
    return ProjectError("sheet_import_" + code, "가져오기 검토 후 원문·매핑·저장 상태가 바뀌었습니다. 보존된 원본으로 다시 검토해 주세요.", 409)


class SheetImportService:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine, self.project_id = engine, project_id
        self.store = SheetImportStore(engine.storage, project_id)
        self.source_store = SheetImportSourceStore(engine.storage, project_id)

    @staticmethod
    def job_id(project_id: str, request_id: str) -> str:
        return "simport_" + json_digest({"project_id": project_id, "request_id": request_id})[:32]

    @staticmethod
    def _view(raw: dict[str, Any]) -> SheetImportView:
        view = SheetImportView.model_validate(raw["view"])
        if len(view.model_dump_json().encode()) > MAX_PUBLIC_BYTES:
            raise ProjectError("sheet_import_response_limit", "가져오기 검토 표시 한도를 넘었습니다. 원본은 보존됩니다.", 413)
        return view

    def _index(self) -> Any:
        try:
            return self.engine._index()
        except ProjectError:
            raise
        except (ValueError, TypeError, UnicodeError, RecursionError) as error:
            raise ProjectError("sheet_import_invalid_original", "현재 프로젝트 원문의 형식을 확인해 주세요.", 422) from error

    def _reserve(self, raw: dict[str, Any]) -> None:
        """Reject review size before publication, including later receipt fields."""
        base = raw["view"]
        maximum = {**base, "revision": 9007199254740991, "finished_at": "9999-12-31T23:59:59.999999Z",
            "status": "conflicted", "error": {"code": "e" * 128, "message": "😀" * 512}}
        self._view({"view": maximum})
        if base["status"] == "ready":
            checkpoint = {"initial_head_oid": base["preview"]["head_oid"], "commit_oid": "f" * 64,
                "sheet_id": base["sheet_id"], "files": source_files(base["sheet_id"], sources(raw)),
                "committed": True, "verified_at": "9999-12-31T23:59:59.999999Z"}
            maximum.update(status="applied", checkpoint_status="recorded", checkpoint=checkpoint,
                receipt={"operation_id": "op_" + "f" * 36, "generation": 9007199254740991, "saved": True,
                    "committed": True, "synced": False, "commit_oid": "f" * 64})
            self._view({"view": maximum})

    def _source(self, raw: dict[str, Any], check: Callable[[], None]) -> bytes:
        value, view = self.source_store.read(raw["input"]["source_id"], authorize=check)
        if view.sha256 != raw["input"]["expected_source_sha256"] or view.kind != raw["view"]["source_kind"]:
            raise failure("source_changed")
        return value

    def _actual(self, raw: dict[str, Any], check: Callable[[], None]) -> None:
        source = self._source(raw, check)
        if not _same_sources(self.engine.storage, raw["view"]["sheet_id"], sources(raw)):
            raise failure()
        payload = SheetImportPrepareInput.model_validate(raw["input"])
        parsed = parse_source(source, raw["view"]["source_kind"], payload.has_header, project_id=self.project_id)
        index = self._index()
        rebuilt = build_plan(payload, parsed, index, raw["issued"], request_id=payload.request_id)
        rebuilt_preview = rebuilt.preview(binding(raw), raw["view"]["preview"]["read_digest"], raw["view"]["preview"]["head_oid"])
        if (rebuilt.changes != raw["change_set"] or rebuilt.sheet_id != raw["view"]["sheet_id"]
                or rebuilt_preview != self._view(raw).preview):
            raise failure("projection")
        if raw["change_set"] is not None:
            plan, mapping = self.engine._plan(*self.engine._payload(rebuilt.changes), "change", index)
            expected = {path: value for path, value in sources(raw, "projected").items() if value != sources(raw)[path]}
            if mapping or plan.files != expected:
                raise failure("scope")

    @current_authority
    def prepare(self, payload: SheetImportPrepareInput, *, key: str, authorize: Callable[[], None] | None = None) -> SheetImportView:
        check = authorize or (lambda: None)
        fingerprint = self.store.prepare_fingerprint(payload)
        # Replay/cold lookup happens before the explicit initialization action.
        with self.engine.storage._lock.mutex:
            replay = self.store.replay(key, payload.request_id, fingerprint)
            if replay is not None:
                return self.get(replay, authorize=check)
        content, source = self.source_store.read(payload.source_id, authorize=check)
        if source.sha256 != payload.expected_source_sha256:
            raise failure("source_changed")
        parsed = parse_source(content, source.kind, payload.has_header, project_id=self.project_id)
        with self.engine.storage.locked():
            # Explicit prepare may establish the original M1 baseline only.
            # _load initializes journal/initial_dirty; it does not recover.
            self.engine.storage._load()
            with readonly_batch(self.engine.storage):
                replay = self.store.replay(key, payload.request_id, fingerprint)
                if replay is not None:
                    return self.get(replay, authorize=check)
                self.store.capacity_for_ticket(key)
                issued: dict[str, Any] = {"sheet_id": None, "column_ids": [], "row_ids": []}
                if payload.mode == "new" and not parsed.error_count:
                    fixed = self.engine.issue_ids(["sheet", *(["col"] * len(payload.columns))], idempotency_key="sheet-import-cols-" + fingerprint)
                    issued.update(sheet_id=fixed[0], column_ids=fixed[1:])
                if payload.mode in {"new", "append"} and parsed.rows and not parsed.error_count:
                    issued["row_ids"] = self.engine.issue_ids(["row"] * len(parsed.rows), idempotency_key="sheet-import-rows-" + fingerprint)
                index = self._index()
                result = build_plan(payload, parsed, index, issued, request_id=payload.request_id)
                original: dict[str, bytes | None] = {}
                projected: dict[str, bytes | None] = {}
                head = HistoryGitReader(self.engine.storage).pin_head()
                if head is None:
                    raise ProjectError("sheet_import_unborn", "초기 Git 커밋이 있는 프로젝트에서 가져오기를 사용해 주세요.", 409)
                if result.sheet_id is not None and not result.error_count:
                    prefix = f"sheets/{result.sheet_id}/"
                    original = {path: value for path, value in index.files.items() if path.startswith(prefix)}
                    projected = dict(original)
                    if result.changes is not None:
                        try:
                            plan, mapping = self.engine._plan(*self.engine._payload(result.changes), "change", index)
                            if mapping or any(not path.startswith(prefix) for path in plan.files):
                                raise failure("scope")
                            for path, value in plan.files.items():
                                original.setdefault(path, None)
                                projected[path] = value
                            source_files(result.sheet_id, original)
                            source_files(result.sheet_id, projected)
                        except ProjectError as error:
                            result.issue("operation_size" if error.status == 413 else "reference_missing" if error.code in {"missing_reference", "reference_missing"} else "invalid_original")
                            result.changes = None
                            original = projected = {}
                    if original:
                        # Ensure current full inventory, raw bounds and baseline proof.
                        if not _same_sources(self.engine.storage, result.sheet_id, original):
                            raise failure()
                        require_current_sources(self.engine.storage, expected_head_oid=head, sheet_id=result.sheet_id, sources=original)
                raw: dict[str, Any] = {"scope": self.store.scope, "input": payload.model_dump(mode="json"),
                    "fingerprint": fingerprint, "key_hash": hashlib.sha256(key.encode()).hexdigest(), "issued": issued,
                    "originals": {path: value.decode() if value is not None else None for path, value in original.items()},
                    "projected": {path: value.decode() if value is not None else None for path, value in projected.items()},
                    "change_set": result.changes, "actions": {}, "apply_intent": None}
                proof = json_digest(source_files(result.sheet_id, original)) if original else json_digest({})
                preview = result.preview(binding(raw), proof, head)
                view = SheetImportView(id=self.job_id(self.project_id, payload.request_id), project_id=self.project_id,
                    request_id=payload.request_id, source_id=source.id, source_sha256=source.sha256, source_kind=source.kind,
                    mode=payload.mode, sheet_id=result.sheet_id, target_title=result.title,
                    status="invalid" if result.error_count else "ready" if result.changes is not None else "no_changes",
                    preview_digest=preview.digest, preview=preview, created_at=utc_now())
                raw["view"] = view.model_dump(mode="json")
                self._view(raw)
                self._reserve(raw)
                self._source(raw, check)
                HistoryGitReader(self.engine.storage).pin_head(head)
                check()
                self.store.write(raw)
                self.store.remember(key, payload.request_id, fingerprint, view.id)
                return view

    @staticmethod
    def _receipt(result: dict[str, Any]) -> dict[str, Any]:
        if result.get("saved") is not True:
            raise failure("recovery_required")
        return ProposalReceipt(operation_id=result["operation_id"], generation=result["generation"],
            committed=bool(result.get("committed")), commit_oid=result.get("commit_oid")).model_dump(mode="json")

    def _changed(self, raw: dict[str, Any]) -> dict[str, bytes | None]:
        before = sources(raw)
        return {path: value for path, value in sources(raw, "projected").items() if value != before[path]}

    def _reconcile(self, raw: dict[str, Any], *, persist: bool = False) -> dict[str, Any]:
        intent = raw["apply_intent"]
        if intent is None:
            return raw
        changes, fingerprint = self.engine._payload(raw["change_set"])
        actual = self.engine.storage.lookup(intent["key"], changes["request_id"], fingerprint)
        if actual is None:
            if raw["view"]["status"] == "applied":
                raise failure("receipt_missing")
            return raw
        if not actual.get("saved"):
            raw["view"]["error"] = {"code": "sheet_import_recovery_required", "message": "저장이 중단됐습니다. 원래 적용 요청으로 상태를 확인해 주세요."}
            return raw
        changed = sorted(self._changed(raw))
        if actual.get("committed"):
            # The user may commit the import together with other saves; that
            # commit then names more files than this operation.
            if not set(changed).issubset(actual.get("changed_paths") or []):
                raise failure("receipt_invalid")
        else:
            entry = next((item for item in self.engine.storage._load()["pending"] if item["operation_id"] == actual["operation_id"]), None)
            before = sources(raw)
            if (entry is None or actual.get("changed_paths") != changed or self.engine.storage._decode(entry) != self._changed(raw)
                    or any(entry["expected"].get(path) != hashlib.sha256(value).hexdigest() if value is not None
                           else entry["expected"].get(path) is not None for path, value in before.items() if path in self._changed(raw))):
                raise failure("receipt_invalid")
        raw["view"].update(status="applied", receipt=self._receipt(actual),
            finished_at=raw["view"]["finished_at"] or utc_now(), error=None)
        if persist:
            self.store.write(raw)
        return raw

    @current_authority
    def get(self, job_id: str, *, authorize: Callable[[], None] | None = None) -> SheetImportView:
        check = authorize or (lambda: None)
        with self.engine.storage._lock.mutex:
            raw = self.store.read(job_id)  # Missing cold jobs never enter storage.locked/_load.
            with readonly_batch(self.engine.storage, allow_recovery=True):
                self._source(raw, check)
                raw = self._reconcile(raw)
                if raw["view"]["status"] in {"ready", "no_changes"} and raw["apply_intent"] is None:
                    try:
                        with readonly_batch(self.engine.storage):
                            HistoryGitReader(self.engine.storage).pin_head(raw["view"]["preview"]["head_oid"])
                            self._actual(raw, check)
                    except ProjectError as error:
                        if error.status not in {404, 409, 412, 422}:
                            raise
                        raw["view"].update(status="conflicted", error={"code": "sheet_import_changed", "message": "검토 이후 원문이 바뀌었습니다. 보존 원본으로 다시 검토해 주세요."})
                return self._view(raw)

    @current_authority
    def by_request(self, request_id: str, *, authorize: Callable[[], None] | None = None) -> SheetImportView:
        return self.get(self.job_id(self.project_id, request_id), authorize=authorize)

    def _decision(self, job_id: str, payload: SheetImportDecisionInput, key: str, action: str) -> tuple[dict[str, Any], str, bool]:
        fingerprint = action_fingerprint(action, job_id, payload)
        replay = self.store.replay(key, payload.request_id, fingerprint)
        raw = self.store.read(job_id)
        if replay is not None and replay != job_id:
            raise failure("decision")
        linked = raw["actions"].get(payload.request_id) == {
            "fingerprint": fingerprint, "key_hash": hashlib.sha256(key.encode()).hexdigest()}
        if replay is not None or linked:
            return raw, fingerprint, True
        if payload.expected_preview_digest != raw["view"]["preview_digest"]:
            raise ProjectError("sheet_import_preview_conflict", "검토한 가져오기 버전이 다릅니다.", 412)
        allowed = {"ready"} if action == "apply" else {"ready", "invalid", "no_changes", "conflicted"}
        if raw["view"]["status"] not in allowed or raw["apply_intent"] is not None:
            raise failure("decided")
        self.store.capacity_for_ticket(key)
        if len(raw["actions"]) >= 32:
            raise failure("request_limit")
        raw["actions"][payload.request_id] = {"fingerprint": fingerprint, "key_hash": hashlib.sha256(key.encode()).hexdigest()}
        return raw, fingerprint, False

    def _recover(self, raw: dict[str, Any], check: Callable[[], None]) -> None:
        intent = raw["apply_intent"]
        if intent is None:
            return
        with readonly_batch(self.engine.storage, allow_recovery=True):
            changes, fingerprint = self.engine._payload(raw["change_set"])
            receipt = self.engine.storage.lookup(intent["key"], changes["request_id"], fingerprint)
            if receipt is None or receipt.get("saved"):
                return
            state = self.engine.storage._load()
            # Other saved operations may stay queued; only this one is unfinished.
            entry = next((item for item in state["pending"] if item["operation_id"] == receipt["operation_id"]), None)
            before, after = sources(raw), sources(raw, "projected")
            if (state["problem"] or entry is None or [item for item in state["pending"] if not item["saved"]] != [entry]
                    or entry["request_id"] != changes["request_id"] or entry["fingerprint"] != fingerprint
                    or entry["key"] != hashlib.sha256(intent["key"].encode()).hexdigest()
                    or self.engine.storage._decode(entry) != self._changed(raw)
                    or self.engine.storage._git_state() != state["baseline"]
                    or any(self.engine.storage.read_file(path) not in {before[path], after[path]} for path in before)
                    or any(entry["expected"].get(path) != hashlib.sha256(value).hexdigest() if value is not None
                           else entry["expected"].get(path) is not None for path, value in before.items() if path in self._changed(raw))):
                raise failure("recovery_guard")
        check()
        self.engine.storage.recover(authorize=check)

    @current_authority
    def apply(self, job_id: str, payload: SheetImportDecisionInput, *, key: str, authorize: Callable[[], None] | None = None) -> SheetImportView:
        check = authorize or (lambda: None)
        # An existing signed job must precede all storage writes.
        self.store.read(job_id)
        with self.engine.storage.locked():
            raw, fingerprint, replay = self._decision(job_id, payload, key, "apply")
            self._source(raw, check)
            self._recover(raw, check)
            with readonly_batch(self.engine.storage, allow_recovery=True):
                raw = self._reconcile(raw, persist=True)
            if raw["view"]["status"] != "applied":
                first = raw["apply_intent"] is None
                if first:
                    with readonly_batch(self.engine.storage):
                        HistoryGitReader(self.engine.storage).pin_head(raw["view"]["preview"]["head_oid"])
                        self._actual(raw, check)
                    require_current_sources(self.engine.storage, expected_head_oid=raw["view"]["preview"]["head_oid"],
                                            sheet_id=raw["view"]["sheet_id"], sources=sources(raw))
                    raw["apply_intent"] = {"request_id": payload.request_id, "key": key, "fingerprint": fingerprint}
                    check()
                    self.store.write(raw)
                intent = raw["apply_intent"]
                if (intent["request_id"], intent["key"], intent["fingerprint"]) != (payload.request_id, key, fingerprint):
                    raise failure("decision_pending")

                def publication() -> None:
                    # The reviewed originals must still be the current saved bytes.
                    # A resumed request does not pin HEAD: the user may have
                    # committed other saves meanwhile, which does not change them.
                    check()
                    with readonly_batch(self.engine.storage):
                        self._actual(raw, check)
                    require_current_sources(self.engine.storage, sheet_id=raw["view"]["sheet_id"], sources=sources(raw))

                # An ordinary saved operation: the import is not committed here.
                result = self.engine.apply(raw["change_set"], idempotency_key=key, authorize=publication, publish_authorize=check)
                raw["view"].update(status="applied", receipt=self._receipt(result), finished_at=utc_now(), error=None)
                self.store.write(raw)
            self.store.remember(key, payload.request_id, fingerprint, job_id)
            return self._view(raw)

    @current_authority
    def discard(self, job_id: str, payload: SheetImportDecisionInput, *, key: str, authorize: Callable[[], None] | None = None) -> SheetImportView:
        check = authorize or (lambda: None)
        with self.engine.storage._lock.mutex:
            raw, fingerprint, replay = self._decision(job_id, payload, key, "discard")
            if replay:
                return self.get(job_id, authorize=check)
            raw["view"].update(status="discarded", finished_at=utc_now())
            check()
            self.store.write(raw)
            self.store.remember(key, payload.request_id, fingerprint, job_id)
            return self._view(raw)
