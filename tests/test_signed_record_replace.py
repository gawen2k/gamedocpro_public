"""Atomic record replacement retries fresh opens without weakening file checks."""
from __future__ import annotations

import hashlib
import json
import os

import pytest

from gdp.project_backup_store import ProjectBackupStore
from gdp.project_config import ProjectError

LIMIT = 4096


@pytest.fixture
def record(tmp_path):
    store = ProjectBackupStore(tmp_path / "private")
    path = store.root / "record.json"
    store._write(path, {"payload": "old"}, LIMIT)
    return store, path


def snapshot(root):
    return {str(path.relative_to(root)): (path.stat().st_mode, hashlib.sha256(path.read_bytes()).hexdigest())
            for path in root.rglob("*") if path.is_file()}


@pytest.mark.skipif(os.name == "nt", reason="POSIX path-relative open race injection")
def test_signed_record_fresh_open_after_actual_atomic_replace(record, monkeypatch):
    store, path = record
    replacement = store.root / "replacement.json"
    store._write(replacement, {"payload": "new"}, LIMIT)
    expected = replacement.read_bytes()
    original_open = os.open
    replaced = False
    opens = 0

    def racing_open(name, flags, mode=0o777, *, dir_fd=None):
        nonlocal replaced, opens
        descriptor = original_open(name, flags, mode, dir_fd=dir_fd)
        if name == path.name and dir_fd is not None:
            opens += 1
            if not replaced:
                replaced = True
                os.replace(replacement, path)
                assert os.fstat(descriptor).st_nlink == 0
        return descriptor

    monkeypatch.setattr(os, "open", racing_open)
    assert store._read(path, LIMIT)["payload"] == "new"
    assert replaced and opens == 2
    assert path.read_bytes() == expected and not replacement.exists()
    after = snapshot(store.state_dir)
    assert store._read(path, LIMIT)["payload"] == "new"
    assert snapshot(store.state_dir) == after


@pytest.mark.skipif(os.name == "nt", reason="POSIX path-relative open race injection")
def test_repeated_atomic_replacement_is_bounded_to_three_opens(record, monkeypatch):
    store, path = record
    candidates = []
    for index in range(3):
        replacement = store.root / f"replacement-{index}.json"
        store._write(replacement, {"payload": index}, LIMIT)
        candidates.append(replacement)
    original_open = os.open
    opens = 0

    def racing_open(name, flags, mode=0o777, *, dir_fd=None):
        nonlocal opens
        descriptor = original_open(name, flags, mode, dir_fd=dir_fd)
        if name == path.name and dir_fd is not None:
            os.replace(candidates[opens], path)
            opens += 1
        return descriptor

    monkeypatch.setattr(os, "open", racing_open)
    with pytest.raises(ProjectError) as error:
        store._read(path, LIMIT)
    assert error.value.code == "invalid_file" and opens == 3


def test_hardlinked_record_remains_rejected_without_state_changes(record, monkeypatch):
    store, path = record
    link = store.root / "linked.json"
    os.link(path, link)
    before = snapshot(store.state_dir)
    original_open = os.open
    opens = 0

    def counting_open(name, flags, mode=0o777, *, dir_fd=None):
        nonlocal opens
        if name == path.name or name == path:
            opens += 1
        return original_open(name, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", counting_open)
    with pytest.raises(ProjectError) as error:
        store._read(path, LIMIT)
    assert error.value.code == "invalid_file" and opens == 3
    assert snapshot(store.state_dir) == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX private mode enforcement")
def test_nonprivate_record_is_rejected_without_retry_or_changes(record, monkeypatch):
    store, path = record
    path.chmod(0o644)
    before = snapshot(store.state_dir)
    original_open = os.open
    opens = 0

    def counting_open(name, flags, mode=0o777, *, dir_fd=None):
        nonlocal opens
        if name == path.name or name == path:
            opens += 1
        return original_open(name, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", counting_open)
    with pytest.raises(ProjectError) as error:
        store._read(path, LIMIT)
    assert error.value.code == "state_permissions" and opens == 1
    assert snapshot(store.state_dir) == before


def test_bad_hmac_is_rejected_without_retry_or_changes(record, monkeypatch):
    store, path = record
    raw = json.loads(path.read_bytes())
    raw["payload"] = "unsigned change"
    path.write_text(json.dumps(raw))
    before = snapshot(store.state_dir)
    original_open = os.open
    opens = 0

    def counting_open(name, flags, mode=0o777, *, dir_fd=None):
        nonlocal opens
        if name == path.name or name == path:
            opens += 1
        return original_open(name, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", counting_open)
    with pytest.raises(ProjectError) as error:
        store._read(path, LIMIT)
    assert error.value.code == "question_invalid" and opens == 1
    assert snapshot(store.state_dir) == before
