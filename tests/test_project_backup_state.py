"""Real portable proof identity and stopped restore, without running providers."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from gdp.contracts import canonical_json
from gdp.git_snapshot import GitAuthor
from gdp.document_import_contracts import DocumentImportPrepareInput
from gdp.document_import_service import DocumentImportService
from gdp.document_import_source import DocumentImportSourceStore
from gdp.document_import_store import DocumentImportStore
from gdp.project_backup_archive import BackupBudget
from gdp.project_backup_bundle import create_bundle, inspect_bundle
from gdp.project_backup_state import capture_state, final_check_state, validate_state
from gdp.project_config import ProjectError, ProjectSettings
from gdp.project_contracts import CreateProject
from gdp.projects import ProjectStore
from gdp.mutation import MutationEngine
from gdp.storage import WorkspaceStorage

pytestmark = pytest.mark.integration


@pytest.fixture
def space(tmp_path):
    parent = tmp_path / "user-projects"
    parent.mkdir()
    store = ProjectStore(ProjectSettings(state_dir=tmp_path / "source-registry", default_parent=parent))
    view = store.create(CreateProject(name="원형 기획", parent_path=str(parent), folder_name="source"), "create-source")
    repo, state = store.workspace_paths(view.id)
    storage = WorkspaceStorage(repo, state)
    storage.status()
    return store, view.id, storage


def backup(space, tmp_path):
    _, project_id, storage = space
    bundle = create_bundle(storage, project_id, tmp_path / "project.parkd.zip")
    verified = inspect_bundle(bundle.path, tmp_path / "verified")
    target = ProjectStore(ProjectSettings(state_dir=tmp_path / "target-registry", default_parent=tmp_path))
    payload = dict(project_id=project_id, parent_path=str(tmp_path), folder_name="restored",
        source_sha256=bundle.sha256, manifest_digest=verified.manifest_digest,
        restore_id="prestore_" + "1" * 32, request_id="req_restore", idempotency_key="restore-key",
        expected_parent=(tmp_path.stat().st_dev, tmp_path.stat().st_ino))
    return bundle, verified, target, payload


def test_state_capture_preserves_unknown_bytes_and_noop_but_omits_host_authority(space, tmp_path):
    _, project_id, storage = space
    private = storage.state / "future-state"
    private.mkdir(mode=0o700)
    (private / "opaque.bin").write_bytes(b"\x00future\xff")
    (private / "opaque.bin").chmod(0o600)
    for name in ("search-cache", "ai-execution"):
        (storage.state / name).mkdir(mode=0o700)
        (storage.state / name / "not-portable").write_bytes(b"runtime-only")
    noop = storage.save({}, {}, operation_id="op_noop", request_id="req_noop", idempotency_key="noop-key", fingerprint="noop-fingerprint", message="no change")
    with patch.object(storage, "_recover", side_effect=AssertionError("recover")), patch.object(storage, "commit_selected", side_effect=AssertionError("commit_selected")):
        meta = capture_state(storage, tmp_path / "state-copy", budget=BackupBudget())
        final_check_state(storage, meta, budget=BackupBudget())
    assert (tmp_path / "state-copy/future-state/opaque.bin").read_bytes() == b"\x00future\xff"
    assert not (tmp_path / "state-copy/ai-execution").exists() and not (tmp_path / "state-copy/search-cache").exists()
    assert meta["noop_receipts"][0]["request_id"] == noop["request_id"] and meta["project_id"] == project_id


def test_named_editor_uncommitted_save_and_commit_receipt_survive_backup(space, tmp_path):
    store, project_id, created = space
    storage = WorkspaceStorage(created.repo, created.state, author=GitAuthor("Fixture", "fixture@example.invalid"))
    def save(number):
        storage.save({f"docs/saved-{number}.md": b"saved\n"}, {f"docs/saved-{number}.md": None}, operation_id=f"op_{number}",
            request_id=f"req_{number}", idempotency_key=f"save-{number}", fingerprint=f"print-{number}", message="Saved change")
    storage.set_local_contributor("기획 담당")
    save(1)
    storage.commit_selected(["docs/saved-1.md"], "첫 커밋", idempotency_key="commit-1",
        expected_generation=storage.status()["generation"])
    save(2)
    storage.save({}, {}, operation_id="op_noop", request_id="req_noop", idempotency_key="noop-key", fingerprint="noop-print", message="no change")
    journal = json.loads((storage.state / "storage.json").read_bytes())
    assert journal["local_contributor"] == journal["pending"][0]["contributor"] == "기획 담당" and len(journal["commit_receipts"]) == 1
    _, verified, _, _ = backup((store, project_id, storage), tmp_path)
    assert json.loads((verified.stage_path / "state/storage.json").read_bytes()) == journal
    assert verified.manifest.state.pending_count == 1 and verified.manifest.state.saved
    # The manifest format is unchanged, so earlier releases still read these receipts.
    assert "contributor" not in verified.manifest.state.noop_receipts[0].model_dump()


@pytest.mark.parametrize("damage", [
    lambda value: value.update(local_contributor="line\nbreak"),
    lambda value: value["pending"][0].update(contributor=7),
    lambda value: value.update(commit_receipts=[{"key": "x", "fingerprint": "y", "result": {}}]),
    lambda value: value.update(unknown_field=True),
])
def test_unknown_or_malformed_journal_fields_still_refuse_backup(space, tmp_path, damage):
    storage = space[2]
    storage.save({"docs/a.md": b"a\n"}, {"docs/a.md": None}, operation_id="op_a", request_id="req_a",
        idempotency_key="key-a", fingerprint="print-a", message="Saved change")
    path = storage.state / "storage.json"
    journal = json.loads(path.read_bytes())
    damage(journal)
    path.write_bytes(canonical_json(journal))
    with pytest.raises(ProjectError):
        capture_state(storage, tmp_path / "state-copy", budget=BackupBudget())


@pytest.mark.parametrize("fault", ["change", "add", "remove", "noop"])
def test_capture_final_check_rejects_source_state_races(space, tmp_path, fault):
    storage = space[2]
    meta = capture_state(storage, tmp_path / "state-copy", budget=BackupBudget())
    if fault == "change":
        (storage.state / "storage.json").write_bytes((storage.state / "storage.json").read_bytes() + b" ")
    elif fault == "add":
        (storage.state / "new-file").write_bytes(b"new")
        (storage.state / "new-file").chmod(0o600)
    elif fault == "remove":
        (storage.state / "storage.json").unlink()
    else:
        storage._noop["new"] = {"operation_id": "op_new", "request_id": "req_new", "key": "new", "fingerprint": "same", "message": "noop", "generation": 0, "files": {}, "expected": {}, "saved": True}
    with pytest.raises(ProjectError):
        final_check_state(storage, meta, budget=BackupBudget())


@pytest.mark.parametrize("fault", ["symlink", "hardlink", "public", "credentials"])
def test_state_rejects_unsafe_paths_or_unexpected_authentication(space, tmp_path, fault):
    storage = space[2]
    path = storage.state / ("auth.json" if fault == "credentials" else "opaque")
    if fault == "symlink":
        path.symlink_to(storage.state / "storage.json")
    elif fault == "hardlink":
        os.link(storage.state / "storage.json", path)
    else:
        path.write_bytes(b"do not export credentials")
        path.chmod(0o644 if fault == "public" else 0o600)
    with pytest.raises(ProjectError):
        capture_state(storage, tmp_path / "state-copy", budget=BackupBudget())


def test_real_restore_keeps_signed_upload_review_noop_and_physical_isolation(space, tmp_path):
    _, project_id, storage = space
    engine = MutationEngine(storage)
    imports = DocumentImportService(engine, project_id)
    source = imports.source_store.save(b"\xef\xbb\xbf# raw\r\n<script>no execution</script>\nlast", key="source-key", request_id="req_source")
    review = imports.prepare(DocumentImportPrepareInput(request_id="req_prepare", source_id=source.id,
        expected_source_sha256=source.sha256, mode="new", title="원형"), key="prepare-key")
    storage.save({}, {}, operation_id="op_noop", request_id="req_noop", idempotency_key="noop-key", fingerprint="noop-fingerprint", message="no change")
    executable = storage.repo / "untracked-tool.sh"
    executable.write_bytes(b"#!/bin/sh\nexit 0\n")
    executable.chmod(0o755)
    source_journal = (storage.state / "storage.json").read_bytes()
    _, verified, target, payload = backup(space, tmp_path)
    restored = target.publish_restored(verified.stage_path, **payload)
    repo, state = target.workspace_paths(project_id)
    identity = target.verified_state_binding(project_id)
    clone = WorkspaceStorage(repo, state, proof_identity=identity)
    assert restored.id == project_id and clone.restore_stopped
    assert clone.repo != storage.repo and clone.state != storage.state
    assert clone.proof_repo == str(storage.repo) and clone.proof_state == str(storage.state)
    assert DocumentImportSourceStore(clone, project_id).read(source.id) == imports.source_store.read(source.id)
    assert DocumentImportStore(clone, project_id).read(review.id) == imports.store.read(review.id)
    assert json.loads((state / "storage.json").read_bytes())["repo"] == str(repo)
    assert (storage.state / "storage.json").read_bytes() == source_journal
    assert (repo / executable.name).read_bytes() == executable.read_bytes() and (repo / executable.name).stat().st_mode & 0o111
    with pytest.raises(ProjectError, match="작업 시작"):
        clone.commit_selected(["project.yaml"], "복원 전 커밋", expected_generation=0)
    with patch.object(WorkspaceStorage, "commit_selected", side_effect=AssertionError("commit_selected")):
        target.activate_restored(project_id, expected_restore_id=payload["restore_id"])
    active = WorkspaceStorage(repo, state, proof_identity=target.verified_state_binding(project_id))
    receipt = active.lookup("noop-key", "req_noop", "noop-fingerprint")
    assert receipt["committed"] and receipt["changed_paths"] == []
    assert review.id in active.proof_identity.legacy_job_ids  # type: ignore[union-attr]


def test_no_raw_path_transplant_can_validate_old_import_identity(space, tmp_path):
    _, project_id, storage = space
    source = DocumentImportSourceStore(storage, project_id).save(b"# raw", key="source", request_id="req_source")
    _, verified, target, payload = backup(space, tmp_path)
    target.publish_restored(verified.stage_path, **payload)
    repo, state = target.workspace_paths(project_id)
    with pytest.raises(ProjectError):
        DocumentImportSourceStore(WorkspaceStorage(repo, state), project_id).read(source.id)
    foreign_registry = ProjectStore(ProjectSettings(state_dir=tmp_path / "foreign-registry", default_parent=tmp_path))
    with pytest.raises(ProjectError, match="복원"):
        foreign_registry.connect(str(repo))


def test_same_restore_replays_but_other_ticket_and_existing_source_id_do_not(space, tmp_path):
    source_store, project_id, _ = space
    _, verified, target, payload = backup(space, tmp_path)
    before = source_store.list()
    with pytest.raises(ProjectError):
        source_store.review_restore(str(tmp_path), "other", project_id)
    assert source_store.list() == before
    first = target.publish_restored(verified.stage_path, **payload)
    assert target.publish_restored(verified.stage_path, **payload).id == first.id
    with pytest.raises(ProjectError):
        target.publish_restored(verified.stage_path, **{**payload, "idempotency_key": "different"})
    assert len(target.list()) == 1


@pytest.mark.parametrize("fault", ["bytes", "mode", "hook"])
def test_publish_rechecks_verified_stage_and_preserves_destination(space, tmp_path, fault):
    _, verified, target, payload = backup(space, tmp_path)
    if fault == "bytes":
        (verified.stage_path / "repo/project.yaml").write_bytes(b"changed")
    elif fault == "mode":
        (verified.stage_path / "repo/project.yaml").chmod(0o755)
    else:
        path = verified.stage_path / "repo/.git/hooks"
        path.mkdir()
        (path / "post-checkout").write_bytes(b"#!/bin/sh\nexit 99\n")
    with pytest.raises((ProjectError, ValueError)):
        target.publish_restored(verified.stage_path, **payload)
    assert not (tmp_path / "restored").exists() and target.list() == []


def test_current_denial_and_existing_user_folder_do_not_publish(space, tmp_path):
    _, verified, target, payload = backup(space, tmp_path)
    def denied():
        raise ProjectError("forbidden", "denied", 403)
    with pytest.raises(ProjectError, match="denied"):
        target.publish_restored(verified.stage_path, **payload, authorize=denied)
    existing = tmp_path / "restored"
    existing.mkdir()
    (existing / "user-file").write_bytes(b"user")
    with pytest.raises(ProjectError):
        target.publish_restored(verified.stage_path, **payload)
    assert (existing / "user-file").read_bytes() == b"user" and target.list() == []


def test_binding_tamper_stays_stopped_and_does_not_recover(space, tmp_path):
    _, project_id, _ = space
    _, verified, target, payload = backup(space, tmp_path)
    target.publish_restored(verified.stage_path, **payload)
    path = target.settings.state_dir / "restore-registrations" / (project_id + ".json")
    raw = json.loads(path.read_bytes())
    raw["activated"] = True
    path.write_bytes(canonical_json(raw))
    with patch.object(WorkspaceStorage, "recover", side_effect=AssertionError("recover")), pytest.raises(ProjectError):
        target.activate_restored(project_id, expected_restore_id=payload["restore_id"])


def test_unknown_private_bytes_and_invalid_discarded_source_survive_full_bundle(space, tmp_path):
    _, project_id, storage = space
    store = DocumentImportSourceStore(storage, project_id)
    source = store.save(b"\xff\x00invalid MD original", key="invalid", request_id="req_invalid")
    unknown = storage.state / "future-binary"
    unknown.write_bytes(b"\x00\xffretain opaque")
    unknown.chmod(0o600)
    _, verified, target, payload = backup(space, tmp_path)
    target.publish_restored(verified.stage_path, **payload)
    repo, state = target.workspace_paths(project_id)
    clone = WorkspaceStorage(repo, state, proof_identity=target.verified_state_binding(project_id))
    assert (state / unknown.name).read_bytes() == unknown.read_bytes()
    assert DocumentImportSourceStore(clone, project_id).read(source.id) == store.read(source.id)
    assert not any("seal" in f.path or "ai-execution/" in f.path for f in verified.manifest.files)


@pytest.mark.parametrize("edge", ["building-leftover", "before-rename", "after-rename", "after-registration"])
def test_exact_restore_restarts_across_publication_crash_edges(space, tmp_path, edge):
    _, project_id, _ = space
    _, verified, target, payload = backup(space, tmp_path)
    from gdp import project_restore_registration as registration
    publish = registration._publish_directory
    write = registration._write_registration
    def interrupted_publish(source, destination):
        if destination != tmp_path / "restored":
            return publish(source, destination)
        if edge == "building-leftover":
            marker = source / "restore-publication.json"
            (source / "restore-building.json").write_bytes(marker.read_bytes())
            (source / "restore-building.json").chmod(0o600)
        if edge == "after-rename":
            publish(source, destination)
        raise RuntimeError("simulated process stop")
    def interrupted_write(store, raw):
        if raw["status"] == "published":
            raise RuntimeError("simulated process stop")
        write(store, raw)
    if edge == "after-registration":
        guard = patch.object(registration, "_write_registration", interrupted_write)
    else:
        guard = patch.object(registration, "_publish_directory", interrupted_publish)
    with guard, pytest.raises(RuntimeError, match="process stop"):
        target.publish_restored(verified.stage_path, **payload)
    cold = ProjectStore(target.settings)
    result = cold.publish_restored(verified.stage_path, **payload)
    assert result.id == project_id and len(cold.list()) == 1
    assert cold.verified_state_binding(project_id).stopped


def test_reviewed_parent_replacement_cannot_receive_published_data(space, tmp_path):
    _, verified, target, payload = backup(space, tmp_path)
    parent = tmp_path / "chosen-parent"
    parent.mkdir()
    reviewed = target.review_restore(str(parent), "restored", space[1])
    parent.rename(tmp_path / "original-parent")
    parent.mkdir()
    with pytest.raises(ProjectError, match="상위 폴더"):
        target.publish_restored(verified.stage_path, **{**payload, "parent_path": str(parent),
            "expected_parent": (reviewed["parent_device"], reviewed["parent_inode"])})
    assert list(parent.iterdir()) == [] and target.list() == []


def test_atomic_publish_never_replaces_a_user_empty_directory(tmp_path):
    from gdp.project_restore_registration import _publish_directory
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    (source / "generated").write_bytes(b"private")
    target.mkdir()
    with pytest.raises(OSError):
        _publish_directory(source, target)
    assert list(target.iterdir()) == [] and (source / "generated").read_bytes() == b"private"


def test_foreign_windows_origin_is_opaque_evidence_never_opened_on_this_host(space, tmp_path):
    storage = space[2]
    meta = capture_state(storage, tmp_path / "state-copy", budget=BackupBudget())
    public = {key: value for key, value in meta.items() if not key.startswith("_")}
    public["logical_repo"], public["logical_state"] = "C:\\Users\\planner\\repo", "C:\\Users\\planner\\private-state"
    validate_state(tmp_path / "state-copy", storage.repo, space[1], public, budget=BackupBudget())


def test_initialized_state_capture_and_verification_emit_only_public_progress_phases(space, tmp_path):
    from gdp.project_backup_contracts import ProjectBackupProgress
    observations = []
    def progress(done, total, phase):
        observations.append(ProjectBackupProgress(phase=phase, processed_bytes=done, total_bytes=total))
    create_bundle(space[2], space[1], tmp_path / "progress.zip", progress=progress)
    assert observations and any(item.phase == "state" for item in observations)


def test_activation_does_not_hold_registry_mutex_while_waiting_for_workspace_recovery(space, tmp_path):
    _, verified, target, payload = backup(space, tmp_path)
    target.publish_restored(verified.stage_path, **payload)
    entered, release = threading.Event(), threading.Event()
    recover = WorkspaceStorage.recover
    def blocked(storage, **kwargs):
        entered.set()
        assert release.wait(5)
        return recover(storage, **kwargs)
    with patch.object(WorkspaceStorage, "recover", blocked), ThreadPoolExecutor(max_workers=1) as workers:
        future = workers.submit(target.activate_restored, space[1], expected_restore_id=payload["restore_id"])
        assert entered.wait(5)
        acquired = target.lock.acquire(blocking=False)
        try:
            assert acquired
        finally:
            if acquired:
                target.lock.release()
            release.set()
        assert future.result(timeout=10).id == space[1]


def test_interrupted_owned_partial_copy_can_retry_without_discarding_uploaded_or_verified_original(space, tmp_path):
    _, verified, target, payload = backup(space, tmp_path)
    calls = 0
    def interrupted(size):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OSError("interrupted disk copy")
    with pytest.raises(OSError):
        target.publish_restored(verified.stage_path, **payload, disk=interrupted)
    assert verified.path.exists() and verified.stage_path.exists() and not (tmp_path / "restored").exists()
    result = target.publish_restored(verified.stage_path, **payload)
    assert result.id == space[1] and verified.path.exists() and verified.stage_path.exists()


def test_unknown_empty_user_directory_in_interrupted_transfer_is_preserved(space, tmp_path):
    _, verified, target, payload = backup(space, tmp_path)
    def interrupted(size):
        if size > 0:
            # Initial marker writes first; interrupt the first data copy later.
            interrupted.calls += 1
            if interrupted.calls == 2:
                raise OSError("interrupted copy")
    interrupted.calls = 0
    with pytest.raises(OSError):
        target.publish_restored(verified.stage_path, **payload, disk=interrupted)
    transfer = tmp_path / (".parkd-restore-" + payload["restore_id"])
    (transfer / "unknown-user-directory").mkdir()
    with pytest.raises(ProjectError):
        target.publish_restored(verified.stage_path, **payload)
    assert (transfer / "unknown-user-directory").is_dir() and not (tmp_path / "restored").exists()
