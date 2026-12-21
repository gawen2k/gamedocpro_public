"""Signed private job records outside project originals/history.

``QuestionStore`` began as the question job store. Question jobs were removed by ADR 0111;
the class stays the shared base of the import, history revert, schema review, backup and
transfer stores, which keep its ``question.key`` signing convention and record format."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from gdp.blob_files import regular_file
from gdp.contracts import canonical_json
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.sheet_codec import load_json, pretty_json
from gdp.storage import WorkspaceStorage

MAX_JOBS = 64
MAX_RECORD_BYTES = 8 * 1024 * 1024
MAX_TOTAL_BYTES = 128 * 1024 * 1024
MAX_TICKETS = 1024
MAX_ACTIONS = 32
_JOB = re.compile(r"qjob_[a-f0-9]{32}\Z")


class QuestionStore:
    def __init__(self, storage: WorkspaceStorage, project_id: str) -> None:
        self.storage, self.project_id = storage, project_id
        self.root = safe_path(storage.state / "question-jobs")

    def directory(self) -> None:
        private_directory(self.root)
        if os.name != "nt" and self.root.stat().st_uid != os.geteuid():
            raise ProjectError("question_permissions", "질문 작업 상태 폴더의 소유자를 확인해 주세요.", 503)

    def path(self, job_id: str) -> Path:
        if not _JOB.fullmatch(job_id):
            raise ProjectError("question_missing", "질문 작업을 찾을 수 없습니다.", 404)
        return safe_path(self.root / f"{job_id}.json")

    def _key_path(self) -> Path:
        return safe_path(self.storage.state / "question.key")

    def key(self, *, create: bool = False) -> bytes:
        path = self._key_path()
        if create:
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                pass
            else:
                key = os.urandom(32)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(key)
                    handle.flush()
                    os.fsync(handle.fileno())
                return key
        try:
            with regular_file(path, private=True) as handle:
                key = handle.read(33)
            if len(key) != 32:
                raise ValueError("question key size")
            return key
        except (OSError, ValueError) as error:
            if isinstance(error, ProjectError):
                raise
            raise ProjectError("question_invalid", "질문 작업 인증 상태를 확인해 주세요.", 409) from error

    def _read(self, path: Path, limit: int) -> dict[str, Any]:
        try:
            for attempt in range(3):
                try:
                    with regular_file(path, private=True) as handle:
                        source = handle.read(limit + 1)
                    break
                except ProjectError as error:
                    # An atomic writer can replace the name after open but
                    # before regular_file's fstat, unlinking that old inode.
                    # Fresh opens retain every private/no-follow/link check.
                    if error.code != "invalid_file" or attempt == 2:
                        raise
            if len(source) > limit:
                raise ValueError("question record size")
            raw = load_json(source)
            signature = raw.pop("signature")
            expected = hmac.new(self.key(), canonical_json(raw), hashlib.sha256).hexdigest()
            if not isinstance(signature, str) or not hmac.compare_digest(signature, expected):
                raise ValueError("question signature")
            if raw.get("project_id") != self.project_id or raw.get("format_version") != 1:
                raise ValueError("question owner")
            return raw
        except (OSError, KeyError, TypeError, ValueError, UnicodeError) as error:
            if isinstance(error, ProjectError):
                raise
            raise ProjectError("question_invalid", "질문 작업 상태가 손상되었습니다. 원문은 보존돼 있습니다.", 409) from error

    def _write(self, path: Path, data: dict[str, Any], limit: int) -> None:
        workspace = getattr(self, "storage", None)
        if isinstance(workspace, WorkspaceStorage):
            with workspace.locked():
                workspace.require_current_write()
                self._write_record(path, data, limit)
            return
        self._write_record(path, data, limit)

    def _write_record(self, path: Path, data: dict[str, Any], limit: int) -> None:
        self.directory()
        data = {**data, "format_version": 1, "project_id": self.project_id}
        signature = hmac.new(self.key(create=True), canonical_json(data), hashlib.sha256).hexdigest()
        source = pretty_json({**data, "signature": signature})
        if len(source) > limit:
            raise ProjectError("question_size", "질문 작업 상태 크기 한도를 넘었습니다.", 413)
        if path.exists():
            with regular_file(path, private=True):
                pass
        descriptor, temporary = tempfile.mkstemp(prefix="question-", dir=self.root)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(source)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            if os.name != "nt":
                directory = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            from gdp.workspace_events import publish_job
            workspace = getattr(self, "storage", None)
            if workspace is not None:
                publish_job(workspace, self.root.name, data)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def job_ids(self) -> list[str]:
        if not self.root.exists():
            return []
        self.directory()
        result: list[str] = []
        for path in self.root.iterdir():
            if path.name.endswith(".json") and _JOB.fullmatch(path.stem):
                safe_path(path)
                with regular_file(path, private=True):
                    pass
                result.append(path.stem)
                if len(result) > MAX_JOBS:
                    raise ProjectError("question_capacity", "질문 작업 수가 안전한 한도를 넘었습니다.", 413)
        return sorted(result)

    def read(self, job_id: str) -> dict[str, Any]:
        """Each store validates its own record family; the base has no record format of its own."""
        raise NotImplementedError

    def write(self, raw: dict[str, Any]) -> None:
        job_id = raw["view"]["id"]
        path = self.path(job_id)
        ids = self.job_ids()
        if job_id not in ids and len(ids) >= MAX_JOBS:
            raise ProjectError("question_capacity", "보관할 수 있는 질문 작업 수에 도달했습니다.", 413)
        total = sum(self.path(item).stat().st_size for item in ids if item != job_id)
        if total + len(pretty_json(raw)) + 256 > MAX_TOTAL_BYTES:
            raise ProjectError("question_capacity", "질문 작업 상태의 전체 크기 한도에 도달했습니다.", 413)
        self._write(path, raw, MAX_RECORD_BYTES)

    def ledger(self) -> dict[str, Any]:
        path = safe_path(self.root / "requests.json")
        if not path.exists():
            return {"entries": {}}
        self.directory()
        return self._read(path, 1024 * 1024)

    def remember(self, key: str, request_id: str, fingerprint: str, job_id: str) -> None:
        ledger = self.ledger()
        entry_key = hashlib.sha256(key.encode()).hexdigest()
        if entry_key not in ledger["entries"] and len(ledger["entries"]) >= MAX_TICKETS:
            raise ProjectError("question_request_limit", "질문 작업 요청 수가 한도에 도달했습니다.", 413)
        ledger["entries"][entry_key] = {"request_id": request_id, "fingerprint": fingerprint, "job_id": job_id}
        self._write(safe_path(self.root / "requests.json"), ledger, 1024 * 1024)

    def capacity_for_ticket(self, key: str) -> None:
        ledger = self.ledger()
        if hashlib.sha256(key.encode()).hexdigest() not in ledger["entries"] and len(ledger["entries"]) >= MAX_TICKETS:
            raise ProjectError("question_request_limit", "질문 작업 요청 수가 한도에 도달했습니다.", 413)

    def replay(self, key: str, request_id: str, fingerprint: str) -> str | None:
        if not isinstance(key, str) or not 1 <= len(key) <= 200:
            raise ProjectError("question_request_key", "유효한 질문 작업 요청 키가 필요합니다.", 422)
        ledger = self.ledger()
        digest = hashlib.sha256(key.encode()).hexdigest()
        entry_key = digest
        entry = ledger["entries"].get(digest)
        if entry is None:
            selected = next(((entry_key, item) for entry_key, item in ledger["entries"].items()
                             if item["request_id"] == request_id), None)
            if selected is not None:
                entry_key, entry = selected
        if entry is not None:
            try:
                raw = self.read(entry["job_id"])
                generation = (entry["request_id"] == raw["view"]["request_id"]
                              and entry["fingerprint"] == raw["fingerprint"] and entry_key == raw["key_hash"])
                action = raw.get("actions", {}).get(entry["request_id"])
                decision = action == {"fingerprint": entry["fingerprint"], "key_hash": entry_key}
                if not generation and not decision:
                    raise ValueError("ticket has no matching durable job claim")
            except (ProjectError, KeyError, TypeError, ValueError) as error:
                raise ProjectError("question_invalid", "질문 요청과 저장된 작업의 연결이 다릅니다.", 409) from error
        if entry is None:
            digest = hashlib.sha256(key.encode()).hexdigest()
            # A record/action may be durable even if its ledger ACK failed.
            # Authenticate those claims before deciding this is a new request.
            for job_id in self.job_ids():
                raw = self.read(job_id)
                if raw["view"]["request_id"] == request_id or raw.get("key_hash") == digest:
                    entry = {"request_id": raw["view"]["request_id"], "fingerprint": raw["fingerprint"], "job_id": job_id}
                    break
                for action_id, action in raw.get("actions", {}).items():
                    if action_id == request_id or action["key_hash"] == digest:
                        entry = {"request_id": action_id, "fingerprint": action["fingerprint"], "job_id": job_id}
                        break
                if entry is not None:
                    break
            if entry is None:
                return None
        if entry["request_id"] != request_id or entry["fingerprint"] != fingerprint:
            raise ProjectError("idempotency_conflict", "같은 질문 요청에 다른 입력을 사용할 수 없습니다.", 409)
        return str(entry["job_id"])
