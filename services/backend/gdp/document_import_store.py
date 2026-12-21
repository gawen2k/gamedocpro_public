"""Signed scope-bound Markdown reviews and exact durable request claims."""
from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path
from typing import Any

from gdp.blob_files import regular_file
from gdp.contracts import json_digest
from gdp.document_import_checkpoint import validate_checkpoint_plan
from gdp.document_import_contracts import MAX_RECORD_BYTES, MAX_TOTAL_RECORD_BYTES, DocumentImportDecisionInput, DocumentImportPrepareInput, DocumentImportView
from gdp.document_import_logic import prepare_fingerprint, project_source
from gdp.document_import_source import DocumentImportSourceStore
from gdp.project_config import ProjectError, safe_path
from gdp.question_store import QuestionStore
from gdp.sheet_codec import pretty_json
from gdp.storage import WorkspaceStorage
from gdp.project_backup_evidence import evidence_scope
from gdp.import_evidence import write_signed_import

_ID = re.compile(r"dimport_[a-f0-9]{32}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")


def action_fingerprint(action: str, job_id: str, payload: DocumentImportDecisionInput) -> str:
    return json_digest({"action": action, "job_id": job_id, "input": payload.model_dump(mode="json")})


def sources(raw: dict[str, Any], key: str = "originals") -> dict[str, bytes | None]:
    result = {}
    for path,value in raw[key].items():
        if value is None:
            result[path] = None
            continue
        if not isinstance(value,str) or len(value)>11184812:
            raise ValueError("encoded original limit")
        decoded = base64.b64decode(value,validate=True)
        if len(decoded)>8388608 or base64.b64encode(decoded).decode("ascii")!=value:
            raise ValueError("canonical original encoding")
        result[path] = decoded
    return result


def binding(raw: dict[str, Any]) -> dict[str, Any]:
    return {"fingerprint": raw["fingerprint"], "scope": raw["scope"], "issued_id": raw["issued_id"],
        "originals": {path: hashlib.sha256(value).hexdigest() if value is not None else None for path, value in sources(raw).items()},
        "projected": {path: hashlib.sha256(value).hexdigest() if value is not None else None for path, value in sources(raw,"projected").items()},
        "mutation": raw["mutation"]}


