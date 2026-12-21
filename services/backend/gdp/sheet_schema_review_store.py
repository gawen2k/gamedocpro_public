"""Private signed schema reviews and their exact original request claims."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

from gdp.blob_files import regular_file
from gdp.contracts import json_digest
from gdp.import_evidence import write_signed_import
from gdp.project_backup_evidence import evidence_scope
from gdp.project_config import ProjectError, safe_path
from gdp.question_store import MAX_TICKETS, QuestionStore
from gdp.sheet_codec import pretty_json
from gdp.sheet_import_contracts import MAX_RECORD_BYTES, MAX_TOTAL_RECORD_BYTES
from gdp.sheet_schema_review_contracts import SheetSchemaReviewDecisionInput, SheetSchemaReviewPrepareInput
from gdp.sheet_schema_review_logic import prepare_fingerprint, validate_record
from gdp.storage import WorkspaceStorage

MAX_JOBS = 32
_ID = re.compile(r"sreview_[a-f0-9]{32}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")


def invalid() -> ProjectError:
    return ProjectError("sheet_schema_review_invalid", "열 변경 검토와 원문·원래 요청의 연결을 확인할 수 없습니다.", 409)


def action_fingerprint(action: str, job_id: str, payload: SheetSchemaReviewDecisionInput) -> str:
    if action not in {"apply", "discard"}:
        raise ValueError("closed schema review action")
    return json_digest({"action": action, "job_id": job_id, "input": payload.model_dump(mode="json")})


class SheetSchemaReviewStore(QuestionStore):
    def __init__(self, storage: WorkspaceStorage, project_id: str) -> None:
        self.storage, self.project_id = storage, project_id
        self.root = safe_path(storage.state / "sheet-schema-reviews")
        self.scope = evidence_scope(storage)

    def _key_path(self) -> Path:
        return safe_path(self.storage.state / "sheet-schema-review.key")

    def _write(self, path: Path, data: dict[str, Any], limit: int) -> None:
        # This writer rechecks the one-way local source fence immediately
        # before replacement, including ledger publication.
        write_signed_import(self, path, data, limit)

    def _read_directory(self) -> None:
        safe_path(self.root)
        info = self.root.stat()
        if not self.root.is_dir() or os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.geteuid()):
            raise invalid()

    def path(self, job_id: str) -> Path:
        if not isinstance(job_id, str) or not _ID.fullmatch(job_id):
            raise ProjectError("sheet_schema_review_missing", "현재 프로젝트의 열 변경 검토를 찾을 수 없습니다.", 404)
        return safe_path(self.root / (job_id + ".json"))

    def job_ids(self) -> list[str]:
        if not self.root.exists():
            return []
        self._read_directory()
        result = []
        for path in self.root.iterdir():
            if path.suffix == ".json" and _ID.fullmatch(path.stem):
                with regular_file(safe_path(path), private=True):
                    pass
                result.append(path.stem)
                if len(result) > MAX_JOBS:
                    raise ProjectError("sheet_schema_review_capacity", "보관된 열 변경 검토 수가 한도를 넘었습니다.", 413)
        return sorted(result)

    def _validate(self, raw: dict[str, Any], job_id: str) -> None:
        validate_record(raw, project_id=self.project_id, job_id=job_id,
                        scope=self.scope)

    def read(self, job_id: str) -> dict[str, Any]:
        path = self.path(job_id)
        if not path.exists():
            raise ProjectError("sheet_schema_review_missing", "현재 프로젝트의 열 변경 검토를 찾을 수 없습니다.", 404)
        try:
            self._read_directory()
            raw = self._read(path, MAX_RECORD_BYTES)
            self._validate(raw, job_id)
            return raw
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, ProjectError) as error:
            raise invalid() from error

    def write(self, raw: dict[str, Any]) -> None:
        value = {**raw, "format_version": 1, "project_id": self.project_id}
        job_id = value["view"]["id"]
        path = self.path(job_id)
        self._validate(value, job_id)
        ids = self.job_ids()
        size = len(pretty_json(value)) + 256
        total = sum(self.path(item).stat().st_size for item in ids if item != job_id)
        if size > MAX_RECORD_BYTES or total + size > MAX_TOTAL_RECORD_BYTES or job_id not in ids and len(ids) >= MAX_JOBS:
            raise ProjectError("sheet_schema_review_capacity", "열 변경 검토 보관 크기·개수 한도에 도달했습니다. 원문은 보존됩니다.", 413)
        self._write(path, value, MAX_RECORD_BYTES)

    def ledger(self) -> dict[str, Any]:
        # QuestionStore.ledger() calls directory(), which may chmod a folder.
        # Cold lookups only observe existing private records and never repair.
        if not self.root.exists():
            return {"entries": {}}
        try:
            self._read_directory()
            path = safe_path(self.root / "requests.json")
            if not path.exists():
                return {"entries": {}}
            raw = self._read(path, 1024 * 1024)
            entries = raw["entries"]
            if set(raw) != {"format_version", "project_id", "entries"} or not isinstance(entries, dict) or len(entries) > MAX_TICKETS:
                raise ValueError("closed review ledger")
            for key, claim in entries.items():
                if (not isinstance(key, str) or not _HASH.fullmatch(key) or not isinstance(claim, dict)
                        or set(claim) != {"request_id", "fingerprint", "job_id"}
                        or not isinstance(claim["fingerprint"], str) or not _HASH.fullmatch(claim["fingerprint"])
                        or not isinstance(claim["job_id"], str) or not _ID.fullmatch(claim["job_id"])):
                    raise ValueError("closed request claim")
                SheetSchemaReviewDecisionInput(request_id=claim["request_id"], expected_preview_digest=claim["fingerprint"])
            return raw
        except (OSError, ValueError, TypeError, KeyError, ProjectError) as error:
            raise invalid() from error

    def prepare_fingerprint(self, payload: SheetSchemaReviewPrepareInput) -> str:
        return prepare_fingerprint(self.project_id, payload)

    def replay(self, key: str, request_id: str, fingerprint: str) -> str | None:
        if not isinstance(key, str) or not 1 <= len(key) <= 200 or any(value in key for value in "\r\n\0"):
            raise ProjectError("sheet_schema_review_request_key", "유효한 열 변경 검토 요청 키가 필요합니다.", 422)
        job_id = super().replay(key, request_id, fingerprint)
        if job_id is None:
            return None
        raw = self.read(job_id)
        key_hash = hashlib.sha256(key.encode()).hexdigest()
        if not (raw["view"]["request_id"] == request_id and raw["fingerprint"] == fingerprint and raw["key_hash"] == key_hash
                or raw["actions"].get(request_id) == {"fingerprint": fingerprint, "key_hash": key_hash}):
            raise ProjectError("idempotency_conflict", "원래 열 변경 요청은 같은 키와 입력으로만 다시 확인해 주세요.", 409)
        return job_id

    def remember(self, key: str, request_id: str, fingerprint: str, job_id: str) -> None:
        if self.replay(key, request_id, fingerprint) != job_id:
            raise invalid()
        try:
            super().remember(key, request_id, fingerprint, job_id)
        except ProjectError as error:
            if error.status in {413, 422}:
                raise ProjectError("sheet_schema_review_ack_pending", "검토·결정 기록의 응답을 확인하지 못했습니다. 원래 요청을 다시 확인해 주세요.", 503) from error
            raise
