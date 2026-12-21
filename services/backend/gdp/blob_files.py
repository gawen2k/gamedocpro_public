"""Private file snapshots and bounded-memory hashing for media originals."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from gdp.project_config import ProjectError, safe_path

CHUNK_SIZE = 1024 * 1024
PLAIN_GIT_LIMIT = 8 * 1024 * 1024
LFS_LIMIT = 128 * 1024 * 1024
_HASH = re.compile(r"[0-9a-f]{64}\Z")


def hash_stream(handle: BinaryIO) -> tuple[str, int]:
    hasher = hashlib.sha256()
    size = 0
    while chunk := handle.read(CHUNK_SIZE):
        hasher.update(chunk)
        size += len(chunk)
    return hasher.hexdigest(), size


@contextmanager
def regular_file(path: Path, *, private: bool = False) -> Iterator[BinaryIO]:
    """Open only a regular unlinked file, refusing redirected ancestors too."""
    path = safe_path(path.absolute())
    parents: list[int] = []
    try:
        if os.name == "nt":
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                 | getattr(os, "O_NONBLOCK", 0))
        else:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            current = os.open(path.anchor, flags)
            parents.append(current)
            for part in path.parts[1:-1]:
                current = os.open(part, flags, dir_fd=current)
                parents.append(current)
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=current)
    finally:
        for parent in reversed(parents):
            os.close(parent)
    try:
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ProjectError("invalid_file", "일반 원본 파일만 사용할 수 있습니다.")
        if private and os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.geteuid()):
            raise ProjectError("state_permissions", "미디어 임시 파일의 접근 권한을 확인해 주세요.", 503)
        with os.fdopen(descriptor, "rb", closefd=False) as handle:
            yield handle
    finally:
        os.close(descriptor)


def hash_file(path: Path, *, private: bool = False) -> tuple[str, int]:
    with regular_file(path, private=private) as handle:
        return hash_stream(handle)


@dataclass(frozen=True)
class FileSnapshot:
    """An immutable upload captured in a workspace-owned private snapshot spool.

    Only ``ref`` is journalled. WorkspaceStorage supplies the private root on
    recovery, so a journal can never choose an arbitrary external source path.
    """

    root: Path
    ref: str
    sha256: str
    size: int
    storage_mode: str

    def __post_init__(self) -> None:
        limit = PLAIN_GIT_LIMIT if self.storage_mode == "plain_git" else LFS_LIMIT
        if (self.storage_mode not in {"plain_git", "lfs"}
                or not _HASH.fullmatch(self.sha256) or not _HASH.fullmatch(self.ref)
                or type(self.size) is not int or not 0 <= self.size <= limit):
            raise ValueError("Invalid private snapshot descriptor")

    @property
    def path(self) -> Path:
        return self.root / self.ref

    def verify(self) -> None:
        if hash_file(self.path, private=True) != (self.sha256, self.size):
            raise ProjectError("recovery_required", "미디어 snapshot의 해시와 크기를 확인해야 합니다.", 409)

    def descriptor(self) -> dict[str, str | int]:
        return {"type": "file", "ref": self.ref, "sha256": self.sha256,
                "size": self.size, "storage_mode": self.storage_mode}
