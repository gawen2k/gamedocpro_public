"""Reviewed column migrations through existing exact Git and Mutation boundaries.

Applying saves the migration like a manual edit and never commits (ADR 0111).
"""
from __future__ import annotations

import copy
import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from gdp.block_history_revert_checkpoint import _own_chain, _readonly_lookup
from gdp.contracts import json_digest
from gdp.history_git import HistoryGitReader
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.project_diagnostics_observation import ReadBudget, _stamp, readonly_scope
from gdp.projects import utc_now
from gdp.decision_contracts import ProposalReceipt
from gdp.resource_index import ResourceIndex
from gdp.saved_export import SavedExportJournal
from gdp.sheet_import_checkpoint import _same_sources, require_current_sources
from gdp.sheet_schema_review_contracts import (
    SheetSchemaReviewDecisionInput, SheetSchemaReviewList, SheetSchemaReviewPrepareInput,
    SheetSchemaReviewPreview, SheetSchemaReviewSummary, SheetSchemaReviewView,
)
from gdp.sheet_schema_review_logic import binding, failure, recipe, sources
from gdp.sheet_schema_review_store import SheetSchemaReviewStore, action_fingerprint

Authorize = Callable[[], None]


class SheetSchemaReviewService:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine, self.project_id = engine, project_id
        self.store = SheetSchemaReviewStore(engine.storage, project_id)

    @staticmethod
    def job_id(project_id: str, request_id: str) -> str:
        return "sreview_" + json_digest({"project_id": project_id, "request_id": request_id})[:32]

    @staticmethod
    def _bounded(value: SheetSchemaReviewView | SheetSchemaReviewList) -> None:
        if len(value.model_dump_json().encode()) > 2 * 1024 * 1024:
            raise failure("size", "열 정의 검토 응답 한도를 넘었습니다. 조회 범위를 줄여 주세요.", 413)

    @contextmanager
    def _reading(self, check: Authorize, *, allow_recovery: bool = False) -> Iterator[None]:
        check()
        try:
            budget = ReadBudget()
            with readonly_scope(self.engine.storage, budget):
                before = _stamp(self.engine.storage._journal, private=True)
                journal = None
                if not allow_recovery:
                    journal = SavedExportJournal(self.engine.storage, budget, error_prefix="sheet_schema_review")
                    journal.read()
                yield
                if _stamp(self.engine.storage._journal, private=True) != before:
                    raise failure("changed", "조회 중 저장 상태가 바뀌었습니다. 원래 요청을 다시 확인해 주세요.")
                if journal is not None:
                    journal.final_check()
                budget(0)
        finally:
            check()

    def _write_check(self, read: Authorize, write: Authorize | None) -> None:
        read()
        if write is not None:
            write()
        self.engine.storage.require_current_write()

    def _index(self) -> ResourceIndex:
        # Reviews pin actual source bytes; no cached query or rendered rows are originals.
        return ResourceIndex(self.engine.storage)

    @staticmethod
    def _read_digest(index: ResourceIndex) -> str:
        # Cross-sheet formula/view/reference validation can depend on other originals.
        return json_digest([{"path": path, "digest": digest} for path, _, digest in
            index.source_digests(sorted((path, data) for path, data in index.files.items()
                if path.startswith(("docs/", "sheets/", "assets/meta/", "views/", "redirects/"))), use_cache=False)])

    def _fresh(self, raw: dict[str, Any]) -> ResourceIndex:
        if not _same_sources(self.engine.storage, raw["input"]["sheet_id"], sources(raw)):
            raise failure("stale", "검토한 시트의 전체 원문이 바뀌었습니다. 원래 입력은 보존됩니다.", 412)
        index = self._index()
        if self._read_digest(index) != raw["view"]["preview"]["read_digest"] or not index.is_current():
            raise failure("stale", "검토한 열·행·참조의 기준 원문이 바뀌었습니다. 새 검토가 필요합니다.", 412)
        reader = HistoryGitReader(self.engine.storage)
        head = reader.pin_head()
        if head is None:
            raise failure("git", "검토한 실제 Git 기준을 확인하지 못했습니다.")
        intent = raw["apply_intent"]
        if intent is None:
            if head != raw["view"]["preview"]["head_oid"]:
                raise failure()
        elif "checkpoint_plan" in intent:
            # A record from before ADR 0111 whose checkpoint commit moved HEAD.
            _own_chain(reader, intent["checkpoint_plan"], head)
        # A started apply does not pin HEAD: the user may commit other saves,
        # which leaves the reviewed originals (checked above) unchanged.
        reader.check_publication(head)
        return index

    def _actual(self, raw: dict[str, Any], index: ResourceIndex) -> None:
        payload = SheetSchemaReviewPrepareInput.model_validate(raw["input"])
        change, projected, _ = recipe(payload, sources(raw), raw["issued"])
        if change != raw["change_set"] or projected != sources(raw, "projected"):
            raise failure("projection")
        plan, mapping = self.engine._plan(*self.engine._payload(change), "change", index)
        expected = {path: value for path, value in projected.items() if value != sources(raw)[path]}
        if mapping or plan.files != expected:
            raise failure("scope", "실제 변경이 검토한 열·행 원문 범위와 다릅니다.", 422)

    def _receipt(self, result: dict[str, Any]) -> dict[str, Any]:
        return ProposalReceipt(operation_id=result["operation_id"], generation=result["generation"], saved=result["saved"],
            committed=result["committed"], commit_oid=result.get("commit_oid")).model_dump(mode="json")

    def _reconcile(self, raw: dict[str, Any]) -> dict[str, Any]:
        intent = raw["apply_intent"]
        if intent is None or raw["view"]["status"] in {"discarded", "no_change", "conflicted"}:
            return raw
        change, fingerprint = self.engine._payload(raw["change_set"])
        result = _readonly_lookup(self.engine.storage, intent["key"], change["request_id"], fingerprint)
        if result is None:
            if raw["view"]["status"] == "applied":
                raise failure("receipt_missing", "원래 원본 저장의 영수증을 확인하지 못했습니다.")
            return raw
        preview = raw["view"]["preview"]
        # A pending save names exactly the reviewed files. The user may later
        # commit it together with other saves, so a commit can name more files.
        paths = result.get("changed_paths") or []
        if (not result.get("saved") or result.get("committed") and not set(preview["changed_files"]).issubset(paths)
                or not result.get("committed") and paths != preview["changed_files"]):
            raise failure("receipt_invalid", "실제 저장 영수증과 검토 범위를 확인하지 못했습니다.")
        receipt = self._receipt(result)
        if raw["view"]["status"] != "applied" or raw["view"]["receipt"] != receipt:
            raw["view"].update(status="applied", freshness="historical", receipt=receipt,
                revision=raw["view"]["revision"] + 1, finished_at=raw["view"]["finished_at"] or utc_now(), error=None)
        return raw

    def _current(self, raw: dict[str, Any]) -> SheetSchemaReviewView:
        raw = self._reconcile(copy.deepcopy(raw))
        if raw["view"]["status"] in {"ready", "no_change"}:
            try:
                self._fresh(raw)
            except ProjectError as error:
                if error.status not in {404, 409, 412, 422}:
                    raise
                raw["view"].update(status="conflicted", freshness="conflicted", preview=None, receipt=None,
                    finished_at=utc_now(), revision=raw["view"]["revision"] + 1,
                    error={"code": "originals_changed", "message": "검토한 열·행·참조 또는 Git 기준이 바뀌었습니다. 최신 원문으로 다시 검토해 주세요."})
        view = SheetSchemaReviewView.model_validate(raw["view"])
        self._bounded(view)
        return view

    def get(self, job_id: str, *, authorize: Authorize | None = None) -> SheetSchemaReviewView:
        with self._reading(authorize or (lambda: None)):
            return self._current(self.store.read(job_id))

    def list(self, sheet_id: str, *, limit: int = 20, offset: int = 0,
             authorize: Authorize | None = None) -> SheetSchemaReviewList:
        if type(limit) is not int or type(offset) is not int or not 1 <= limit <= 50 or not 0 <= offset <= 1000:
            raise failure("page", "열 정의 검토 조회 범위를 확인해 주세요.", 422)
        with self._reading(authorize or (lambda: None)):
            self._index().get(sheet_id, "sheet")
            items = []
            for job_id in self.store.job_ids():
                raw = self.store.read(job_id)
                if raw["view"]["sheet_id"] == sheet_id:
                    value = self._current(raw)
                    items.append(SheetSchemaReviewSummary.model_validate({key: item for key, item in
                        value.model_dump(mode="json").items() if key in SheetSchemaReviewSummary.model_fields}))
            items.sort(key=lambda item: (item.created_at, item.id), reverse=True)
            value = SheetSchemaReviewList(project_id=self.project_id, storage="local", sheet_id=sheet_id,
                items=items[offset:offset + limit], total=len(items), limit=limit, offset=offset,
                digest=json_digest([item.model_dump(mode="json") for item in items]))
            self._bounded(value)
            return value

    def _prepare_replay(self, job_id: str, payload: SheetSchemaReviewPrepareInput, key: str, fingerprint: str) -> bool:
        previous = self.store.replay(key, payload.request_id, fingerprint)
        if previous is not None and previous != job_id:
            raise failure("idempotency_conflict")
        if not self.store.path(job_id).exists():
            return False
        raw = self.store.read(job_id)
        if raw["fingerprint"] != fingerprint or raw["key_hash"] != hashlib.sha256(key.encode()).hexdigest():
            raise failure("idempotency_conflict", "원래 준비 요청의 본문이나 키를 바꿀 수 없습니다.")
        return True

    def prepare(self, payload: SheetSchemaReviewPrepareInput, *, key: str, authorize: Authorize | None = None,
                write_authorize: Authorize | None = None) -> SheetSchemaReviewView:
        check = authorize or (lambda: None)
        job_id = self.job_id(self.project_id, payload.request_id)
        with self._reading(check):
            fingerprint = self.store.prepare_fingerprint(payload)
            if self._prepare_replay(job_id, payload, key, fingerprint):
                return self._current(self.store.read(job_id))
        with self.engine.storage.locked():
            self._write_check(check, write_authorize)
            with self._reading(check):
                if self._prepare_replay(job_id, payload, key, fingerprint):
                    return self._current(self.store.read(job_id))
                index = self._index()
                index.get(payload.sheet_id, "sheet")
                prefix = f"sheets/{payload.sheet_id}/"
                originals = {path: data for path, data in index.files.items() if path.startswith(prefix)}
                added = {column.id for column in payload.columns} - {column.id for column in index.schemas[payload.sheet_id].schema.columns}
                issued = sorted(added.intersection(self.engine._registry()["issued"]))
                change, projected, base = recipe(payload, originals, issued)
                raw = {"format_version": 1, "project_id": self.project_id, "scope": self.store.scope,
                    "input": payload.model_dump(mode="json"), "fingerprint": fingerprint,
                    "key_hash": hashlib.sha256(key.encode()).hexdigest(), "issued": issued,
                    "originals": {path: data.decode() if data is not None else None for path, data in originals.items()},
                    "projected": {path: data.decode() if data is not None else None for path, data in projected.items()},
                    "change_set": change, "actions": {}, "apply_intent": None}
                self._actual(raw, index)
                reader = HistoryGitReader(self.engine.storage)
                head = reader.pin_head()
                if head is None:
                    raise failure("git", "실제 Git 기준을 확인한 뒤 열 변경을 검토해 주세요.")
                review = {**base, "read_digest": self._read_digest(index), "head_oid": head}
                preview = SheetSchemaReviewPreview.model_validate({**review, "digest": json_digest({"binding": binding(raw), "review": review})})
                now = utc_now()
                view = SheetSchemaReviewView(id=job_id, project_id=self.project_id, storage="local",
                    sheet_id=payload.sheet_id, request_id=payload.request_id, expected_schema_digest=payload.expected_schema_digest,
                    preview_digest=preview.digest, revision=1, status="ready" if base["changed_files"] else "no_change",
                    freshness="current", created_at=now, finished_at=None if base["changed_files"] else now, preview=preview)
                raw["view"] = view.model_dump(mode="json")
                self._fresh(raw)
                reader.check_publication(head)
                self._bounded(view)
            self._write_check(check, write_authorize)
            self.store.capacity_for_ticket(key)
            self.store.write(raw)
            self.store.remember(key, payload.request_id, fingerprint, job_id)
            check()
            return view

    def _decision(self, job_id: str, payload: SheetSchemaReviewDecisionInput, key: str, action: str) -> tuple[dict[str, Any], str, bool]:
        fingerprint = action_fingerprint(action, job_id, payload)
        previous = self.store.replay(key, payload.request_id, fingerprint)
        if previous is not None and previous != job_id:
            raise failure("idempotency_conflict")
        raw = self._reconcile(self.store.read(job_id))
        existing = raw["actions"].get(payload.request_id)
        expected = {"fingerprint": fingerprint, "key_hash": hashlib.sha256(key.encode()).hexdigest()}
        if existing is not None and existing != expected or any(item["key_hash"] == expected["key_hash"]
                and request != payload.request_id for request, item in raw["actions"].items()):
            raise failure("idempotency_conflict", "원래 적용·폐기 요청의 키나 본문을 바꿀 수 없습니다.")
        if payload.expected_preview_digest != raw["view"]["preview_digest"]:
            raise failure("preview_changed", "검토한 열 정의의 버전이 다릅니다.", 412)
        return raw, fingerprint, previous is not None or existing is not None

    def _recover(self, raw: dict[str, Any], read: Authorize, write: Authorize) -> None:
        intent = raw["apply_intent"]
        if intent is None:
            return
        with self._reading(read, allow_recovery=True):
            change, fingerprint = self.engine._payload(raw["change_set"])
            receipt = _readonly_lookup(self.engine.storage, intent["key"], change["request_id"], fingerprint)
            if receipt is None or receipt.get("saved"):
                return
        # Only this exact signed intent can recover its one partial transaction.
        write()
        with self.engine.storage.locked():
            with self._reading(read, allow_recovery=True):
                state = self.engine.storage._load()
                # Other saved operations may stay queued; only this one is unfinished.
                entry = next((item for item in state["pending"] if item["operation_id"] == receipt["operation_id"]), None)
                before, after = sources(raw), sources(raw, "projected")
                changed = {path: data for path, data in after.items() if data != before[path]}
                if (state["problem"] or entry is None or [item for item in state["pending"] if not item["saved"]] != [entry]
                        or entry["request_id"] != change["request_id"] or entry["fingerprint"] != fingerprint
                        or entry["key"] != hashlib.sha256(intent["key"].encode()).hexdigest()
                        or self.engine.storage._decode(entry) != changed
                        or self.engine.storage._git_state() != state["baseline"]
                        or any(self.engine.storage.read_file(path) not in {before[path], after[path]} for path in before)
                        or any(entry["expected"].get(path) != (hashlib.sha256(data).hexdigest() if data is not None else None)
                               for path, data in before.items() if path in changed)):
                    raise failure("recovery_guard", "중단된 원래 적용의 원문·저장 계획을 확인하지 못했습니다.")
            write()
            self.engine.storage.recover(authorize=write)

    def _decide(self, job_id: str, payload: SheetSchemaReviewDecisionInput, key: str, action: str,
                check: Authorize, write: Authorize | None) -> SheetSchemaReviewView:
        if action == "apply":
            with self._reading(check, allow_recovery=True):
                initial = self.store.read(job_id)
                intent = initial["apply_intent"]
                if intent is not None and ((intent["request_id"], intent["key"], intent["fingerprint"]) !=
                        (payload.request_id, key, action_fingerprint("apply", job_id, payload))
                        or payload.expected_preview_digest != initial["view"]["preview_digest"]):
                    raise failure("decision_pending", "중단된 원래 요청의 ID·키·검토 버전을 바꿀 수 없습니다.")
            if intent is not None:
                self._recover(initial, check, lambda: self._write_check(check, write))
        with self._reading(check):
            raw, fingerprint, replay = self._decision(job_id, payload, key, action)
            if replay and raw["view"]["status"] in {"applied", "discarded", "no_change"}:
                return self._current(raw)
        with self.engine.storage.locked():
            with self._reading(check):
                raw, fingerprint, replay = self._decision(job_id, payload, key, action)
                if replay and raw["view"]["status"] in {"applied", "discarded", "no_change"}:
                    return self._current(raw)
                if raw["view"]["status"] not in {"ready", "no_change"}:
                    raise failure("decided", "이미 종료한 검토입니다. 원래 결정 결과를 확인해 주세요.")
                intent = raw["apply_intent"]
                if intent is not None and (action != "apply" or intent["request_id"] != payload.request_id or intent["key"] != key):
                    raise failure("decision_pending", "원래 적용 요청의 결과를 먼저 확인해 주세요.")
                migrate = False
                if action == "apply":
                    index = self._fresh(raw)
                    self._actual(raw, index)
                    if raw["view"]["status"] != "no_change":
                        migrate = True
                        require_current_sources(self.engine.storage, sheet_id=raw["view"]["sheet_id"], sources=sources(raw),
                            expected_head_oid=raw["view"]["preview"]["head_oid"] if intent is None else None)
            self._write_check(check, write)
            self.store.capacity_for_ticket(key)
            if not replay and len(raw["actions"]) >= 32:
                raise failure("capacity", "검토의 결정 요청 한도에 도달했습니다.", 413)
            raw["actions"][payload.request_id] = {"fingerprint": fingerprint, "key_hash": hashlib.sha256(key.encode()).hexdigest()}
            if migrate:
                if raw["apply_intent"] is None:
                    raw["apply_intent"] = {"request_id": payload.request_id, "key": key, "fingerprint": fingerprint}
                    self.store.write(raw)
                authorize = lambda: self._write_check(check, write)
                with self._reading(check):
                    index = self._fresh(raw)
                    self._actual(raw, index)
                def publication() -> None:
                    authorize()
                    with self._reading(check):
                        self._actual(raw, self._fresh(raw))
                    require_current_sources(self.engine.storage, sheet_id=raw["view"]["sheet_id"], sources=sources(raw))
                # An ordinary saved operation: the migration is not committed here.
                result = self.engine.apply(raw["change_set"], idempotency_key=key, mode="change",
                    authorize=publication, publish_authorize=authorize, originals=index)
                raw["view"].update(status="applied", freshness="historical", receipt=self._receipt(result),
                    revision=raw["view"]["revision"] + 1, finished_at=utc_now())
            elif action == "discard":
                raw["view"].update(status="discarded", freshness="historical", revision=raw["view"]["revision"] + 1, finished_at=utc_now())
            self._write_check(check, write)
            self.store.write(raw)
            self.store.remember(key, payload.request_id, fingerprint, job_id)
            check()
            return SheetSchemaReviewView.model_validate(raw["view"])

    def apply(self, job_id: str, payload: SheetSchemaReviewDecisionInput, *, key: str, authorize: Authorize | None = None,
              write_authorize: Authorize | None = None) -> SheetSchemaReviewView:
        return self._decide(job_id, payload, key, "apply", authorize or (lambda: None), write_authorize)

    def discard(self, job_id: str, payload: SheetSchemaReviewDecisionInput, *, key: str, authorize: Authorize | None = None,
                write_authorize: Authorize | None = None) -> SheetSchemaReviewView:
        return self._decide(job_id, payload, key, "discard", authorize or (lambda: None), write_authorize)
