"""Authenticated project/scope-bound reviews and exact durable action claims."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from gdp.blob_files import regular_file
from gdp.contracts import ChangeSet, json_digest
from gdp.project_config import ProjectError, safe_path
from gdp.question_store import QuestionStore
from gdp.sheet_codec import parse_rows, parse_schema, pretty_json
from gdp.sheet_import_checkpoint import source_files, validate_checkpoint_plan
from gdp.sheet_import_contracts import MAX_RECORD_BYTES, MAX_TOTAL_RECORD_BYTES, SheetImportDecisionInput, SheetImportPrepareInput, SheetImportView
from gdp.sheet_import_logic import build_plan, prepare_fingerprint
from gdp.sheet_import_codec import parse_source
from gdp.sheet_import_source import SheetImportSourceStore
from gdp.storage import WorkspaceStorage
from gdp.project_backup_evidence import evidence_scope
from gdp.import_evidence import write_signed_import

_ID = re.compile(r"simport_[a-f0-9]{32}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")
MAX_JOBS = 32


def action_fingerprint(action: str, job_id: str, payload: SheetImportDecisionInput) -> str:
    return json_digest({"action": action, "job_id": job_id, "input": payload.model_dump(mode="json")})


def sources(raw: dict[str, Any], key: str = "originals") -> dict[str, bytes | None]:
    return {path: text.encode("utf-8") if text is not None else None for path, text in raw[key].items()}


def binding(raw: dict[str, Any]) -> dict[str, Any]:
    return {"fingerprint": raw["fingerprint"], "scope": raw["scope"], "issued": raw["issued"],
        "originals": {path: hashlib.sha256(value).hexdigest() if value is not None else None for path, value in sources(raw).items()},
        "projected": {path: hashlib.sha256(value).hexdigest() if value is not None else None for path, value in sources(raw, "projected").items()},
        "changes": raw["change_set"]}


class SheetImportStore(QuestionStore):
    def __init__(self, storage: WorkspaceStorage, project_id: str) -> None:
        self.storage, self.project_id = storage, project_id
        self.root = safe_path(storage.state / "sheet-imports")
        self.scope = evidence_scope(storage)

    def _key_path(self) -> Path:
        return safe_path(self.storage.state / "sheet-import.key")

    def _write(self, path: Path, data: dict[str, Any], limit: int) -> None:
        write_signed_import(self, path, data, limit)

    def path(self, job_id: str) -> Path:
        if not _ID.fullmatch(job_id):
            raise ProjectError("sheet_import_missing", "현재 프로젝트의 가져오기 검토를 찾을 수 없습니다.", 404)
        return safe_path(self.root / (job_id + ".json"))

    def job_ids(self) -> list[str]:
        if not self.root.exists():
            return []
        result = []
        for path in self.root.iterdir():
            if _ID.fullmatch(path.stem) and path.suffix == ".json":
                with regular_file(safe_path(path), private=True):
                    pass
                result.append(path.stem)
                if len(result) > MAX_JOBS:
                    raise ProjectError("sheet_import_capacity", "가져오기 검토 보관 한도를 넘었습니다.", 413)
        return sorted(result)

    def read(self, job_id: str) -> dict[str, Any]:
        path = self.path(job_id)
        if not path.exists():
            raise ProjectError("sheet_import_missing", "현재 프로젝트의 가져오기 검토를 찾을 수 없습니다.", 404)
        try:
            raw = self._read(path, MAX_RECORD_BYTES)
            if set(raw) != {"format_version", "project_id", "scope", "view", "input", "fingerprint", "key_hash", "issued",
                            "originals", "projected", "change_set", "actions", "apply_intent"} or raw["scope"] != self.scope:
                raise ValueError("review scope")
            view = SheetImportView.model_validate(raw["view"])
            payload = SheetImportPrepareInput.model_validate(raw["input"])
            if (view.project_id != self.project_id or view.id != job_id or view.request_id != payload.request_id
                    or view.source_id != payload.source_id or view.source_sha256 != payload.expected_source_sha256
                    or view.mode != payload.mode or raw["fingerprint"] != prepare_fingerprint(self.project_id, payload)
                    or job_id != "simport_" + json_digest({"project_id": self.project_id, "request_id": payload.request_id})[:32]
                    or not _HASH.fullmatch(raw["key_hash"])):
                raise ValueError("review identity")
            if raw["change_set"] is not None:
                ChangeSet.model_validate(raw["change_set"])
                if raw["change_set"]["request_id"] != payload.request_id:
                    raise ValueError("mutation request identity")
            if raw["originals"]:
                source_files(view.sheet_id, sources(raw))
                source_files(view.sheet_id, sources(raw, "projected"))
                if set(raw["originals"]) != set(raw["projected"]):
                    raise ValueError("complete path union")
            review = view.preview.model_dump(mode="json")
            review.pop("digest")
            if view.preview_digest != json_digest({"binding": binding(raw), "review": review}):
                raise ValueError("review projection digest")
            content, source = SheetImportSourceStore(self.storage, self.project_id).read(view.source_id)
            if source.sha256 != view.source_sha256 or source.kind != view.source_kind:
                raise ValueError("immutable source identity")
            if not view.preview.counts.error_count:
                selected = sources(raw)
                schema_path = f"sheets/{view.sheet_id}/schema.json"
                schema = parse_schema(selected[schema_path]) if selected.get(schema_path) is not None else None
                rows = {}
                if schema is not None:
                    for path, content_raw in selected.items():
                        if path != schema_path and content_raw is not None:
                            rows.update(parse_rows(content_raw, schema.schema, path.rsplit("/", 1)[1][:-6]))
                original_index = SimpleNamespace(schemas={view.sheet_id: schema} if schema is not None else {},
                    rows={view.sheet_id: rows}, resources={})
                parsed = parse_source(content, source.kind, payload.has_header, project_id=self.project_id)
                # Cross-project reference existence is revalidated by the common
                # engine at publication; this pure check proves values/ID/mapping.
                rebuilt = build_plan(payload, parsed, original_index, raw["issued"], request_id=payload.request_id,
                                     validate_references=False)
                if (rebuilt.changes != raw["change_set"] or rebuilt.sheet_id != view.sheet_id
                        or rebuilt.preview(binding(raw), view.preview.read_digest, view.preview.head_oid) != view.preview):
                    raise ValueError("source/mapping projection")
            if not isinstance(raw["actions"], dict) or len(raw["actions"]) > 32:
                raise ValueError("action capacity")
            for request_id, action in raw["actions"].items():
                decision = SheetImportDecisionInput(request_id=request_id, expected_preview_digest=view.preview_digest)
                if (set(action) != {"fingerprint", "key_hash"} or not _HASH.fullmatch(action["key_hash"])
                        or action["fingerprint"] not in {action_fingerprint(a, job_id, decision) for a in ("apply", "discard")}):
                    raise ValueError("action identity")
            intent = raw["apply_intent"]
            if intent is not None:
                # Records written before ADR 0111 also carry their Git checkpoint plan.
                if set(intent) not in ({"request_id", "key", "fingerprint"},
                                       {"request_id", "key", "fingerprint", "checkpoint_plan"}):
                    raise ValueError("intent shape")
                decision = SheetImportDecisionInput(request_id=intent["request_id"], expected_preview_digest=view.preview_digest)
                if (not isinstance(intent["key"], str) or not 1 <= len(intent["key"]) <= 200
                        or intent["fingerprint"] != action_fingerprint("apply", job_id, decision)
                        or raw["actions"].get(intent["request_id"]) != {"fingerprint": intent["fingerprint"],
                            "key_hash": hashlib.sha256(intent["key"].encode()).hexdigest()}):
                    raise ValueError("intent identity")
                if "checkpoint_plan" in intent:
                    validate_checkpoint_plan(intent["checkpoint_plan"], expected_head_oid=view.preview.head_oid,
                                             sheet_id=view.sheet_id, sources=sources(raw))
                elif view.checkpoint is not None or view.checkpoint_status != "not_started":
                    raise ValueError("a legacy checkpoint requires its durable plan")
                if view.checkpoint is not None and (
                        view.checkpoint.initial_head_oid != view.preview.head_oid
                        or view.checkpoint.initial_head_oid != intent["checkpoint_plan"]["initial_head_oid"]
                        or view.checkpoint.sheet_id != view.sheet_id
                        or [entry.model_dump(mode="json") for entry in view.checkpoint.files] != intent["checkpoint_plan"]["files"]
                        or intent["checkpoint_plan"]["files"] != source_files(view.sheet_id, sources(raw))):
                    raise ValueError("public checkpoint differs from the durable original plan")
            if (view.checkpoint_status != "not_started" or view.status == "applied") and intent is None:
                raise ValueError("missing intent")
            return raw
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
            raise ProjectError("sheet_import_invalid", "가져오기 검토·원문·결정 연결을 확인할 수 없습니다.", 409) from error

    def prepare_fingerprint(self, payload: SheetImportPrepareInput) -> str:
        return prepare_fingerprint(self.project_id, payload)

    def write(self, raw: dict[str, Any]) -> None:
        path = self.path(raw["view"]["id"])
        ids = self.job_ids()
        size = len(pretty_json(raw)) + 256
        total = sum(self.path(item).stat().st_size for item in ids if item != path.stem)
        if size > MAX_RECORD_BYTES or total + size > MAX_TOTAL_RECORD_BYTES or path.stem not in ids and len(ids) >= MAX_JOBS:
            raise ProjectError("sheet_import_capacity", "가져오기 검토 보관 크기·개수 한도에 도달했습니다. 업로드 원본은 보존됩니다.", 413)
        self._write(path, raw, MAX_RECORD_BYTES)

    def replay(self, key: str, request_id: str, fingerprint: str) -> str | None:
        job_id = super().replay(key, request_id, fingerprint)
        if job_id is not None:
            raw = self.read(job_id)
            claim = raw["key_hash"] if raw["view"]["request_id"] == request_id else raw["actions"].get(request_id, {}).get("key_hash")
            if claim != hashlib.sha256(key.encode()).hexdigest():
                raise ProjectError("idempotency_conflict", "원래 요청은 같은 키와 입력으로만 다시 확인해 주세요.", 409)
        return job_id

    def remember(self, key: str, request_id: str, fingerprint: str, job_id: str) -> None:
        # Every caller records this acknowledgement after its signed job/action.
        # A ledger byte-limit failure cannot prove that publication did not occur.
        try:
            super().remember(key, request_id, fingerprint, job_id)
        except ProjectError as error:
            if error.status in {413, 422}:
                raise ProjectError("sheet_import_ack_pending", "검토·결정 기록의 응답을 확인하지 못했습니다. 원래 요청을 조회해 주세요.", 503) from error
            raise
