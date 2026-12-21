"""Private signed durable intents and disk spools outside project workspaces."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from gdp.blob_files import regular_file
from gdp.contracts import json_digest
from gdp.project_backup_contracts import MAX_JOB_DISK_BYTES, MAX_JOBS, ProjectBackupView, ProjectRestoreStartInput, ProjectRestoreView
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.question_store import QuestionStore

_RECORD_BYTES = 2 * 1024 * 1024
_ID = re.compile(r"(?:pbackup|prestore)_[a-f0-9]{32}\Z")
_HASH = re.compile(r"[a-f0-9]{64}\Z")
_LOCKS: dict[str, threading.RLock] = {}
_LOCK_GUARD = threading.Lock()


def fail(code: str = "invalid_job", status: int = 409) -> ProjectError:
    return ProjectError("project_backup_" + code, "백업·복원 원본과 원래 요청의 저장된 결과를 확인해 주세요.", status)


def fingerprint(action: str, job_id: str, payload: dict[str, Any]) -> str:
    return json_digest({"domain": "project-backup-v1", "action": action, "job_id": job_id, "input": payload})


class ProjectBackupStore(QuestionStore):
    """Only closed signed records refer to derived local spool names.

    Reads never initialize a directory/key, run a worker or reclaim a partial.
    Chunk completion and long-phase intent are durable before acknowledgement.
    """
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = safe_path(state_dir.absolute())
        self.root = safe_path(self.state_dir / "project-backup-jobs")
        self.project_id = "local-project-backup-jobs-v1"
        self.scope = {"registry_state": str(self.state_dir), "profile": "parkd-local-backup-jobs-v1"}
        with _LOCK_GUARD:
            self.lock = _LOCKS.setdefault(str(self.root), threading.RLock())

    def _key_path(self) -> Path:
        return safe_path(self.state_dir / "project-backup-jobs.key")

    @contextmanager
    def locked(self) -> Iterator[None]:
        with self.lock:
            private_directory(self.state_dir)
            self.directory()
            path = safe_path(self.root / "coordinator.lock")
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            windows_locked = False
            try:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.geteuid())):
                    raise fail("storage_unavailable", 503)
                if os.name == "nt":
                    import msvcrt
                    try:
                        os.lseek(descriptor, 0, os.SEEK_SET)
                        msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
                        windows_locked = True
                        # Match worker leases: initialize only after holding
                        # the first byte, including an initially empty file.
                        if info.st_size == 0:
                            os.write(descriptor, b"0")
                            os.fsync(descriptor)
                    except OSError as error:
                        raise fail("storage_unavailable", 503) from error
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    if os.name == "nt":
                        if windows_locked:
                            try:
                                os.lseek(descriptor, 0, os.SEEK_SET)
                                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                            except OSError as error:
                                raise fail("storage_unavailable", 503) from error
                    else:
                        import fcntl
                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                finally:
                    os.close(descriptor)

    def path(self, job_id: str) -> Path:
        if not _ID.fullmatch(job_id):
            raise fail("missing", 404)
        return safe_path(self.root / f"{job_id}.json")

    def spool(self, job_id: str, name: str | None = None) -> Path:
        self.path(job_id)
        folder = safe_path(self.root / job_id)
        if name is None:
            return folder
        if not re.fullmatch(r"(?:source\.zip|artifact-[0-9]{1,6}\.zip|stage-[0-9]{1,6}|manifest-[0-9]{1,6}\.json)", name):
            raise fail()
        return safe_path(folder / name)

    def job_ids(self) -> list[str]:
        if not self.root.exists():
            return []
        result = []
        with os.scandir(safe_path(self.root)) as iterator:
            for item in iterator:
                if item.name.endswith(".json") and _ID.fullmatch(item.name[:-5]):
                    with regular_file(self.root / item.name, private=True):
                        pass
                    result.append(item.name[:-5])
                    if len(result) > MAX_JOBS:
                        raise fail("limit", 413)
        return sorted(result)

    def read(self, job_id: str) -> dict[str, Any]:
        path = self.path(job_id)
        if not path.exists():
            raise fail("missing", 404)
        try:
            raw = self._read(path, _RECORD_BYTES)
            if (set(raw) != {"format_version", "project_id", "scope", "kind", "view", "input", "actions", "intent", "attempt", "artifact", "stage", "manifest", "manifest_digest", "destination_identity", "phase_disk_peak_bytes", "phase_disk_write_limit"}
                    or raw["scope"] != self.scope or raw["kind"] not in {"backup", "restore"}):
                raise ValueError("closed job scope")
            model = ProjectBackupView if raw["kind"] == "backup" else ProjectRestoreView
            if raw["view"].get("origin", "") is None:
                del raw["view"]["origin"]  # an always-empty field of earlier records
            view = model.model_validate(raw["view"])
            if view.id != job_id or not job_id.startswith("pbackup_" if raw["kind"] == "backup" else "prestore_"):
                raise ValueError("job identity")
            if not isinstance(raw["input"], dict) or raw["input"].get("request_id") != view.request_id:
                raise ValueError("initial request")
            if raw["kind"] == "backup":
                if (set(raw["input"]) != {"request_id", "project_id"} or raw["input"]["project_id"] != view.project_id
                        or job_id != "pbackup_" + json_digest(raw["input"])[:32]):
                    raise ValueError("backup initial identity")
            else:
                original = ProjectRestoreStartInput.model_validate(raw["input"])
                if (job_id != "prestore_" + json_digest({"request_id": original.request_id})[:32]
                        or original.sha256 != view.expected_sha256 or original.size_bytes != view.size_bytes):
                    raise ValueError("restore immutable source")
            if type(raw["attempt"]) is not int or not 0 <= raw["attempt"] <= 999999:
                raise ValueError("attempt count")
            if (any(type(raw[name]) is not int or not 0 <= raw[name] <= MAX_JOB_DISK_BYTES
                    for name in ("phase_disk_peak_bytes", "phase_disk_write_limit"))
                    or raw["phase_disk_write_limit"] > raw["phase_disk_peak_bytes"]):
                raise ValueError("private disk reservation")
            for name in ("artifact", "stage", "manifest"):
                if raw[name] is not None:
                    self.spool(job_id, raw[name])
            actions = raw["actions"]
            if not isinstance(actions, dict) or not 1 <= len(actions) <= 8192:
                raise ValueError("action capacity")
            for request_id, action in actions.items():
                if (not isinstance(request_id, str) or not request_id.startswith("req_") or len(request_id) > 256
                        or set(action) != {"key_hash", "fingerprint", "action"}
                        or not _HASH.fullmatch(action["key_hash"]) or not _HASH.fullmatch(action["fingerprint"])
                        or action["action"] not in {"backup", "upload", "chunk", "verify", "review", "apply", "cancel", "activate"}):
                    raise ValueError("action identity")
            initial = actions.get(view.request_id)
            initial_action = "backup" if raw["kind"] == "backup" else "upload"
            if (initial is None or initial["action"] != initial_action
                    or initial["fingerprint"] != fingerprint(initial_action, job_id, raw["input"])):
                raise ValueError("initial durable claim")
            identity = raw["destination_identity"]
            if identity is not None:
                if (set(identity) != {"device", "inode"} or any(type(value) is not int or value < 0 for value in identity.values())
                        or raw["kind"] != "restore" or view.review is None):
                    raise ValueError("destination parent identity")
                review = view.review.model_dump(mode="json")
                digest = review.pop("digest")
                if digest != json_digest({"job_id": job_id, "manifest_digest": raw["manifest_digest"], "destination_identity": identity, "review": review}):
                    raise ValueError("review destination binding")
            if raw["intent"] is not None:
                intent = raw["intent"]
                if (set(intent) != {"action", "request_id", "key", "payload", "fingerprint"}
                        or intent["fingerprint"] != fingerprint(intent["action"], job_id, intent["payload"])
                        or actions.get(intent["request_id"]) != {"action": intent["action"], "key_hash": hashlib.sha256(intent["key"].encode()).hexdigest(), "fingerprint": intent["fingerprint"]}):
                    raise ValueError("durable intent")
            return raw
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as error:
            raise fail() from error
        except ProjectError as error:
            if error.code.startswith("question_"):
                raise fail() from error
            raise

    def write(self, raw: dict[str, Any]) -> None:
        try:
            self._write(self.path(raw["view"]["id"]), raw, _RECORD_BYTES)
        except ProjectError as error:
            if error.code.startswith("question_"):
                raise fail("limit" if error.status == 413 else "invalid_job", error.status) from error
            raise

    def replay(self, key: str, request_id: str, expected: str) -> str | None:
        key_hash = hashlib.sha256(key.encode()).hexdigest()
        match = None
        for job_id in self.job_ids():
            raw = self.read(job_id)
            for previous_id, action in raw["actions"].items():
                if previous_id == request_id or action["key_hash"] == key_hash:
                    if previous_id != request_id or action["key_hash"] != key_hash or action["fingerprint"] != expected:
                        raise fail("idempotency_conflict", 409)
                    if match is not None and match != job_id:
                        raise fail()
                    match = job_id
        return match

    def claim(self, raw: dict[str, Any], action: str, payload: dict[str, Any], key: str) -> bool:
        request_id = payload["request_id"]
        digest = fingerprint(action, raw["view"]["id"], payload)
        previous = self.replay(key, request_id, digest)
        if previous is not None:
            if previous != raw["view"]["id"]:
                raise fail("idempotency_conflict", 409)
            return False
        if len(raw["actions"]) >= 8192:
            raise fail("limit", 413)
        raw["actions"][request_id] = {"key_hash": hashlib.sha256(key.encode()).hexdigest(), "fingerprint": digest, "action": action}
        return True

    def usage(self) -> tuple[int, dict[str, int]]:
        """Count disk payloads without reading them; partial copies stay charged."""
        loose, jobs = 0, {}
        if not self.root.exists():
            return loose, jobs
        def denied(error: OSError) -> None:
            raise error
        for directory, names, files in os.walk(self.root, followlinks=False, onerror=denied):
            if any((Path(directory) / name).is_symlink() for name in names):
                raise fail()
            relative = Path(directory).relative_to(self.root).parts
            job_id = relative[0] if relative and _ID.fullmatch(relative[0]) else None
            for name in files:
                with regular_file(Path(directory) / name) as handle:
                    size = os.fstat(handle.fileno()).st_size
                if job_id is None:
                    loose += size
                else:
                    jobs[job_id] = jobs.get(job_id, 0) + size
                if loose + sum(jobs.values()) > MAX_JOB_DISK_BYTES:
                    raise fail("limit", 413)
        return loose, jobs

    def capacity(self, additional: int = 0, *, new: bool = False,
                 job_id: str | None = None, peak: int | None = None) -> None:
        if new and len(self.job_ids()) >= MAX_JOBS:
            raise fail("limit", 413)
        if type(additional) is not int or additional < 0 or (peak is not None and (type(peak) is not int or peak < 0 or job_id is None)):
            raise fail()
        loose, usage = self.usage()
        records = {identity: self.read(identity) for identity in self.job_ids()}
        identities = set(usage) | set(records) | ({job_id} if job_id is not None else set())
        total, remaining = loose + additional, additional
        for identity in identities:
            actual = usage.get(identity, 0)
            reserved = peak if identity == job_id and peak is not None else records.get(identity, {}).get("phase_disk_peak_bytes", 0)
            total += max(actual, reserved)
            remaining += max(0, reserved - actual)
        if total > MAX_JOB_DISK_BYTES:
            raise fail("limit", 413)
        if shutil.disk_usage(self.state_dir).free < remaining + 16 * 1024 * 1024:
            raise fail("storage_unavailable", 503)
