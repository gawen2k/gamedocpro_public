"""Closed portable archive records and bounded, cancellable disk operations."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from gdp.project_config import ProjectError, make_private

MAX_ARCHIVE_BYTES = 32 * 1024**3
MAX_FILE_BYTES = 16 * 1024**3
MAX_FILES = 200000
MAX_MANIFEST_BYTES = 32 * 1024**2
MAX_CENTRAL_BYTES = 64 * 1024**2
MAX_OBJECTS = 200000
MAX_PHASE_SECONDS = 300
CHUNK_BYTES = 1024**2
Progress = Callable[[int, int, str], None]
_HASH = re.compile(r"[a-f0-9]{64}\Z")
_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?\Z", re.I)


def failure(code: str, status: int = 409) -> ProjectError:
    return ProjectError("project_backup_" + code, "전체 프로젝트 보존 묶음의 완전성과 안전한 복원 조건을 확인해 주세요.", status)


def archive_path(value: str) -> str:
    if (not isinstance(value, str) or not value or len(value.encode("utf-8")) > 4096
            or "\\" in value or any(ord(c) < 32 or c in '<>:"|?*' for c in value)):
        raise ValueError("unsafe portable path")
    parts = value.split("/")
    if any(not p or p in {".", ".."} or p.endswith((".", " ")) or _RESERVED.fullmatch(p) for p in parts):
        raise ValueError("unsafe portable path")
    if PurePosixPath(value).is_absolute():
        raise ValueError("absolute portable path")
    return value


class ArchiveModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ArchiveFile(ArchiveModel):
    path: str
    size_bytes: int = Field(ge=0, le=MAX_FILE_BYTES)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    mode: Literal[384, 420, 493]

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        archive_path(value)
        if not value.startswith(("repo/", "git/", "state/")):
            raise ValueError("closed archive roots")
        if value.startswith("repo/.git/") or value == "repo/.git":
            raise ValueError("git has a dedicated archive root")
        return value


class ArchiveRef(ArchiveModel):
    name: str = Field(min_length=6, max_length=4096)
    oid: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        archive_path(value)
        if not value.startswith("refs/"):
            raise ValueError("fixed ref namespace")
        return value


class ArchiveLFS(ArchiveModel):
    oid: str = Field(pattern=r"^[a-f0-9]{64}$")
    size_bytes: int = Field(ge=0, le=MAX_FILE_BYTES)


class ArchiveGit(ArchiveModel):
    object_format: Literal["sha1", "sha256"]
    head: str = Field(min_length=1, max_length=4096)
    refs: list[ArchiveRef] = Field(max_length=MAX_FILES)
    object_count: int = Field(ge=0, le=MAX_OBJECTS)
    lfs_objects: list[ArchiveLFS] = Field(max_length=MAX_FILES)
    index_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    index_size_bytes: int | None = Field(default=None, ge=0, le=MAX_FILE_BYTES)

    @model_validator(mode="after")
    def consistent(self) -> ArchiveGit:
        width = 40 if self.object_format == "sha1" else 64
        if self.head.startswith("ref: "):
            ArchiveRef(name=self.head[5:], oid="0" * width)
        elif not re.fullmatch(r"[a-f0-9]{" + str(width) + "}", self.head):
            raise ValueError("head identity")
        if (self.refs != sorted(self.refs, key=lambda x: x.name)
                or len({x.name for x in self.refs}) != len(self.refs)
                or any(len(x.oid) != width for x in self.refs)
                or self.lfs_objects != sorted(self.lfs_objects, key=lambda x: x.oid)
                or len({x.oid for x in self.lfs_objects}) != len(self.lfs_objects)
                or (self.index_sha256 is None) != (self.index_size_bytes is None)):
            raise ValueError("git evidence shape")
        return self


class ArchiveNoop(ArchiveModel):
    operation_id: str = Field(min_length=1, max_length=4096)
    request_id: str = Field(min_length=1, max_length=4096)
    key: str = Field(min_length=1, max_length=4096)
    fingerprint: str = Field(min_length=1, max_length=4096)
    message: str = Field(min_length=1, max_length=4096)
    generation: int = Field(ge=0, le=9007199254740991)
    files: dict[str, None]
    expected: dict[str, None]
    saved: Literal[True]

    @model_validator(mode="after")
    def empty_files(self) -> ArchiveNoop:
        if self.files or self.expected:
            raise ValueError("no-op cannot publish files")
        return self


class ArchiveState(ArchiveModel):
    format_version: Literal[1]
    project_id: str = Field(pattern=r"^proj_[a-f0-9]{32}$")
    storage_mode: Literal["local"]
    captured_repo: str = Field(min_length=1, max_length=4096)
    captured_state: str = Field(min_length=1, max_length=4096)
    logical_repo: str = Field(min_length=1, max_length=4096)
    logical_state: str = Field(min_length=1, max_length=4096)
    inventory_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    file_count: int = Field(ge=0, le=MAX_FILES)
    total_bytes: int = Field(ge=0, le=MAX_ARCHIVE_BYTES)
    journal_sha256: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    pending_count: int = Field(ge=0, le=9007199254740991)
    saved: bool
    problem: str | None = Field(max_length=128)
    excluded: list[str] = Field(max_length=MAX_FILES)
    noop_receipts: list[ArchiveNoop] = Field(max_length=1024)

    @model_validator(mode="after")
    def bounded(self) -> ArchiveState:
        if len(self.model_dump_json().encode()) > 4 * 1024**2:
            raise ValueError("portable state metadata limit")
        for path in self.excluded:
            archive_path(path)
        return self


class ArchiveManifest(ArchiveModel):
    format_version: Literal[1] = 1
    profile: Literal["parkd-project-backup-v1"] = "parkd-project-backup-v1"
    project_id: str = Field(pattern=r"^proj_[a-f0-9]{32}$")
    created_at: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}T.*Z$")
    files: list[ArchiveFile] = Field(max_length=MAX_FILES)
    git: ArchiveGit
    state: ArchiveState
    omitted: list[Literal["search-cache", "ai-runtime"]] = ["search-cache", "ai-runtime"]

    @model_validator(mode="after")
    def file_set(self) -> ArchiveManifest:
        names = [f.path for f in self.files]
        if (names != sorted(names) or len(set(names)) != len(names)
                or len({p.casefold() for p in names}) != len(names)
                or sum(f.size_bytes for f in self.files) > MAX_ARCHIVE_BYTES
                or self.omitted != ["search-cache", "ai-runtime"]):
            raise ValueError("archive inventory")
        names_set = set(names)
        if self.state.project_id != self.project_id:
            raise ValueError("state project identity")
        if any("/".join(p.split("/")[:i]) in names_set for p in names for i in range(1, len(p.split("/")))):
            raise ValueError("file directory collision")
        return self


def parse_manifest(source: bytes | dict[str, Any]) -> ArchiveManifest:
    return ArchiveManifest.model_validate_json(source) if isinstance(source, bytes) else ArchiveManifest.model_validate(source)


PROJECT_BACKUP_ARCHIVE_SCHEMAS = {"project-backup-manifest": ArchiveManifest}


class BackupBudget:
    def __init__(self, *, authorize: Callable[[], None] | None = None,
                 cancel: Callable[[], bool] | None = None, progress: Progress | None = None,
                 disk: Callable[[int], None] | None = None) -> None:
        self.deadline = time.monotonic() + MAX_PHASE_SECONDS
        self.authorize, self.cancel, self.progress = authorize, cancel, progress
        self.disk = disk
        self.done_bytes = 0

    def check(self) -> None:
        if self.cancel is not None and self.cancel():
            raise failure("cancelled")
        if time.monotonic() > self.deadline:
            raise failure("budget", 413)

    def account(self, size: int, *, phase: str = "collect", total: int = 0) -> None:
        self.check()
        self.done_bytes += size
        if self.progress is not None:
            self.progress(self.done_bytes, total, phase)

    def write_account(self, size: int) -> None:
        self.check()
        if type(size) is not int or size < 0:
            raise ValueError("invalid disk write size")
        if self.disk is not None and size:
            self.disk(size)

    def publish(self) -> None:
        self.check()
        if self.authorize is not None:
            self.authorize()

    def start_phase(self) -> None:
        self.check()
        self.deadline = time.monotonic() + MAX_PHASE_SECONDS


def stamp(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise failure("linked_file")
    if not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise failure("linked_file")
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def inventory(root: Path, budget: BackupBudget, *, skip_git: bool = False) -> dict[str, tuple[int, ...]]:
    result = {"": stamp(root)}
    folded: set[str] = set()
    def walk(folder: Path, prefix: str) -> None:
        budget.check()
        with os.scandir(folder) as entries:
            items = sorted(entries, key=lambda e: e.name)
        for entry in items:
            if skip_git and not prefix and entry.name == ".git":
                continue
            name = prefix + entry.name
            archive_path(name)
            if name.casefold() in folded:
                raise failure("path_collision")
            folded.add(name.casefold())
            path = folder / entry.name
            observed = stamp(path)
            result[name] = observed
            if len(result) > MAX_FILES + 1:
                raise failure("file_limit", 413)
            if stat.S_ISDIR(observed[2]):
                walk(path, name + "/")
            elif observed[4] > MAX_FILE_BYTES:
                raise failure("file_limit", 413)
    walk(root, "")
    return result


def copy_file(source: Path, target: Path, budget: BackupBudget, *, phase: str = "collect") -> tuple[str, int]:
    before = stamp(source)
    if not stat.S_ISREG(before[2]) or before[4] > MAX_FILE_BYTES:
        raise failure("file_limit", 413)
    make_private(target.parent)
    digest, size = hashlib.sha256(), 0
    fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        with os.fdopen(fd, "rb", closefd=False) as src, target.open("xb") as out:
            opened = os.fstat(fd)
            if (opened.st_dev, opened.st_ino) != before[:2]:
                raise failure("source_changed")
            while chunk := src.read(CHUNK_BYTES):
                budget.account(len(chunk), phase=phase)
                digest.update(chunk)
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise failure("file_limit", 413)
                budget.write_account(len(chunk))
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
    finally:
        os.close(fd)
    if stamp(source) != before or size != before[4]:
        raise failure("source_changed")
    return digest.hexdigest(), size


def hash_file(path: Path, budget: BackupBudget, *, phase: str = "verify") -> tuple[str, int]:
    before = stamp(path)
    digest, size = hashlib.sha256(), 0
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        with os.fdopen(fd, "rb", closefd=False) as handle:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != before[:2]:
                raise failure("source_changed")
            while chunk := handle.read(CHUNK_BYTES):
                budget.account(len(chunk), phase=phase)
                digest.update(chunk)
                size += len(chunk)
                if size > MAX_ARCHIVE_BYTES:
                    raise failure("file_limit", 413)
    finally:
        os.close(fd)
    if stamp(path) != before or size != before[4]:
        raise failure("source_changed")
    return digest.hexdigest(), size
