"""Disk-streamed complete project archives and independent staged verification."""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
import struct
import tempfile
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from gdp.contracts import canonical_json
from gdp.project_backup_archive import (
    ArchiveFile, ArchiveManifest, ArchiveState, parse_manifest, BackupBudget, CHUNK_BYTES, MAX_ARCHIVE_BYTES,
    MAX_CENTRAL_BYTES, MAX_FILES, MAX_MANIFEST_BYTES, Progress, archive_path, copy_file,
    failure, hash_file, inventory, stamp,
)
from gdp.project_backup_git import _portable_git_file, capture_git, final_check_git, safe_config, verify_git
from gdp.project_config import ProjectError, make_private, safe_path
from gdp.projects import read_metadata, utc_now
from gdp.storage import WorkspaceStorage


@dataclass(frozen=True)
class BundleProof:
    path: Path
    sha256: str
    size_bytes: int
    manifest: ArchiveManifest
    manifest_digest: str


@dataclass(frozen=True)
class VerifiedBundle:
    path: Path
    stage_path: Path
    sha256: str
    size_bytes: int
    manifest: ArchiveManifest
    manifest_digest: str


class _DiskWriter:
    """Count ZIP headers, central directory and payload at the actual writer.

    Entry writers must not charge again: ZipFile may buffer or rewrite headers,
    and each physical write is checked here before it reaches the file.
    """
    def __init__(self, handle: BinaryIO, budget: BackupBudget) -> None:
        self.handle, self.budget = handle, budget

    def write(self, data: bytes) -> int:
        self.budget.write_account(len(data))
        return self.handle.write(data)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.handle, name)


def _manifest_bytes(manifest: ArchiveManifest) -> bytes:
    raw = canonical_json(manifest.model_dump(mode="json"))
    if len(raw) > MAX_MANIFEST_BYTES:
        raise failure("manifest_limit", 413)
    return raw


def staged_file(stage: Path, name: str) -> Path:
    archive_path(name)
    return stage / "repo/.git" / name[4:] if name.startswith("git/") else stage / name


def _zip_preflight(path: Path) -> None:
    size = stamp(path)[4]
    if size > MAX_ARCHIVE_BYTES or size < 22:
        raise failure("archive_limit", 413)
    with path.open("rb") as handle:
        handle.seek(size - 22)
        end = handle.read(22)
        if end[:4] != b"PK\x05\x06":
            raise failure("archive_invalid")
        _, disk, central_disk, disk_count, count, central_size, central_offset, comment = struct.unpack("<4s4H2LH", end)
        if disk or central_disk or comment or disk_count != count:
            raise failure("archive_invalid")
        central_end = size - 22
        if count == 65535 or central_size == 0xffffffff or central_offset == 0xffffffff:
            handle.seek(size - 42)
            locator = handle.read(20)
            if locator[:4] != b"PK\x06\x07":
                raise failure("archive_invalid")
            _, zip_disk, offset, disks = struct.unpack("<4sLQL", locator)
            if zip_disk or disks != 1 or offset + 56 != size - 42:
                raise failure("archive_invalid")
            handle.seek(offset)
            record = handle.read(56)
            if (record[:4] != b"PK\x06\x06" or int.from_bytes(record[4:12], "little") != 44
                    or record[16:24] != b"\0" * 8):
                raise failure("archive_invalid")
            disk_count = int.from_bytes(record[24:32], "little")
            count = int.from_bytes(record[32:40], "little")
            central_size = int.from_bytes(record[40:48], "little")
            central_offset = int.from_bytes(record[48:56], "little")
            if disk_count != count:
                raise failure("archive_invalid")
            central_end = offset
        if (not 1 <= count <= MAX_FILES + 1 or central_size > MAX_CENTRAL_BYTES
                or central_offset + central_size != central_end):
            raise failure("archive_limit", 413)


def _zip_layout(path: Path, infos: list[zipfile.ZipInfo], central_start: int) -> None:
    expected_offset = 0
    with path.open("rb") as handle:
        for item in sorted(infos, key=lambda entry: entry.header_offset):
            if (item.header_offset != expected_offset or item.flag_bits & ~0x800 or item.compress_type != zipfile.ZIP_STORED
                    or item.compress_size != item.file_size or item.is_dir() or item.comment):
                raise failure("archive_invalid")
            mode = item.external_attr >> 16
            if stat.S_IFMT(mode) != stat.S_IFREG or stat.S_IMODE(mode) not in {0o600, 0o644, 0o755}:
                raise failure("archive_invalid")
            archive_path(item.filename)
            handle.seek(item.header_offset)
            local = handle.read(30)
            if local[:4] != b"PK\x03\x04":
                raise failure("archive_invalid")
            name_size, extra_size = struct.unpack("<HH", local[26:30])
            name = handle.read(name_size)
            encoding = "utf-8" if item.flag_bits & 0x800 else "cp437"
            if name.decode(encoding) != item.filename:
                raise failure("archive_invalid")
            expected_offset = item.header_offset + 30 + name_size + extra_size + item.compress_size
        if expected_offset != central_start:
            raise failure("archive_invalid")


