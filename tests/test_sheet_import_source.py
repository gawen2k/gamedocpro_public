"""Private preserved bytes, immutable retries and signed source scope."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from gdp.project_config import ProjectError
from gdp.sheet_import_codec import parse_source
from gdp.sheet_import_source import SheetImportSourceStore
from gdp.storage import WorkspaceStorage


@pytest.fixture
def source_store(tmp_path: Path) -> SheetImportSourceStore:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "user.txt").write_bytes(b"untouched user source\r\n")
    return SheetImportSourceStore(WorkspaceStorage(repo, tmp_path / "state"), "proj_import")


def files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()} if root.exists() else {}


def save(store: SheetImportSourceStore, raw: bytes = b"a,b\r\n001,\\N\r\n", **kwargs):
    return store.save(raw, key=kwargs.pop("key", "upload-key"), request_id=kwargs.pop("request_id", "req_source"),
                      kind=kwargs.pop("kind", "csv"), **kwargs)


def test_exact_bytes_survive_parse_failure_and_reads_do_not_rewrite_or_recover(source_store) -> None:
    raw = b'\xef\xbb\xbfheader\r\n"unterminated'
    before = files(source_store.storage.repo)
    with patch.object(source_store.storage, "_recover", side_effect=AssertionError("recover")), \
         patch.object(source_store.storage, "commit_selected", side_effect=AssertionError("commit")), \
         patch("subprocess.Popen", side_effect=AssertionError("process")):
        view = save(source_store, raw)
        private = files(source_store.storage.state)
        assert parse_source(raw, "csv").errors[0].code == "invalid_csv"
        assert source_store.read(view.id) == (raw, view)
        assert source_store.by_request("req_source") == view
    assert view.preview is None and view.sha256 == hashlib.sha256(raw).hexdigest()
    assert files(source_store.storage.repo) == before and files(source_store.storage.state) == private
    assert not source_store.storage._journal.exists()


def test_cold_reconciliation_does_not_create_state(source_store) -> None:
    assert source_store.by_request("req_never_uploaded") is None
    assert not source_store.storage.state.exists()


def test_exact_retry_preserves_creation_time_and_all_bytes(source_store) -> None:
    view = save(source_store)
    before = files(source_store.storage.state)
    assert save(source_store) == view
    assert files(source_store.storage.state) == before


@pytest.mark.parametrize("change", ["bytes", "kind", "key", "request"])
def test_retry_identity_conflicts_never_replace_original(source_store, change) -> None:
    view = save(source_store)
    before = files(source_store.storage.state)
    options = {"bytes": {"raw": b"changed"}, "kind": {"kind": "tsv"}, "key": {"key": "other-key"},
               "request": {"request_id": "req_other"}}[change]
    with pytest.raises(ProjectError) as failure:
        save(source_store, **options)
    assert failure.value.code == "sheet_import_source_conflict"
    assert files(source_store.storage.state) == before and source_store.read(view.id)[1] == view


@pytest.mark.parametrize("fault", ["raw", "metadata", "signature", "key", "public", "hardlink", "symlink"])
def test_tampering_or_redirected_private_files_are_not_downloaded(source_store, tmp_path, fault) -> None:
    view = save(source_store)
    folder = source_store.root / view.id
    path = folder / "source"
    if fault == "raw":
        path.write_bytes(b"different")
    elif fault == "metadata":
        payload = json.loads((folder / "metadata.json").read_bytes())
        payload["view"]["kind"] = "tsv"
        (folder / "metadata.json").write_text(json.dumps(payload))
    elif fault == "signature":
        payload = json.loads((folder / "metadata.json").read_bytes())
        payload["signature"] = "0" * 64
        (folder / "metadata.json").write_text(json.dumps(payload))
    elif fault == "key":
        source_store.key_path.write_bytes(b"x" * 32)
    elif fault == "public":
        path.chmod(0o644)
    elif fault == "hardlink":
        os.link(path, tmp_path / "external-link")
    else:
        outside = tmp_path / "outside"
        outside.write_bytes(path.read_bytes())
        path.unlink()
        path.symlink_to(outside)
    with pytest.raises(ProjectError):
        source_store.read(view.id)


@pytest.mark.parametrize("scope", ["project", "repo", "state_copy"])
def test_signed_bytes_cannot_be_transplanted_to_another_scope(source_store, tmp_path, scope) -> None:
    view = save(source_store)
    storage = source_store.storage
    project = "proj_import"
    if scope == "project":
        project = "proj_other"
    elif scope == "repo":
        repo = tmp_path / "other-repo"
        repo.mkdir()
        storage = WorkspaceStorage(repo, storage.state)
    else:
        target = tmp_path / "copied-state"
        shutil.copytree(storage.state, target)
        storage = WorkspaceStorage(storage.repo, target)
    other = SheetImportSourceStore(storage, project)
    with pytest.raises(ProjectError):
        other.read(view.id)


@pytest.mark.parametrize("source_id", ["../source", "isource_" + "a" * 32 + "/../secret", "isource_" + "a" * 31, "isource_" + "A" * 32])
def test_source_ids_cannot_select_paths(source_store, source_id) -> None:
    with pytest.raises(ProjectError):
        source_store.read(source_id)
    assert not source_store.storage.state.exists()


def test_current_denial_creates_no_bytes_and_late_denial_preserves_exact_source(source_store) -> None:
    def denied():
        raise ProjectError("read_forbidden", "denied", 403)
    with pytest.raises(ProjectError, match="denied"):
        save(source_store, authorize=denied)
    assert not source_store.storage.state.exists()
    calls = 0
    def late_denied():
        nonlocal calls
        calls += 1
        if calls == 3:
            denied()
    with pytest.raises(ProjectError, match="denied"):
        save(source_store, authorize=late_denied)
    assert source_store.by_request("req_source").sha256 == hashlib.sha256(b"a,b\r\n001,\\N\r\n").hexdigest()


def test_late_read_denial_overrides_a_successful_snapshot(source_store) -> None:
    view = save(source_store)
    calls = 0
    def check():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ProjectError("read_forbidden", "denied", 403)
    with pytest.raises(ProjectError, match="denied"):
        source_store.read(view.id, authorize=check)


def test_per_file_count_and_total_limits_do_not_delete_saved_sources(source_store) -> None:
    with patch("gdp.sheet_import_source.MAX_TEXT_BYTES", 4):
        with pytest.raises(ProjectError) as failure:
            save(source_store, b"12345")
        assert failure.value.status == 413 and not source_store.storage.state.exists()
    view = save(source_store, b"1234")
    before = files(source_store.storage.state)
    for quota in (patch("gdp.sheet_import_source.MAX_SOURCES", 1), patch("gdp.sheet_import_source.MAX_SOURCE_BYTES", 5)):
        with quota, pytest.raises(ProjectError) as failure:
            save(source_store, b"12", key="another", request_id="req_another")
        assert failure.value.code == "sheet_import_source_capacity"
        assert files(source_store.storage.state) == before
    assert source_store.read(view.id)[0] == b"1234"


def test_existing_over_capacity_spool_stops_scanning_without_deleting_preserved_sources(source_store) -> None:
    first = save(source_store, b"1234")
    second = save(source_store, b"5678", request_id="req_second", key="second")
    before = files(source_store.storage.state)
    with patch("gdp.sheet_import_source.MAX_SOURCE_BYTES", 6), pytest.raises(ProjectError) as failure:
        save(source_store, b"9", request_id="req_third", key="third")
    assert failure.value.code == "sheet_import_source_capacity"
    assert files(source_store.storage.state) == before
    assert source_store.read(first.id)[0] == b"1234" and source_store.read(second.id)[0] == b"5678"


def test_expired_save_and_read_budgets_do_not_create_or_rewrite_sources(source_store) -> None:
    with patch("gdp.sheet_import_source.TIMEOUT_SECONDS", 0), pytest.raises(ProjectError) as failure:
        save(source_store)
    assert failure.value.code == "sheet_import_source_budget" and failure.value.status == 503 and not source_store.storage.state.exists()
    view = save(source_store)
    before = files(source_store.storage.state)
    with patch("gdp.sheet_import_source.TIMEOUT_SECONDS", 0), pytest.raises(ProjectError) as failure:
        source_store.read(view.id)
    assert failure.value.code == "sheet_import_source_budget" and failure.value.status == 503 and files(source_store.storage.state) == before


@pytest.mark.skipif(os.name == "nt", reason="Linux descriptor publication timing probe")
def test_budget_expiring_after_durable_publication_keeps_original_request_reconcilable(source_store) -> None:
    original_fsync = os.fsync
    clock = {"now": 0.0}
    def slow_publication(fd: int) -> None:
        original_fsync(fd)
        if stat.S_ISDIR(os.fstat(fd).st_mode) and Path(os.readlink(f"/proc/self/fd/{fd}")) == source_store.root:
            clock["now"] = 21.0
    with patch("gdp.sheet_import_source.time.monotonic", lambda: clock["now"]), \
         patch("gdp.sheet_import_source.os.fsync", slow_publication), pytest.raises(ProjectError) as failure:
        save(source_store)
    assert failure.value.code == "sheet_import_source_budget" and failure.value.status == 503
    view = source_store.by_request("req_source")
    assert view is not None and source_store.read(view.id)[0] == b"a,b\r\n001,\\N\r\n"
