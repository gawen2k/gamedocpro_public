"""Real temporary Git/SQLite observations without recovery or persistent writes."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from gdp.mutation import MutationEngine
from gdp.project_diagnostics_contracts import ProjectDiagnosticsView
from gdp.project_diagnostics_observation import ProjectDiagnosticsObserver, readonly_scope
from gdp.project_diagnostics_service import ProjectDiagnosticsService
from gdp.resource_index import ResourceIndex
from gdp.search_cache_support import APPLICATION_ID, USER_VERSION
from gdp.search_index import SearchIndex
from gdp.storage import WorkspaceStorage

from test_history_git import git
from test_history_git import history_workspace as history_workspace
from test_history_projection import source

pytestmark = pytest.mark.integration


def view(storage: WorkspaceStorage) -> ProjectDiagnosticsView:
    return ProjectDiagnosticsService(MutationEngine(storage), "proj_fixture").observe()


def private_files(storage: WorkspaceStorage) -> dict[str, bytes]:
    if not storage.state.exists():
        return {}
    return {str(path.relative_to(storage.state)): path.read_bytes()
            for path in storage.state.rglob("*") if path.is_file()}


def initialized(storage: WorkspaceStorage) -> dict:
    storage.status()
    return json.loads(storage._journal.read_bytes())


def cache(storage: WorkspaceStorage) -> None:
    status = storage.status()
    index = ResourceIndex(storage)
    with SearchIndex(storage).snapshot(index, status["generation"], rebuild=True):
        pass


def test_uninitialized_diagnostics_never_create_private_state_or_call_recovery(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    assert not storage.state.exists()
    index = (storage.repo / ".git/index").read_bytes()
    with patch.object(storage, "locked", side_effect=AssertionError("no writable coordinator")), \
         patch.object(storage, "_recover", side_effect=AssertionError("no recovery")), \
         patch.object(storage, "_load", side_effect=AssertionError("no journal initialization")), \
         patch.object(storage, "_write_state", side_effect=AssertionError("no writes")):
        result = view(storage)
    assert not storage.state.exists()
    assert result.storage.journal == "uninitialized"
    assert result.storage.saved is result.storage.committed is result.storage.pending_count is None
    assert result.git.status == result.source.status == "ready"
    assert result.cache.state == "missing" and result.git.remote_sync == "unverified"
    assert result.runtime.ai_authentication == result.runtime.ai_execution == "unverified"
    assert (storage.repo / ".git/index").read_bytes() == index


def test_initialized_state_cache_manifest_and_same_generation_external_change(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    cache(storage)
    before = private_files(storage)
    result = view(storage)
    assert result.storage.status == "ready" and result.storage.saved and result.storage.committed
    assert result.cache.state == "current" and result.cache.generation == result.storage.generation
    assert private_files(storage) == before
    (storage.repo / "docs/sample/a.md").write_bytes(source(title="External update without generation"))
    changed = view(storage)
    assert changed.cache.state == "stale" and changed.storage.generation == result.storage.generation
    assert changed.git.tracked_changed_count == 1 and changed.git.unstaged_count == 1
    assert changed.storage.pending_conflict_count == 0 and not changed.storage.recovery_required
    assert private_files(storage) == before


def test_v2_cache_metadata_is_observed_readonly_without_activating_search(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    cache(storage)
    target = SearchIndex(storage).path
    with sqlite3.connect(target) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == USER_VERSION == 2
        assert connection.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID == 0x50445332
        expected_count = connection.execute("SELECT count(*) FROM entries").fetchone()[0]
    before = private_files(storage)
    originals = {str(path.relative_to(storage.repo)): path.read_bytes() for path in storage.repo.rglob("*")
                 if path.is_file() and ".git" not in path.relative_to(storage.repo).parts}
    index = (storage.repo / ".git/index").read_bytes()
    head = git(storage.repo, "rev-parse", "HEAD")
    original_connect = sqlite3.connect
    opened: list[str] = []
    statements: list[str] = []

    def read_only(database, *args, **kwargs):
        if database != ":memory:":
            assert database == target.as_uri() + "?mode=ro&immutable=1"
            assert kwargs == {"uri": True, "timeout": 0}
            opened.append(database)
        connection = original_connect(database, *args, **kwargs)
        if database != ":memory:":
            connection.set_trace_callback(statements.append)
        return connection

    with patch("gdp.project_diagnostics_observation.sqlite3.connect", side_effect=read_only), \
         patch.object(SearchIndex, "__init__", side_effect=AssertionError("diagnostics must not activate a search cache")), \
         patch.object(storage, "_recover", side_effect=AssertionError("no recovery")), \
         patch.object(storage, "commit_selected", side_effect=AssertionError("no flush")), \
         patch.object(storage, "_write_state", side_effect=AssertionError("no initialization")):
        result = view(storage)
    assert opened == [target.as_uri() + "?mode=ro&immutable=1"]
    assert "PRAGMA query_only=ON" in statements and "PRAGMA trusted_schema=OFF" in statements
    assert result.cache.state == "current" and result.cache.status == "ready"
    assert result.cache.indexed_count == expected_count > 0
    assert private_files(storage) == before
    assert originals == {str(path.relative_to(storage.repo)): path.read_bytes() for path in storage.repo.rglob("*")
                         if path.is_file() and ".git" not in path.relative_to(storage.repo).parts}
    assert head == git(storage.repo, "rev-parse", "HEAD") and index == (storage.repo / ".git/index").read_bytes()


@pytest.mark.parametrize("change", [
    "legacy_version", "user_version", "application_id", "extra_metadata", "indexed_count",
    "entries_shape", "contexts_shape", "contexts_owner_shape", "owners_shape", "postings_shape", "fts_docsize_count",
])
def test_v2_cache_header_layout_and_fts_counts_cannot_claim_current_or_trigger_repair(
    history_workspace: WorkspaceStorage, change: str,
) -> None:
    storage = history_workspace
    cache(storage)
    target = SearchIndex(storage).path
    sql = {
        "legacy_version": "UPDATE metadata SET value='parkd-search-v1' WHERE key='version'",
        "user_version": "PRAGMA user_version=1",
        "application_id": "PRAGMA application_id=0",
        "extra_metadata": "INSERT INTO metadata(key,value) VALUES('private_extra','private raw cache detail')",
        "indexed_count": "UPDATE metadata SET value='0' WHERE key='indexed_count'",
        "entries_shape": "ALTER TABLE entries RENAME COLUMN fields TO invalid_fields",
        "contexts_shape": "ALTER TABLE contexts RENAME COLUMN digest_scope TO invalid_scope",
        "contexts_owner_shape": "ALTER TABLE contexts RENAME COLUMN owner_id TO invalid_owner_id",
        "owners_shape": "ALTER TABLE owners RENAME COLUMN posting_count TO invalid_posting_count",
        "postings_shape": "ALTER TABLE postings RENAME COLUMN entry_id TO invalid_entry_id",
        "fts_docsize_count": "DELETE FROM entries_fts WHERE rowid=(SELECT min(entry_id) FROM entries)",
    }[change]
    with sqlite3.connect(target) as connection:
        connection.execute(sql)
        if change == "fts_docsize_count":
            # External-content SELECT count(*) still sees all entries; the actual FTS row count differs.
            entries = connection.execute("SELECT count(*) FROM entries").fetchone()[0]
            assert connection.execute("SELECT count(*) FROM entries_fts").fetchone()[0] == entries
            assert connection.execute("SELECT count(*) FROM entries_fts_docsize").fetchone()[0] == entries - 1
    before = private_files(storage)
    with patch.object(SearchIndex, "__init__", side_effect=AssertionError("no cache activation or repair")):
        result = view(storage)
    assert result.cache.state == "invalid" and result.cache.status == "unavailable"
    assert result.cache.coverage.codes == ["cache_invalid"]
    assert result.git.status == result.source.status == "ready"
    assert "private raw cache detail" not in result.model_dump_json() and private_files(storage) == before
    assert not list(target.parent.glob("quarantine-*"))


@pytest.mark.parametrize("present", [False, True])
def test_staging_database_and_worker_lease_are_never_activated_by_diagnostics(
    history_workspace: WorkspaceStorage, present: bool,
) -> None:
    storage = history_workspace
    if present:
        cache(storage)
    else:
        initialized(storage)
    root = storage.state / "search-cache"
    root.mkdir(mode=0o700, exist_ok=True)
    for name in ("building-" + "a" * 32 + ".sqlite3", "worker.lock"):
        path = root / name
        path.write_bytes(b"private incomplete builder data")
        path.chmod(0o600)
    before = private_files(storage)
    result = view(storage)
    assert result.cache.state == ("current" if present else "missing")
    assert private_files(storage) == before and "private incomplete builder data" not in result.model_dump_json()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory", "fifo"])
def test_cache_special_paths_are_rejected_before_any_sqlite_open(
    history_workspace: WorkspaceStorage, tmp_path: Path, kind: str,
) -> None:
    if kind == "fifo" and not hasattr(os, "mkfifo"):
        pytest.skip("FIFO is unavailable on this platform")
    storage = history_workspace
    cache(storage)
    target = SearchIndex(storage).path
    target.unlink()
    external = tmp_path / "unrelated-cache"
    external.write_bytes(b"unrelated original must not be opened or modified")
    if kind == "symlink":
        target.symlink_to(external)
    elif kind == "hardlink":
        os.link(external, target)
    elif kind == "directory":
        target.mkdir()
    else:
        os.mkfifo(target)
    observer = ProjectDiagnosticsObserver(storage)
    with patch("gdp.project_diagnostics_observation.sqlite3.connect", side_effect=AssertionError("unsafe cache must not open")):
        observed = observer.cache(0)
    assert observed.state == "invalid" and observed.status == "unavailable"
    assert external.read_bytes() == b"unrelated original must not be opened or modified"


@pytest.mark.parametrize("interrupt_sql", [False, True])
def test_cache_observation_budget_is_unknown_instead_of_false_corruption(
    history_workspace: WorkspaceStorage, interrupt_sql: bool,
) -> None:
    storage = history_workspace
    cache(storage)
    before = private_files(storage)
    observer = ProjectDiagnosticsObserver(storage)
    if not interrupt_sql:
        observer.budget.deadline = time.monotonic() - 1
        observed = observer.cache(0)
    else:
        class InterruptedCount(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                if sql == "SELECT count(*) FROM entries":
                    self.set_progress_handler(lambda: 1, 1)
                return super().execute(sql, *args, **kwargs)

        original_connect = sqlite3.connect
        with patch("gdp.project_diagnostics_observation.sqlite3.connect", side_effect=lambda *args, **kwargs:
                   original_connect(*args, **kwargs, factory=InterruptedCount)):
            observed = observer.cache(0)
    assert observed.state == "unknown" and observed.status == "limited"
    assert observed.coverage.codes == ["budget_exceeded"] and private_files(storage) == before


def test_atomic_cache_replacement_is_detected_after_readonly_observation(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    cache(storage)
    observer = ProjectDiagnosticsObserver(storage)
    with readonly_scope(storage, observer.budget):
        git_view, storage_view = observer.git(), observer.journal()
        source_view = observer.source()
        cache_view = observer.cache(storage_view.generation)
        assert cache_view.state == "current"
        target = SearchIndex(storage).path
        replacement = target.with_name("building-" + "b" * 32 + ".sqlite3")
        replacement.write_bytes(target.read_bytes())
        replacement.chmod(0o600)
        os.replace(replacement, target)
        observer.final_check(git_view, source_view, storage_view, cache_view)
    assert cache_view.state == "changed" and cache_view.coverage.codes == ["cache_changed"]


@pytest.mark.parametrize("kind", ["corrupt", "oversized_counter", "interrupted"])
def test_bad_and_interrupted_journals_keep_other_sections_and_bytes(history_workspace: WorkspaceStorage, kind: str) -> None:
    storage = history_workspace
    state = initialized(storage)
    if kind == "corrupt":
        storage._journal.write_bytes(b"private raw secret corrupted recovery state")
    elif kind == "oversized_counter":
        state["generation"] = 2 ** 70
        storage._journal.write_text(json.dumps(state))
    else:
        state["problem"] = "recovery_required"
        storage._journal.write_text(json.dumps(state))
    before = private_files(storage)
    result = view(storage)
    assert result.storage.status in {"limited", "unavailable"}
    assert result.git.status == result.source.status == "ready"
    assert "private raw secret" not in result.model_dump_json()
    assert private_files(storage) == before


def test_pending_scope_is_distinct_from_tracked_git_changes(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    initialized(storage)
    engine = MutationEngine(storage)
    old = (storage.repo / "docs/sample/a.md").read_bytes()
    storage.save({"docs/sample/a.md": source(title="Pending saved update")},
                 idempotency_key="diagnostics-pending", request_id="req_diagnostics_pending", operation_id="op_diagnostics_pending",
                 fingerprint="a" * 64, message="Pending", expected={"docs/sample/a.md": hashlib.sha256(old).hexdigest()})
    (storage.repo / "docs/sample/b.md").write_bytes(source("doc_two", blocks=[], title="Unrelated external"))
    result = ProjectDiagnosticsService(engine, "proj_fixture").observe()
    assert result.storage.saved and result.storage.committed is False and result.storage.pending_count == 1
    assert result.storage.pending_conflict_count == 0 and not result.storage.recovery_required
    assert result.git.tracked_changed_count == 2
    (storage.repo / "docs/sample/a.md").write_bytes(source(title="Colliding external"))
    before = private_files(storage)
    result = view(storage)
    assert result.storage.pending_conflict_count == 1 and result.storage.recovery_required
    assert result.storage.conflict_scope == "pending_paths" and private_files(storage) == before


def test_external_branch_and_user_index_require_reconciliation_without_mutation(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    initialized(storage)
    git(storage.repo, "checkout", "-b", "private-branch-secret")
    (storage.repo / "user.txt").write_text("user staging")
    git(storage.repo, "add", "--", "user.txt")
    index, before = (storage.repo / ".git/index").read_bytes(), private_files(storage)
    result = view(storage)
    assert result.storage.reconciliation_required and result.git.branch == "private-branch-secret"
    assert result.git.staged_count == 1 and result.git.tracked_changed_count == 1
    assert (storage.repo / ".git/index").read_bytes() == index and private_files(storage) == before


def test_detached_and_unborn_git_are_distinct(history_workspace: WorkspaceStorage, tmp_path: Path) -> None:
    storage = history_workspace
    git(storage.repo, "checkout", "--detach")
    detached = view(storage)
    assert detached.git.status == "ready" and detached.git.detached and detached.git.branch is None
    unborn = tmp_path / "unborn"
    unborn.mkdir()
    git(unborn, "init", "--initial-branch=empty", "--template=")
    empty = view(WorkspaceStorage(unborn, tmp_path / "empty-state"))
    assert empty.git.status == "ready" and empty.git.head_oid is None and empty.git.branch == "empty"


def test_source_errors_are_partial_and_preserve_normal_eight_mib_document_limit(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    (storage.repo / "docs/sample/a.md").write_bytes(source(blocks=[], raw="x" * (300 * 1024)))
    sheets = storage.repo / "sheets/sheet_broken"
    sheets.mkdir(parents=True)
    (sheets / "schema.json").write_bytes(b"private invalid schema raw")
    result = view(storage)
    assert result.source.status == "limited" and result.source.document_count == 2
    assert result.source.issues[0].path == "sheets/sheet_broken/schema.json"
    assert result.source.issues[0].code == "source_invalid"
    assert result.git.status == "ready" and "private invalid schema raw" not in result.model_dump_json()


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_cache_sidecars_are_not_opened_or_recovered(history_workspace: WorkspaceStorage, suffix: str) -> None:
    storage = history_workspace
    cache(storage)
    target = SearchIndex(storage).path
    target.with_name(target.name + suffix).write_bytes(b"private sidecar data")
    before = private_files(storage)
    with patch("gdp.project_diagnostics_observation.sqlite3.connect", side_effect=AssertionError("no cache open")):
        observer = ProjectDiagnosticsObserver(storage)
        observed = observer.cache(0)
    assert observed.state == "sidecars" and observed.status == "limited" and private_files(storage) == before


@pytest.mark.parametrize("corrupt", [True, False])
def test_invalid_or_wrong_identity_cache_is_unavailable_without_rebuild(history_workspace: WorkspaceStorage, corrupt: bool) -> None:
    storage = history_workspace
    cache(storage)
    target = SearchIndex(storage).path
    if corrupt:
        target.write_bytes(b"private invalid sqlite raw")
    else:
        connection = sqlite3.connect(target)
        connection.execute("UPDATE metadata SET value='wrong' WHERE key='identity'")
        connection.commit()
        connection.close()
    before = private_files(storage)
    result = view(storage)
    assert result.cache.state == "invalid" and result.cache.status == "unavailable"
    assert result.git.status == result.source.status == "ready" and private_files(storage) == before


def test_bounded_source_path_and_byte_limits_are_explicit(history_workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = history_workspace
    monkeypatch.setattr("gdp.project_diagnostics_observation.MAX_PATHS", 1)
    limited = view(storage)
    assert limited.source.status == "limited" and not limited.source.coverage.complete
    monkeypatch.setattr("gdp.project_diagnostics_observation.MAX_PATHS", 20000)
    monkeypatch.setattr("gdp.project_diagnostics_observation.MAX_ORIGINAL_BYTES", 128)
    limited = view(storage)
    assert limited.source.status == "limited" and limited.source.bytes_read <= 128


def test_publication_rechecks_added_sources_and_index(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    observer = ProjectDiagnosticsObserver(storage)
    with readonly_scope(storage, observer.budget):
        git_view, storage_view = observer.git(), observer.journal()
        source_view = observer.source()
        (storage.repo / "docs/sample/new.md").write_bytes(source("doc_new", blocks=[]))
        (storage.repo / "user.txt").write_text("index change")
        git(storage.repo, "add", "--", "user.txt")
        observer.final_check(git_view, source_view, storage_view)
    assert source_view.coverage.codes == ["source_changed"] and git_view.coverage.codes == ["git_changed"]


def test_expired_budget_retains_section_limits_and_never_waits_for_git(history_workspace: WorkspaceStorage) -> None:
    observer = ProjectDiagnosticsObserver(history_workspace)
    observer.budget.deadline = observer.git_reader._deadline = time.monotonic() - 1
    assert observer.git().coverage.codes == ["budget_exceeded"]
    assert observer.source().status == "limited"


def test_remote_url_and_alias_shell_never_execute_or_escape_into_diagnostics(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    marker = storage.repo / "alias-executed"
    git(storage.repo, "config", "remote.secret-remote.url", "https://private.invalid/token-secret")
    git(storage.repo, "config", "alias.lfs", "!touch alias-executed")
    result = view(storage)
    exported = ProjectDiagnosticsService.export(result)
    assert result.git.remote_configured is True and not marker.exists()
    assert "token-secret" not in result.model_dump_json() and "secret-remote" not in result.model_dump_json()
    assert "work/history" not in exported.model_dump_json()


def test_same_head_branch_switch_and_late_cache_change_are_rechecked(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    cache(storage)
    observer = ProjectDiagnosticsObserver(storage)
    with readonly_scope(storage, observer.budget):
        git_view, storage_view = observer.git(), observer.journal()
        source_view = observer.source()
        cache_view = observer.cache(storage_view.generation)
        assert cache_view.state == "current"
        git(storage.repo, "branch", "other-same-head")
        git(storage.repo, "symbolic-ref", "HEAD", "refs/heads/other-same-head")
        target = SearchIndex(storage).path
        target.with_name(target.name + "-wal").write_bytes(b"concurrent WAL")
        observer.final_check(git_view, source_view, storage_view, cache_view)
    assert git_view.coverage.codes == ["git_changed"] and storage_view.reconciliation_required
    assert cache_view.state == "changed" and cache_view.coverage.codes == ["cache_changed"]


def test_directory_io_failure_is_not_an_empty_complete_source_scan(history_workspace: WorkspaceStorage) -> None:
    observer = ProjectDiagnosticsObserver(history_workspace)
    with patch("gdp.project_diagnostics_observation.os.scandir", side_effect=PermissionError("private error")):
        result = observer.source()
    assert result.status == "limited" and result.coverage.codes == ["source_invalid"]
    assert "private error" not in result.model_dump_json()


def test_source_issue_list_is_bounded_and_export_drops_relative_paths(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    for number in range(105):
        (storage.repo / "docs/sample" / f"bad-{number}.md").write_bytes(b"invalid document")
    result = view(storage)
    assert result.source.diagnostic_count == 105 and len(result.source.issues) == 100
    assert result.source.issues_truncated and "bad-" not in ProjectDiagnosticsService.export(result).model_dump_json()


@pytest.mark.parametrize("driver", ["clean", "process"])
def test_tracked_counts_never_execute_repository_content_filters(history_workspace: WorkspaceStorage, driver: str) -> None:
    storage = history_workspace
    marker = storage.repo / "filter-executed"
    (storage.repo / ".gitattributes").write_text("docs/**/*.md filter=unsafe\n")
    git(storage.repo, "config", f"filter.unsafe.{driver}", "touch filter-executed")
    (storage.repo / "docs/sample/a.md").write_bytes(source(title="Raw external bytes"))
    index = (storage.repo / ".git/index").read_bytes()
    result = view(storage)
    assert result.git.status == "ready" and result.git.unstaged_count == 1
    assert result.git.tracked_changed_count == 1 and not marker.exists()
    assert (storage.repo / ".git/index").read_bytes() == index


def test_lfs_index_pointer_is_compared_to_real_local_bytes_without_filters(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    data = b"actual local LFS bytes\n" * 100
    sha = hashlib.sha256(data).hexdigest()
    relative = f"assets/blobs/{sha[:2]}/{sha}.bin"
    target = storage.repo / relative
    target.parent.mkdir(parents=True)
    target.write_bytes(data)
    pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{sha}\nsize {len(data)}\n".encode()
    oid = git(storage.repo, "hash-object", "-w", "--no-filters", "--stdin", data=pointer).strip().decode()
    git(storage.repo, "update-index", "--add", "--cacheinfo", "100644", oid, relative)
    git(storage.repo, "commit", "-m", "Local pointer")
    (storage.repo / ".gitattributes").write_text("assets/blobs/** filter=lfs\n")
    git(storage.repo, "config", "filter.lfs.clean", "touch filter-executed")
    index = (storage.repo / ".git/index").read_bytes()
    result = view(storage)
    assert result.git.status == "ready" and result.git.tracked_changed_count == 0
    assert (storage.repo / ".git/index").read_bytes() == index and not (storage.repo / "filter-executed").exists()
    target.write_bytes(data + b"external update")
    changed = view(storage)
    assert changed.git.status == "ready" and changed.git.unstaged_count == 1


def test_mode_only_and_late_non_source_tracked_changes_are_visible(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    (storage.repo / "user.txt").write_text("tracked user original")
    git(storage.repo, "add", "--", "user.txt")
    git(storage.repo, "commit", "-m", "User original")
    target = storage.repo / "docs/sample/a.md"
    target.chmod(0o755)
    result = view(storage)
    assert result.git.status == "ready" and result.git.unstaged_count == 1
    observer = ProjectDiagnosticsObserver(storage)
    with readonly_scope(storage, observer.budget):
        git_view, storage_view = observer.git(), observer.journal()
        source_view = observer.source()
        (storage.repo / "user.txt").write_text("late external non-source update")
        observer.final_check(git_view, source_view, storage_view)
    assert git_view.coverage.codes == ["git_changed"] and source_view.coverage.complete


def test_settings_original_id_requires_settings_prefix_and_standard_id_format(history_workspace: WorkspaceStorage) -> None:
    path = history_workspace.repo / "settings/preferences.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"id": "settings_valid"}))
    assert ProjectDiagnosticsObserver(history_workspace).source().status == "ready"
    for resource_id in ("doc_wrong_kind", "settings_bad id"):
        path.write_text(json.dumps({"id": resource_id}))
        result = ProjectDiagnosticsObserver(history_workspace).source()
        assert result.status == "limited" and result.diagnostic_count == 1
        assert result.issues[0].path == "settings/preferences.json" and result.issues[0].code == "source_invalid"
