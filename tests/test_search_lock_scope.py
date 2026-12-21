"""Real Git/SQLite regressions for unlocked search work and final freshness."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from typing import Any

import pytest

import gdp.search_query as query_module
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.search_contracts import SearchInput, SearchReference
from gdp.search_index import SearchIndex
from gdp.search_query import query_search_index, rebuild_search
from test_mutation import engine, git, operation  # noqa: F401
from test_search_index import add_document, ask

pytestmark = pytest.mark.integration


def source_bytes(engine: MutationEngine) -> dict[str, bytes]:
    return {path.relative_to(engine.storage.repo).as_posix(): path.read_bytes()
            for path in engine.storage.repo.rglob("*")
            if ".git" not in path.relative_to(engine.storage.repo).parts and path.is_file()}


def git_state(engine: MutationEngine) -> tuple[str, bytes]:
    return git(engine.storage.repo, "rev-parse", "HEAD"), (engine.storage.repo / ".git/index").read_bytes()


def pause_once(monkeypatch: pytest.MonkeyPatch, name: str) -> tuple[Event, Event]:
    entered, release = Event(), Event()
    original = getattr(query_module, name)

    def paused(*args: Any, **kwargs: Any) -> Any:
        if not entered.is_set():
            entered.set()
            assert release.wait(30), "test did not release its search worker"
        return original(*args, **kwargs)

    monkeypatch.setattr(query_module, name, paused)
    return entered, release


def warm_document(engine: MutationEngine) -> Path:
    path = add_document(engine, "doc_parallel", "독립조회", "원문과 고정 위치를 보존합니다.")
    assert ask(engine, "독립조회", kinds=["doc"]).total_count == 1
    return path


@pytest.mark.parametrize("phase", ["_candidates", "_score"])
def test_candidate_scoring_releases_workspace_for_reads(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    warm_document(engine)
    expected = ask(engine, "독립조회", kinds=["doc"])
    before, before_git = source_bytes(engine), git_state(engine)
    entered, release = pause_once(monkeypatch, phase)
    with ThreadPoolExecutor(max_workers=2) as pool:
        search = pool.submit(ask, engine, "독립조회", kinds=["doc"])
        try:
            assert entered.wait(10)
            read = pool.submit(engine.document, "doc_parallel")
            assert read.result(timeout=10)["metadata"]["id"] == "doc_parallel"
            assert not search.done()
        finally:
            release.set()
        assert search.result(timeout=10).model_dump() == expected.model_dump()
    assert source_bytes(engine) == before and git_state(engine) == before_git


def test_actual_mutation_save_finishes_during_search_and_rejects_old_generation(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    warm_document(engine)
    payload = operation(engine, "replace_block")
    expected_files = engine.preview(payload)["changed_paths"]
    before, before_git, generation = source_bytes(engine), git_state(engine), engine._generation()
    entered, release = pause_once(monkeypatch, "_score")
    with ThreadPoolExecutor(max_workers=2) as pool:
        search = pool.submit(ask, engine, "독립조회", kinds=["doc"])
        try:
            assert entered.wait(10)
            saved = pool.submit(engine.apply, payload, idempotency_key="save-during-search").result(timeout=10)
            assert saved["saved"] and not saved["committed"]
            assert saved["changed_paths"] == expected_files
            assert engine._generation() == generation + 1 and not search.done()
        finally:
            release.set()
        with pytest.raises(ProjectError) as stale:
            search.result(timeout=10)
    assert stale.value.code == "stale_digest" and stale.value.status == 412
    after = source_bytes(engine)
    assert set(after) == set(before)
    assert {path for path in before if before[path] != after[path]} == set(expected_files)
    block = next(item for item in engine.document("doc_example")["blocks"] if item["id"] == "blk_overview")
    assert block["body"] == "바뀐 규칙\n"
    assert git_state(engine) == before_git


def test_same_generation_rebuild_commits_after_reader_closes_without_lock_cycle(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    warm_document(engine)
    expected = ask(engine, "독립조회", kinds=["doc"])
    before, before_git = source_bytes(engine), git_state(engine)
    entered, release = pause_once(monkeypatch, "_score")
    publishing = Event()
    prepare = SearchIndex.prepare

    def observed_prepare(cache: SearchIndex, *args: Any, **kwargs: Any) -> bool:
        if kwargs.get("rebuild"):
            finalize = kwargs["finalize"]

            def observed_finalize(publish: Any) -> None:
                def observed_publish() -> None:
                    # The real _prepare.finalize has acquired workspace lock.
                    # commit must wait for the real DELETE-journal reader.
                    publishing.set()
                    publish()

                finalize(observed_publish)

            kwargs["finalize"] = observed_finalize
        return prepare(cache, *args, **kwargs)

    monkeypatch.setattr(SearchIndex, "prepare", observed_prepare)
    with ThreadPoolExecutor(max_workers=2) as pool:
        search = pool.submit(ask, engine, "독립조회", kinds=["doc"])
        try:
            assert entered.wait(10)
            build = pool.submit(rebuild_search, engine)
            assert publishing.wait(10), "builder could not reach locked SQLite commit"
            assert not search.done() and not build.done()
        finally:
            release.set()
        assert build.result(timeout=15).cache.state == "rebuilt"
        assert search.result(timeout=15).model_dump() == expected.model_dump()
    assert source_bytes(engine) == before and git_state(engine) == before_git


@pytest.mark.parametrize("race", ["raw", "same_mtime", "new_path", "generation"])
def test_final_boundary_rechecks_raw_inventory_and_generation(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    path = warm_document(engine)
    before_git, generation = git_state(engine), engine._generation()
    snapshot = SearchIndex.snapshot
    closed = Event()

    @contextmanager
    def raced_snapshot(cache: SearchIndex, *args: Any, **kwargs: Any) -> Iterator[Any]:
        with snapshot(cache, *args, **kwargs) as current:
            yield current
        closed.set()
        if race == "generation":
            monkeypatch.setattr(engine, "_generation", lambda: generation + 1)
        elif race == "new_path":
            add_document(engine, "doc_added_during_search", "독립조회", "새 위치")
        else:
            stamp = path.stat()
            if race == "same_mtime":
                original = path.read_bytes()
                changed = original.replace("원문".encode(), "자료".encode(), 1)
                assert changed != original and len(changed) == len(original)
                path.write_bytes(changed)
                os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            else:
                path.write_bytes(path.read_bytes() + b"\n")

    monkeypatch.setattr(SearchIndex, "snapshot", raced_snapshot)
    with pytest.raises(ProjectError) as stale:
        ask(engine, "독립조회", kinds=["doc"])
    assert closed.is_set() and stale.value.code == "stale_digest" and stale.value.status == 412
    assert git_state(engine) == before_git


@pytest.mark.parametrize("race", ["raw", "generation"])
def test_stale_source_precedes_cursor_or_sql_error(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    path = warm_document(engine)
    same_generation, generation = query_module._same_generation, engine._generation()
    injected = False

    def raced_guard(*args: Any, **kwargs: Any) -> None:
        nonlocal injected
        if not injected:
            injected = True
            if race == "raw":
                path.write_bytes(path.read_bytes() + b"\n")
            else:
                monkeypatch.setattr(engine, "_generation", lambda: generation + 1)
        same_generation(*args, **kwargs)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("stale originals must be rejected before cursor or SQL work")

    monkeypatch.setattr(query_module, "_same_generation", raced_guard)
    monkeypatch.setattr(query_module, "_offset", forbidden)
    monkeypatch.setattr(query_module, "_candidates", forbidden)
    with pytest.raises(ProjectError) as stale:
        ask(engine, "독립조회", kinds=["doc"], cursor="not@@base64")
    assert injected and stale.value.code == "stale_digest" and stale.value.status == 412


def test_trusted_caller_retains_outer_workspace_lock(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    warm_document(engine)
    expected = ask(engine, "독립조회", kinds=["doc"])
    entered, release_search = pause_once(monkeypatch, "_score")
    searched, release_outer, read_attempted, read_finished = Event(), Event(), Event(), Event()

    def trusted() -> Any:
        with engine.storage.read_batch():
            result = query_search_index(engine, engine._index(), SearchInput(query="독립조회", kinds=["doc"]))
            searched.set()
            assert release_outer.wait(30), "test did not release caller's outer lock"
            return result

    def read() -> Any:
        read_attempted.set()
        result = engine.document("doc_parallel")
        read_finished.set()
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        search = pool.submit(trusted)
        try:
            assert entered.wait(10)
            reader = pool.submit(read)
            assert read_attempted.wait(10) and not read_finished.wait(0.1)
            release_search.set()
            assert searched.wait(10)
            assert not read_finished.wait(0.1), "callee released caller's outer lock"
        finally:
            release_search.set()
            release_outer.set()
        assert reader.result(timeout=10)["metadata"]["id"] == "doc_parallel"
        assert search.result(timeout=10).model_dump() == expected.model_dump()


@pytest.mark.parametrize("corrupt", [False, True])
def test_trusted_projection_runs_without_new_owned_lock_and_checks_full_originals(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, corrupt: bool,
) -> None:
    add_document(engine, "doc_nonmatching", "별도 기획", "후보에 없는 원문도 확인합니다.")
    query = "01" if corrupt else "001"
    ask(engine, query, kinds=["cell"])
    expected = ask(engine, query, kinds=["cell"])
    originals = engine._index()
    before, before_git = source_bytes(engine), git_state(engine)
    if corrupt:
        with sqlite3.connect(SearchIndex(engine.storage).path) as connection:
            connection.execute("DELETE FROM postings WHERE gram='01'")
    projection = query_module.projection
    entered, release = Event(), Event()
    visited = 0

    def streamed(index: Any) -> Iterator[Any]:
        nonlocal visited
        for entry in projection(index):
            visited += 1
            if not entered.is_set():
                entered.set()
                assert release.wait(30)
            yield entry

    monkeypatch.setattr(query_module, "projection", streamed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        search = pool.submit(query_search_index, engine, originals, SearchInput(query=query, kinds=["cell"]))
        try:
            assert entered.wait(10)
            assert pool.submit(engine.document, "doc_nonmatching").result(timeout=10)["metadata"]["id"] == "doc_nonmatching"
            assert not search.done()
        finally:
            release.set()
        if corrupt:
            with pytest.raises(ProjectError) as rejected:
                search.result(timeout=10)
            assert rejected.value.code == "search_cache_corrupt" and rejected.value.status == 503
        else:
            result = search.result(timeout=10)
            assert result.model_dump() == expected.model_dump()
            assert visited == result.cache.indexed_count and visited > result.total_count
    assert visited > 0 and source_bytes(engine) == before and git_state(engine) == before_git


def test_snapshot_closes_before_final_workspace_recovery(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    warm_document(engine)
    snapshot, read_batch = SearchIndex.snapshot, engine.storage.read_batch
    opened, closed = Event(), Event()
    connections: list[sqlite3.Connection] = []
    final_reads = 0

    @contextmanager
    def observed_snapshot(cache: SearchIndex, *args: Any, **kwargs: Any) -> Iterator[Any]:
        with snapshot(cache, *args, **kwargs) as current:
            connections.append(current.connection)
            opened.set()
            yield current
        closed.set()

    @contextmanager
    def observed_batch() -> Iterator[None]:
        nonlocal final_reads
        if opened.is_set():
            assert closed.is_set(), "workspace recovery began while SQLite reader was live"
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connections[-1].execute("SELECT 1")
            final_reads += 1
        with read_batch():
            yield

    monkeypatch.setattr(SearchIndex, "snapshot", observed_snapshot)
    monkeypatch.setattr(engine.storage, "read_batch", observed_batch)
    result = ask(engine, "독립조회", kinds=["doc"])
    assert result.total_count == 1 and final_reads >= 1 and closed.is_set()


@pytest.mark.parametrize("failure", ["domain", "interrupted", "sqlite", "validation", "runtime"])
def test_query_error_closes_reader_and_preserves_originals(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    warm_document(engine)
    before, before_git = source_bytes(engine), git_state(engine)
    snapshot = SearchIndex.snapshot
    connections: list[sqlite3.Connection] = []
    sentinel: Exception = ProjectError("search_query_size", "owned test bound", 422) if failure == "domain" else RuntimeError("owned test failure")

    @contextmanager
    def observed_snapshot(cache: SearchIndex, *args: Any, **kwargs: Any) -> Iterator[Any]:
        with snapshot(cache, *args, **kwargs) as current:
            connections.append(current.connection)
            yield current

    def fail(*args: Any, **kwargs: Any) -> Any:
        if failure in {"domain", "runtime"}:
            raise sentinel
        if failure == "validation":
            SearchReference.model_validate({})
        raise sqlite3.OperationalError("interrupted" if failure == "interrupted" else "owned SQLite failure")

    with monkeypatch.context() as patch:
        patch.setattr(SearchIndex, "snapshot", observed_snapshot)
        patch.setattr(query_module, "_score", fail)
        with pytest.raises(RuntimeError if failure == "runtime" else ProjectError) as rejected:
            ask(engine, "독립조회", kinds=["doc"])
    if failure in {"domain", "runtime"}:
        assert rejected.value is sentinel
    else:
        assert isinstance(rejected.value, ProjectError)
        assert (rejected.value.code, rejected.value.status) == (("search_query_size", 422) if failure == "interrupted" else ("search_cache_corrupt", 503))
    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")
    assert engine.document("doc_parallel")["metadata"]["id"] == "doc_parallel"
    assert rebuild_search(engine).cache.state == "rebuilt"
    assert ask(engine, "독립조회", kinds=["doc"]).total_count == 1
    assert source_bytes(engine) == before and git_state(engine) == before_git


def test_stale_final_boundary_precedes_response_size_error(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = warm_document(engine)
    snippet = query_module._snippet

    def raced_snippet(*args: Any, **kwargs: Any) -> str:
        result = snippet(*args, **kwargs)
        path.write_bytes(path.read_bytes() + b"\n")
        return result

    monkeypatch.setattr(query_module, "MAX_RESPONSE_BYTES", 1)
    monkeypatch.setattr(query_module, "_snippet", raced_snippet)
    with pytest.raises(ProjectError) as stale:
        ask(engine, "독립조회", kinds=["doc"])
    assert stale.value.code == "stale_digest" and stale.value.status == 412
