"""Bounded multi-term candidates over the existing posting/FTS cache schema.

Only a completed, scoped AND candidate consumes the candidate-count limit.
Raw anchor rows are streamed, never truncated or retained as a project list.
The planner's container bound excludes the existing ResourceIndex/SQLite cache
and one decoded norm plus its at-most-equal-sized compact temporary string.
"""
from __future__ import annotations

import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from gdp.project_config import ProjectError
from gdp.search_contracts import SearchInput
from gdp.search_projection import grams

MAX_SQL_STEPS = 5_000_000
MAX_PYTHON_STEPS = 5_000_000
MAX_NORM_BYTES = 256 * 1024 * 1024
MAX_CONTAINER_BYTES = 16 * 1024 * 1024
SQL_STATEMENT_FLOOR = 1000
PROBE_ROWS = 256
ID_BATCH = 400


def _large() -> ProjectError:
    return ProjectError("search_query_size", "검색 작업량 한도를 넘었습니다. 검색 범위를 좁혀 주세요.", 422)


def scope_for(payload: SearchInput) -> tuple[str, list[str]]:
    conditions: list[str] = []
    values: list[str] = []
    if payload.kinds is not None:
        conditions.append("e.kind IN (" + ",".join("?" for _ in payload.kinds) + ")")
        values.extend(payload.kinds)
    if payload.module is not None:
        conditions.append("c.module=?")
        values.append(payload.module)
    if payload.status is not None:
        conditions.append("c.status=?")
        values.append(payload.status)
    if payload.archive == "current_only":
        conditions.append("c.status!='archived'")
    elif payload.archive == "archived_only":
        conditions.append("c.status='archived'")
    return " AND ".join(conditions) or "1", values


class PlannerBudget:
    """One request's counters, with an optional existing SQL-counter owner.

    Each statement charges 1000 BEFORE execute, in addition to every 1000 VM
    instructions observed by the progress callback. Thus a statement's missing
    final interval is covered conservatively; counters never reset per term.
    The ordinary search supplies its existing counter and owns its handler.
    Direct callers get a private handler for this invocation, removed on exit.
    """
    def __init__(self, *, sql_charge: Callable[[int], None] | None = None) -> None:
        self.sql_charge = sql_charge
        self.sql_steps = 0
        self.python_steps = 0
        self.norm_bytes = 0
        self.container_bytes = 0
        self.result_bytes = 0
        self.plan_bytes = 0
        self.batch_bytes = 0

    def work(self, amount: int = 1) -> None:
        self.python_steps += amount
        if amount < 0 or self.python_steps > MAX_PYTHON_STEPS:
            raise _large()

    def scan(self, text: str) -> None:
        # Charge BEFORE replace/in: four bytes per code point bounds Python's
        # Unicode representation and each actual character-inspection pass.
        self.work()
        self.norm_bytes += 4 * len(text)
        if self.norm_bytes > MAX_NORM_BYTES:
            raise _large()

    def statement(self) -> None:
        self.work()
        self.sql_steps += SQL_STATEMENT_FLOOR
        if self.sql_charge is not None:
            self.sql_charge(SQL_STATEMENT_FLOOR)
        elif self.sql_steps > MAX_SQL_STEPS:
            raise _large()

    def progress(self) -> int:
        self.sql_steps += 1000
        return int(self.sql_steps > MAX_SQL_STEPS)

    @contextmanager
    def sql_scope(self, connection: sqlite3.Connection) -> Iterator[None]:
        if self.sql_charge is None:
            connection.set_progress_handler(self.progress, 1000)
        try:
            yield
        finally:
            if self.sql_charge is None:
                connection.set_progress_handler(None, 0)

    def containers(self, result: set[str], *batches: list[int], extra: int = 0) -> None:
        # Batches are at most 400 integers. Result strings are charged only on
        # insertion, avoiding a quadratic walk over all retained candidates.
        if batches:
            self.work(sum(map(len, batches)))
            self.batch_bytes = sum(sys.getsizeof(batch) + sum(map(sys.getsizeof, batch)) for batch in batches)
        amount = self.plan_bytes + self.result_bytes + sys.getsizeof(result)
        amount += 8 * len(result) + 64  # reserve the caller's sorted key list
        amount += self.batch_bytes + 262144 + extra  # bounded SQL/parameter/probe overhead
        self.container_bytes = max(self.container_bytes, amount)
        if amount > MAX_CONTAINER_BYTES:
            raise _large()


