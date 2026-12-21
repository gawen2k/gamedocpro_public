"""Durable explicit local jobs; GET never resumes, applies, flushes or reclaims."""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

from gdp.blob_files import regular_file
from gdp.contracts import json_digest
from gdp.project_backup_archive import ArchiveManifest, BackupBudget, inventory, parse_manifest
from gdp.project_backup_contracts import (MAX_CHUNK_BYTES, MAX_MANIFEST_BYTES, ProjectBackupActionInput,
    ProjectBackupArtifact, ProjectBackupStartInput, ProjectBackupView, ProjectRestoreActivateInput,
    ProjectRestoreActivation, ProjectRestoreApplyInput, ProjectRestoreResult, ProjectRestoreReview,
    ProjectRestoreReviewInput, ProjectRestoreStartInput, ProjectRestoreView)
from gdp.project_backup_store import ProjectBackupStore, fail, fingerprint
from gdp.project_backup_job_lease import JobLease
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.projects import ProjectStore, utc_now
from gdp.storage import WorkspaceStorage

Authorize = Callable[[], None]
_GIT_SCRATCH_BYTES = 256 * 1024**2
_FREE_HEADROOM = 16 * 1024**2


def _error(error: BaseException) -> dict[str, str]:
    code = getattr(error, "code", "")
    if getattr(error, "status", 0) in {401, 403}:
        category = "authorization_changed"
    elif code == "project_backup_interrupted":
        category = "interrupted"
    elif "cancel" in code:
        category = "cancelled"
    elif "changed" in code:
        category = "source_changed"
    elif any(word in code for word in ("budget", "limit", "capacity", "size")):
        category = "limit"
    elif any(word in code for word in ("shallow", "partial", "alternates", "history", "lfs")):
        category = "missing_history"
    elif any(word in code for word in ("destination", "registered", "conflict")):
        category = "destination_conflict"
    elif isinstance(error, OSError):
        category = "storage_unavailable"
    else:
        category = "invalid_archive"
    return {"code": category, "message": "전체 보존·복원 검증을 완료하지 못했습니다. 원본과 원래 요청은 보존됐습니다."}


