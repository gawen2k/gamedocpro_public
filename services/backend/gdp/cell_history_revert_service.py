"""One deterministic historical cell undo with a durable review and decision.

The inverse is an ordinary saved, uncommitted operation (ADR 0111). The service
never commits: the user commits it, with any other saves, on the 변경 사항 screen.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from functools import wraps
from typing import Any

from gdp.cell_history_revert_checkpoint import readonly_batch, source_files
from gdp.cell_history_revert_contracts import (
    CellHistoryRevertCheckpoint, CellHistoryRevertDecisionInput, CellHistoryRevertEnvelope,
    CellHistoryRevertPrepareInput, CellHistoryRevertUnavailable, CellHistoryRevertView,
)
from gdp.cell_history_revert_logic import (
    CellHistoryRevertUnavailableError, changes_for, envelope_for, materialized,
    prepare_fingerprint, preview_for, verify_current,
)
from gdp.cell_history_revert_store import CellHistoryRevertStore, action_fingerprint
from gdp.contracts import json_digest, require_prefix
from gdp.sheet_history_contracts import SheetHistoryDetail
from gdp.sheet_history_git import SheetHistoryGitReader
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.projects import utc_now
from gdp.decision_contracts import ProposalReceipt


def current_authority(method: Callable[..., Any]) -> Callable[..., Any]:
    """Current permission takes priority over successful views and private errors."""
    @wraps(method)
    def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
        authorize = kwargs.get("authorize")
        if authorize is not None:
            authorize()
        try:
            return method(self, *args, **kwargs)
        finally:
            if authorize is not None:
                authorize()
    return guarded


class CellHistoryRevertService:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine, self.project_id = engine, project_id
        self.store = CellHistoryRevertStore(engine.storage, project_id)

    @staticmethod
    def job_id(project_id: str, request_id: str) -> str:
        return "crevert_" + json_digest({"project_id": project_id, "request_id": request_id})[:32]

    @staticmethod
    def _fixed_sheet(sheet_id: str) -> None:
        try:
            require_prefix(sheet_id, "sheet")
        except ValueError as error:
            raise ProjectError("cell_history_revert_target", "고정 시트 ID를 지정해 주세요.", 422) from error

    @staticmethod
    def _sources(envelope: CellHistoryRevertEnvelope) -> dict[str, bytes]:
        return {envelope.schema_path: envelope.current_schema_source.encode(),
                envelope.shard_path: envelope.current_shard_source.encode()}

    def _index(self) -> Any:
        try:
            return self.engine._index()
        except ProjectError:
            raise
        except (ValueError, TypeError, UnicodeError, RecursionError) as error:
            raise ProjectError("cell_history_revert_invalid_original", "현재 원문 형식을 확인해 주세요. 원본은 변경하지 않았습니다.", 422) from error

    @staticmethod
    def _error(error: ProjectError) -> dict[str, str]:
        return {"code": error.code[:128], "message": error.message[:512]}

    @staticmethod
    def _view(raw: dict[str, Any]) -> CellHistoryRevertView:
        view = CellHistoryRevertView.model_validate(raw["view"])
        if len(view.model_dump_json().encode("utf-8")) > view.limits.max_public_bytes:
            raise ProjectError("cell_history_revert_size", "취소 변경안의 전체 검토 응답이 표시 한도를 넘었습니다.", 413)
        return view

    def _reserve(self, view: CellHistoryRevertView) -> None:
        # Reserve the actual full review through errors and final receipts,
        # including a legacy checkpoint of the earlier flow (the largest stored
        # shape). These conservative values are only sizing inputs,
        # never persisted or presented as actual Git or operation evidence.
        raw = view.model_dump(mode="json")
        checkpoint = CellHistoryRevertCheckpoint(
            initial_head_oid=view.preview.head_oid, commit_oid="f" * 64,
            sheet_id=view.sheet_id, files=source_files(view.sheet_id, {
                view.preview.schema_path: view.preview.current_schema_source.encode(),
                view.preview.shard_path: view.preview.current_shard_source.encode()}),
            verified_at="9999-12-31T23:59:59.999999Z",
        ).model_dump(mode="json")
        examples = [
            raw,
            {**raw, "checkpoint_status": "pending"},
            {**raw, "checkpoint_status": "recorded", "checkpoint": checkpoint, "revision": 1000000},
            {**raw, "status": "conflicted", "freshness": "conflicted", "finished_at": "9999-12-31T23:59:59.999999Z",
             "error": {"code": "e" * 128, "message": "원문은 그대로 보존됩니다." * 50}},
        ]
        for committed in (False, True):
            examples.append({**raw, "status": "applied", "freshness": "historical", "revision": 1000000,
                "finished_at": "9999-12-31T23:59:59.999999Z", "checkpoint_status": "recorded", "checkpoint": checkpoint,
                "receipt": {"operation_id": "op_" + "f" * 36, "generation": 9999999999999999999,
                    "saved": True, "committed": committed, "synced": False, "commit_oid": "f" * 64 if committed else None},
                "error": {"code": "e" * 128, "message": "원문은 그대로 보존됩니다." * 50}})
        for example in examples:
            self._view({"view": example})

    def _verify_history(self, envelope: CellHistoryRevertEnvelope) -> None:
        # Operational signatures authenticate a saved review, but Git remains
        # the authority for the historical value being restored.
        reader = SheetHistoryGitReader(self.engine.storage)
        head = reader.pin_head()
        if head is None:
            raise ProjectError("cell_history_revert_history_changed", "취소할 과거 Git 원문을 확인할 수 없습니다.", 409)
        reader._reachable(envelope.input.head_oid, head)
        actual = reader.detail_sheet(envelope.sheet_id, head, envelope.input.commit_oid,
            parent_oid=envelope.history.parent_oid)
        observed = SheetHistoryDetail.model_validate({**actual, "project_id": self.project_id,
            "head_oid": envelope.input.head_oid})
        if observed != envelope.history:
            raise ProjectError("cell_history_revert_history_changed", "저장된 검토의 과거 값이 실제 Git 원문과 다릅니다.", 409)
        reader.check_publication(head)

    def _actual(self, envelope: CellHistoryRevertEnvelope, *, history_verified: bool = False) -> dict[str, Any]:
        if not history_verified:
            self._verify_history(envelope)
        index = self._index()
        verify_current(envelope, index)
        changes = changes_for(envelope)
        actual = self.engine.preview(changes, originals=index)
        plan, mapping = self.engine._plan(*self.engine._payload(changes), "change", index)
        if mapping or plan.files != materialized(envelope):
            raise ProjectError("cell_history_revert_scope", "실제 변경이 검토한 셀 하나의 원문 범위를 벗어났습니다.", 409)
        preview_for(envelope, actual)
        return actual

    @current_authority
    def prepare(
        self, sheet_id: str, payload: CellHistoryRevertPrepareInput, *, key: str,
        authorize: Callable[[], None] | None = None,
    ) -> CellHistoryRevertView | CellHistoryRevertUnavailable:
        check = authorize or (lambda: None)
        check()
        self._fixed_sheet(sheet_id)
        fingerprint = prepare_fingerprint(self.project_id, sheet_id, payload)
        with readonly_batch(self.engine.storage, allow_recovery=True):
            replay = self.store.replay(key, payload.request_id, fingerprint)
            if replay is not None:
                return self.get(replay, authorize=check)
        reader = SheetHistoryGitReader(self.engine.storage)
        try:
            historical = reader.detail_sheet(sheet_id, payload.head_oid, payload.commit_oid)
            history = SheetHistoryDetail.model_validate({**historical, "project_id": self.project_id})
        except ProjectError as error:
            check()
            if error.code == "history_parent_required":
                reader.check_publication(payload.head_oid)
                check()
                return CellHistoryRevertUnavailable(project_id=self.project_id, sheet_id=sheet_id,
                    row_id=payload.row_id, column_id=payload.column_id, reason="unsupported_commit")
            raise
        with readonly_batch(self.engine.storage):
            replay = self.store.replay(key, payload.request_id, fingerprint)
            if replay is not None:
                return self.get(replay, authorize=check)
            self.store.capacity_for_ticket(key)
            try:
                envelope = envelope_for(self.project_id, sheet_id, payload, history, self._index())
            except CellHistoryRevertUnavailableError as error:
                reader.check_publication(payload.head_oid)
                check()
                return CellHistoryRevertUnavailable(project_id=self.project_id, sheet_id=sheet_id,
                    row_id=payload.row_id, column_id=payload.column_id, reason=error.reason,
                    historical_before=error.historical_before, historical_after=error.historical_after,
                    current_cell=error.current_cell)
            actual = self._actual(envelope, history_verified=True)
            preview = preview_for(envelope, actual)
            view = CellHistoryRevertView(id=self.job_id(self.project_id, payload.request_id), project_id=self.project_id,
                sheet_id=sheet_id, row_id=payload.row_id, column_id=payload.column_id, request_id=payload.request_id,
                preview_digest=preview.digest, revision=1, status="ready", freshness="current", created_at=utc_now(), preview=preview)
            self._reserve(view)
            reader.check_publication(payload.head_oid)
            verify_current(envelope, self._index())
            check()
            raw = {"view": view.model_dump(mode="json"), "envelope": envelope.model_dump(mode="json"),
                "change_set": changes_for(envelope).model_dump(mode="json", exclude_unset=True),
                "engine_preview": actual, "prepared_documents": {path: source.decode() for path, source in materialized(envelope).items()},
                "fingerprint": fingerprint, "key_hash": hashlib.sha256(key.encode()).hexdigest(), "actions": {}, "apply_intent": None}
            self.store.write(raw)
            self.store.remember(key, payload.request_id, fingerprint, view.id)
            check()
            return view

    @staticmethod
    def _receipt(result: dict[str, Any]) -> dict[str, Any]:
        if result.get("saved") is not True:
            raise ProjectError("cell_history_revert_receipt_invalid", "전체 원문 저장이 끝나지 않은 취소 기록입니다.", 409)
        return ProposalReceipt(operation_id=result["operation_id"], generation=result["generation"],
            committed=bool(result.get("committed")), commit_oid=result.get("commit_oid")).model_dump(mode="json")

    def _reconcile(self, raw: dict[str, Any]) -> dict[str, Any]:
        intent = raw["apply_intent"]
        if intent is None:
            return raw
        envelope = CellHistoryRevertEnvelope.model_validate(raw["envelope"])
        changes, fingerprint = self.engine._payload(changes_for(envelope))
        result = self.engine.storage.lookup(intent["key"], changes["request_id"], fingerprint)
        if result is None:
            if raw["view"]["status"] == "applied":
                raise ProjectError("cell_history_revert_receipt_missing", "기록된 취소 변경의 실제 저장 영수증을 확인할 수 없습니다.", 409)
            return raw
        if not result.get("saved"):
            if raw["view"]["status"] == "applied":
                raise ProjectError("cell_history_revert_receipt_invalid", "실제 원문 발행 완료가 확인되지 않은 취소 기록입니다.", 409)
            error = {"code": "cell_history_revert_recovery_required", "message": "취소 원문 저장이 중단됐습니다. 원래 적용 요청으로 상태를 확인해 주세요."}
            if raw["view"]["error"] != error:
                raw["view"].update(error=error, revision=raw["view"]["revision"] + 1)
                self.store.write(raw)
            return raw
        expected = {path: source.encode() for path, source in raw["prepared_documents"].items()}
        if result.get("committed"):
            # The user may commit the inverse together with other saves; the
            # commit then names every path it recorded.
            if envelope.shard_path not in (result.get("changed_paths") or []):
                raise ProjectError("cell_history_revert_receipt_invalid", "취소 저장을 기록한 커밋에 검토한 shard가 없습니다.", 409)
        else:
            if result.get("changed_paths") != [envelope.shard_path]:
                raise ProjectError("cell_history_revert_receipt_invalid", "취소 저장 영수증의 대상이 검토한 shard와 다릅니다.", 409)
            entry = next((entry for entry in self.engine.storage._load()["pending"] if entry["operation_id"] == result["operation_id"]), None)
            if entry is None or self.engine.storage._decode(entry) != expected:
                raise ProjectError("cell_history_revert_receipt_invalid", "취소 대기 snapshot이 검토한 원문과 다릅니다.", 409)
            if entry["expected"].get(envelope.shard_path) != envelope.shard_source_digest:
                raise ProjectError("cell_history_revert_receipt_invalid", "취소 snapshot의 이전 원문 증거가 다릅니다.", 409)
        receipt = self._receipt(result)
        if raw["view"]["status"] != "applied" or raw["view"]["receipt"] != receipt:
            raw["view"].update(status="applied", freshness="historical", receipt=receipt,
                revision=raw["view"]["revision"] + 1, finished_at=raw["view"]["finished_at"] or utc_now(),
                error=None)
            self.store.write(raw)
        return raw

    def _recover_pending(self, raw: dict[str, Any], check: Callable[[], None]) -> bool:
        intent = raw["apply_intent"]
        if intent is None:
            return False
        envelope = CellHistoryRevertEnvelope.model_validate(raw["envelope"])
        change_set, fingerprint = self.engine._payload(changes_for(envelope))
        with readonly_batch(self.engine.storage, allow_recovery=True):
            receipt = self.engine.storage.lookup(intent["key"], change_set["request_id"], fingerprint)
            if receipt is None or receipt.get("saved"):
                return False
            state = self.engine.storage._load()
            pending = state["pending"]
            expected = {path: source.encode() for path, source in raw["prepared_documents"].items()}
            # An interrupted save is always the last queued operation. Earlier
            # saved operations (for example unrelated user edits) stay queued.
            if (state["problem"] is not None or not pending
                    or any(not entry["saved"] for entry in pending[:-1])
                    or pending[-1]["operation_id"] != receipt["operation_id"]
                    or pending[-1]["request_id"] != change_set["request_id"]
                    or pending[-1]["key"] != hashlib.sha256(intent["key"].encode()).hexdigest()
                    or pending[-1]["fingerprint"] != fingerprint
                    or pending[-1]["expected"].get(envelope.shard_path) != envelope.shard_source_digest
                    or self.engine.storage._decode(pending[-1]) != expected
                    or self.engine.storage._git_state() != state["baseline"]):
                raise ProjectError("cell_history_revert_recovery_guard", "원래 취소 요청의 정확한 저장 복구 상태를 확인할 수 없습니다.", 409)
            current = self.engine.storage.read_file(envelope.shard_path)
            if (current not in {envelope.current_shard_source.encode(), expected[envelope.shard_path]}
                    or self.engine.storage.read_file(envelope.schema_path) != envelope.current_schema_source.encode()):
                raise ProjectError("cell_history_revert_recovery_guard", "중단된 취소 이후 원문이 바뀌었습니다. 추가로 덮어쓰지 않았습니다.", 409)
        check()
        self.engine.storage.recover(authorize=check)
        check()
        return True

    @current_authority
    def get(self, job_id: str, *, authorize: Callable[[], None] | None = None) -> CellHistoryRevertView:
        check = authorize or (lambda: None)
        check()
        with readonly_batch(self.engine.storage, allow_recovery=True):
            raw = self._reconcile(self.store.read(job_id))
            self._verify_history(CellHistoryRevertEnvelope.model_validate(raw["envelope"]))
            if raw["view"]["status"] == "ready" and raw["apply_intent"] is None:
                try:
                    with readonly_batch(self.engine.storage):
                        envelope = CellHistoryRevertEnvelope.model_validate(raw["envelope"])
                        SheetHistoryGitReader(self.engine.storage).pin_head(envelope.input.head_oid)
                        if preview_for(envelope, self._actual(envelope)) != self._view(raw).preview:
                            raise ProjectError("cell_history_revert_preview_conflict", "검토 이후 변경안 원문이 바뀌었습니다.", 412)
                except ProjectError as error:
                    if error.code == "cell_history_revert_history_changed" or error.status not in {404, 409, 412, 422}:
                        raise
                    raw["view"].update(status="conflicted", freshness="conflicted", error=self._error(error),
                        finished_at=utc_now(), revision=raw["view"]["revision"] + 1)
                    self.store.write(raw)
            elif raw["view"]["status"] == "ready" and raw["apply_intent"] is not None:
                # A save may have completed immediately before an ACK failed.
                # GET recognizes receipts; it never finishes a write.
                raw["view"]["freshness"] = "historical"
            value = self._view(raw)
            check()
            return value

    @current_authority
    def by_request(self, sheet_id: str, request_id: str, *, authorize: Callable[[], None] | None = None) -> CellHistoryRevertView:
        check = authorize or (lambda: None)
        check()
        self._fixed_sheet(sheet_id)
        try:
            require_prefix(request_id, "req")
        except ValueError as error:
            raise ProjectError("cell_history_revert_request", "원래 준비 요청 ID를 지정해 주세요.", 422) from error
        with readonly_batch(self.engine.storage, allow_recovery=True):
            job_id = self.job_id(self.project_id, request_id)
            raw = self.store.read(job_id)
            if raw["view"]["sheet_id"] != sheet_id or raw["view"]["request_id"] != request_id:
                raise ProjectError("cell_history_revert_missing", "현재 시트의 원래 취소 준비 요청을 찾을 수 없습니다.", 404)
            return self.get(job_id, authorize=check)

    def _decision(self, job_id: str, payload: CellHistoryRevertDecisionInput, key: str,
                  action: str, check: Callable[[], None]) -> tuple[dict[str, Any], str, bool]:
        fingerprint = action_fingerprint(action, job_id, payload)
        replay = self.store.replay(key, payload.request_id, fingerprint)
        raw = self._reconcile(self.store.read(job_id))
        if replay is not None and replay != job_id:
            raise ProjectError("cell_history_revert_invalid", "결정 요청과 취소 변경안의 연결이 다릅니다.", 409)
        linked = raw["actions"].get(payload.request_id) == {
            "fingerprint": fingerprint, "key_hash": hashlib.sha256(key.encode()).hexdigest(),
        }
        if replay is not None or linked:
            self.store.remember(key, payload.request_id, fingerprint, job_id)
            return raw, fingerprint, True
        if payload.expected_preview_digest != raw["view"]["preview_digest"]:
            raise ProjectError("cell_history_revert_preview_conflict", "검토한 취소 변경안 버전이 다릅니다.", 412)
        if raw["view"]["status"] != "ready":
            raise ProjectError("cell_history_revert_decided", "이미 종료된 취소 변경안입니다.", 409)
        if raw["apply_intent"] is not None:
            raise ProjectError("cell_history_revert_decision_pending", "최초 적용 요청의 실제 상태를 먼저 확인해 주세요.", 409)
        self.store.capacity_for_ticket(key)
        if len(raw["actions"]) >= 32:
            raise ProjectError("cell_history_revert_request_limit", "이 취소 변경안의 결정 요청 수가 한도에 도달했습니다.", 413)
        check()
        raw["actions"][payload.request_id] = {"fingerprint": fingerprint, "key_hash": hashlib.sha256(key.encode()).hexdigest()}
        return raw, fingerprint, False

    @current_authority
    def apply(self, job_id: str, payload: CellHistoryRevertDecisionInput, *, key: str,
              authorize: Callable[[], None] | None = None) -> CellHistoryRevertView:
        check = authorize or (lambda: None)
        check()
        with self.engine.storage.locked():
            with readonly_batch(self.engine.storage, allow_recovery=True):
                raw, fingerprint, replay = self._decision(job_id, payload, key, "apply", check)
            if raw["view"]["status"] == "discarded" or raw["view"]["status"] == "conflicted":
                if replay:
                    return self.get(job_id, authorize=check)
                raise ProjectError("cell_history_revert_decided", "이미 종료된 취소 변경안입니다.", 409)
            envelope = CellHistoryRevertEnvelope.model_validate(raw["envelope"])
            self._verify_history(envelope)
            if self._recover_pending(raw, check):
                with readonly_batch(self.engine.storage, allow_recovery=True):
                    raw = self._reconcile(raw)
            if raw["view"]["status"] != "applied":
                if raw["apply_intent"] is None:
                    with readonly_batch(self.engine.storage):
                        SheetHistoryGitReader(self.engine.storage).pin_head(envelope.input.head_oid)
                        actual = self._actual(envelope)
                        if preview_for(envelope, actual) != self._view(raw).preview:
                            raise ProjectError("cell_history_revert_preview_conflict", "검토 이후 취소 대상 원문이 바뀌었습니다.", 412)
                    raw["apply_intent"] = {"request_id": payload.request_id, "key": key, "fingerprint": fingerprint}
                    check()
                    self.store.write(raw)
                intent = raw["apply_intent"]
                if intent["request_id"] != payload.request_id or intent["key"] != key or intent["fingerprint"] != fingerprint:
                    raise ProjectError("cell_history_revert_decision_pending", "최초 적용 요청의 응답을 먼저 확인해 주세요.", 409)
                if raw["view"]["checkpoint_status"] == "pending" and raw["view"]["checkpoint"] is None:
                    raw["view"]["checkpoint_status"] = "not_started"  # legacy intent; no checkpoint is recorded now
                # The current saved schema/shard (committed or not) must still be
                # the reviewed source; the engine's expected digests bind the save.
                with readonly_batch(self.engine.storage):
                    self._actual(envelope)

                def publication() -> None:
                    check()
                    with readonly_batch(self.engine.storage):
                        verify_current(envelope, self._index())

                result = self.engine.apply(changes_for(envelope), idempotency_key=key,
                    authorize=publication, publish_authorize=check)
                raw["view"].update(status="applied", freshness="historical", receipt=self._receipt(result),
                    finished_at=utc_now(), error=None, revision=raw["view"]["revision"] + 1)
                self.store.write(raw)
            self.store.remember(key, payload.request_id, fingerprint, job_id)
            check()
            return self._view(raw)

    @current_authority
    def discard(self, job_id: str, payload: CellHistoryRevertDecisionInput, *, key: str,
                authorize: Callable[[], None] | None = None) -> CellHistoryRevertView:
        check = authorize or (lambda: None)
        check()
        with readonly_batch(self.engine.storage, allow_recovery=True):
            raw, _, replay = self._decision(job_id, payload, key, "discard", check)
            if replay:
                return self.get(job_id, authorize=check)
            if raw["apply_intent"] is not None:
                raise ProjectError("cell_history_revert_decision_pending", "최초 적용 요청의 실제 상태를 먼저 확인해 주세요.", 409)
            raw["view"].update(status="discarded", freshness="historical", finished_at=utc_now(),
                revision=raw["view"]["revision"] + 1, error=None)
            check()
            self.store.write(raw)
            self.store.remember(key, payload.request_id, action_fingerprint("discard", job_id, payload), job_id)
            check()
            return self._view(raw)
