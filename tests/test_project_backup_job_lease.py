"""Actual kernel worker exclusion and read-only cold lock observation."""
from __future__ import annotations

import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from gdp.project_backup_job_lease import JobLease
from gdp.project_config import ProjectError

pytestmark = pytest.mark.integration


def test_cold_probe_creates_neither_file_nor_parent(tmp_path):
    missing = tmp_path / "cold/worker.lock"
    assert not JobLease.held(missing)
    assert not missing.parent.exists()


def test_independent_instances_exclude_each_other_and_probe_is_unchanged(tmp_path):
    path = tmp_path / "private/worker.lock"
    first, second = JobLease(path), JobLease(path)
    assert first.acquire() and first.acquire()
    before = path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ctime_ns
    assert JobLease.held(path) and not second.acquire()
    assert (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ctime_ns) == before
    first.release()
    assert not JobLease.held(path) and second.acquire()
    second.close()
    second.close()


def test_context_release_and_busy_are_explicit(tmp_path):
    path = tmp_path / "private/worker.lock"
    with JobLease(path):
        with pytest.raises(ProjectError) as error:
            with JobLease(path):
                pytest.fail("busy lease entered")
        assert error.value.code == "project_backup_job_busy"
    assert not JobLease.held(path)


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "public"])
def test_link_or_public_lock_is_rejected(tmp_path, kind):
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    path, other = parent / "worker.lock", parent / "other"
    other.write_bytes(b"private")
    other.chmod(0o600)
    if kind == "symlink":
        path.symlink_to(other)
    elif kind == "hardlink":
        os.link(other, path)
    else:
        path.write_bytes(b"public")
        path.chmod(0o644)
    with pytest.raises(ProjectError):
        JobLease(path).acquire()
    with pytest.raises(ProjectError):
        JobLease.held(path)


def test_real_other_process_cannot_start_same_worker(tmp_path):
    path = tmp_path / "private/worker.lock"
    script = "from pathlib import Path; from gdp.project_backup_job_lease import JobLease; import sys; lease=JobLease(Path(sys.argv[1])); print(lease.acquire()); lease.release()"
    with JobLease(path):
        child = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True, check=True, timeout=10)
        assert child.stdout.strip() == b"False"
    child = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True, check=True, timeout=10)
    assert child.stdout.strip() == b"True"


def _windows_coordinator(monkeypatch, *, fault=None):
    """Exercise the Windows branch with a real kernel lock on this POSIX host."""
    import errno
    import fcntl
    from gdp import project_backup_store

    calls = []
    def locking(descriptor, mode, size):
        assert os.lseek(descriptor, 0, os.SEEK_CUR) == 0 and size == 1
        calls.append((descriptor, mode))
        if fault == ("acquire" if mode == 1 else "release"):
            raise OSError(errno.EIO, "owned fixture lock failure")
        fcntl.flock(descriptor, fcntl.LOCK_EX if mode == 1 else fcntl.LOCK_UN)

    # Replace this module's OS view, never process-global os.name/pathlib.
    monkeypatch.setattr(project_backup_store, "os", SimpleNamespace(**(vars(os) | {"name": "nt"})))
    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(LK_LOCK=1, LK_UNLCK=0, locking=locking))
    return project_backup_store, calls


@pytest.mark.skipif(os.name == "nt", reason="POSIX kernel adapter for the Windows API branch")
def test_windows_coordinator_excludes_other_process_and_releases_after_body_error(tmp_path, monkeypatch):
    module, calls = _windows_coordinator(monkeypatch)
    store = module.ProjectBackupStore(tmp_path / "registry")
    script = "import fcntl,sys; f=open(sys.argv[1],'r+b');\ntry: fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB); print('free')\nexcept BlockingIOError: print('held')"
    path = store.root / "coordinator.lock"
    with pytest.raises(RuntimeError, match="owned body failure"):
        with store.locked():
            assert path.read_bytes() == b"0"
            child = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True, check=True, timeout=10)
            assert child.stdout.strip() == b"held"
            raise RuntimeError("owned body failure")
    assert [mode for _, mode in calls] == [1, 0]
    with pytest.raises(OSError):
        os.fstat(calls[0][0])
    child = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True, check=True, timeout=10)
    assert child.stdout.strip() == b"free"
    before = path.read_bytes(), path.stat().st_mtime_ns
    with store.locked():
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert [mode for _, mode in calls] == [1, 0, 1, 0]


@pytest.mark.skipif(os.name == "nt", reason="POSIX kernel adapter for the Windows API branch")
@pytest.mark.parametrize("fault", ["acquire", "release"])
def test_windows_coordinator_lock_failure_closes_descriptor_without_false_release(tmp_path, monkeypatch, fault):
    module, calls = _windows_coordinator(monkeypatch, fault=fault)
    store = module.ProjectBackupStore(tmp_path / "registry")
    entered = False
    with pytest.raises(ProjectError) as failure:
        with store.locked():
            entered = True
    assert failure.value.code == "project_backup_storage_unavailable" and failure.value.status == 503
    assert entered is (fault == "release")
    assert [mode for _, mode in calls] == ([1] if fault == "acquire" else [1, 0])
    assert (store.root / "coordinator.lock").read_bytes() == (b"" if fault == "acquire" else b"0")
    with pytest.raises(OSError):
        os.fstat(calls[0][0])