class DocumentImportStore(QuestionStore):
    def __init__(self, storage: WorkspaceStorage, project_id: str) -> None:
        self.storage, self.project_id = storage, project_id
        self.root = safe_path(storage.state / "document-imports")
        self.scope = evidence_scope(storage)

    def _key_path(self) -> Path:
        return safe_path(self.storage.state / "document-import.key")

    def _write(self, path: Path, data: dict[str, Any], limit: int) -> None:
        write_signed_import(self, path, data, limit)

    def path(self, job_id: str) -> Path:
        if not _ID.fullmatch(job_id):
            raise ProjectError("document_import_missing", "현재 프로젝트의 문서 가져오기 검토를 찾을 수 없습니다.", 404)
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
                if len(result) > 32:
                    raise ProjectError("document_import_capacity", "문서 가져오기 보관 한도를 넘었습니다.", 413)
        return sorted(result)

    def read(self, job_id: str) -> dict[str, Any]:
        path = self.path(job_id)
        if not path.exists():
            raise ProjectError("document_import_missing", "현재 프로젝트의 문서 가져오기 검토를 찾을 수 없습니다.", 404)
        try:
            raw = self._read(path, MAX_RECORD_BYTES)
            if set(raw) != {"format_version", "project_id", "scope", "view", "input", "fingerprint", "key_hash", "issued_id",
                            "originals", "projected", "mutation", "actions", "apply_intent"} or raw["scope"] != self.scope:
                raise ValueError("review scope")
            view = DocumentImportView.model_validate(raw["view"])
            payload = DocumentImportPrepareInput.model_validate(raw["input"])
            if (view.project_id != self.project_id or view.id != job_id or view.request_id != payload.request_id
                    or view.source_id != payload.source_id or view.source_sha256 != payload.expected_source_sha256
                    or view.mode != payload.mode or raw["fingerprint"] != prepare_fingerprint(self.project_id, payload)
                    or job_id != "dimport_" + json_digest({"project_id": self.project_id, "request_id": payload.request_id})[:32]
                    or not _HASH.fullmatch(raw["key_hash"])):
                raise ValueError("review identity")
            original, projected = sources(raw), sources(raw, "projected")
            if set(original) != set(projected) or len(original) > 1:
                raise ValueError("single complete path")
            for values in (original, projected):
                if any(value is not None and len(value) > 8*1024*1024 for value in values.values()):
                    raise ValueError("raw limit")
            review = view.preview.model_dump(mode="json")
            review.pop("digest")
            if view.preview_digest != json_digest({"binding": binding(raw), "review": review}):
                raise ValueError("review digest")
            content, source = DocumentImportSourceStore(self.storage,self.project_id).read(view.source_id)
            if source.sha256 != view.source_sha256:
                raise ValueError("immutable source identity")
            if not view.preview.counts.error_count:
                path = next(iter(original))
                result = project_source(payload, content, issued_id=raw["issued_id"], current_path=path, current_raw=original[path])
                if (result.mutation != raw["mutation"] or result.document_id != view.document_id or result.path != path
                        or result.projected != projected[path]
                        or result.preview(binding(raw), view.preview.read_digest, view.preview.head_oid) != view.preview):
                    raise ValueError("independent source projection")
            if not isinstance(raw["actions"], dict) or len(raw["actions"]) > 32:
                raise ValueError("action capacity")
            for request_id, action in raw["actions"].items():
                decision = DocumentImportDecisionInput(request_id=request_id, expected_preview_digest=view.preview_digest)
                if (set(action) != {"fingerprint", "key_hash"} or not _HASH.fullmatch(action["key_hash"])
                        or action["fingerprint"] not in {action_fingerprint(a,job_id,decision) for a in ("apply","discard")}):
                    raise ValueError("action identity")
            intent = raw["apply_intent"]
            if intent is not None:
                # ``checkpoint_plan`` only remains in legacy (pre-ADR 0111) intents.
                if set(intent) not in ({"request_id", "key", "fingerprint"}, {"request_id", "key", "fingerprint", "checkpoint_plan"}):
                    raise ValueError("intent shape")
                decision = DocumentImportDecisionInput(request_id=intent["request_id"],expected_preview_digest=view.preview_digest)
                if (not isinstance(intent["key"],str) or not 1 <= len(intent["key"]) <= 200
                        or intent["fingerprint"] != action_fingerprint("apply",job_id,decision)
                        or raw["actions"].get(intent["request_id"]) != {"fingerprint":intent["fingerprint"],"key_hash":hashlib.sha256(intent["key"].encode()).hexdigest()}):
                    raise ValueError("intent identity")
                plan = intent.get("checkpoint_plan")
                path = next(iter(original))
                if plan is not None:
                    validate_checkpoint_plan(plan,expected_head_oid=view.preview.head_oid,document_id=view.document_id,path=path,source=original[path])
                checkpoint = view.checkpoint
                if checkpoint is not None and (plan is None or checkpoint.initial_head_oid != view.preview.head_oid
                        or checkpoint.initial_head_oid != plan["initial_head_oid"] or checkpoint.document_id != view.document_id
                        or checkpoint.path != path or checkpoint.path != plan["path"] or checkpoint.digest != plan["digest"]
                        or checkpoint.digest != (hashlib.sha256(original[path]).hexdigest() if original[path] is not None else None)):
                    raise ValueError("checkpoint crosslinks")
            if (view.checkpoint_status != "not_started" or view.status == "applied") and intent is None:
                raise ValueError("missing intent")
            return raw
        except (ValueError,TypeError,KeyError,AttributeError,RecursionError,StopIteration) as error:
            raise ProjectError("document_import_invalid","문서 가져오기 검토·원문·결정 연결을 확인할 수 없습니다.",409) from error

    def prepare_fingerprint(self, payload: DocumentImportPrepareInput) -> str:
        return prepare_fingerprint(self.project_id, payload)

    def write(self, raw: dict[str, Any]) -> None:
        path, ids = self.path(raw["view"]["id"]), self.job_ids()
        size = len(pretty_json(raw)) + 256
        total = sum(self.path(item).stat().st_size for item in ids if item != path.stem)
        if size > MAX_RECORD_BYTES or total+size > MAX_TOTAL_RECORD_BYTES or path.stem not in ids and len(ids)>=32:
            raise ProjectError("document_import_capacity","문서 가져오기 검토 보관 한도에 도달했습니다. 원본은 보존됩니다.",413)
        self._write(path,raw,MAX_RECORD_BYTES)

    def replay(self,key:str,request_id:str,fingerprint:str)->str|None:
        job_id=super().replay(key,request_id,fingerprint)
        if job_id is not None:
            raw=self.read(job_id)
            claim=raw["key_hash"] if raw["view"]["request_id"]==request_id else raw["actions"].get(request_id,{}).get("key_hash")
            if claim!=hashlib.sha256(key.encode()).hexdigest():
                raise ProjectError("idempotency_conflict","원래 요청은 같은 키와 입력으로 다시 확인해 주세요.",409)
        return job_id

    def remember(self,key:str,request_id:str,fingerprint:str,job_id:str)->None:
        try:
            super().remember(key,request_id,fingerprint,job_id)
        except ProjectError as error:
            if error.status in {413,422}:
                raise ProjectError("document_import_ack_pending","문서 검토·결정 응답을 확인하지 못했습니다. 원래 요청을 조회해 주세요.",503) from error
            raise
