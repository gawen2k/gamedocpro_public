"""Real signed job spools, resumable ACKs and explicit Git/registry restoration."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from gdp.contracts import new_id
from gdp.project_backup_contracts import (ProjectBackupActionInput, ProjectBackupStartInput, ProjectRestoreActivateInput,
    ProjectRestoreApplyInput, ProjectRestoreReviewInput, ProjectRestoreStartInput)
from gdp.project_backup_service import ProjectBackupService
from gdp.project_config import ProjectError, ProjectSettings
from gdp.project_contracts import CreateProject
from gdp.projects import ProjectStore
from gdp.workspace_api import WorkspaceHub

pytestmark = pytest.mark.integration


def sha(raw): return hashlib.sha256(raw).hexdigest()
def req(): return new_id("req")
def key(): return new_id("req")


@pytest.fixture
def jobs(tmp_path):
    parent = tmp_path / "local"
    parent.mkdir()
    projects = ProjectStore(ProjectSettings(state_dir=tmp_path / "registry", default_parent=parent))
    service = ProjectBackupService(projects)
    yield service
    service.close()


def restore(jobs, source=b"0123456789", **extra):
    return jobs.start_restore(ProjectRestoreStartInput(request_id=extra.get("request_id", req()), size_bytes=len(source), sha256=sha(source)), extra.get("key", key()), authorize=lambda: None)


def wait(jobs, view, *, project_id=None):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        result = jobs.get(view.id, project_id=project_id, authorize=lambda: None)
        if result.status not in {"queued", "collecting", "verifying", "restoring"}:
            return result
        time.sleep(.01)
    raise AssertionError("owned job deadline")


def project(jobs):
    return jobs.projects.create(CreateProject(name="실제 보존 원본", parent_path=str(jobs.projects.settings.default_parent), folder_name="source"), key())


def verified_restore(jobs, tmp_path):
    original = project(jobs)
    view = jobs.start_backup(original.id, ProjectBackupStartInput(request_id=req()), key(), authorize=lambda: None)
    backup = wait(jobs, view, project_id=original.id)
    assert backup.status == "ready", backup
    _, stream = jobs.download(backup.id, original.id, authorize=lambda: None)
    raw = b"".join(stream)
    parent = tmp_path / "destination"
    parent.mkdir()
    destination = ProjectBackupService(ProjectStore(ProjectSettings(state_dir=tmp_path / "other-registry", default_parent=parent)))
    source = restore(destination, raw)
    destination.chunk(source.id, 0, raw, sha(raw), req(), key(), authorize=lambda: None)
    view = destination.action(source.id, "verify", ProjectBackupActionInput(request_id=req()), key(), authorize=lambda: None)
    result = wait(destination, view)
    assert result.status == "verified", result
    return destination, original, result


def test_upload_intent_same_request_replays_without_rewriting(jobs):
    request, token = req(), key()
    first = restore(jobs, request_id=request, key=token)
    path = jobs.store.path(first.id)
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert restore(jobs, request_id=request, key=token) == first
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("fault", ["request", "key", "size", "hash"])
def test_same_identity_cannot_be_reused_with_different_upload_input(jobs, fault):
    request, token = req(), key()
    restore(jobs, request_id=request, key=token)
    source = b"changed" if fault == "size" else b"abcdefghij" if fault == "hash" else b"0123456789"
    with pytest.raises(ProjectError):
        restore(jobs, source, request_id=req() if fault == "request" else request, key=key() if fault == "key" else token)


def test_chunk_same_key_body_ack_replays_and_wrong_chunk_never_overwrites(jobs):
    view = restore(jobs)
    request, token = req(), key()
    first = jobs.chunk(view.id, 0, b"01234", sha(b"01234"), request, token, authorize=lambda: None)
    assert jobs.chunk(view.id, 0, b"01234", sha(b"01234"), request, token, authorize=lambda: None) == first
    with pytest.raises(ProjectError):
        jobs.chunk(view.id, 0, b"abcde", sha(b"abcde"), request, token, authorize=lambda: None)
    assert jobs.store.spool(view.id, "source.zip").read_bytes() == b"01234"


@pytest.mark.parametrize("fault", ["gap", "negative", "overrun", "wrong_hash", "empty"])
def test_bad_chunk_applies_no_prior_prefix_or_progress(jobs, fault):
    view = restore(jobs)
    source = b"" if fault == "empty" else b"x" * (11 if fault == "overrun" else 5)
    offset = 1 if fault == "gap" else -1 if fault == "negative" else 0
    with pytest.raises(ProjectError):
        jobs.chunk(view.id, offset, source, "0" * 64 if fault == "wrong_hash" else sha(source), req(), key(), authorize=lambda: None)
    assert jobs.get(view.id, authorize=lambda: None).uploaded_bytes == 0


def test_chunk_durable_intent_reconciles_after_append_before_ack(jobs, monkeypatch):
    view = restore(jobs)
    request, token = req(), key()
    original = jobs._update
    monkeypatch.setattr(jobs, "_update", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("lost record ACK")))
    with pytest.raises(OSError):
        jobs.chunk(view.id, 0, b"01234", sha(b"01234"), request, token, authorize=lambda: None)
    assert jobs.store.spool(view.id, "source.zip").read_bytes() == b"01234"
    monkeypatch.setattr(jobs, "_update", original)
    assert jobs.chunk(view.id, 0, b"01234", sha(b"01234"), request, token, authorize=lambda: None).uploaded_bytes == 5
    assert jobs.store.spool(view.id, "source.zip").read_bytes() == b"01234"


def test_chunk_late_authority_failure_keeps_signed_intent_and_exact_bytes(jobs):
    view = restore(jobs)
    calls = 0
    def authorize():
        nonlocal calls
        calls += 1
        if calls == 3: raise ProjectError("denied", "private", 403)
    request, token = req(), key()
    with pytest.raises(ProjectError):
        jobs.chunk(view.id, 0, b"01234", sha(b"01234"), request, token, authorize=authorize)
    assert jobs.store.spool(view.id, "source.zip").read_bytes() == b"01234"
    assert jobs.chunk(view.id, 0, b"01234", sha(b"01234"), request, token, authorize=lambda: None).uploaded_bytes == 5


@pytest.mark.parametrize("fault", ["signature", "scope", "symlink", "hardlink", "permissions"])
def test_signed_private_job_refuses_tamper_links_and_permissions(jobs, fault, tmp_path):
    view = restore(jobs)
    path = jobs.store.path(view.id)
    if fault in {"signature", "scope"}:
        raw = json.loads(path.read_bytes())
        if fault == "signature": raw["view"]["uploaded_bytes"] = 1
        else: raw["scope"]["registry_state"] = "/foreign"
        path.write_text(json.dumps(raw))
    elif fault == "symlink":
        original = path.read_bytes(); path.unlink(); target = tmp_path / "foreign"; target.write_bytes(original); path.symlink_to(target)
    elif fault == "hardlink": os.link(path, tmp_path / "alias")
    else: path.chmod(0o644)
    with pytest.raises(ProjectError): jobs.get(view.id, authorize=lambda: None)


def test_cold_missing_reads_create_no_key_directory_or_worker(jobs):
    before = list(jobs.projects.settings.state_dir.parent.iterdir())
    with pytest.raises(ProjectError): jobs.get("prestore_" + "a" * 32, authorize=lambda: None)
    with pytest.raises(ProjectError): jobs.by_request(req(), authorize=lambda: None)
    assert list(jobs.projects.settings.state_dir.parent.iterdir()) == before
    assert not jobs.store.root.exists() and not jobs.workers


def test_interrupted_read_is_derived_without_rewrite_or_worker(jobs):
    view = restore(jobs)
    with jobs.store.locked():
        raw = jobs.store.read(view.id)
        jobs._update(raw, status="verifying", progress={"phase": "verify"})
    before = jobs.store.path(view.id).read_bytes()
    result = jobs.get(view.id, authorize=lambda: None)
    assert result.status == "interrupted" and result.error.code == "interrupted"
    assert jobs.store.path(view.id).read_bytes() == before and not jobs.workers


def test_incomplete_upload_cannot_verify_or_review_or_apply(jobs):
    view = restore(jobs)
    with pytest.raises(ProjectError): jobs.action(view.id, "verify", ProjectBackupActionInput(request_id=req()), key(), authorize=lambda: None)
    with pytest.raises(ProjectError): jobs.action(view.id, "apply", ProjectRestoreApplyInput(request_id=req(), expected_review_digest="a" * 64), key(), authorize=lambda: None)
    with pytest.raises(ProjectError): jobs.review(view.id, ProjectRestoreReviewInput(request_id=req(), parent_path=str(jobs.projects.settings.default_parent), folder_name="new"), key(), authorize=lambda: None)


def test_invalid_full_archive_stays_preserved_after_failed_verify(jobs):
    source = b"not a ZIP archive with at least twenty-two bytes"
    view = restore(jobs, source)
    jobs.chunk(view.id, 0, source, sha(source), req(), key(), authorize=lambda: None)
    verifying = jobs.action(view.id, "verify", ProjectBackupActionInput(request_id=req()), key(), authorize=lambda: None)
    failed = wait(jobs, verifying)
    assert failed.status == "failed" and failed.error.code == "invalid_archive"
    assert jobs.store.spool(view.id, "source.zip").read_bytes() == source


def test_cancel_retains_all_upload_bytes_and_cannot_become_apply(jobs):
    view = restore(jobs)
    jobs.chunk(view.id, 0, b"01234", sha(b"01234"), req(), key(), authorize=lambda: None)
    result = jobs.cancel(view.id, ProjectBackupActionInput(request_id=req()), key(), authorize=lambda: None)
    assert result.status == "cancelled" and jobs.store.spool(view.id, "source.zip").read_bytes() == b"01234"
    with pytest.raises(ProjectError): jobs.chunk(view.id, 5, b"56789", sha(b"56789"), req(), key(), authorize=lambda: None)


def test_job_count_and_disk_cap_reject_before_new_intent(jobs):
    with patch("gdp.project_backup_store.MAX_JOBS", 1):
        restore(jobs)
        with pytest.raises(ProjectError): restore(jobs)
    assert len(jobs.store.job_ids()) == 1
    with patch("gdp.project_backup_store.MAX_JOB_DISK_BYTES", 1):
        with pytest.raises(ProjectError): restore(jobs)


def test_real_complete_backup_new_registry_restore_stays_stopped_until_explicit_activation(jobs, tmp_path):
    destination, original, verified = verified_restore(jobs, tmp_path)
    try:
        payload = ProjectRestoreReviewInput(request_id=req(), parent_path=str(destination.projects.settings.default_parent), folder_name="restored")
        reviewed = destination.review(verified.id, payload, key(), authorize=lambda: None)
        apply_request = ProjectRestoreApplyInput(request_id=req(), expected_review_digest=reviewed.review.digest)
        token = key()
        result = wait(destination, destination.action(reviewed.id, "apply", apply_request, token, authorize=lambda: None))
        assert result.status == "restored", result
        assert result.project_id == original.id and result.result.readonly and result.result.paused
        repo, state = destination.projects.workspace_paths(original.id)
        assert repo != Path(original.local_path) and repo.is_dir() and state.is_dir()
        assert destination.action(result.id, "apply", apply_request, token, authorize=lambda: None) == result
        hub = WorkspaceHub()
        with pytest.raises(ProjectError) as denied: hub.get(destination.projects, original.id)
        assert denied.value.code == "restored_project_stopped"
        activation = ProjectRestoreActivateInput(request_id=req(), expected_restore_id=result.id)
        activation_key = key()
        assert destination.activate(original.id, activation, activation_key, authorize=lambda: None).activated
        assert destination.activate(original.id, activation, activation_key, authorize=lambda: None).activated
        assert not hub.get(destination.projects, original.id, manage_local=False).storage.restore_stopped
        hub.close()
    finally: destination.close()


def test_restore_review_rejects_original_registered_id_without_overwrite(jobs, tmp_path):
    original = project(jobs)
    before = Path(original.local_path, "project.yaml").read_bytes()
    with pytest.raises(ProjectError): jobs.projects.review_restore(str(jobs.projects.settings.default_parent), "another", original.id)
    assert Path(original.local_path, "project.yaml").read_bytes() == before


def test_review_binds_actual_parent_inode_and_refuses_replaced_empty_parent(jobs, tmp_path):
    destination, original, verified = verified_restore(jobs, tmp_path)
    try:
        parent = destination.projects.settings.default_parent
        view = destination.review(verified.id, ProjectRestoreReviewInput(request_id=req(), parent_path=str(parent), folder_name="restored"), key(), authorize=lambda: None)
        raw = destination.store.read(view.id)
        assert raw["destination_identity"] == {"device": parent.stat().st_dev, "inode": parent.stat().st_ino}
        parent.rename(parent.with_name("original-parent"))
        parent.mkdir()
        result = wait(destination, destination.action(view.id, "apply", ProjectRestoreApplyInput(request_id=req(), expected_review_digest=view.review.digest), key(), authorize=lambda: None))
        assert result.status == "failed" and not (parent / "restored").exists()
        assert not destination.projects.list()
    finally: destination.close()


def test_uploaded_archive_change_after_verified_review_never_publishes(jobs, tmp_path):
    destination, original, verified = verified_restore(jobs, tmp_path)
    try:
        parent = destination.projects.settings.default_parent
        view = destination.review(verified.id, ProjectRestoreReviewInput(request_id=req(), parent_path=str(parent), folder_name="restored"), key(), authorize=lambda: None)
        path = destination.store.spool(view.id, "source.zip")
        source = path.read_bytes()
        path.write_bytes(source[:-1] + bytes([source[-1] ^ 1]))
        result = wait(destination, destination.action(view.id, "apply", ProjectRestoreApplyInput(request_id=req(), expected_review_digest=view.review.digest), key(), authorize=lambda: None))
        assert result.status == "failed" and result.error.code == "source_changed"
        assert not (parent / "restored").exists() and not destination.projects.list()
    finally: destination.close()


def test_published_restore_before_job_ack_keeps_original_ticket_and_explicit_same_apply_replays(jobs, tmp_path, monkeypatch):
    destination, original, verified = verified_restore(jobs, tmp_path)
    try:
        parent = destination.projects.settings.default_parent
        view = destination.review(verified.id, ProjectRestoreReviewInput(request_id=req(), parent_path=str(parent), folder_name="restored"), key(), authorize=lambda: None)
        request = ProjectRestoreApplyInput(request_id=req(), expected_review_digest=view.review.digest)
        token = key()
        update = destination._update
        def lose_ack(raw, **changes):
            if changes.get("status") == "restored": raise OSError("owned lost job acknowledgement")
            return update(raw, **changes)
        monkeypatch.setattr(destination, "_update", lose_ack)
        result = wait(destination, destination.action(view.id, "apply", request, token, authorize=lambda: None))
        assert result.status == "interrupted" and (parent / "restored/repo/project.yaml").is_file()
        with pytest.raises(ProjectError): destination.cancel(view.id, ProjectBackupActionInput(request_id=req()), key(), authorize=lambda: None)
        record = destination.store.path(view.id).read_bytes()
        assert destination.get(view.id, authorize=lambda: None).status == "interrupted"
        assert destination.store.path(view.id).read_bytes() == record
        monkeypatch.setattr(destination, "_update", update)
        finished = wait(destination, destination.action(view.id, "apply", request, token, authorize=lambda: None))
        assert finished.status == "restored" and finished.result.project.id == original.id
        assert len(destination.projects.list()) == 1
    finally: destination.close()


def test_independent_service_observes_live_kernel_lease_and_same_ticket_runs_once(jobs, monkeypatch):
    from gdp.project_backup_bundle import create_bundle
    entered, release = threading.Event(), threading.Event()
    calls = []
    def collect(*args, **kwargs):
        calls.append(args[1]); entered.set()
        assert release.wait(60)
        return create_bundle(*args, **kwargs)
    monkeypatch.setattr("gdp.project_backup_bundle.create_bundle", collect)
    original = project(jobs)
    payload, token = ProjectBackupStartInput(request_id=req()), key()
    first = jobs.start_backup(original.id, payload, token, authorize=lambda: None)
    assert entered.wait(5)
    other = ProjectBackupService(jobs.projects)
    try:
        record = jobs.store.path(first.id).read_bytes()
        observed = other.get(first.id, project_id=original.id, authorize=lambda: None)
        assert observed.status == "collecting"
        assert other.start_backup(original.id, payload, token, authorize=lambda: None).id == first.id
        assert len(calls) == 1 and not other.workers
        assert jobs.store.path(first.id).read_bytes() == record
    finally:
        release.set(); other.close()
    assert wait(jobs, first, project_id=original.id).status == "ready"


def test_global_kernel_lease_serializes_distinct_large_phases(jobs, monkeypatch):
    from gdp.project_backup_bundle import create_bundle
    entered, release = threading.Event(), threading.Event()
    calls = []
    def collect(*args, **kwargs):
        calls.append(args[1])
        if len(calls) == 1:
            entered.set(); assert release.wait(60)
        return create_bundle(*args, **kwargs)
    monkeypatch.setattr("gdp.project_backup_bundle.create_bundle", collect)
    original = project(jobs)
    first = jobs.start_backup(original.id, ProjectBackupStartInput(request_id=req()), key(), authorize=lambda: None)
    assert entered.wait(5)
    other = ProjectBackupService(jobs.projects)
    try:
        second = other.start_backup(original.id, ProjectBackupStartInput(request_id=req()), key(), authorize=lambda: None)
        time.sleep(.15)
        assert len(calls) == 1 and other.get(second.id, project_id=original.id, authorize=lambda: None).status == "collecting"
        release.set()
        assert wait(jobs, first, project_id=original.id).status == "ready"
        assert wait(other, second, project_id=original.id).status == "ready"
        assert len(calls) == 2
    finally: release.set(); other.close()


def test_upload_intents_reserve_remaining_bytes_before_any_chunk_and_cancel_releases_only_virtual(jobs):
    from gdp.project_backup_contracts import ProjectRestoreStartInput
    with patch("gdp.project_backup_store.MAX_JOB_DISK_BYTES", 75 * 1024**2):
        first = jobs.start_restore(ProjectRestoreStartInput(request_id=req(), size_bytes=50 * 1024**2, sha256="a" * 64), key(), authorize=lambda: None)
        assert not jobs.store.spool(first.id, "source.zip").exists()
        with pytest.raises(ProjectError) as error:
            jobs.start_restore(ProjectRestoreStartInput(request_id=req(), size_bytes=30 * 1024**2, sha256="b" * 64), key(), authorize=lambda: None)
        assert error.value.code == "project_backup_limit"
        jobs.cancel(first.id, ProjectBackupActionInput(request_id=req()), key(), authorize=lambda: None)
        second = jobs.start_restore(ProjectRestoreStartInput(request_id=req(), size_bytes=30 * 1024**2, sha256="b" * 64), key(), authorize=lambda: None)
        assert second.status == "uploading" and len(jobs.store.job_ids()) == 2


def test_disk_write_over_estimate_is_refused_before_output_and_preserves_project(jobs, monkeypatch):
    original = project(jobs)
    before = Path(original.local_path, "project.yaml").read_bytes()
    def exceed(storage, project_id, output, **kwargs):
        raw = jobs.store.read(output.parent.name)
        assert raw["phase_disk_peak_bytes"] > raw["phase_disk_write_limit"] > 0
        kwargs["disk"](raw["phase_disk_write_limit"] + 1)
        output.write_bytes(b"must not be written")
    monkeypatch.setattr("gdp.project_backup_bundle.create_bundle", exceed)
    result = wait(jobs, jobs.start_backup(original.id, ProjectBackupStartInput(request_id=req()), key(), authorize=lambda: None), project_id=original.id)
    assert result.status == "failed" and result.error.code == "limit"
    raw = jobs.store.read(result.id)
    assert not jobs.store.spool(result.id, raw["artifact"]).exists()
    assert raw["phase_disk_peak_bytes"] == 0 and Path(original.local_path, "project.yaml").read_bytes() == before


def test_interrupted_get_keeps_capacity_reservation_until_explicit_cancel(jobs):
    view = restore(jobs)
    with jobs.store.locked():
        raw = jobs.store.read(view.id)
        raw["phase_disk_peak_bytes"], raw["phase_disk_write_limit"] = 1024**2, 512 * 1024
        jobs._update(raw, status="verifying", progress={"phase": "verify"})
    path = jobs.store.path(view.id)
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert jobs.get(view.id, authorize=lambda: None).status == "interrupted"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    token, payload = key(), ProjectBackupActionInput(request_id=req())
    jobs.cancel(view.id, payload, token, authorize=lambda: None)
    assert jobs.store.read(view.id)["phase_disk_peak_bytes"] == 0
    before = path.read_bytes(), path.stat().st_mtime_ns
    jobs.cancel(view.id, payload, token, authorize=lambda: None)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_actual_close_is_interrupted_and_new_service_resumes_only_original_request(jobs):
    from gdp.project_backup_job_lease import JobLease
    original = project(jobs)
    payload, token = ProjectBackupStartInput(request_id=req()), key()
    # Queue behind another kernel owner, then use the real close/event/join
    # path rather than fabricating an interrupted signed record.
    with JobLease(jobs.store.root / "global-worker.lock"):
        first = jobs.start_backup(original.id, payload, token, authorize=lambda: None)
        thread = jobs.workers[first.id][0]
        intent = jobs.store.read(first.id)["intent"]
        jobs.close()
        assert not thread.is_alive() and not jobs._active(first.id)
    stopped = jobs.get(first.id, project_id=original.id, authorize=lambda: None)
    assert stopped.status == "interrupted" and stopped.error.code == "interrupted"
    assert jobs.store.read(first.id)["intent"] == intent
    fresh = ProjectBackupService(jobs.projects)
    try:
        before = {str(path.relative_to(jobs.store.root)): (sha(path.read_bytes()), path.stat().st_mtime_ns)
                  for path in jobs.store.root.rglob("*") if path.is_file()}
        with patch("gdp.project_backup_bundle.create_bundle", side_effect=AssertionError("GET resumed worker")), \
                patch.object(WorkspaceHub, "schedule", side_effect=AssertionError("GET scheduled")):
            assert fresh.get(first.id, project_id=original.id, authorize=lambda: None) == stopped
            assert fresh.by_request(payload.request_id, project_id=original.id, authorize=lambda: None) == stopped
        assert not fresh.workers and fresh.store.read(first.id)["intent"] == intent
        assert {str(path.relative_to(jobs.store.root)): (sha(path.read_bytes()), path.stat().st_mtime_ns)
                for path in jobs.store.root.rglob("*") if path.is_file()} == before
        with pytest.raises(ProjectError) as denied:
            fresh.start_backup(original.id, payload, key(), authorize=lambda: None)
        assert denied.value.code == "project_backup_idempotency_conflict" and not fresh.workers
        resumed = fresh.start_backup(original.id, payload, token, authorize=lambda: None)
        result = wait(fresh, resumed, project_id=original.id)
        assert result.id == first.id and result.status == "ready", result
        assert fresh.store.read(first.id)["intent"] == intent
        assert fresh.store.read(first.id)["attempt"] == 2
    finally:
        fresh.close()


def test_small_project_does_not_require_maximum_archive_free_space(jobs, monkeypatch):
    from types import SimpleNamespace
    original = project(jobs)
    monkeypatch.setattr("gdp.project_backup_store.shutil.disk_usage", lambda path: SimpleNamespace(free=512 * 1024**2))
    result = wait(jobs, jobs.start_backup(original.id, ProjectBackupStartInput(request_id=req()), key(), authorize=lambda: None), project_id=original.id)
    assert result.status == "ready", result


def test_native_stream_stops_before_next_chunk_after_actual_registration_access_is_removed(jobs):
    original = project(jobs)
    Path(original.local_path, "preserved-large.bin").write_bytes(b"x" * (2 * 1024**2 + 1))
    authorize = lambda: jobs.projects.workspace_paths(original.id)
    ready = wait(jobs, jobs.start_backup(original.id, ProjectBackupStartInput(request_id=req()), key(), authorize=authorize), project_id=original.id)
    assert ready.status == "ready", ready
    _, stream = jobs.download(ready.id, original.id, authorize=authorize)
    assert len(next(stream)) == 1024**2
    with jobs.projects._db() as db:
        db.execute("DELETE FROM projects WHERE id=?", (original.id,))
    with pytest.raises(ProjectError) as error:
        next(stream)
    assert error.value.status == 404
    assert Path(original.local_path, "preserved-large.bin").stat().st_size == 2 * 1024**2 + 1