class ProjectBackupService:
    def __init__(self, projects: ProjectStore, *, storage_for: Callable[[str], WorkspaceStorage] | None = None) -> None:
        self.projects = projects
        self.storage_for = storage_for
        self.store = ProjectBackupStore(projects.settings.state_dir)
        self.workers: dict[str, tuple[threading.Thread, threading.Event]] = {}
        self.lock = threading.RLock()
        self.closed = False

    def close(self) -> None:
        with self.lock:
            self.closed = True
            workers = list(self.workers.values())
        for _, stopped in workers:
            stopped.set()
        deadline = time.monotonic() + 5
        for thread, _ in workers:
            thread.join(max(0, deadline - time.monotonic()))

    def _active(self, job_id: str) -> bool:
        return JobLease.held(self.store.spool(job_id) / "worker.lock")

    def _view(self, raw: dict[str, Any]) -> ProjectBackupView | ProjectRestoreView:
        model = ProjectBackupView if raw["kind"] == "backup" else ProjectRestoreView
        view = model.model_validate(raw["view"])
        if view.status in {"queued", "collecting", "verifying", "restoring"} and not self._active(view.id):
            # Completion can commit between the first signed read and the
            # kernel probe. Prefer that durable receipt over a stale derived
            # interruption; this second observation still performs no write.
            view = model.model_validate(self.store.read(view.id)["view"])
            if view.status not in {"queued", "collecting", "verifying", "restoring"} or self._active(view.id):
                return view
            return model.model_validate({**view.model_dump(mode="json"), "status": "interrupted", "progress": {"phase": "stopped"},
                "error": {"code": "interrupted", "message": "작업이 중단됐습니다. 조회는 재개하지 않으며 원래의 같은 요청으로만 계속할 수 있습니다."}})
        return view

    def get(self, job_id: str, *, authorize: Authorize, project_id: str | None = None) -> ProjectBackupView | ProjectRestoreView:
        authorize()
        try:
            raw = self.store.read(job_id)
            if (raw["kind"] == "backup") != (project_id is not None) or project_id is not None and raw["view"]["project_id"] != project_id:
                raise fail("missing", 404)
            return self._view(raw)
        finally:
            authorize()

    def by_request(self, request_id: str, *, authorize: Authorize, project_id: str | None = None) -> ProjectBackupView | ProjectRestoreView:
        authorize()
        try:
            for job_id in self.store.job_ids():
                raw = self.store.read(job_id)
                if request_id in raw["actions"] and ((raw["kind"] == "backup") == (project_id is not None)):
                    if project_id is None or raw["view"]["project_id"] == project_id:
                        return self._view(raw)
            raise fail("missing", 404)
        finally:
            authorize()

    def _new(self, kind: str, view: ProjectBackupView | ProjectRestoreView, payload: dict[str, Any], key: str) -> dict[str, Any]:
        self.store.capacity(new=True)
        raw = {"format_version": 1, "project_id": self.store.project_id, "scope": self.store.scope,
            "kind": kind, "view": view.model_dump(mode="json"), "input": payload, "actions": {}, "intent": None,
            "attempt": 0, "artifact": None, "stage": None, "manifest": None, "manifest_digest": None, "destination_identity": None,
            "phase_disk_peak_bytes": 0, "phase_disk_write_limit": 0}
        self.store.claim(raw, "backup" if kind == "backup" else "upload", payload, key)
        private_directory(self.store.spool(view.id))
        return raw

    def _update(self, raw: dict[str, Any], **changes: Any) -> None:
        raw["view"].update(changes)
        raw["view"]["updated_at"] = utc_now()
        raw["view"]["revision"] += 1
        self.store.write(raw)

    def _intent(self, raw: dict[str, Any], action: str, payload: dict[str, Any], key: str) -> None:
        raw["intent"] = {"action": action, "request_id": payload["request_id"], "key": key, "payload": payload,
            "fingerprint": fingerprint(action, raw["view"]["id"], payload)}

    def start_backup(self, project_id: str, payload: ProjectBackupStartInput, key: str, *, authorize: Authorize) -> ProjectBackupView:
        authorize()
        self.projects.workspace_paths(project_id)
        data = {**payload.model_dump(mode="json"), "project_id": project_id}
        job_id = "pbackup_" + json_digest({"project_id": project_id, "request_id": payload.request_id})[:32]
        with self.store.locked():
            replay = self.store.replay(key, payload.request_id, fingerprint("backup", job_id, data))
            if replay:
                raw = self.store.read(replay)
                if raw["view"]["status"] in {"ready", "failed", "cancelled"} or self._active(job_id):
                    return self._view(raw)
            else:
                now = utc_now()
                raw = self._new("backup", ProjectBackupView(id=job_id, project_id=project_id, request_id=payload.request_id,
                    status="queued", progress={"phase": "queued"}, created_at=now, updated_at=now), data, key)
            self._intent(raw, "backup", data, key)
            self._begin(raw, "backup", authorize)
            return ProjectBackupView.model_validate(raw["view"])

    def start_restore(self, payload: ProjectRestoreStartInput, key: str, *, authorize: Authorize) -> ProjectRestoreView:
        authorize()
        data = payload.model_dump(mode="json")
        job_id = "prestore_" + json_digest({"request_id": payload.request_id})[:32]
        with self.store.locked():
            replay = self.store.replay(key, payload.request_id, fingerprint("upload", job_id, data))
            if replay:
                return self._view(self.store.read(replay))
            self.store.capacity(payload.size_bytes, new=True)
            now = utc_now()
            raw = self._new("restore", ProjectRestoreView(id=job_id, request_id=payload.request_id, status="uploading",
                expected_sha256=payload.sha256, size_bytes=payload.size_bytes, uploaded_bytes=0,
                progress={"phase": "upload", "total_bytes": payload.size_bytes}, created_at=now, updated_at=now), data, key)
            raw["phase_disk_peak_bytes"] = payload.size_bytes
            raw["phase_disk_write_limit"] = payload.size_bytes
            authorize()
            self.store.write(raw)
            return ProjectRestoreView.model_validate(raw["view"])

    def chunk(self, job_id: str, offset: int, source: bytes, sha256: str, request_id: str, key: str, *, authorize: Authorize,
              publication_scope: Callable[[], AbstractContextManager[Any]] | None = None) -> ProjectRestoreView:
        authorize()
        if not source or len(source) > MAX_CHUNK_BYTES or hashlib.sha256(source).hexdigest() != sha256:
            raise fail("chunk_invalid", 422)
        payload = {"request_id": request_id, "offset": offset, "size_bytes": len(source), "sha256": sha256}
        with self.store.locked():
            raw = self.store.read(job_id)
            if raw["kind"] != "restore":
                raise fail("missing", 404)
            view = ProjectRestoreView.model_validate(raw["view"])
            previous = self.store.replay(key, request_id, fingerprint("chunk", job_id, payload))
            if previous and offset + len(source) <= view.uploaded_bytes:
                with regular_file(self.store.spool(job_id, "source.zip"), private=True) as handle:
                    handle.seek(offset)
                    if handle.read(len(source)) != source:
                        raise fail()
                return view
            if view.status != "uploading" or offset != view.uploaded_bytes or offset + len(source) > view.size_bytes:
                raise fail("chunk_offset", 409)
            if raw["intent"] is not None and (raw["intent"]["action"] != "chunk" or raw["intent"]["fingerprint"] != fingerprint("chunk", job_id, payload)):
                raise fail("pending_request", 409)
            self.store.capacity()
            self.store.claim(raw, "chunk", payload, key)
            self._intent(raw, "chunk", payload, key)
            self.store.write(raw)
            target = self.store.spool(job_id, "source.zip")
            descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                with regular_file(target, private=True) as current:
                    length = os.fstat(current.fileno()).st_size
                    if not offset <= length <= offset + len(source):
                        raise fail()
                    current.seek(offset)
                    if current.read(length - offset) != source[:length - offset]:
                        raise fail()
                with publication_scope() if publication_scope is not None else nullcontext():
                    authorize()
                    with os.fdopen(descriptor, "ab", closefd=False) as output:
                        output.write(source[length - offset:])
                        output.flush()
                        os.fsync(output.fileno())
                    authorize()
            finally:
                os.close(descriptor)
            raw["intent"] = None
            self._update(raw, uploaded_bytes=offset + len(source), progress={"phase": "upload", "processed_bytes": offset + len(source), "total_bytes": view.size_bytes})
            return ProjectRestoreView.model_validate(raw["view"])

    def action(self, job_id: str, action: str, payload: ProjectBackupActionInput | ProjectRestoreApplyInput,
               key: str, *, authorize: Authorize) -> ProjectRestoreView:
        authorize()
        data = payload.model_dump(mode="json")
        with self.store.locked():
            raw = self.store.read(job_id)
            if raw["kind"] != "restore":
                raise fail("missing", 404)
            prior = self.store.replay(key, payload.request_id, fingerprint(action, job_id, data))
            if prior and (self._active(job_id) or raw["view"]["status"] in {"verified", "reviewed", "restored", "failed", "cancelled"}):
                return self._view(raw)
            if self._active(job_id):
                raise fail("pending_request", 409)
            intent = raw["intent"]
            resuming = prior and intent is not None and intent["fingerprint"] == fingerprint(action, job_id, data)
            if action == "verify":
                if not resuming and (raw["view"]["status"] != "uploading" or raw["intent"] is not None or raw["view"]["uploaded_bytes"] != raw["view"]["size_bytes"]):
                    raise fail("upload_incomplete", 409)
            elif action == "apply":
                if (raw["view"].get("review") or {}).get("digest") != data["expected_review_digest"]:
                    raise fail("review_changed", 412)
                if not resuming and raw["view"]["status"] != "reviewed":
                    raise fail("review_required", 409)
            else:
                raise fail()
            self.store.claim(raw, action, data, key)
            self._intent(raw, action, data, key)
            self._begin(raw, action, authorize)
            return ProjectRestoreView.model_validate(raw["view"])

    def _manifest(self, raw: dict[str, Any]) -> ArchiveManifest:
        with regular_file(self.store.spool(raw["view"]["id"], raw["manifest"]), private=True) as handle:
            source = handle.read(MAX_MANIFEST_BYTES + 1)
        if len(source) > MAX_MANIFEST_BYTES or hashlib.sha256(source).hexdigest() != raw["manifest_digest"]:
            raise fail()
        return parse_manifest(source)

    def review(self, job_id: str, payload: ProjectRestoreReviewInput, key: str, *, authorize: Authorize) -> ProjectRestoreView:
        authorize()
        data = payload.model_dump(mode="json")
        with self.store.locked():
            raw = self.store.read(job_id)
            previous = self.store.replay(key, payload.request_id, fingerprint("review", job_id, data))
            if previous:
                return self._view(raw)
            if raw["kind"] != "restore" or raw["view"]["status"] not in {"verified", "reviewed"} or self._active(job_id):
                raise fail("verification_required", 409)
            manifest = self._manifest(raw)
            target = self.projects.review_restore(payload.parent_path, payload.folder_name, manifest.project_id)
            review = {"parent_path": payload.parent_path, "folder_name": payload.folder_name, "destination_path": target["destination_path"],
                "project_id": manifest.project_id, "project_name": raw["view"]["project_name"], "source_sha256": raw["view"]["expected_sha256"], "file_count": len(manifest.files)}
            identity = {"device": target["parent_device"], "inode": target["parent_inode"]}
            review["digest"] = json_digest({"job_id": job_id, "manifest_digest": raw["manifest_digest"], "destination_identity": identity, "review": review})
            raw["destination_identity"] = identity
            self.store.claim(raw, "review", data, key)
            authorize()
            self._update(raw, status="reviewed", review=ProjectRestoreReview.model_validate(review).model_dump(mode="json"), progress={"phase": "review"})
            return ProjectRestoreView.model_validate(raw["view"])

    def _publication_reserved(self, raw: dict[str, Any]) -> bool:
        if raw["kind"] != "restore" or raw["view"].get("project_id") is None:
            return False
        intent = raw["intent"]
        if intent is None or intent["action"] != "apply":
            return False
        from gdp.project_restore_registration import read_registration
        try:
            registration = read_registration(self.projects, raw["view"]["project_id"])
        except ProjectError:
            return True  # An unreadable publication proof cannot authorize abandonment.
        return registration is not None and registration["restore_id"] == raw["view"]["id"]

    def cancel(self, job_id: str, payload: ProjectBackupActionInput, key: str, *, authorize: Authorize) -> ProjectBackupView | ProjectRestoreView:
        authorize()
        with self.store.locked():
            raw = self.store.read(job_id)
            if (raw["view"]["status"] in {"ready", "restored"} or raw["view"]["progress"]["phase"] == "publish"
                    or self._publication_reserved(raw)):
                raise fail("already_completed", 409)
            claimed = self.store.claim(raw, "cancel", payload.model_dump(mode="json"), key)
            if not claimed and raw["view"]["status"] == "cancelled":
                if raw["phase_disk_peak_bytes"] and not self._active(job_id):
                    raw["phase_disk_peak_bytes"] = raw["phase_disk_write_limit"] = 0
                    self.store.write(raw)
                return self._view(raw)
            with self.lock:
                worker = self.workers.get(job_id)
                if worker:
                    worker[1].set()
            authorize()
            if not self._active(job_id):
                raw["phase_disk_peak_bytes"] = raw["phase_disk_write_limit"] = 0
            self._update(raw, status="cancelled", error={"code": "cancelled", "message": "명시적으로 중단했습니다. 보관 원본과 부분 작업은 삭제하지 않았습니다."}, progress={"phase": "stopped"})
            return self._view(raw)

    def _begin(self, raw: dict[str, Any], action: str, authorize: Authorize) -> None:
        job_id = raw["view"]["id"]
        if self.closed:
            raise fail("interrupted", 503)
        lease = JobLease(self.store.spool(job_id) / "worker.lock")
        if not lease.acquire():
            raise fail("pending_request", 409)
        raw["attempt"] += 1
        if raw["attempt"] > 999999:
            lease.release()
            raise fail("limit", 413)
        if action == "backup":
            raw["artifact"] = f"artifact-{raw['attempt']}.zip"
        elif action == "verify":
            raw["stage"] = f"stage-{raw['attempt']}"
        status = "collecting" if action == "backup" else "verifying" if action == "verify" else "restoring"
        try:
            self._update(raw, status=status, error=None, progress={"phase": "queued"})
        except BaseException:
            lease.release()
            raise
        stopped = threading.Event()
        thread = threading.Thread(target=self._run, args=(job_id, action, authorize, stopped, lease, raw["attempt"], raw["intent"]["fingerprint"]), daemon=True, name="parkd-project-preservation")
        with self.lock:
            self.workers[job_id] = (thread, stopped)
        try:
            thread.start()
        except BaseException:
            with self.lock:
                self.workers.pop(job_id, None)
            lease.release()
            raise

    def _run(self, job_id: str, action: str, authorize: Authorize, stopped: threading.Event,
             lease: JobLease, attempt: int, owner: str) -> None:
        from gdp.contracts import canonical_json
        from gdp.projects import read_metadata
        global_lease = JobLease(self.store.root / "global-worker.lock")
        acquired = False
        try:
            from gdp.project_backup_bundle import create_bundle, inspect_bundle
            while not acquired:
                current = self.store.read(job_id)
                if stopped.is_set() or current["view"]["status"] == "cancelled":
                    raise fail("interrupted" if self.closed else "cancelled", 409)
                acquired = global_lease.acquire()
                if not acquired:
                    stopped.wait(.1)
            raw = self.store.read(job_id)
            last_update, last_phase = 0.0, ""
            source_stamp: tuple[int, int, int, int, int] | None = None
            record_stamp: tuple[int, int, int, int, int] | None = None
            def owned(current: dict[str, Any]) -> None:
                if current["attempt"] != attempt or current["intent"] is None or current["intent"]["fingerprint"] != owner:
                    raise fail("worker_ownership", 409)
                if current["view"]["status"] == "cancelled":
                    raise fail("cancelled", 409)
            owned(raw)
            def stamp(value: os.stat_result) -> tuple[int, int, int, int, int]:
                return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns
            def check() -> None:
                nonlocal record_stamp
                authorize()
                if action == "backup":
                    self.projects.workspace_paths(raw["view"]["project_id"])
                observed = stamp(self.store.path(job_id).stat())
                if observed != record_stamp:
                    owned(self.store.read(job_id))
                    record_stamp = observed
                if source_stamp is not None and stamp(os.lstat(safe_path(self.store.spool(job_id, "source.zip")))) != source_stamp:
                    raise fail("source_changed", 409)
                if stopped.is_set():
                    raise fail("interrupted" if self.closed else "cancelled", 409)
            def progress(done: int, total: int, phase: str) -> None:
                nonlocal last_update, last_phase
                check()
                now = time.monotonic()
                if now - last_update < 0.5 and phase == last_phase:
                    return
                last_update, last_phase = now, phase
                with self.store.locked():
                    current = self.store.read(job_id)
                    owned(current)
                    self._update(current, progress={"phase": phase, "processed_bytes": done, "total_bytes": total})
            def reserve(write_limit: int, *, parent: Path | None = None) -> Callable[[int], None]:
                # Git subprocess scratch is independently bounded at 256 MiB.
                # Its peak is reserved separately from all measured copy/ZIP
                # writes; read/hash progress never consumes this reservation.
                check()
                extra = write_limit + _GIT_SCRATCH_BYTES
                with self.store.locked():
                    current = self.store.read(job_id)
                    owned(current)
                    _, usage = self.store.usage()
                    peak = usage.get(job_id, 0) + extra
                    self.store.capacity(job_id=job_id, peak=peak)
                    if shutil.disk_usage(tempfile.gettempdir()).free < _GIT_SCRATCH_BYTES + _FREE_HEADROOM:
                        raise fail("storage_unavailable", 503)
                    if parent is not None and shutil.disk_usage(parent).free < extra + _FREE_HEADROOM:
                        raise fail("storage_unavailable", 503)
                    current["phase_disk_peak_bytes"], current["phase_disk_write_limit"] = peak, write_limit
                    self.store.write(current)
                written = 0
                def account(size: int) -> None:
                    nonlocal written
                    check()
                    if type(size) is not int or size < 0 or size > write_limit - written:
                        raise fail("disk_limit", 413)
                    written += size
                return account
            check()
            if action == "backup":
                project_id = raw["view"]["project_id"]
                repo, state = self.projects.workspace_paths(project_id)
                storage = self.storage_for(project_id) if self.storage_for is not None else WorkspaceStorage(repo, state, proof_identity=self.projects.verified_state_binding(project_id))
                from gdp.project_backup_state import _catalog
                estimate_budget = BackupBudget(authorize=check, cancel=stopped.is_set)
                records = list(inventory(storage.repo, estimate_budget).items()) + list(_catalog(storage.state, estimate_budget).items())
                size = sum(info[4] for _, info in records if stat.S_ISREG(info[2]))
                overhead = sum(2 * len(name.encode("utf-8")) + 512 for name, info in records if stat.S_ISREG(info[2]))
                disk = reserve(3 * size + overhead + 3 * MAX_MANIFEST_BYTES + 4 * 1024**2)
                result = create_bundle(storage, project_id, self.store.spool(job_id, raw["artifact"]), authorize=check,
                    cancel=stopped.is_set, progress=progress, disk=disk)
                manifest = result.manifest
                artifact = {"sha256": result.sha256, "size_bytes": result.size_bytes,
                    "manifest_digest": json_digest(manifest.model_dump(mode="json")), "file_count": len(manifest.files)}
                result_changes: dict[str, Any] = {"status": "ready", "artifact": ProjectBackupArtifact.model_validate(artifact).model_dump(mode="json")}
            elif action == "verify":
                source = self.store.spool(job_id, "source.zip")
                disk = reserve(2 * raw["view"]["size_bytes"] + 2 * MAX_MANIFEST_BYTES)
                budget = BackupBudget(authorize=check, cancel=stopped.is_set)
                hasher = hashlib.sha256()
                size = 0
                with regular_file(source, private=True) as handle:
                    while chunk := handle.read(1024 * 1024):
                        budget.check()
                        hasher.update(chunk)
                        size += len(chunk)
                if size != raw["view"]["size_bytes"] or hasher.hexdigest() != raw["view"]["expected_sha256"]:
                    raise fail("source_changed", 422)
                result = inspect_bundle(source, self.store.spool(job_id, raw["stage"]), authorize=check, cancel=stopped.is_set,
                    progress=progress, disk=disk)
                manifest = result.manifest
                metadata = read_metadata(result.stage_path / "repo")
                if metadata.id != manifest.project_id:
                    raise fail("invalid_archive", 422)
                result_changes = {"status": "verified", "project_id": manifest.project_id, "project_name": metadata.name,
                    "manifest_digest": json_digest(manifest.model_dump(mode="json")), "file_count": len(manifest.files)}
            else:
                # Revalidate immutable uploaded bytes after review, before any
                # destination reservation, then retain their physical stamp.
                hasher = hashlib.sha256()
                total = 0
                budget = BackupBudget(authorize=check, cancel=stopped.is_set)
                with regular_file(self.store.spool(job_id, "source.zip"), private=True) as source:
                    before = stamp(os.fstat(source.fileno()))
                    while chunk := source.read(1024 * 1024):
                        budget.check()
                        hasher.update(chunk)
                        total += len(chunk)
                    if stamp(os.fstat(source.fileno())) != before:
                        raise fail("source_changed", 409)
                if (hasher.hexdigest(), total) != (raw["view"]["expected_sha256"], raw["view"]["size_bytes"]):
                    raise fail("source_changed", 409)
                source_stamp = before
                review = ProjectRestoreReview.model_validate(raw["view"]["review"])
                manifest = self._manifest(raw)
                # Journal rebinding may serialize up to the preserved 64 MiB
                # journal once more; parent publication is outside the spool.
                disk = reserve(sum(item.size_bytes for item in manifest.files) + 3 * MAX_MANIFEST_BYTES + 1024**2,
                    parent=Path(review.parent_path))
                # The core rechecks every extracted file/Git/state relationship
                # during publication validation; root helper binds and latches.
                check()
                progress(0, 0, "publish")
                intent = raw["intent"]
                project = self.projects.publish_restored(self.store.spool(job_id, raw["stage"]), project_id=manifest.project_id,
                    parent_path=review.parent_path, folder_name=review.folder_name, source_sha256=raw["view"]["expected_sha256"],
                    manifest_digest=raw["manifest_digest"], restore_id=job_id, request_id=intent["request_id"],
                    idempotency_key=intent["key"], authorize=check,
                    expected_parent=(raw["destination_identity"]["device"], raw["destination_identity"]["inode"]), disk=disk)
                result_changes = {"status": "restored", "result": ProjectRestoreResult(project=project,
                    source_sha256=raw["view"]["expected_sha256"], restored_at=utc_now()).model_dump(mode="json")}
                manifest = None
            check()
            with self.store.locked():
                current = self.store.read(job_id)
                owned(current)
                if manifest is not None:
                    filename = f"manifest-{current['attempt']}.json"
                    source = canonical_json(manifest.model_dump(mode="json"))
                    disk(len(source))
                    descriptor = os.open(self.store.spool(job_id, filename), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(descriptor, "wb") as handle:
                        handle.write(source)
                        handle.flush()
                        os.fsync(handle.fileno())
                    current["manifest"] = filename
                    current["manifest_digest"] = hashlib.sha256(source).hexdigest()
                current["phase_disk_peak_bytes"] = current["phase_disk_write_limit"] = 0
                self.store.capacity(job_id=job_id, peak=0)
                self._update(current, **result_changes, error=None, progress={"phase": "complete"})
        except (ProjectError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as error:
            try:
                with self.store.locked():
                    raw = self.store.read(job_id)
                    if raw["attempt"] != attempt or raw["intent"] is None or raw["intent"]["fingerprint"] != owner:
                        return
                    if raw["view"]["status"] != "cancelled":
                        uncertain = self.closed or action == "apply" and self._publication_reserved(raw)
                        if not uncertain:
                            raw["phase_disk_peak_bytes"] = raw["phase_disk_write_limit"] = 0
                        self._update(raw, status="interrupted" if uncertain else "failed", error=_error(error), progress={"phase": "stopped"})
                    elif raw["phase_disk_peak_bytes"]:
                        raw["phase_disk_peak_bytes"] = raw["phase_disk_write_limit"] = 0
                        self.store.write(raw)
            except (ProjectError, OSError, ValueError):
                pass  # Durable intent and partial bytes remain for explicit reconciliation.
        finally:
            if acquired:
                global_lease.release()
            lease.release()
            with self.lock:
                self.workers.pop(job_id, None)

    def activate(self, project_id: str, payload: ProjectRestoreActivateInput, key: str, *, authorize: Authorize) -> ProjectRestoreActivation:
        authorize()
        with self.store.locked():
            raw = self.store.read(payload.expected_restore_id)
            if raw["kind"] != "restore" or raw["view"]["status"] != "restored" or raw["view"]["project_id"] != project_id:
                raise fail("restore_required", 409)
            data = payload.model_dump(mode="json")
            prior = self.store.replay(key, payload.request_id, fingerprint("activate", payload.expected_restore_id, data))
            if prior and raw["view"].get("activation") is not None:
                return ProjectRestoreActivation.model_validate(raw["view"]["activation"])
            intent = raw["intent"]
            if intent is not None and intent["action"] == "activate" and not prior and raw["view"].get("activation") is None:
                raise fail("pending_request", 409)
            self.store.claim(raw, "activate", data, key)
            self._intent(raw, "activate", data, key)
            self.store.write(raw)
        # No global job lock while explicit recovery takes the workspace lock.
        project = self.projects.activate_restored(project_id, expected_restore_id=payload.expected_restore_id, authorize=authorize)
        result = ProjectRestoreActivation(project=project, restore_id=payload.expected_restore_id)
        with self.store.locked():
            raw = self.store.read(payload.expected_restore_id)
            self._update(raw, activation=result.model_dump(mode="json"))
        return result

    def download(self, job_id: str, project_id: str, *, authorize: Authorize) -> tuple[ProjectBackupView, Iterator[bytes]]:
        view = self.get(job_id, authorize=authorize, project_id=project_id)
        if not isinstance(view, ProjectBackupView) or view.status != "ready" or view.artifact is None:
            raise fail("not_ready", 409)
        raw = self.store.read(job_id)
        target = self.store.spool(job_id, raw["artifact"])
        budget = BackupBudget(authorize=authorize)
        digest, size = hashlib.sha256(), 0
        with regular_file(target, private=True) as handle:
            initial = os.fstat(handle.fileno())
            while chunk := handle.read(1024 * 1024):
                budget.check()
                authorize()
                digest.update(chunk)
                size += len(chunk)
        if (size, digest.hexdigest()) != (view.artifact.size_bytes, view.artifact.sha256):
            raise fail("source_changed", 409)
        authorize()
        def stream() -> Iterator[bytes]:
            digest, count = hashlib.sha256(), 0
            budget = BackupBudget(authorize=authorize)
            with regular_file(target, private=True) as handle:
                stamp = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
                if stamp(os.fstat(handle.fileno())) != stamp(initial):
                    raise fail("source_changed", 409)
                while chunk := handle.read(1024 * 1024):
                    budget.check()
                    digest.update(chunk)
                    count += len(chunk)
                    if stamp(os.fstat(handle.fileno())) != stamp(initial) or count > size:
                        raise fail("source_changed", 409)
                    if count == size:
                        if digest.hexdigest() != view.artifact.sha256:
                            raise fail("source_changed", 409)
                    # Native streaming cannot recall prior bytes. Recheck
                    # current access before disclosing every next 1 MiB.
                    authorize()
                    yield chunk
        return view, stream()
