"""Same-transaction ready reads and one original fallback over real Git/SQLite."""
from __future__ import annotations

import base64
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

import gdp.search_index as index_module
import gdp.search_query as query
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.search_contracts import SearchInput, SearchReference
from gdp.search_index import SearchIndex
from test_mutation import engine, operation  # noqa: F401
from test_search_index import add_document, ask
from test_search_lock_scope import git_state, source_bytes

pytestmark = pytest.mark.integration


def seeded(engine: MutationEngine, *, warm: bool = True) -> Path:
    path = add_document(engine, "doc_ready", "alpha beta", "original fixed bytes")
    if warm:
        assert ask(engine, "alpha beta", kinds=["doc"]).total_count == 1
    return path


def trace_connections(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    opened: list[dict[str, Any]] = []
    original = SearchIndex._open

    def traced(cache: SearchIndex, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = original(cache, *args, **kwargs)
        record: dict[str, Any] = {"connection": connection, "create": kwargs["create"], "sql": []}
        opened.append(record)
        connection.set_trace_callback(record["sql"].append)
        return connection

    monkeypatch.setattr(SearchIndex, "_open", traced)
    return opened


def all_closed(opened: list[dict[str, Any]]) -> None:
    for record in opened:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            record["connection"].execute("SELECT 1")


def observe_prepare(monkeypatch: pytest.MonkeyPatch, opened: list[dict[str, Any]]) -> list[dict[str, Any]]:
    prepare = query._prepare
    calls: list[dict[str, Any]] = []

    def observed(*args: Any, **kwargs: Any) -> bool:
        all_closed(opened)
        assert kwargs.get("rebuild", False) is False
        calls.append(dict(kwargs))
        return prepare(*args, **kwargs)

    monkeypatch.setattr(query, "_prepare", observed)
    return calls


def forbidden(*args: Any, **kwargs: Any) -> Any:
    pytest.fail("ready query must not prepare or retry query execution")


def damage_cache(engine: MutationEngine, kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    cache = SearchIndex(engine.storage)
    payload = cache.path
    if kind in {"schema", "identity", "count"}:
        name, value = {"schema": ("version", "foreign-v99"), "identity": ("identity", "foreign-project"),
                       "count": ("indexed_count", "99999999")}[kind]
        with sqlite3.connect(cache.path) as connection:
            connection.execute("UPDATE metadata SET value=? WHERE key=?", (value, name))
    elif kind == "corrupt":
        cache.path.write_bytes(b"owned corrupt SQLite fixture")
    elif kind == "fts":
        monkeypatch.setattr(index_module, "fts5_available", lambda: False)
    elif kind == "hardlink":
        os.link(cache.path, tmp_path / "other-owned-link.sqlite3")
    elif kind == "symlink":
        payload = tmp_path / "owned-target.sqlite3"
        cache.path.rename(payload)
        cache.path.symlink_to(payload)
    return payload


@pytest.mark.parametrize("trusted", [False, True])
def test_ready_counts_and_candidates_use_one_actual_connection_and_begin(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, trusted: bool,
) -> None:
    seeded(engine)
    expected = ask(engine, "alpha beta", kinds=["doc"])
    originals = engine._index()
    before, before_git = source_bytes(engine), git_state(engine)
    cache = SearchIndex(engine.storage)
    cache_bytes = cache.path.read_bytes()
    opened = trace_connections(monkeypatch)
    candidates = query._candidates
    candidate_connections: list[sqlite3.Connection] = []

    def observed(connection: sqlite3.Connection, *args: Any, **kwargs: Any) -> Any:
        assert connection.in_transaction
        candidate_connections.append(connection)
        return candidates(connection, *args, **kwargs)

    monkeypatch.setattr(query, "_prepare", forbidden)
    monkeypatch.setattr(query, "_candidates", observed)
    payload = SearchInput(query="alpha beta", kinds=["doc"])
    actual = query.query_search_index(engine, originals, payload) if trusted else query.query_search(engine, payload)
    assert actual.model_dump() == expected.model_dump()
    assert len(opened) == 1 and not opened[0]["create"]
    assert candidate_connections == [opened[0]["connection"]]
    sql = [" ".join(item.lower().split()) for item in opened[0]["sql"]]
    assert sql.count("begin") == 1
    assert sql.count("select key,value from metadata") == 1
    assert sql.count("select count(*) from entries") == 1
    assert sql.count("select count(*) from entries_fts_docsize") == 1
    assert sql.index("begin") < sql.index("select count(*) from entries")
    all_closed(opened)
    assert cache.path.read_bytes() == cache_bytes
    assert source_bytes(engine) == before and git_state(engine) == before_git


@pytest.mark.parametrize("removed", ["entries", "entries_fts_docsize"])
def test_next_ready_request_revalidates_actual_counts_instead_of_reusing_old_values(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, removed: str,
) -> None:
    seeded(engine)
    assert ask(engine, "alpha beta", kinds=["doc"]).cache.state == "ready"
    cache = SearchIndex(engine.storage)
    with sqlite3.connect(cache.path) as connection:
        connection.execute(f"DELETE FROM {removed} WHERE rowid=(SELECT min(rowid) FROM {removed})")
    before = cache.path.read_bytes()
    opened = trace_connections(monkeypatch)
    prepares = observe_prepare(monkeypatch, opened)
    with pytest.raises(ProjectError) as failed:
        ask(engine, "alpha beta", kinds=["doc"])
    assert failed.value.code == "search_cache_corrupt" and failed.value.status == 503
    assert len(prepares) == 1 and cache.path.read_bytes() == before
    assert not list(cache.root.glob("quarantine-*"))
    all_closed(opened)


@pytest.mark.parametrize("state", ["cold", "missing", "source_changed", "generation_changed"])
def test_not_ready_fallback_closes_probe_then_prepares_once_and_returns_rebuilt(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, state: str,
) -> None:
    path = seeded(engine, warm=state != "cold")
    cache = SearchIndex(engine.storage)
    if state == "missing":
        cache.path.unlink()  # Only the disposable cache in this test's temp root.
    elif state == "source_changed":
        path.write_bytes(path.read_bytes().replace(b"original fixed", b"modified fixed"))
    elif state == "generation_changed":
        saved = engine.apply(operation(engine, "replace_block"), idempotency_key="before-ready-fallback")
        assert saved["saved"] and not saved["committed"]
    before, before_git = source_bytes(engine), git_state(engine)
    opened = trace_connections(monkeypatch)
    prepares = observe_prepare(monkeypatch, opened)
    actual = ask(engine, "alpha beta", kinds=["doc"])
    assert actual.total_count == 1 and actual.items[0].resource_id == "doc_ready"
    assert actual.items[0].observed_digest == engine.resource("doc_ready")["digest"]
    assert actual.cache.state == "rebuilt" and len(prepares) == 1
    assert ask(engine, "alpha beta", kinds=["doc"]).cache.state == "ready" and len(prepares) == 1
    all_closed(opened)
    assert source_bytes(engine) == before and git_state(engine) == before_git


@pytest.mark.parametrize("kind", ["schema", "identity", "count", "corrupt", "fts", "hardlink", "symlink"])
def test_failed_ready_probe_preserves_original_prepare_errors_without_force_repair(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str,
) -> None:
    seeded(engine)
    payload = damage_cache(engine, kind, monkeypatch, tmp_path)
    cache = SearchIndex(engine.storage)
    with pytest.raises(ProjectError) as legacy:
        query._prepare(engine, engine._index(), engine._generation(), cache)
    before, before_git, cache_bytes = source_bytes(engine), git_state(engine), payload.read_bytes()
    opened = trace_connections(monkeypatch)
    prepares = observe_prepare(monkeypatch, opened)
    monkeypatch.setattr(query, "_candidates", forbidden)
    with pytest.raises(ProjectError) as failed:
        ask(engine, "alpha beta", kinds=["doc"])
    assert (failed.value.code, failed.value.status) == (legacy.value.code, legacy.value.status)
    assert len(prepares) == 1 and payload.read_bytes() == cache_bytes
    assert not list(cache.root.glob("quarantine-*"))
    all_closed(opened)
    assert source_bytes(engine) == before and git_state(engine) == before_git


@pytest.mark.parametrize("kind", ["healthy", "schema", "identity", "count", "corrupt", "fts"])
@pytest.mark.parametrize("race", ["source", "generation"])
def test_pre_sql_guard_keeps_original_cache_error_priority_and_guard_identity(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str, race: str,
) -> None:
    path = seeded(engine)
    damage_cache(engine, kind, monkeypatch, tmp_path)
    expected: tuple[str, int] | None = None
    if kind != "healthy":
        with pytest.raises(ProjectError) as legacy:
            query._prepare(engine, engine._index(), engine._generation(), SearchIndex(engine.storage))
        expected = legacy.value.code, legacy.value.status
    generation, same_generation = engine._generation(), query._same_generation
    opened = trace_connections(monkeypatch)
    prepare = query._prepare
    errors: list[ProjectError] = []
    prepared = 0

    def raced_guard(*args: Any, **kwargs: Any) -> None:
        if not errors:
            if race == "source":
                path.write_bytes(path.read_bytes() + b"\n")
            else:
                monkeypatch.setattr(engine, "_generation", lambda: generation + 1)
        try:
            same_generation(*args, **kwargs)
        except ProjectError as error:
            errors.append(error)
            raise

    def observed_prepare(*args: Any, **kwargs: Any) -> bool:
        nonlocal prepared
        assert not opened, "guard failure opened a SQLite probe before original preparation"
        prepared += 1
        assert not kwargs.get("rebuild", False)
        return prepare(*args, **kwargs)

    monkeypatch.setattr(query, "_same_generation", raced_guard)
    monkeypatch.setattr(query, "_prepare", observed_prepare)
    monkeypatch.setattr(SearchIndex, "snapshot", forbidden)
    monkeypatch.setattr(query, "_candidates", forbidden)
    with pytest.raises(ProjectError) as failed:
        ask(engine, "alpha beta", kinds=["doc"], cursor="not@@base64")
    assert prepared == 1 and len(errors) == 1
    if expected is None:
        assert failed.value is errors[0] and failed.value.code == "stale_digest" and failed.value.status == 412
    else:
        assert (failed.value.code, failed.value.status) == expected and failed.value is not errors[0]
    all_closed(opened)


@pytest.mark.parametrize("stage", ["guard", "probe"])
def test_non_domain_setup_failure_propagates_without_prepare_or_retry(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    seeded(engine)
    sentinel = RuntimeError("owned setup failure")

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise sentinel

    monkeypatch.setattr(query, "_prepare", forbidden)
    monkeypatch.setattr(query, "_candidates", forbidden)
    monkeypatch.setattr(query if stage == "guard" else SearchIndex, "_same_generation" if stage == "guard" else "snapshot", fail)
    with pytest.raises(RuntimeError) as failed:
        ask(engine, "alpha beta", kinds=["doc"])
    assert failed.value is sentinel


@pytest.mark.parametrize("failure", ["domain", "interrupted", "sqlite", "validation", "runtime"])
def test_successful_probe_never_retries_query_body_exceptions(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    seeded(engine)
    before, before_git = source_bytes(engine), git_state(engine)
    cache = SearchIndex(engine.storage)
    cache_bytes = cache.path.read_bytes()
    opened = trace_connections(monkeypatch)
    sentinel: Exception = ProjectError("owned_query_failure", "owned query failure", 422) if failure == "domain" else RuntimeError("owned query failure")
    calls = 0

    def fail(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if failure in {"domain", "runtime"}:
            raise sentinel
        if failure == "validation":
            SearchReference.model_validate({})
        raise sqlite3.OperationalError("interrupted" if failure == "interrupted" else "owned SQL failure")

    monkeypatch.setattr(query, "_prepare", forbidden)
    monkeypatch.setattr(query, "_candidates", fail)
    with pytest.raises(RuntimeError if failure == "runtime" else ProjectError) as failed:
        ask(engine, "alpha beta", kinds=["doc"])
    assert calls == 1 and len(opened) == 1
    if failure in {"domain", "runtime"}:
        assert failed.value is sentinel
    else:
        assert (failed.value.code, failed.value.status) == (("search_query_size", 422) if failure == "interrupted" else ("search_cache_corrupt", 503))
    all_closed(opened)
    assert cache.path.read_bytes() == cache_bytes
    assert source_bytes(engine) == before and git_state(engine) == before_git


@pytest.mark.parametrize("race", ["source", "generation"])
def test_change_after_ready_probe_is_rejected_by_original_final_guard(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    path = seeded(engine)
    candidates, generation = query._candidates, engine._generation()
    opened = trace_connections(monkeypatch)
    calls = 0

    def changed(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        result = candidates(*args, **kwargs)
        if race == "source":
            path.write_bytes(path.read_bytes() + b"\n")
        else:
            monkeypatch.setattr(engine, "_generation", lambda: generation + 1)
        return result

    monkeypatch.setattr(query, "_prepare", forbidden)
    monkeypatch.setattr(query, "_candidates", changed)
    with pytest.raises(ProjectError) as stale:
        ask(engine, "alpha beta", kinds=["doc"])
    assert calls == 1 and stale.value.code == "stale_digest" and stale.value.status == 412
    all_closed(opened)


def test_second_snapshot_entry_failure_is_propagated_after_exactly_one_prepare(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(engine)
    snapshot = SearchIndex.snapshot
    first, second = ProjectError("owned_first", "first entry failure", 412), ProjectError("owned_second", "second entry failure", 503)
    entered = 0

    @contextmanager
    def fail_entry(cache: SearchIndex, *args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal entered
        entered += 1
        with snapshot(cache, *args, **kwargs):
            raise first if entered == 1 else second
            yield  # pragma: no cover - contextmanager entry never yields

    opened = trace_connections(monkeypatch)
    prepares = observe_prepare(monkeypatch, opened)
    monkeypatch.setattr(SearchIndex, "snapshot", fail_entry)
    monkeypatch.setattr(query, "_candidates", forbidden)
    with pytest.raises(ProjectError) as failed:
        ask(engine, "alpha beta", kinds=["doc"])
    assert failed.value is second and entered == 2 and len(prepares) == 1
    all_closed(opened)


def test_no_change_prepare_after_probe_refusal_preserves_ready_cache_flag(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(engine)
    expected = ask(engine, "alpha beta", kinds=["doc"])
    snapshot, entered = SearchIndex.snapshot, 0

    @contextmanager
    def refuse_once(cache: SearchIndex, *args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal entered
        entered += 1
        with snapshot(cache, *args, **kwargs) as current:
            if entered == 1:
                raise ProjectError("owned_not_ready", "one probe refusal", 412)
            yield current

    opened = trace_connections(monkeypatch)
    prepares = observe_prepare(monkeypatch, opened)
    monkeypatch.setattr(SearchIndex, "snapshot", refuse_once)
    actual = ask(engine, "alpha beta", kinds=["doc"])
    assert actual.model_dump() == expected.model_dump() and actual.cache.state == "ready"
    assert entered == 2 and len(prepares) == 1
    all_closed(opened)


def test_ready_trusted_snapshot_still_rejects_matches_missing_from_candidates(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for number in range(5):
        add_document(engine, f"doc_nonmatching_{number}", "unrelated", "outside the literal matches")
    ask(engine, "01", kinds=["cell"])
    originals = engine._index()
    cache = SearchIndex(engine.storage)
    with sqlite3.connect(cache.path) as connection:
        connection.execute("DELETE FROM postings WHERE gram='01'")
    cache_bytes = cache.path.read_bytes()
    visited: set[str] = set()
    projection = query.projection

    def independent(index: ResourceIndex) -> Iterator[Any]:
        for entry in projection(index):
            visited.add(entry.key)
            yield entry

    monkeypatch.setattr(query, "_prepare", forbidden)
    monkeypatch.setattr(query, "projection", independent)
    with pytest.raises(ProjectError) as failed:
        query.query_search_index(engine, originals, SearchInput(query="01", kinds=["cell"]))
    assert failed.value.code == "search_cache_corrupt" and failed.value.status == 503
    assert any(key.startswith("doc:doc_nonmatching_") for key in visited)
    assert cache.path.read_bytes() == cache_bytes


@pytest.mark.parametrize("cursor", ["malformed", "other_query", "other_generation"])
def test_ready_cursor_failure_is_query_body_failure_without_prepare(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, cursor: str,
) -> None:
    seeded(engine)
    add_document(engine, "doc_ready_second", "alpha beta", "another fixed result")
    first = ask(engine, "alpha beta", kinds=["doc"], limit=1)
    assert first.next_cursor
    text, value, expected = "alpha beta", first.next_cursor, ("search_cursor", 422)
    if cursor == "malformed":
        value = "not@@base64"
    elif cursor == "other_query":
        text = "alpha gamma"
    else:
        raw = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
        raw["generation"] += 1
        value = base64.urlsafe_b64encode(json.dumps(raw).encode()).decode().rstrip("=")
        expected = "stale_cursor", 412
    monkeypatch.setattr(query, "_prepare", forbidden)
    monkeypatch.setattr(query, "_candidates", forbidden)
    with pytest.raises(ProjectError) as failed:
        ask(engine, text, kinds=["doc"], limit=1, cursor=value)
    assert (failed.value.code, failed.value.status) == expected


@pytest.mark.parametrize("limit,code", [("MAX_SQL_STEPS", "search_query_size"),
                                      ("MAX_RETAINED_MATCH_BYTES", "search_query_size"),
                                      ("MAX_RESPONSE_BYTES", "search_result_size")])
def test_fallback_snapshot_keeps_real_query_budgets_and_does_not_retry_failures(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, limit: str, code: str,
) -> None:
    seeded(engine)
    cache = SearchIndex(engine.storage)
    before, before_git, cache_bytes = source_bytes(engine), git_state(engine), cache.path.read_bytes()
    snapshot, entered = SearchIndex.snapshot, 0

    @contextmanager
    def refuse_once(cache: SearchIndex, *args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal entered
        entered += 1
        with snapshot(cache, *args, **kwargs) as current:
            if entered == 1:
                raise ProjectError("owned_probe_refusal", "one probe refusal", 412)
            yield current

    opened = trace_connections(monkeypatch)
    prepares = observe_prepare(monkeypatch, opened)
    monkeypatch.setattr(SearchIndex, "snapshot", refuse_once)
    monkeypatch.setattr(query, limit, 1)
    with pytest.raises(ProjectError) as failed:
        ask(engine, "alpha beta", kinds=["doc"])
    assert failed.value.code == code and failed.value.status == 422
    assert entered == 2 and len(prepares) == 1
    all_closed(opened)
    assert cache.path.read_bytes() == cache_bytes
    assert source_bytes(engine) == before and git_state(engine) == before_git


def test_change_during_failed_probe_is_guarded_before_fallback_reader_opens(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = seeded(engine)
    snapshot, entered = SearchIndex.snapshot, 0

    @contextmanager
    def fail_entry(cache: SearchIndex, *args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal entered
        entered += 1
        try:
            with snapshot(cache, *args, **kwargs):
                raise ProjectError("owned_probe_refusal", "one probe refusal", 412)
                yield  # pragma: no cover - entry failure never yields
        finally:
            path.write_bytes(path.read_bytes() + b"\n")

    opened = trace_connections(monkeypatch)
    prepares = observe_prepare(monkeypatch, opened)
    monkeypatch.setattr(SearchIndex, "snapshot", fail_entry)
    monkeypatch.setattr(query, "_candidates", forbidden)
    with pytest.raises(ProjectError) as failed:
        ask(engine, "alpha beta", kinds=["doc"])
    assert failed.value.code == "stale_digest" and failed.value.status == 412
    assert entered == 1 and len(prepares) == 1
    all_closed(opened)


def test_successful_reader_teardown_failure_is_not_a_probe_retry(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(engine)
    snapshot, entered = SearchIndex.snapshot, 0
    sentinel = ProjectError("owned_teardown", "reader teardown failure", 503)

    @contextmanager
    def fail_exit(cache: SearchIndex, *args: Any, **kwargs: Any) -> Iterator[Any]:
        nonlocal entered
        entered += 1
        with snapshot(cache, *args, **kwargs) as current:
            yield current
        raise sentinel

    opened = trace_connections(monkeypatch)
    monkeypatch.setattr(SearchIndex, "snapshot", fail_exit)
    monkeypatch.setattr(query, "_prepare", forbidden)
    with pytest.raises(ProjectError) as failed:
        ask(engine, "alpha beta", kinds=["doc"])
    assert failed.value is sentinel and entered == 1
    all_closed(opened)


def test_ready_hit_keeps_three_complete_source_freshness_checks(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    seeded(engine)
    originals = engine._index()
    current = ResourceIndex.is_current
    checked: list[ResourceIndex] = []

    def observed(index: ResourceIndex) -> bool:
        checked.append(index)
        return current(index)  # Execute the real inventory and fresh stamps.

    monkeypatch.setattr(ResourceIndex, "is_current", observed)
    monkeypatch.setattr(query, "_prepare", forbidden)
    assert ask(engine, "alpha beta", kinds=["doc"]).total_count == 1
    assert checked == [originals, originals, originals]
