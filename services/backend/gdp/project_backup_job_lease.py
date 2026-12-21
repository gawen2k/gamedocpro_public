"""Private kernel leases shared by all preservation workers on this host."""
from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import BinaryIO

from gdp.blob_files import regular_file
from gdp.project_config import ProjectError, private_directory, safe_path


def _error() -> ProjectError:
    return ProjectError("project_backup_lease_invalid", "보존 작업의 전용 실행 잠금을 확인할 수 없습니다.", 503)


def _lock(handle: BinaryIO) -> bool:
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as error:
        if error.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
            return False
        raise _error() from error


def _unlock(handle: BinaryIO) -> None:
    if os.name == "nt":
        import msvcrt
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class JobLease:
    def __init__(self, path: Path) -> None:
        self.path = safe_path(path.absolute())
        self.handle: BinaryIO | None = None

    def acquire(self) -> bool:
        if self.handle is not None:
            return True
        private_directory(self.path.parent)
        parent_fd: int | None = None
        try:
            if os.name != "nt":
                parent_fd = os.open(self.path.anchor, os.O_RDONLY | os.O_DIRECTORY)
                for part in self.path.parent.parts[1:]:
                    next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
                    os.close(parent_fd)
                    parent_fd = next_fd
            fd = os.open(self.path.name if parent_fd is not None else self.path,
                os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0), 0o600, dir_fd=parent_fd)
            handle = os.fdopen(fd, "r+b", buffering=0)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
                    raise _error()
                if not _lock(handle):
                    handle.close()
                    return False
                # Windows locks a byte range; only an actual acquisition may
                # initialize it. held() never creates or writes anything.
                if os.name == "nt" and info.st_size == 0:
                    handle.write(b"0")
                    os.fsync(fd)
                self.handle = handle
                return True
            except BaseException:
                handle.close()
                raise
        except OSError as error:
            raise _error() from error
        finally:
            if parent_fd is not None:
                os.close(parent_fd)

    @staticmethod
    def held(path: Path) -> bool:
        path = safe_path(path.absolute())
        try:
            # regular_file opens every POSIX ancestor with nofollow and checks
            # owner, mode, link count and the opened descriptor itself.
            if os.name == "nt":
                if not path.exists():
                    return False
                fd = os.open(path, os.O_RDWR | getattr(os, "O_NOINHERIT", 0))
                with os.fdopen(fd, "r+b", buffering=0) as handle:
                    info = os.fstat(handle.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise _error()
                    if not _lock(handle):
                        return True
                    _unlock(handle)
                    return False
            with regular_file(path, private=True) as handle:
                if not _lock(handle):
                    return True
                _unlock(handle)
                return False
        except FileNotFoundError:
            return False
        except OSError as error:
            raise _error() from error

    def release(self) -> None:
        handle, self.handle = self.handle, None
        if handle is not None:
            try:
                _unlock(handle)
            finally:
                handle.close()

    close = release

    def __enter__(self) -> JobLease:
        if not self.acquire():
            raise ProjectError("project_backup_job_busy", "같은 보존 작업이 다른 실행기에서 진행 중입니다.", 409)
        return self

    def __exit__(self, *_args: object) -> None:
        self.release()


def held(path: Path) -> bool:
    return JobLease.held(path)