def _write_entry(archive: zipfile.ZipFile, name: str, source: Path | bytes, mode: int, budget: BackupBudget) -> None:
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.create_system = 3
    info.external_attr = (stat.S_IFREG | mode) << 16
    info.compress_type = zipfile.ZIP_STORED
    if isinstance(source, bytes):
        info.file_size = len(source)
        with archive.open(info, "w", force_zip64=True) as output:
            output.write(source)
        return
    observed = stamp(source)
    info.file_size = observed[4]
    with source.open("rb") as handle, archive.open(info, "w", force_zip64=True) as output:
        while chunk := handle.read(CHUNK_BYTES):
            budget.account(len(chunk), phase="archive")
            output.write(chunk)
    if stamp(source) != observed:
        raise failure("source_changed")


def create_bundle(storage: WorkspaceStorage, project_id: str, output_path: Path, *,
                  authorize: Callable[[], None] | None = None, cancel: Callable[[], bool] | None = None,
                  progress: Progress | None = None, disk: Callable[[int], None] | None = None) -> BundleProof:
    from gdp.project_backup_state import capture_state, final_check_state
    budget = BackupBudget(authorize=authorize, cancel=cancel, progress=progress, disk=disk)
    budget.publish()
    output_path = safe_path(output_path.absolute())
    if output_path.exists() or not output_path.parent.is_dir():
        raise failure("destination_exists")
    if output_path.is_relative_to(storage.repo) or output_path.is_relative_to(storage.state):
        raise failure("destination_scope")
    temporary = output_path.parent / (output_path.name + ".part-" + uuid.uuid4().hex)
    try:
        if read_metadata(storage.repo).id != project_id:
            raise failure("project_identity")
        with tempfile.TemporaryDirectory(prefix="backup-build-", dir=output_path.parent) as folder:
            stage = Path(folder)
            (stage / "repo").mkdir(mode=0o700)
            original = inventory(storage.repo, budget, skip_git=True)
            files = []
            total = 0
            for name, observed in original.items():
                if not name:
                    continue
                if stat.S_ISDIR(observed[2]):
                    make_private(stage / "repo" / name)
                    continue
                total += observed[4]
                if total > MAX_ARCHIVE_BYTES:
                    raise failure("archive_limit", 413)
                digest, size = copy_file(storage.repo / name, stage / "repo" / name, budget)
                mode = 0o755 if observed[2] & 0o111 else 0o644
                os.chmod(stage / "repo" / name, mode)
                files.append(ArchiveFile(path="repo/" + name, size_bytes=size, sha256=digest, mode=mode))
            git_capture = capture_git(storage.repo, stage / "git", budget=budget)
            for name, observed in inventory(stage / "git", budget).items():
                if name and stat.S_ISREG(observed[2]):
                    digest, size = hash_file(stage / "git" / name, budget)
                    files.append(ArchiveFile(path="git/" + name, size_bytes=size, sha256=digest, mode=0o600))
            state = capture_state(storage, stage / "state", budget=budget)
            files.extend(ArchiveFile.model_validate(item) for item in state["_files"])
            values = {key: value for key, value in state.items() if not key.startswith("_")}
            manifest = ArchiveManifest(project_id=project_id, created_at=utc_now(), files=sorted(files, key=lambda f: f.path),
                git=git_capture.manifest, state=ArchiveState.model_validate(values))
            manifest_raw = _manifest_bytes(manifest)
            budget.start_phase()
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as output:
                with zipfile.ZipFile(_DiskWriter(output, budget), "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
                    _write_entry(archive, "manifest.json", manifest_raw, 0o600, budget)
                    for item in manifest.files:
                        _write_entry(archive, item.path, stage / item.path, item.mode, budget)
                output.flush()
                os.fsync(output.fileno())
            if temporary.stat().st_size > MAX_ARCHIVE_BYTES:
                raise failure("archive_limit", 413)
            if inventory(storage.repo, budget, skip_git=True) != original:
                raise failure("source_changed")
            final_check_git(storage.repo, git_capture, budget=budget)
            final_check_state(storage, state, budget=budget)
            proof = inspect_bundle(temporary, stage / "independent", authorize=authorize, cancel=cancel, progress=progress, disk=disk)
            # A completed independent verification is a separate bounded phase.
            budget = BackupBudget(authorize=authorize, cancel=cancel, progress=progress, disk=disk)
            with storage.locked():
                budget.publish()
                if output_path.exists():
                    raise failure("destination_exists")
                # Hard-link publication cannot replace a file won by another writer.
                os.link(temporary, output_path, follow_symlinks=False)
                temporary.unlink()
            if os.name != "nt":
                directory_fd = os.open(output_path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            return BundleProof(output_path, proof.sha256, proof.size_bytes, manifest, proof.manifest_digest)
    except ProjectError:
        raise
    except (OSError, ValueError, UnicodeError, zipfile.BadZipFile, KeyError, TypeError) as error:
        raise failure("invalid") from error
    finally:
        temporary.unlink(missing_ok=True)
        if authorize is not None:
            authorize()


def inspect_bundle(bundle_path: Path, stage_path: Path, *, authorize: Callable[[], None] | None = None,
                   cancel: Callable[[], bool] | None = None, progress: Progress | None = None,
                   disk: Callable[[int], None] | None = None) -> VerifiedBundle:
    from gdp.project_backup_state import validate_state
    budget = BackupBudget(authorize=authorize, cancel=cancel, progress=progress, disk=disk)
    budget.publish()
    bundle_path, stage_path = safe_path(bundle_path.absolute()), safe_path(stage_path.absolute())
    observed = stamp(bundle_path)
    try:
        _zip_preflight(bundle_path)
        digest, size = hash_file(bundle_path, budget)
        with zipfile.ZipFile(bundle_path) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if len(names) != len(set(names)) or len({x.casefold() for x in names}) != len(names):
                raise failure("archive_invalid")
            _zip_layout(bundle_path, infos, archive.start_dir)
            metadata = archive.getinfo("manifest.json")
            if metadata.file_size > MAX_MANIFEST_BYTES:
                raise failure("manifest_limit", 413)
            raw = archive.read(metadata)
            manifest = parse_manifest(raw)
            if raw != _manifest_bytes(manifest) or set(names) != {"manifest.json", *(f.path for f in manifest.files)}:
                raise failure("manifest_invalid")
            if stage_path.exists():
                raise failure("destination_exists")
            stage_path.mkdir(mode=0o700)
            (stage_path / "repo").mkdir(mode=0o700)
            (stage_path / "state").mkdir(mode=0o700)
            (stage_path / "git").mkdir(mode=0o700)
            budget.write_account(len(raw))
            (stage_path / "manifest.json").write_bytes(raw)
            os.chmod(stage_path / "manifest.json", 0o600)
            for item in manifest.files:
                if item.path.startswith("git/") and item.path != "git/config" and not _portable_git_file(item.path[4:]):
                    raise failure("unsafe_git_config")
                info = archive.getinfo(item.path)
                if info.file_size != item.size_bytes or stat.S_IMODE(info.external_attr >> 16) != item.mode:
                    raise failure("manifest_invalid")
                target = stage_path / item.path
                make_private(target.parent)
                value, count = hashlib.sha256(), 0
                with archive.open(info) as source, target.open("xb") as output:
                    while chunk := source.read(CHUNK_BYTES):
                        budget.account(len(chunk), phase="extract")
                        count += len(chunk)
                        if count > item.size_bytes:
                            raise failure("manifest_invalid")
                        value.update(chunk)
                        budget.write_account(len(chunk))
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                os.chmod(target, item.mode)
                if value.hexdigest() != item.sha256 or count != item.size_bytes:
                    raise failure("manifest_invalid")
            shutil.move(str(stage_path / "git"), stage_path / "repo/.git")
            if (stage_path / "repo/.git/config").read_bytes() != safe_config(manifest.git.object_format):
                raise failure("unsafe_git_config")
            actual_git = verify_git(stage_path / "repo", budget)
            if actual_git != manifest.git or read_metadata(stage_path / "repo").id != manifest.project_id:
                raise failure("manifest_invalid")
            validate_state(stage_path / "state", stage_path / "repo", manifest.project_id,
                manifest.state.model_dump(mode="json"), budget=budget)
            if stamp(bundle_path) != observed:
                raise failure("source_changed")
            budget.publish()
            return VerifiedBundle(bundle_path, stage_path, digest, size, manifest, hashlib.sha256(raw).hexdigest())
    except ProjectError:
        raise
    except (OSError, ValueError, UnicodeError, zipfile.BadZipFile, KeyError, TypeError, RuntimeError) as error:
        raise failure("invalid") from error
    finally:
        if authorize is not None:
            authorize()
