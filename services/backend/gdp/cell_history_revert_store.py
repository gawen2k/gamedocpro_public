"""Project-private, signed operational undo reviews and exact request claims."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from gdp.blob_files import regular_file
from gdp.cell_history_revert_checkpoint import validate_checkpoint_plan
from gdp.cell_history_revert_contracts import (
    MAX_RECORD_BYTES, MAX_TOTAL_RECORD_BYTES,
    CellHistoryRevertDecisionInput, CellHistoryRevertEnvelope, CellHistoryRevertView,
)
from gdp.cell_history_revert_logic import changes_for, materialized, prepare_fingerprint, preview_for
from gdp.contracts import json_digest
from gdp.project_config import ProjectError, safe_path
from gdp.question_store import MAX_ACTIONS, MAX_TICKETS, QuestionStore
from gdp.sheet_codec import pretty_json
from gdp.storage import WorkspaceStorage

_ID = re.compile(r"crevert_[a-f0-9]{32}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")
MAX_JOBS = 32


def action_fingerprint(action: str, job_id: str, payload: CellHistoryRevertDecisionInput) -> str:
    if action not in {"apply", "discard"}:
        raise ProjectError("cell_history_revert_action", "지원하는 취소 변경안 결정이 아닙니다.", 422)
    return json_digest({"action": action, "job_id": job_id, "input": payload.model_dump(mode="json")})


class CellHistoryRevertStore(QuestionStore):
    def __init__(self, storage: WorkspaceStorage, project_id: str) -> None:
        self.storage, self.project_id = storage, project_id
        self.root = safe_path(storage.state / "cell-history-reverts")

    def _key_path(self) -> Path:
        return safe_path(self.storage.state / "cell-history-revert.key")

    def path(self, job_id: str) -> Path:
        if not _ID.fullmatch(job_id):
            raise ProjectError("cell_history_revert_missing", "현재 프로젝트의 셀 취소 변경안을 찾을 수 없습니다.", 404)
        return safe_path(self.root / f"{job_id}.json")

    def job_ids(self) -> list[str]:
        if not self.root.exists():
            return []
        self.directory()
        ids: list[str] = []
        for path in self.root.iterdir():
            if path.name.endswith(".json") and _ID.fullmatch(path.stem):
                with regular_file(safe_path(path), private=True):
                    pass
                ids.append(path.stem)
                if len(ids) > MAX_JOBS:
                    raise ProjectError("cell_history_revert_capacity", "취소 변경안의 보관 수가 한도를 넘었습니다.", 413)
        return sorted(ids)

    def ledger(self) -> dict[str, Any]:
        ledger = super().ledger()
        try:
            if set(ledger) - {"format_version", "project_id", "entries"} or not isinstance(ledger["entries"], dict):
                raise ValueError("undo request ledger shape")
            if len(ledger["entries"]) > MAX_TICKETS:
                raise ValueError("undo request ledger capacity")
            for key, value in ledger["entries"].items():
                if (not isinstance(key, str) or not _HASH.fullmatch(key) or not isinstance(value, dict)
                        or set(value) != {"request_id", "fingerprint", "job_id"}
                        or not isinstance(value["fingerprint"], str) or not _HASH.fullmatch(value["fingerprint"])
                        or not isinstance(value["job_id"], str) or not _ID.fullmatch(value["job_id"])):
                    raise ValueError("undo request ticket")
                CellHistoryRevertDecisionInput(request_id=value["request_id"], expected_preview_digest=value["fingerprint"])
        except (KeyError, TypeError, ValueError, ValidationError) as error:
            raise ProjectError("cell_history_revert_invalid", "취소 변경안의 요청 연결을 확인할 수 없습니다.", 409) from error
        return ledger

    def read(self, job_id: str) -> dict[str, Any]:
        path = self.path(job_id)
        if not path.exists():
            raise ProjectError("cell_history_revert_missing", "현재 프로젝트의 셀 취소 변경안을 찾을 수 없습니다.", 404)
        raw = self._read(path, MAX_RECORD_BYTES)
        try:
            if set(raw) != {"format_version", "project_id", "view", "envelope", "change_set", "engine_preview",
                            "prepared_documents", "fingerprint", "key_hash", "actions", "apply_intent"}:
                raise ValueError("closed undo record shape")
            view = CellHistoryRevertView.model_validate(raw["view"])
            envelope = CellHistoryRevertEnvelope.model_validate(raw["envelope"])
            if (view.id != job_id or view.project_id != self.project_id or envelope.project_id != self.project_id
                    or view.sheet_id != envelope.sheet_id or view.row_id != envelope.input.row_id
                    or view.column_id != envelope.input.column_id
                    or view.request_id != envelope.input.request_id
                    or job_id != "crevert_" + json_digest({"project_id": self.project_id, "request_id": envelope.input.request_id})[:32]):
                raise ValueError("undo original identity")
            expected = prepare_fingerprint(self.project_id, envelope.sheet_id, envelope.input)
            if raw["fingerprint"] != expected or not isinstance(raw["key_hash"], str) or not _HASH.fullmatch(raw["key_hash"]):
                raise ValueError("undo original request identity")
            changes = changes_for(envelope)
            if changes.model_dump(mode="json", exclude_unset=True) != raw["change_set"]:
                raise ValueError("undo changed server-owned mutation")
            prepared = materialized(envelope)
            if (not isinstance(raw["prepared_documents"], dict)
                    or any(not isinstance(value, str) for value in raw["prepared_documents"].values())
                    or {path: value.encode() for path, value in raw["prepared_documents"].items()} != prepared):
                raise ValueError("undo changed original outside selected cell")
            preview = preview_for(envelope, raw["engine_preview"])
            if preview != view.preview or preview.digest != view.preview_digest:
                raise ValueError("undo view differs from the actual mutation preview")
            actions = raw["actions"]
            if not isinstance(actions, dict) or len(actions) > MAX_ACTIONS:
                raise ValueError("undo action capacity")
            for request_id, action in actions.items():
                payload = CellHistoryRevertDecisionInput(request_id=request_id, expected_preview_digest=view.preview_digest)
                if (not isinstance(action, dict) or set(action) != {"fingerprint", "key_hash"}
                        or not isinstance(action["key_hash"], str) or not _HASH.fullmatch(action["key_hash"])
                        or action["fingerprint"] not in {
                            action_fingerprint("apply", job_id, payload), action_fingerprint("discard", job_id, payload),
                        }):
                    raise ValueError("undo action identity")
            intent = raw["apply_intent"]
            if intent is not None:
                # New intents carry no checkpoint plan (ADR 0111); intents stored by
                # the earlier checkpoint flow keep their validated plan.
                if (not isinstance(intent, dict)
                        or set(intent) not in ({"request_id", "key", "fingerprint"},
                                               {"request_id", "key", "fingerprint", "checkpoint_plan"})
                        or not isinstance(intent["key"], str) or not 1 <= len(intent["key"]) <= 200
                        or any(value in intent["key"] for value in ("\0", "\r", "\n"))):
                    raise ValueError("undo durable intent shape")
                if "checkpoint_plan" in intent:
                    if not isinstance(intent["checkpoint_plan"], dict):
                        raise ValueError("legacy checkpoint plan shape")
                    validate_checkpoint_plan(intent["checkpoint_plan"], expected_head_oid=envelope.input.head_oid,
                        sheet_id=envelope.sheet_id, sources={envelope.schema_path: envelope.current_schema_source.encode(),
                            envelope.shard_path: envelope.current_shard_source.encode()})
                payload = CellHistoryRevertDecisionInput(request_id=intent["request_id"], expected_preview_digest=view.preview_digest)
                if (intent["fingerprint"] != action_fingerprint("apply", job_id, payload)
                        or actions.get(intent["request_id"]) != {"fingerprint": intent["fingerprint"],
                            "key_hash": hashlib.sha256(intent["key"].encode()).hexdigest()}):
                    raise ValueError("undo durable intent identity")
            if (view.checkpoint_status != "not_started" or view.status == "applied") and intent is None:
                raise ValueError("undo checkpoint or receipt without durable apply intent")
            if view.status == "discarded" and (intent is not None or not any(
                action["fingerprint"] == action_fingerprint("discard", job_id,
                    CellHistoryRevertDecisionInput(request_id=request_id, expected_preview_digest=view.preview_digest))
                for request_id, action in actions.items()
            )):
                raise ValueError("undo discarded state without its exact decision")
        except ProjectError:
            raise
        except (KeyError, TypeError, ValueError, ValidationError, AttributeError, RecursionError) as error:
            raise ProjectError("cell_history_revert_invalid", "취소 변경안의 원문·검토·결정 연결이 손상되었습니다.", 409) from error
        return raw

    def write(self, raw: dict[str, Any]) -> None:
        path = self.path(raw["view"]["id"])
        ids = self.job_ids()
        size = len(pretty_json({**raw, "format_version": 1, "project_id": self.project_id, "signature": "0" * 64}))
        if size > MAX_RECORD_BYTES or path.stem not in ids and len(ids) >= MAX_JOBS:
            raise ProjectError("cell_history_revert_capacity", "셀 취소 검토 상태의 보관 크기·개수 한도에 도달했습니다.", 413)
        total = sum(self.path(item).stat().st_size for item in ids if item != path.stem)
        if total + size > MAX_TOTAL_RECORD_BYTES:
            raise ProjectError("cell_history_revert_capacity", "셀 취소 상태의 전체 보관 크기 한도에 도달했습니다.", 413)
        self._write(path, raw, MAX_RECORD_BYTES)

    def replay(self, key: str, request_id: str, fingerprint: str) -> str | None:
        job_id = super().replay(key, request_id, fingerprint)
        if job_id is None:
            return None
        raw = self.read(job_id)
        claim = raw["key_hash"] if raw["view"]["request_id"] == request_id else raw["actions"].get(request_id, {}).get("key_hash")
        if claim != hashlib.sha256(key.encode()).hexdigest():
            raise ProjectError("idempotency_conflict", "원래 셀 취소 요청은 같은 Idempotency-Key로만 다시 확인해 주세요.", 409)
        return job_id
