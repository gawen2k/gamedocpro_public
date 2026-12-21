"""Bounded multiword candidates, real SQLite/FTS and independent Git originals.

Small budgets are injected to exercise the real refusal boundary. They never
raise production limits or replace SQL with a mock candidate result.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import unicodedata
import weakref
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Iterator

import pytest

from gdp import search_planner as planner
from gdp import search_query as query
from gdp.contracts import json_digest
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.search_cache_support import create_schema
from gdp.search_contracts import SearchInput
from gdp.search_index import SearchEntry, SearchIndex, compact_text, grams, normalize_text, projection, select_entries
from test_search_index import add_document, ask, engine  # noqa: F401


def terms(text: str) -> list[str]:
    return list(dict.fromkeys(normalize_text(text).split()))


@pytest.fixture
def database() -> Iterator[sqlite3.Connection]:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    create_schema(db)
    db.execute("INSERT INTO owners VALUES(1,'docs/unit.md',?,?,0,0,0)", ("a" * 64, "b" * 64))
    try:
        yield db
    finally:
        db.close()


def entry(db: sqlite3.Connection, number: int, text: str, *, module: str = "inside",
          status: str = "draft", kind: str = "doc", fts: str | None = None) -> str:
    resource = f"doc_unit_{number}"
    key = f"{kind}:{resource}"
    norm = compact_text(text)
    value = SearchEntry(key=key, kind=kind, resource_id=resource, title=text, module=module,
                        status=status, digest="c" * 64, digest_scope="resource", fields={"title": text})
    db.execute("INSERT INTO contexts(context_id,key,owner_id,resource_id,title,module,status,digest,digest_scope,block_id,row_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (number, key, 1, resource, text, module, status, "c" * 64, "resource", None, None))
    db.execute("INSERT INTO entries VALUES(?,?,?,?,?,?,?,?,?)",
               (number, key, 1, number, kind, None, json.dumps(value.fields), json_digest(asdict(value)), norm))
    db.executemany("INSERT INTO postings VALUES(?,?)", [(gram, number) for gram in grams(norm)])
    db.execute("INSERT INTO entries_fts(rowid,norm) VALUES(?,?)", (number, norm if fts is None else fts))
    return key


def planned(db: sqlite3.Connection, text: str = "alpha beta", *, maximum: int = 100_000,
            budget: Any = None, **scope: Any) -> set[str]:
    payload = SearchInput.model_validate({"query": text, **scope})
    return planner.plan_candidates(db, payload, terms(text), max_candidates=maximum, budget=budget)


def refused(call: Any) -> ProjectError:
    with pytest.raises(ProjectError) as failure:
        call()
    assert failure.value.code == "search_query_size" and failure.value.status == 422
    return failure.value


@pytest.mark.parametrize("count", [1, 2, 3])
def test_completed_distinct_candidate_cap_and_plus_one(database: sqlite3.Connection, count: int) -> None:
    expected = {entry(database, number, "alpha beta") for number in range(1, count + 1)}
    if count <= 2:
        assert planned(database, maximum=2) == expected
    else:
        refused(lambda: planned(database, maximum=2))
    assert planned(database, maximum=3) == expected


def test_scope_and_full_and_precede_cap_even_after_many_raw_anchor_ids(database: sqlite3.Connection) -> None:
    for number in range(1, 45):
        entry(database, number, "alpha beta", module="outside")
    for number in range(45, 90):
        entry(database, number, "alpha alone", module="inside")
    expected = {entry(database, number, "alpha beta") for number in range(90, 93)}
    assert planned(database, maximum=3, module="inside", kinds=["doc"]) == expected


@pytest.mark.parametrize("scope,expected_ids", [
    ({"archive": "current_only"}, {1}), ({"archive": "archived_only"}, {2}),
    ({"status": "draft"}, {1}), ({"status": "review"}, set()),
    ({"module": "absent"}, set()), ({"kinds": ["asset"]}, set()),
])
def test_every_scope_is_applied_before_distinct_count(database: sqlite3.Connection, scope: Any, expected_ids: set[int]) -> None:
    keys = {1: entry(database, 1, "alpha beta"), 2: entry(database, 2, "alpha beta", status="archived")}
    assert planned(database, maximum=1, **scope) == {keys[number] for number in expected_ids}


@pytest.mark.parametrize("text", ["alpha missing", "missing alpha"])
def test_broad_and_empty_order_returns_complete_empty_without_false_cap(database: sqlite3.Connection, text: str) -> None:
    for number in range(1, 20):
        entry(database, number, "alpha beta")
    assert planned(database, text, maximum=1) == set()


def test_actual_fts_only_route_and_posting_union_are_deduplicated(database: sqlite3.Connection) -> None:
    first = entry(database, 1, "alpha beta", fts="alpha beta")
    second = entry(database, 2, "alpha beta", fts="alpha beta")
    # The real FTS index retains both words while the posting route is absent.
    database.execute("DELETE FROM postings WHERE entry_id=1")
    assert planned(database, maximum=2) == {first, second}
    refused(lambda: planned(database, maximum=1))


@pytest.mark.parametrize("text,needle", [
    ("aaaa aabb", "aaaa aabb"), ("강화 합성", unicodedata.normalize("NFD", "강화 합성")),
    ("STRASSE 합성", "STRAẞE 합성"), ("강화 / 합성", "강화·합성"),
    ("café beta", unicodedata.normalize("NFD", "café beta")),
])
def test_unicode_and_repeated_grams_keep_literal_membership(database: sqlite3.Connection, text: str, needle: str) -> None:
    key = entry(database, 1, text)
    assert planned(database, needle) == {key}


@pytest.mark.parametrize("name,value", [
    ("MAX_PYTHON_STEPS", 0), ("MAX_NORM_BYTES", 0), ("MAX_CONTAINER_BYTES", 1),
])
def test_each_planner_budget_refuses_then_next_query_succeeds_without_writes(
    database: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, name: str, value: int,
) -> None:
    key = entry(database, 1, "alpha beta")
    database.commit()
    before = database.serialize()
    with monkeypatch.context() as bound:
        bound.setattr(planner, name, value)
        refused(lambda: planned(database))
    assert database.serialize() == before
    assert planned(database) == {key} and database.serialize() == before


def test_python_operation_budget_has_exact_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(planner, "MAX_PYTHON_STEPS", 2)
    budget = planner.PlannerBudget()
    budget.work(); budget.work()
    assert budget.python_steps == 2
    refused(lambda: budget.work())


def test_norm_budget_charges_utf8_upper_bound_before_each_real_term_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(planner, "MAX_NORM_BYTES", 8)
    budget = planner.PlannerBudget()
    budget.scan("한😀")
    assert budget.norm_bytes == 8
    refused(lambda: budget.scan("한😀"))
    assert budget.norm_bytes >= 8


def test_small_statements_share_conservative_sql_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(planner, "MAX_SQL_STEPS", planner.SQL_STATEMENT_FLOOR)
    budget = planner.PlannerBudget()
    budget.statement()
    assert budget.sql_steps == planner.SQL_STATEMENT_FLOOR
    refused(lambda: budget.statement())


def test_statement_floor_is_added_to_outer_request_counter(database: sqlite3.Connection) -> None:
    key = entry(database, 1, "alpha beta")
    charged: list[int] = []
    budget = planner.PlannerBudget(sql_charge=charged.append)
    assert planned(database, budget=budget) == {key}
    assert charged and all(value > 0 for value in charged)
    assert sum(charged) >= planner.SQL_STATEMENT_FLOOR


@pytest.mark.parametrize("fail", [False, True])
def test_external_sql_counter_handler_is_preserved_on_success_and_failure(
    database: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, fail: bool,
) -> None:
    key = entry(database, 1, "alpha beta")
    observed = [0]
    def outer_handler() -> int:
        observed[0] += 1
        return 0
    database.set_progress_handler(outer_handler, 1)
    budget = planner.PlannerBudget(sql_charge=lambda amount: None)
    if fail:
        monkeypatch.setattr(planner, "MAX_PYTHON_STEPS", 0)
        refused(lambda: planned(database, budget=budget))
    else:
        assert planned(database, budget=budget) == {key}
    before = observed[0]
    database.execute("SELECT count(*) FROM entries").fetchone()
    assert observed[0] > before
    database.set_progress_handler(None, 0)


def test_valid_casefold_expansion_keeps_literal_membership(database: sqlite3.Connection) -> None:
    text = "ß" * 60 + " ab"
    assert len(text) < len(normalize_text(text)) <= 256
    key = entry(database, 1, text)
    assert planned(database, text) == {key}


@pytest.fixture
def originals(engine: MutationEngine) -> MutationEngine:
    add_document(engine, "doc_plan_exact", "강화 합성", "강화 합성 숙소", aliases=["STRASSE", "인챈트"])
    add_document(engine, "doc_plan_prefix", "강화 합성 단계", "강화 합성 숙소")
    add_document(engine, "doc_plan_reverse", "합성 강화", "숙소의 합성 강화")
    add_document(engine, "doc_plan_archive", "강화 합성", "보관 원형", status="archived")
    add_document(engine, "doc_plan_english", "alpha beta", "alpha beta 원형")
    add_document(engine, "doc_plan_repeat", "aaaa aabb", "aaaa aabb 원형")
    ask(engine, "강화 합성")
    return engine


def oracle(engine: MutationEngine, payload: SearchInput) -> list[tuple[SearchEntry, int, str]]:
    normalized = normalize_text(payload.query)
    selected = []
    with engine.storage.read_batch():
        for value in projection(engine._index()):
            if (payload.kinds is not None and value.kind not in payload.kinds
                    or payload.module is not None and value.module != payload.module
                    or payload.status is not None and value.status != payload.status
                    or payload.archive == "current_only" and value.status == "archived"
                    or payload.archive == "archived_only" and value.status != "archived"):
                continue
            score = query._score(value, terms(payload.query), normalized.replace(" ", ""))
            if score is not None:
                selected.append((value, *score))
    return sorted(selected, key=lambda item: (item[0].status == "archived", -item[1], item[0].key))


def location(value: Any) -> tuple[Any, ...]:
    return value.kind, value.resource_id, value.block_id, value.row_id, value.column_id


@pytest.mark.integration
@pytest.mark.parametrize("text,options", [
    ("강화 합성", {"kinds": ["doc"]}), ("합성 강화", {"kinds": ["doc"]}),
    (unicodedata.normalize("NFD", "강화 합성"), {"kinds": ["doc", "block"]}),
    ("강화 / 합성", {"archive": "current_only"}), ("강화 합성", {"archive": "archived_only"}),
    ("STRAẞE 인챈트", {"kinds": ["doc"]}), ("aaaa aabb", {}),
    ("001 고블린", {"kinds": ["row"]}), ("001 고블린", {"kinds": ["cell"]}),
    ("강화 missing", {}), ("missing 강화", {}), ("강화 합성", {"module": "absent"}),
])
def test_real_original_oracle_preserves_full_results_phrase_order_counts_and_cursor(
    originals: MutationEngine, monkeypatch: pytest.MonkeyPatch, text: str, options: dict[str, Any],
) -> None:
    payload = SearchInput.model_validate({"query": text, "limit": 1, **options})
    expected = oracle(originals, payload)
    actual = query.query_search(originals, payload)
    with monkeypatch.context() as legacy:
        legacy.setattr(query, "_candidates", lambda db, request, words, **kwargs: query._legacy_candidates(db, request, words))
        previous = query.query_search(originals, payload)
    assert actual.model_dump(mode="json") == previous.model_dump(mode="json")
    assert actual.total_count == len(expected)
    assert actual.current_count == sum(value.status != "archived" for value, _, _ in expected)
    assert actual.archived_count == sum(value.status == "archived" for value, _, _ in expected)
    page = actual
    hits = list(page.items)
    while page.has_more:
        assert page.next_cursor
        page = query.query_search(originals, payload.model_copy(update={"cursor": page.next_cursor}))
        assert page.query_digest == actual.query_digest and page.manifest_digest == actual.manifest_digest
        hits.extend(page.items)
    assert [location(hit) for hit in hits] == [location(value) for value, _, _ in expected]
    assert len({location(hit) for hit in hits}) == len(hits)
    for hit, (value, _score, field) in zip(hits, expected, strict=True):
        assert hit.title == value.title and hit.observed_digest == value.digest
        assert hit.digest_scope == hit.reference.digest_scope == value.digest_scope
        assert hit.reference.observed_digest == value.digest
        assert hit.snippet == query._snippet(value.fields[field], terms(text))


@pytest.mark.integration
@pytest.mark.parametrize("text", ["강화", "강 합성", "강화 a", "aaaa aaaa"])
def test_single_or_any_normalized_short_word_keeps_legacy_dispatch(
    originals: MutationEngine, monkeypatch: pytest.MonkeyPatch, text: str,
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("single or any-short input must not enter the multiword planner")
    monkeypatch.setattr(planner, "plan_candidates", forbidden)
    # Cover either a module call or an explicitly imported API alias.
    if hasattr(query, "plan_candidates"):
        monkeypatch.setattr(query, "plan_candidates", forbidden)
    result = ask(originals, text)
    assert result.total_count == len(oracle(originals, SearchInput(query=text)))


@pytest.mark.integration
@pytest.mark.parametrize("race", ["source", "generation"])
def test_empty_multiterm_result_still_rechecks_exact_source_and_generation(
    originals: MutationEngine, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    candidate = query._candidates
    generation = originals._generation()
    def changed(*args: Any, **kwargs: Any) -> set[str]:
        result = candidate(*args, **kwargs)
        assert not result
        if race == "source":
            path = originals.storage.repo / "docs/general/doc_plan_exact.md"
            path.write_bytes(path.read_bytes() + b"\n")
        else:
            monkeypatch.setattr(originals, "_generation", lambda: generation + 1)
        return result
    monkeypatch.setattr(query, "_candidates", changed)
    with pytest.raises(ProjectError) as failure:
        ask(originals, "missing nowhere")
    assert failure.value.code == "stale_digest" and failure.value.status == 412


def tree_hashes(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()}


@pytest.mark.integration
@pytest.mark.parametrize("limit", ["MAX_PYTHON_STEPS", "MAX_NORM_BYTES", "MAX_CONTAINER_BYTES", "sql"])
def test_budget_failure_preserves_sources_git_state_cache_and_next_normal_query(
    originals: MutationEngine, monkeypatch: pytest.MonkeyPatch, limit: str,
) -> None:
    expected = len(oracle(originals, SearchInput(query="강화 합성", kinds=["doc"])))
    before_repo, before_state = tree_hashes(originals.storage.repo), tree_hashes(originals.storage.state)
    with monkeypatch.context() as bound:
        if limit == "sql":
            bound.setattr(query, "MAX_SQL_STEPS", 1)
        else:
            bound.setattr(planner, limit, 0)
        refused(lambda: ask(originals, "강화 합성", kinds=["doc"]))
    assert tree_hashes(originals.storage.repo) == before_repo
    assert tree_hashes(originals.storage.state) == before_state
    assert ask(originals, "강화 합성", kinds=["doc"]).total_count == expected > 0
    assert tree_hashes(originals.storage.repo) == before_repo
    assert tree_hashes(originals.storage.state) == before_state


@pytest.mark.integration
@pytest.mark.parametrize("tamper", ["nonanchor_postings", "anchor_postings", "norm", "context"])
def test_trusted_multiterm_rejects_missing_or_consistently_forged_cache_entries(
    engine: MutationEngine, tamper: str,
) -> None:
    for number in range(8):
        add_document(engine, f"doc_a_decoy_{number}", "broadword", "broadword")
        add_document(engine, f"doc_z_decoy_{number}", "broadword", "broadword")
    add_document(engine, "doc_m_target", "uniqueneedle broadword", "원문 그대로")
    assert ask(engine, "uniqueneedle broadword", kinds=["doc"]).total_count == 1
    cache = SearchIndex(engine.storage)
    key = "doc:doc_m_target"
    with sqlite3.connect(cache.path) as db:
        db.row_factory = sqlite3.Row
        value = next(select_entries(db, [key]))
        row = db.execute("SELECT entry_id,norm,context_id FROM entries WHERE key=?", (key,)).fetchone()
        if tamper in {"nonanchor_postings", "anchor_postings"}:
            db.execute("DELETE FROM postings WHERE entry_id=? AND gram=?", (row["entry_id"], "br" if tamper == "nonanchor_postings" else "un"))
            # Keep docsize/count metadata intact; remove the fallback word from
            # the REAL FTS index instead of making metadata itself invalid.
            db.execute("INSERT INTO entries_fts(entries_fts,rowid,norm) VALUES('delete',?,?)", (row["entry_id"], row["norm"]))
            db.execute("INSERT INTO entries_fts(rowid,norm) VALUES(?,?)", (row["entry_id"], "uniqueneedle" if tamper == "nonanchor_postings" else "broadword"))
        elif tamper == "norm":
            db.execute("UPDATE entries SET norm='' WHERE entry_id=?", (row["entry_id"],))
        else:
            forged = replace(value, title="self-consistent forged title")
            db.execute("UPDATE contexts SET title=? WHERE context_id=?", (forged.title, row["context_id"]))
            db.execute("UPDATE entries SET fingerprint=? WHERE entry_id=?", (json_digest(asdict(forged)), row["entry_id"]))
    with pytest.raises(ProjectError) as failure:
        query.query_search_index(engine, engine._index(), SearchInput(query="uniqueneedle broadword", kinds=["doc"]))
    assert failure.value.code == "search_cache_corrupt" and failure.value.status == 503


@pytest.mark.integration
def test_trusted_multiterm_independent_projection_visits_nonmatching_entries_without_retaining_them(
    originals: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    actual = query.projection
    references: list[weakref.ReferenceType[SearchEntry]] = []
    visited = peak = 0
    def observed(index: Any) -> Iterator[SearchEntry]:
        nonlocal visited, peak
        for source in actual(index):
            value = replace(source)
            visited += 1
            references.append(weakref.ref(value))
            peak = max(peak, sum(reference() is not None for reference in references))
            yield value
    monkeypatch.setattr(query, "projection", observed)
    result = query.query_search_index(originals, originals._index(), SearchInput(query="강화 합성", kinds=["doc"]))
    assert visited == result.cache.indexed_count and visited > result.total_count
    assert peak <= 2
