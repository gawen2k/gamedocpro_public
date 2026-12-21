"""Real SQLite/FTS union coverage and per-ID decoding, without mocked plans."""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from dataclasses import asdict, replace
from typing import Any

import pytest

from gdp import search_planner as planner
from gdp.contracts import json_digest
from gdp.project_config import ProjectError
from gdp.search_index import grams, select_entries
from gdp.search_query import _score
from test_search_planner import database, entry, planned, terms  # noqa: F401


class ScanBudget(planner.PlannerBudget):
    def __init__(self) -> None:
        super().__init__()
        self.scans: Counter[str] = Counter()

    def scan(self, text: str) -> None:
        self.scans[text] += 1
        super().scan(text)


def observe_decodes(db: sqlite3.Connection) -> Counter[int]:
    counts: Counter[int] = Counter()

    def row_factory(cursor: sqlite3.Cursor, row: tuple[Any, ...]) -> sqlite3.Row:
        if tuple(column[0] for column in cursor.description) == ("entry_id", "norm"):
            counts[int(row[0])] += 1
        return sqlite3.Row(cursor, row)

    db.row_factory = row_factory
    return counts


def remove_term_postings(db: sqlite3.Connection, number: int, words: list[str]) -> None:
    pairs = set().union(*(grams(word) for word in words))
    db.executemany("DELETE FROM postings WHERE entry_id=? AND gram=?", [(number, pair) for pair in pairs])
    # An FTS-only anchor may still have postings for unrelated grams. Omitting
    # the exact anchor gram from NOT EXISTS would incorrectly lose this entry.
    db.execute("INSERT OR IGNORE INTO postings VALUES('zz',?)", (number,))


def test_each_union_id_is_decoded_once_even_when_both_routes_fail_norm_and(
    database: sqlite3.Connection,
) -> None:
    both = entry(database, 1, "alpha beta uniqueone", fts="alpha beta")
    fts_only = entry(database, 2, "alpha beta uniquetwo", fts="alpha beta")
    gram_only = entry(database, 3, "alpha beta uniquethree", fts="unrelated")
    rejected = entry(database, 4, "alpha absent uniquefour", fts="alpha beta")
    remove_term_postings(database, 2, ["alpha", "beta"])
    database.executemany("INSERT OR IGNORE INTO postings VALUES(?,4)", [(pair,) for pair in grams("beta")])
    norms = {row["entry_id"]: row["norm"] for row in database.execute("SELECT entry_id,norm FROM entries")}
    decodes = observe_decodes(database)
    budget = ScanBudget()

    assert planned(database, maximum=3, budget=budget) == {both, fts_only, gram_only}
    assert rejected not in {both, fts_only, gram_only}
    # Inspect actual SQLite norm rows, including rejected ID 4. A result-set
    # dedup after two reads does not satisfy this independent processing oracle.
    assert decodes == Counter({1: 1, 2: 1, 3: 1, 4: 1})
    # Existing norm filtering charges one decode scan plus each visited term.
    # "beta" is checked first, so the nonmatching entry stops after two scans.
    assert budget.scans == Counter({norms[1]: 3, norms[2]: 3, norms[3]: 3, norms[4]: 2})


@pytest.mark.parametrize("text", ["alpha beta", "CAFE\u0301 STRAẞE"])
def test_union_keeps_scope_full_and_split_fields_and_exact_completed_cap(
    database: sqlite3.Connection, text: str,
) -> None:
    words = terms(text)
    first, second = words
    fts = " ".join(words)
    for number in range(1, 451):
        entry(database, number, f"{first} {second} outside{number}", module="outside", fts=fts)
    for number in range(451, 476):
        entry(database, number, f"{first} {second} wrongkind{number}", kind="asset", fts=fts)
    for number in range(476, 501):
        entry(database, number, f"{first} {second} archived{number}", status="archived", fts=fts)
    for number in range(501, 526):
        entry(database, number, f"{first} {second} review{number}", status="review", fts=fts)
    for number in range(526, 551):
        entry(database, number, f"{first} nonmatching{number}", fts=fts)
        database.executemany("INSERT OR IGNORE INTO postings VALUES(?,?)", [(pair, number) for pair in grams(second)])
    expected = {entry(database, number, f"{first} {second} accepted{number}", fts=fts if number != 1003 else "unrelated")
                for number in range(1001, 1004)}
    remove_term_postings(database, 1002, words)
    key = "doc:doc_unit_1001"
    value = next(select_entries(database, [key]))
    split = replace(value, fields={"title": first, "body": second, "note": "accepted1001"})
    database.execute("UPDATE entries SET fields=?,fingerprint=? WHERE entry_id=1001",
                     (json.dumps(split.fields), json_digest(asdict(split))))
    assert _score(next(select_entries(database, [key])), words, "".join(words)) is not None
    decodes = observe_decodes(database)
    scope = {"module": "inside", "status": "draft", "archive": "current_only", "kinds": ["doc"]}

    assert planned(database, text, maximum=3, **scope) == expected
    assert set(decodes) == {*range(526, 551), 1001, 1002, 1003}
    assert set(decodes.values()) == {1}
    extra = entry(database, 1004, f"{first} {second} accepted1004", fts=fts)
    remove_term_postings(database, 1004, words)
    with pytest.raises(ProjectError) as capped:
        planned(database, text, maximum=3, **scope)
    assert capped.value.code == "search_query_size" and capped.value.status == 422
    assert planned(database, text, maximum=4, **scope) == expected | {extra}


def test_fts_union_sql_refusal_clears_its_handler_and_preserves_database(
    database: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = {entry(database, number, f"alpha beta token{number}", fts="alpha beta") for number in range(1, 601)}
    database.commit()
    before, writes = database.serialize(), database.total_changes
    entered_fts = False
    budget = planner.PlannerBudget()

    with monkeypatch.context() as bound:
        def trace(sql: str) -> None:
            nonlocal entered_fts
            if sql.startswith("SELECT e.entry_id FROM entries_fts"):
                entered_fts = True
                # Fail inside the actual second stream rather than during
                # probing or the first posting stream's statement floor.
                bound.setattr(planner, "MAX_SQL_STEPS", 0)

        database.set_trace_callback(trace)
        try:
            with pytest.raises(ProjectError) as refused:
                planned(database, maximum=600, budget=budget)
        finally:
            database.set_trace_callback(None)
        assert entered_fts and refused.value.code == "search_query_size" and refused.value.status == 422
        assert isinstance(refused.value.__cause__, sqlite3.OperationalError)
        # MAX_SQL_STEPS is still zero. A leaked private progress callback
        # interrupts this real multi-thousand-instruction read immediately.
        assert database.execute("WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<1000) SELECT sum(x) FROM n").fetchone()[0] == 500500
    assert database.serialize() == before and database.total_changes == writes
    assert planned(database, maximum=600) == expected
    assert database.serialize() == before and database.total_changes == writes