def _execute(connection: sqlite3.Connection, budget: PlannerBudget, sql: str,
             parameters: list[Any]) -> sqlite3.Cursor:
    budget.statement()
    return connection.execute(sql, parameters)


def _literal(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _probe_gram(connection: sqlite3.Connection, budget: PlannerBudget, pair: str) -> tuple[int, int]:
    cursor = _execute(connection, budget,
        "SELECT entry_id FROM postings WHERE gram=? ORDER BY entry_id LIMIT ?", [pair, PROBE_ROWS + 1])
    count = 0
    first = 0
    try:
        for row in cursor:
            budget.work()
            count += 1
            if count == 1:
                first = row[0]
    finally:
        cursor.close()
    if not count:
        return 0, 0
    row = _execute(connection, budget,
        "SELECT entry_id FROM postings WHERE gram=? ORDER BY entry_id DESC LIMIT 1", [pair]).fetchone()
    # Span is only a deterministic cost hint, never a cardinality/empty proof.
    return count, int(row[0]) - int(first) if row is not None else 0


def _probe_fts(connection: sqlite3.Connection, budget: PlannerBudget, term: str) -> int:
    if len(term) < 3:
        return 0
    cursor = _execute(connection, budget,
        "SELECT rowid FROM entries_fts WHERE entries_fts MATCH ? LIMIT ?", [_literal(term), PROBE_ROWS + 1])
    try:
        count = 0
        for _row in cursor:
            budget.work()
            count += 1
        return count
    finally:
        cursor.close()


def _scope_empty(connection: sqlite3.Connection, budget: PlannerBudget, payload: SearchInput) -> bool:
    # Prove obvious empty dimensions BEFORE enumerating another scope's large
    # anchor. These are exact LIMIT-1 queries, not sample-derived zero claims.
    if payload.kinds is not None:
        placeholders = ",".join("?" for _ in payload.kinds)
        if _execute(connection, budget, f"SELECT 1 FROM entries WHERE kind IN ({placeholders}) LIMIT 1",
                    list(payload.kinds)).fetchone() is None:
            return True
    conditions: list[str] = []
    values: list[Any] = []
    if payload.module is not None:
        conditions.append("module=?")
        values.append(payload.module)
    if payload.status is not None:
        conditions.append("status=?")
        values.append(payload.status)
    if payload.archive == "current_only":
        conditions.append("status!='archived'")
    elif payload.archive == "archived_only":
        conditions.append("status='archived'")
    return bool(conditions) and _execute(connection, budget,
        "SELECT 1 FROM contexts WHERE " + " AND ".join(conditions) + " LIMIT 1", values).fetchone() is None


def _membership(terms: list[str]) -> tuple[str, list[str]]:
    conditions = []
    values = []
    for term in terms:
        posting = []
        for pair in sorted(grams(term)):
            posting.append("EXISTS(SELECT 1 FROM postings p WHERE p.entry_id=e.entry_id AND p.gram=?)")
            values.append(pair)
        condition = "(" + " AND ".join(posting) + ")"
        if len(term) >= 3:
            condition = "(" + condition + " OR EXISTS(SELECT 1 FROM entries_fts WHERE entries_fts.rowid=e.entry_id AND entries_fts MATCH ?))"
            values.append(_literal(term))
        conditions.append(condition)
    return " AND ".join(conditions), values


def _plan(connection: sqlite3.Connection, payload: SearchInput, terms: list[str],
          max_candidates: int, budget: PlannerBudget) -> set[str]:
    if not 2 <= len(terms) <= 32 or any(len(term) < 2 for term in terms):
        raise _large()
    scope, scope_values = scope_for(payload)
    result: set[str] = set()
    characters = sum(map(len, terms))
    budget.work(characters)
    # Reserve before constructing grams/SQL. Normal public input is already
    # bounded; this also protects direct internal callers without imposing an
    # extra normalized-query length policy.
    budget.plan_bytes = 1024 * characters + 4096
    budget.containers(result)
    probes: dict[str, tuple[int, int]] = {}
    choices: list[tuple[tuple[int, int, int, int, str], str, str]] = []
    for term in terms:
        budget.work()
        pairs = sorted(grams(term))
        for pair in pairs:
            if pair not in probes:
                probes[pair] = _probe_gram(connection, budget, pair)
        pair = min(pairs, key=lambda value: (probes[value][0] > PROBE_ROWS, probes[value][0]
                   if probes[value][0] <= PROBE_ROWS else probes[value][1], value))
        count, span = probes[pair]
        fts = _probe_fts(connection, budget, term)
        if count == 0 and fts == 0:
            return result
        rank = (int(count > PROBE_ROWS), count if count <= PROBE_ROWS else span, fts, len(term), term)
        choices.append((rank, term, pair))
    budget.containers(result)
    if _scope_empty(connection, budget, payload):
        return result
    _rank, anchor, pair = min(choices)
    membership, member_values = _membership(terms)
    variable_limit = connection.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    size = min(ID_BATCH, variable_limit - max(len(member_values), len(scope_values)) - 4)
    if size < 1:
        raise _large()
    # This is only cheap-filter order; the caller's original terms and phrase
    # used by _score are untouched.
    norm_terms = sorted(terms, key=lambda value: (len(value), value))
    queries = [("SELECT e.entry_id FROM postings pa CROSS JOIN entries e ON e.entry_id=pa.entry_id "
                "JOIN contexts c ON c.context_id=e.context_id WHERE pa.gram=? AND " + scope, [pair, *scope_values])]
    if len(anchor) >= 3:
        # The first stream already visits every scoped ID with this posting.
        # Retain FTS-only IDs without decoding the overlapping norms again.
        queries.append(("SELECT e.entry_id FROM entries_fts CROSS JOIN entries e ON e.entry_id=entries_fts.rowid "
                        "JOIN contexts c ON c.context_id=e.context_id WHERE entries_fts MATCH ? "
                        "AND NOT EXISTS(SELECT 1 FROM postings p WHERE p.gram=? AND p.entry_id=e.entry_id) AND " + scope,
                        [_literal(anchor), pair, *scope_values]))
    for sql, values in queries:
        source = _execute(connection, budget, sql, values)
        try:
            while True:
                ids: list[int] = []
                for _number in range(size):
                    row = source.fetchone()
                    if row is None:
                        break
                    budget.work()
                    ids.append(int(row[0]))
                if not ids:
                    break
                filtered: list[int] = []
                budget.containers(result, ids, filtered)
                placeholders = ",".join("?" for _ in ids)
                norms = _execute(connection, budget,
                    f"SELECT entry_id,norm FROM entries WHERE entry_id IN ({placeholders})", ids)
                try:
                    while True:
                        row = norms.fetchone()
                        if row is None:
                            break
                        budget.work()
                        norm = row[1]
                        if not isinstance(norm, str):
                            raise ProjectError("search_cache_corrupt", "검색 캐시의 정규화 자료를 확인해 주세요.", 503)
                        budget.scan(norm)
                        compact = norm.replace(" ", "")
                        matched = True
                        for term in norm_terms:
                            budget.scan(compact)
                            if term not in compact:
                                matched = False
                                break
                        if matched:
                            filtered.append(int(row[0]))
                        del row, norm, compact
                finally:
                    norms.close()
                budget.containers(result, ids, filtered)
                if not filtered:
                    continue
                placeholders = ",".join("?" for _ in filtered)
                members = _execute(connection, budget,
                    f"SELECT e.key FROM entries e WHERE e.entry_id IN ({placeholders}) AND {membership}",
                    [*filtered, *member_values])
                try:
                    for row in members:
                        budget.work()
                        key = row[0]
                        if not isinstance(key, str):
                            raise ProjectError("search_cache_corrupt", "검색 캐시의 고정 위치를 확인해 주세요.", 503)
                        if key not in result:
                            if len(result) >= max_candidates:
                                raise _large()
                            cost = sys.getsizeof(key)
                            budget.containers(result, extra=cost + 256)
                            result.add(key)
                            budget.result_bytes += cost
                            budget.containers(result)
                finally:
                    members.close()
        finally:
            source.close()
    return result


def plan_candidates(connection: sqlite3.Connection, payload: SearchInput, terms: list[str], *,
                    max_candidates: int = 100_000, budget: PlannerBudget | None = None) -> set[str]:
    request_budget = budget if budget is not None else PlannerBudget()
    try:
        with request_budget.sql_scope(connection):
            return _plan(connection, payload, terms, max_candidates, request_budget)
    except sqlite3.OperationalError as error:
        if "interrupted" in str(error):
            raise _large() from error
        raise
