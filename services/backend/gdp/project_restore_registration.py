"""Empty-destination restore publication and registry-private proof binding.

The durable reservation is signed with an app registry key never included in a
project backup. Filesystem publication may precede SQLite acknowledgement; only
the same restore ticket can finish that reservation after interruption.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import stat
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from collections.abc import Callable

from gdp.blob_files import regular_file
from gdp.contracts import canonical_json
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.project_contracts import ProjectView
from gdp.project_restore_binding import VerifiedProofIdentity
from gdp.project_backup_evidence import legacy_ids

if TYPE_CHECKING:
    from gdp.projects import ProjectStore


def _fail(code: str, message: str = "복원 목적지와 원래 복원 요청을 확인해 주세요.") -> ProjectError:
    return ProjectError("restore_" + code, message, 409)


def _publish_directory(source: Path, target: Path) -> None:
    """An atomic no-replace directory rename, with no empty-folder crash gap."""
    if os.name == "nt":
        source.rename(target)  # Windows rename refuses every existing target.
        return
    if sys.platform.startswith("linux"):
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        rename = getattr(libc, "renameat2", None)
        if rename is not None:
            rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) == 0:
                return
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(target))
    raise _fail("atomic_publish_unavailable", "현재 파일 시스템의 덮어쓰기 없는 원자 복원을 확인할 수 없습니다. 원본과 검증된 복원 사본은 보존했습니다.")


def _publication_budget(check: Callable[[], None], disk: Callable[[int], None] | None = None) -> Any:
    from gdp.project_backup_archive import BackupBudget
    class PublicationBudget(BackupBudget):
        def check(self) -> None:
            super().check()
            check()
    return PublicationBudget(authorize=check, disk=disk)


def _initialize_transfer(transfer: Path, claim: dict[str, Any], check: Callable[[], None], disk: Callable[[int], None] | None) -> None:
    import tempfile
    from gdp.projects import _flush_directory
    # Publish ownership together with the directory; a crash never leaves an
    # ambiguous empty fixed destination that a retry might confuse with a user.
    initial = Path(tempfile.mkdtemp(prefix=".parkd-restore-init-", dir=transfer.parent))
    try:
        check()
        raw = canonical_json(claim)
        if disk is not None:
            disk(len(raw))
        marker = initial / "restore-building.json"
        with marker.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        marker.chmod(0o600)
        _flush_directory(initial)
        check()
        _publish_directory(initial, transfer)
        _flush_directory(transfer.parent)
    finally:
        if initial.exists():
            shutil.rmtree(initial)  # This invocation's unpublished empty/marker copy only.


def _key(store: ProjectStore, *, create: bool = False) -> bytes:
    path = safe_path(store.settings.state_dir / "project-restore-seal.key")
    if create:
        private_directory(store.settings.state_dir)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            pass
        else:
            with os.fdopen(fd, "wb") as handle:
                handle.write(os.urandom(32))
                handle.flush()
                os.fsync(handle.fileno())
    with regular_file(path, private=True) as handle:
        result = handle.read(33)
    if len(result) != 32:
        raise _fail("binding_invalid")
    return result


def _path(store: ProjectStore, project_id: str) -> Path:
    import re
    if not re.fullmatch(r"proj_[a-f0-9]{32}", project_id):
        raise _fail("binding_invalid")
    return safe_path(store.settings.state_dir / "restore-registrations" / (project_id + ".json"))


def read_registration(store: ProjectStore, project_id: str) -> dict[str, Any] | None:
    path = _path(store, project_id)
    if not path.exists():
        return None
    try:
        with regular_file(path, private=True) as handle:
            encoded = handle.read(8 * 1024**2 + 1)
        if len(encoded) > 8 * 1024**2:
            raise ValueError("binding size")
        raw = json.loads(encoded)
        signature = raw.pop("signature")
        if (not isinstance(signature, str) or not hmac.compare_digest(signature, hmac.new(_key(store), canonical_json(raw), hashlib.sha256).hexdigest())
                or raw["format_version"] != 1 or raw["project_id"] != project_id
                or raw["status"] not in {"reserved", "published"} or type(raw["activated"]) is not bool):
            raise ValueError("binding identity")
        for key in ("space", "repo", "state"):
            safe_path(raw[key])
        if raw["repo"] != str(Path(raw["space"]) / "repo") or raw["state"] != str(Path(raw["space"]) / "state"):
            raise ValueError("binding paths")
        return raw
    except (OSError, TypeError, ValueError, KeyError, AttributeError) as error:
        raise _fail("binding_invalid") from error


def _write_registration(store: ProjectStore, raw: dict[str, Any]) -> None:
    import tempfile
    path = _path(store, raw["project_id"])
    private_directory(path.parent)
    encoded = canonical_json({**raw, "signature": hmac.new(_key(store, create=True), canonical_json(raw), hashlib.sha256).hexdigest()})
    if len(encoded) > 8 * 1024**2:
        raise _fail("binding_invalid")
    fd, name = tempfile.mkstemp(prefix="restore-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        from gdp.projects import _flush_directory
        _flush_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def _destination(store: ProjectStore, parent_path: str, name: str) -> Path:
    from gdp.projects import folder_name
    parent = store._local_path(parent_path)
    if not parent.is_dir():
        raise _fail("directory_missing")
    if any((part / "project.yaml").exists() or (part / "repo/project.yaml").exists() for part in (parent, *parent.parents)):
        raise _fail("nested_project")
    return safe_path(parent / folder_name(name))


def review_restore(store: ProjectStore, parent_path: str, name: str, project_id: str) -> dict[str, Any]:
    space = _destination(store, parent_path, name)
    with store.lock, store._db() as db:
        if db.execute("SELECT 1 FROM projects WHERE id=? OR repo=?", (project_id, str(space / "repo"))).fetchone():
            raise _fail("project_conflict", "같은 ID가 이미 등록돼 있습니다. 기존 프로젝트는 보존했습니다.")
        if read_registration(store, project_id) is not None:
            raise _fail("reserved", "이 프로젝트 ID의 복원 요청이 이미 있습니다. 원래 요청에서 이어가 주세요.")
        if space.exists():
            raise _fail("path_exists", "아직 없는 새 폴더 이름을 선택해 주세요. 기존 폴더는 보존했습니다.")
    info = space.parent.stat()
    return {"destination_path": str(space), "parent_path": str(space.parent), "folder_name": space.name,
            "project_id": project_id, "parent_device": info.st_dev, "parent_inode": info.st_ino}


def verified_state_binding(store: ProjectStore, project_id: str) -> VerifiedProofIdentity | None:
    raw = read_registration(store, project_id)
    if raw is None:
        return None
    if raw["status"] != "published":
        raise _fail("incomplete", "복원 등록이 중단됐습니다. 원래 복원 요청에서 이어가 주세요.")
    with store.lock, store._db() as db:
        row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if row is None or row["repo"] != raw["repo"]:
            raise _fail("binding_invalid")
    return VerifiedProofIdentity(project_id=project_id, logical_repo=raw["logical_repo"], logical_state=raw["logical_state"],
        physical_repo=raw["repo"], physical_state=raw["state"], restore_id=raw["restore_id"], stopped=not raw["activated"],
        noop_receipts=tuple(raw["noop_receipts"]), legacy_job_ids=frozenset(raw["legacy_job_ids"]))


def _verify_stage(stage: Path, project_id: str, manifest_digest: str, *, building: bool = False, budget: Any = None) -> Any:
    from gdp.project_backup_archive import parse_manifest, BackupBudget, hash_file
    from gdp.project_backup_state import validate_state
    from gdp.projects import read_metadata
    from gdp.sheet_codec import load_json
    with regular_file(safe_path(stage / "manifest.json"), private=True) as handle:
        encoded = handle.read(32 * 1024**2 + 1)
    if len(encoded) > 32 * 1024**2:
        raise _fail("manifest_invalid")
    manifest = parse_manifest(load_json(encoded))
    if (manifest.project_id != project_id or read_metadata(stage / "repo").id != project_id
            or canonical_json(manifest.model_dump(mode="json")) != encoded or hashlib.sha256(encoded).hexdigest() != manifest_digest):
        raise _fail("manifest_invalid")
    budget = budget or BackupBudget()
    expected = set()
    for item in manifest.files:
        relative = "repo/.git/" + item.path[4:] if item.path.startswith("git/") else item.path
        expected.add(relative)
        target = safe_path(stage / relative)
        if hash_file(target, budget) != (item.sha256, item.size_bytes) or stat.S_IMODE(target.stat().st_mode) != item.mode:
            raise _fail("stage_changed")
    # No new hooks/config/files can appear after archive inspection.
    from gdp.project_backup_archive import inventory
    actual = {name for name, info in inventory(stage, budget).items() if name and stat.S_ISREG(info[2])}
    if actual != expected | {"manifest.json"} | ({"restore-building.json"} if building else set()):
        raise _fail("stage_changed")
    state = manifest.state.model_dump(mode="json")
    validate_state(stage / "state", stage / "repo", project_id, state, budget=budget)
    return manifest


def publish_restored(store: ProjectStore, stage_path: Path, *, project_id: str, parent_path: str, folder_name: str,
                     source_sha256: str, manifest_digest: str, restore_id: str, request_id: str, idempotency_key: str,
                     authorize: Callable[[], None] | None = None, expected_parent: tuple[int, int] | None = None,
                     disk: Callable[[int], None] | None = None) -> ProjectView:
    from gdp.projects import read_metadata, _flush_directory
    if (not re.fullmatch(r"prestore_[a-f0-9]{32}", restore_id)
            or not re.fullmatch(r"[a-f0-9]{64}", source_sha256) or not re.fullmatch(r"[a-f0-9]{64}", manifest_digest)
            or not request_id.startswith("req_") or len(request_id) > 200
            or not 1 <= len(idempotency_key) <= 200 or any(c in request_id + idempotency_key for c in "\0\r\n")):
        raise _fail("invalid_request")
    space = _destination(store, parent_path, folder_name)
    current_parent = space.parent.stat()
    parent_identity = expected_parent or (current_parent.st_dev, current_parent.st_ino)
    def check() -> None:
        if authorize is not None:
            authorize()
        safe_path(space.parent)
        observed_parent = space.parent.stat()
        if (observed_parent.st_dev, observed_parent.st_ino) != parent_identity:
            raise _fail("destination_changed", "검토한 상위 폴더가 바뀌었습니다. 기존 자료는 보존했습니다.")
    claim = {"project_id": project_id, "space": str(space), "source_sha256": source_sha256,
             "manifest_digest": manifest_digest, "restore_id": restore_id, "request_id": request_id,
             "key_hash": hashlib.sha256(idempotency_key.encode()).hexdigest(),
             "parent_device": parent_identity[0], "parent_inode": parent_identity[1]}
    with store.lock, store._db() as db:
        db.execute("BEGIN IMMEDIATE")
        check()
        previous = read_registration(store, project_id)
        if previous is not None:
            if any(previous.get(key) != value for key, value in claim.items()):
                raise _fail("idempotency_conflict")
            if previous["status"] == "published":
                row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
                if row is None or row["repo"] != previous["repo"]:
                    raise _fail("binding_invalid")
                check()
                return store._view(row)
        elif db.execute("SELECT 1 FROM projects WHERE id=? OR repo=?", (project_id, str(space / "repo"))).fetchone():
            raise _fail("project_conflict")
        stage = safe_path(Path(stage_path).absolute())
        if previous is None:
            if space.exists():
                raise _fail("path_exists")
            manifest = _verify_stage(stage, project_id, manifest_digest, budget=_publication_budget(check))
            metadata = manifest.state.model_dump(mode="json")
            jobs = legacy_ids([item.path[6:] for item in manifest.files if item.path.startswith("state/")])
            previous = {"format_version": 1, **claim, "repo": str(space / "repo"), "state": str(space / "state"),
                "logical_repo": metadata["logical_repo"], "logical_state": metadata["logical_state"],
                "status": "reserved", "activated": False, "noop_receipts": metadata["noop_receipts"], "legacy_job_ids": jobs}
            check()
            _write_registration(store, previous)
        if not space.exists():
            # Own sibling staging permits atomic publication across filesystems.
            transfer = safe_path(space.parent / (".parkd-restore-" + restore_id))
            if transfer.exists() and not (transfer / "restore-publication.json").exists():
                building = safe_path(transfer / "restore-building.json")
                with regular_file(building, private=True) as handle:
                    if handle.read(16385) != canonical_json(claim):
                        raise _fail("incomplete")
                # Only this ticket's unpublished derived copy is rebuildable.
                # Uploaded original and verified staging remain intact. Refuse
                # unknown files instead of treating a user folder as disposable.
                from gdp.project_backup_archive import BackupBudget, inventory
                manifest = _verify_stage(stage, project_id, manifest_digest, budget=_publication_budget(check))
                allowed = {"restore-building.json", "manifest.json", "state/restore-stopped.json"}
                allowed.update("repo/.git/" + item.path[4:] if item.path.startswith("git/") else item.path for item in manifest.files)
                allowed_paths = allowed | {"repo", "state"}
                allowed_paths.update("/".join(name.split("/")[:i]) for name in allowed for i in range(1, len(name.split("/"))))
                actual = {name for name in inventory(transfer, BackupBudget()) if name}
                if not actual <= allowed_paths:
                    raise _fail("incomplete")
                check()
                shutil.rmtree(transfer)
            if not transfer.exists():
                _initialize_transfer(transfer, claim, check, disk)
                # Only this newly created unpublished transfer belongs to us.
                try:
                    from gdp.project_backup_archive import BackupBudget, copy_file
                    budget = _publication_budget(check, disk)
                    building = transfer / "restore-building.json"
                    manifest = _verify_stage(stage, project_id, manifest_digest, budget=budget)
                    (transfer / "repo").mkdir(mode=0o700)
                    (transfer / "state").mkdir(mode=0o700)
                    for item in manifest.files:
                        relative = "repo/.git/" + item.path[4:] if item.path.startswith("git/") else item.path
                        sha, size = copy_file(stage / relative, transfer / relative, budget, phase="publish")
                        if (sha, size) != (item.sha256, item.size_bytes):
                            raise _fail("stage_changed")
                        (transfer / relative).chmod(item.mode)
                    copy_file(stage / "manifest.json", transfer / "manifest.json", budget, phase="publish")
                    (transfer / "manifest.json").chmod(0o600)
                    _verify_stage(transfer, project_id, manifest_digest, building=True, budget=budget)
                    journal = transfer / "state/storage.json"
                    if journal.exists():
                        raw = json.loads(journal.read_bytes())
                        raw["repo"] = previous["repo"]
                        budget.write_account(len(canonical_json(raw)))
                        journal.write_bytes(canonical_json(raw))
                    budget.write_account(len(canonical_json({"restore_id": restore_id, "stopped": True})))
                    (transfer / "state/restore-stopped.json").write_bytes(canonical_json({"restore_id": restore_id, "stopped": True}))
                    (transfer / "state/restore-stopped.json").chmod(0o600)
                    for target in (journal, transfer / "state/restore-stopped.json"):
                        if target.exists():
                            with target.open("rb") as handle:
                                os.fsync(handle.fileno())
                    for folder in sorted((path for path in transfer.rglob("*") if path.is_dir()), reverse=True):
                        _flush_directory(folder)
                    marker = transfer / "restore-publication.json"
                    with marker.open("xb") as handle:
                        budget.write_account(len(canonical_json(claim)))
                        handle.write(canonical_json(claim))
                        handle.flush()
                        os.fsync(handle.fileno())
                    marker.chmod(0o600)
                    building.unlink()
                    _flush_directory(transfer)
                except BaseException:
                    # Preserve interrupted unpublished transfer for diagnosis.
                    raise
            marker = transfer / "restore-publication.json"
            if not marker.is_file() or marker.read_bytes() != canonical_json(claim):
                raise _fail("incomplete")
            _verify_prepared(transfer, stage, project_id, manifest_digest, claim, authorize=check)
            check()
            if space.exists():
                raise _fail("path_exists")
            _publish_directory(transfer, space)
            _flush_directory(space.parent)
        marker = safe_path(space / "restore-publication.json")
        with regular_file(marker, private=True) as handle:
            if handle.read(16385) != canonical_json(claim):
                raise _fail("publication_conflict")
        _verify_prepared(space, stage, project_id, manifest_digest, claim, authorize=check)
        metadata_view = read_metadata(space / "repo")
        if metadata_view.id != project_id:
            raise _fail("publication_conflict")
        check()
        row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if row is None:
            store._register(db, space / "repo", metadata_view)
        elif row["repo"] != str(space / "repo"):
            raise _fail("project_conflict")
        # Commit registry before published binding; retry can complete either edge.
        db.commit()
        previous["status"] = "published"
        _write_registration(store, previous)
    return store.get(project_id)


def _verify_prepared(transfer: Path, stage: Path, project_id: str, manifest_digest: str, claim: dict[str, Any], *, authorize: Callable[[], None]) -> None:
    """Recheck an interrupted completed copy before moving or registering it."""
    from gdp.project_backup_archive import BackupBudget, hash_file, inventory
    budget = _publication_budget(authorize)
    manifest = _verify_stage(stage, project_id, manifest_digest, budget=budget)
    expected = {"manifest.json", "restore-publication.json", "state/restore-stopped.json"}
    building = transfer / "restore-building.json"
    if building.exists():
        with regular_file(building, private=True) as handle:
            if handle.read(16385) != canonical_json(claim):
                raise _fail("stage_changed")
        expected.add("restore-building.json")
    for item in manifest.files:
        relative = "repo/.git/" + item.path[4:] if item.path.startswith("git/") else item.path
        expected.add(relative)
        target = safe_path(transfer / relative)
        if relative == "state/storage.json":
            raw = json.loads((stage / relative).read_bytes())
            raw["repo"] = str(Path(claim["space"]) / "repo")
            if target.read_bytes() != canonical_json(raw):
                raise _fail("stage_changed")
        elif hash_file(target, budget) != (item.sha256, item.size_bytes):
            raise _fail("stage_changed")
        if stat.S_IMODE(target.stat().st_mode) != item.mode:
            raise _fail("stage_changed")
    actual = {name for name, info in inventory(transfer, budget).items() if name and stat.S_ISREG(info[2])}
    if (actual != expected or (transfer / "manifest.json").read_bytes() != (stage / "manifest.json").read_bytes()
            or (transfer / "restore-publication.json").read_bytes() != canonical_json(claim)
            or (transfer / "state/restore-stopped.json").read_bytes() != canonical_json({"restore_id": claim["restore_id"], "stopped": True})):
        raise _fail("stage_changed")


def activate_restored(store: ProjectStore, project_id: str, *, expected_restore_id: str,
                      authorize: Callable[[], None] | None = None) -> ProjectView:
    from dataclasses import replace
    from gdp.storage import WorkspaceStorage
    check = authorize or (lambda: None)
    with store.lock:
        check()
        identity = verified_state_binding(store, project_id)
        if identity is None or identity.restore_id != expected_restore_id:
            raise _fail("idempotency_conflict")
    if identity.stopped:
        # A backup worker holds the workspace lock while rechecking the registry.
        # Never wait for that workspace with the registry mutex held.
        storage = WorkspaceStorage(Path(identity.physical_repo), Path(identity.physical_state), proof_identity=replace(identity, stopped=False))
        storage.recover(authorize=check)
        with store.lock:
            check()
            current = verified_state_binding(store, project_id)
            if (current is None or current.restore_id != identity.restore_id
                    or current.physical_repo != identity.physical_repo or current.physical_state != identity.physical_state):
                raise _fail("binding_invalid")
            raw = read_registration(store, project_id)
            assert raw is not None
            raw["activated"] = True
            _write_registration(store, raw)
    return store.get(project_id)
