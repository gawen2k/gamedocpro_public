"""Literal, bounded project searches over latest disposable projections."""

from __future__ import annotations

import base64
import binascii
import json
import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager

from pydantic import ValidationError

from gdp.contracts import json_digest
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.search_contracts import SearchHit, SearchInput, SearchRebuildResult, SearchReference, SearchResult
from gdp.search_index import SearchEntry, SearchIndex, SearchSnapshot, compact_text, grams, normalize_text, projection, select_entries, source_manifest, validate_search_sources
from gdp.search_planner import PlannerBudget, SQL_STATEMENT_FLOOR, plan_candidates, scope_for

MAX_CANDIDATES = 100_000
MAX_SHORT_MATCHES = 20_000
MAX_SQL_STEPS = 5_000_000
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_RETAINED_MATCH_BYTES = 64 * 1024 * 1024


def _scope(payload: SearchInput) -> tuple[str, list[str]]:
    return scope_for(payload)


def _candidates(connection: sqlite3.Connection, payload: SearchInput, terms: list[str], *,
                charge_sql: Callable[[int], None] | None = None) -> set[str]:
    if len(terms) > 1 and all(len(term) >= 2 for term in terms):
        return plan_candidates(connection, payload, terms, max_candidates=MAX_CANDIDATES,
                               budget=PlannerBudget(sql_charge=charge_sql))
    return _legacy_candidates(connection, payload, terms)


def _legacy_candidates(connection: sqlite3.Connection, payload: SearchInput, terms: list[str]) -> set[str]:
    scope, parameters = _scope(payload)
    result: set[str] | None = None
    for term in terms:
        if len(term) == 1:
            rows = connection.execute(
                f"SELECT e.key FROM entries e JOIN contexts c ON c.context_id=e.context_id WHERE {scope} AND instr(e.norm,?)>0 LIMIT ?",
                [*parameters, term, MAX_SHORT_MATCHES + 1],
            ).fetchall()
            if len(rows) > MAX_SHORT_MATCHES:
                raise ProjectError("search_query_size", "매우 짧은 검색어의 결과가 너무 많습니다. 종류·모듈 또는 검색어를 좁혀 주세요.", 422)
            selected = {row[0] for row in rows}
        else:
            pairs = sorted(grams(term))
            placeholders = ",".join("?" for _ in pairs)
            rows = connection.execute(
                f"SELECT e.key FROM entries e JOIN contexts c ON c.context_id=e.context_id JOIN postings p ON p.entry_id=e.entry_id WHERE {scope} AND p.gram IN ({placeholders}) "
                "GROUP BY e.entry_id HAVING count(*)=? LIMIT ?",
                [*parameters, *pairs, len(pairs), MAX_CANDIDATES + 1],
            ).fetchall()
            selected = {row[0] for row in rows}
            if len(term) >= 3:
                # MATCH syntax is authored here; user tokens are quoted data.
                literal = '"' + term.replace('"', '""') + '"'
                found = connection.execute(
                    f"SELECT e.key FROM entries e JOIN contexts c ON c.context_id=e.context_id JOIN entries_fts ON entries_fts.rowid=e.entry_id WHERE {scope} AND entries_fts MATCH ? LIMIT ?",
                    [*parameters, literal, MAX_CANDIDATES + 1],
                ).fetchall()
                selected.update(row[0] for row in found)
            if len(selected) > MAX_CANDIDATES:
                raise ProjectError("search_query_size", "검색 결과의 조회 한도를 넘었습니다. 검색 범위를 좁혀 주세요.", 422)
        result = selected if result is None else result & selected
        if not result:
            break
    return result or set()


def _score(entry: SearchEntry, terms: list[str], phrase: str) -> tuple[int, str] | None:
    fields = entry.normalized_fields
    for term in terms:
        if not any(term in value for value in fields.values()):
            return None
    scores: list[tuple[int, str]] = []
    for field, value in fields.items():
        matches = sum(term in value for term in terms)
        if not matches:
            continue
        weight = 100 if field == "title" else 95 if field == "aliases" else 90 if field == "tags" else 60 if "label" in field else 40 if field in {"value", "asset_title"} else 20
        score = weight + matches * 5
        if value == phrase:
            score += 60
        elif value.startswith(phrase):
            score += 30
        elif phrase in value:
            score += 10
        scores.append((score, field))
    return max(scores, key=lambda item: (item[0], item[1]))


def _snippet(text: str, terms: list[str]) -> str:
    normalized = compact_text(text)
    location = min((normalized.find(term) for term in terms if term in normalized), default=0)
    # Map the compact normalization offset back to original characters. This
    # keeps punctuation, whitespace, leading zero and decimal source spelling.
    low, high = 0, len(text)
    while low < high:
        middle = (low + high) // 2
        if len(compact_text(text[:middle])) < location:
            low = middle + 1
        else:
            high = middle
    start = max(0, low - 150)
    return text[start:start + 600]


def _cursor(identity: str, query: str, manifest: str, generation: int, offset: int) -> str:
    raw = json.dumps({"v": 1, "identity": identity, "query": query, "manifest": manifest,
                      "generation": generation, "offset": offset}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _offset(cursor: str | None, identity: str, query: str, manifest: str, generation: int) -> int:
    if cursor is None:
        return 0
    try:
        from gdp.sheet_codec import load_json

        value = load_json(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
    except (ValueError, UnicodeError, binascii.Error, RecursionError) as error:
        raise ProjectError("search_cursor", "검색 cursor 형식이 올바르지 않습니다.", 422) from error
    if (not isinstance(value, dict) or set(value) != {"v", "identity", "query", "manifest", "generation", "offset"}
            or type(value["v"]) is not int or value["v"] != 1
            or type(value["generation"]) is not int or value["generation"] < 0
            or type(value["offset"]) is not int or not 0 <= value["offset"] <= 250_000):
        raise ProjectError("search_cursor", "검색 cursor 형식이 올바르지 않습니다.", 422)
    if value["identity"] != identity or value["query"] != query:
        raise ProjectError("search_cursor", "이 cursor는 다른 프로젝트 또는 검색 조건에 속합니다.", 422)
    if value["manifest"] != manifest or value["generation"] != generation:
        raise ProjectError("stale_cursor", "검색한 뒤 원본이 변경되었습니다. 처음부터 다시 검색해 주세요.", 412)
    return int(value["offset"])


def _retained_size(entry: SearchEntry) -> int:
    """Conservative Python object-graph size, not encoded JSON/source bytes.

    Shared strings are deduplicated within an entry but counted again across
    matches. The additional 256 bytes cover its score/field tuple, list slot and
    trusted-validation dictionary slot; no second full projection is retained.
    This bounds retained matches, not the process RSS or source ResourceIndex.
    """
    seen: set[int] = set()

    def size(value: object) -> int:
        if id(value) in seen:
            return 0
        seen.add(id(value))
        count = sys.getsizeof(value)
        if isinstance(value, dict):
            count += sum(size(key) + size(item) for key, item in value.items())
        elif isinstance(value, SearchEntry):
            count += size(vars(value))
        return count

    return size(entry) + 256


def _same_generation(engine: MutationEngine, originals: ResourceIndex, generation: int) -> None:
    if engine._generation() != generation or not originals.is_current():
        raise ProjectError("stale_digest", "검색 구축 또는 조회 중 원본 세대가 변경되었습니다. 다시 시도해 주세요.", 412)


def _prepare(engine: MutationEngine, originals: ResourceIndex, generation: int,
             cache: SearchIndex, *, rebuild: bool = False) -> bool:
    def finalize(publish: Callable[[], None]) -> None:
        with engine.storage.read_batch():
            _same_generation(engine, originals, generation)
            publish()

    # The immutable raw-byte ResourceIndex was captured under read_batch. Long
    # staging/SQL work has no lock owned here; only final publication reacquires
    # the exact original/generation boundary. A caller's outer context lock is
    # intentionally retained (ContextService owns its larger atomic read).
    return cache.prepare(originals, generation, rebuild=rebuild, finalize=finalize)


@contextmanager
def _ready_snapshot(engine: MutationEngine, originals: ResourceIndex, generation: int,
                    cache: SearchIndex) -> Iterator[tuple[SearchSnapshot, bool]]:
    with ExitStack() as readers:
        try:
            snapshot = readers.enter_context(cache.snapshot(originals, generation, prepared=True))
        except ProjectError:
            # A failed context entry has already closed its SQLite reader.
            # Keep the original preparation policy, including explicit errors
            # for corrupt caches rather than an automatic forced rebuild.
            changed = _prepare(engine, originals, generation, cache)
            with engine.storage.read_batch():
                _same_generation(engine, originals, generation)
            snapshot = readers.enter_context(cache.snapshot(originals, generation, prepared=True))
        else:
            changed = False
        # Exceptions from query execution are outside the probe-entry catch.
        yield snapshot, changed


def query_search(engine: MutationEngine, payload: SearchInput) -> SearchResult:
    return _query_search(engine, payload, engine._index)


def query_search_index(engine: MutationEngine, originals: ResourceIndex, payload: SearchInput) -> SearchResult:
    """Search the caller's trusted current generation, without loading another index."""
    if originals.storage is not engine.storage:
        raise ProjectError("search_context", "현재 프로젝트의 원문 세대로만 검색할 수 있습니다.", 422)
    return _query_search(engine, payload, lambda: originals, trusted=True)


def _query_search(engine: MutationEngine, payload: SearchInput,
                  index_for: Callable[[], ResourceIndex], *,
                  trusted: bool = False) -> SearchResult:
    normalized = normalize_text(payload.query)
    terms = list(dict.fromkeys(normalized.split()))
    if not terms or len(terms) > 32:
        raise ProjectError("search_query", "문자·숫자를 포함하는 검색어를 32단어 이내로 입력해 주세요.", 422)
    with engine.storage.read_batch():
        originals = index_for()
        validate_search_sources(originals)
        generation = engine._generation()
    cache = SearchIndex(engine.storage)
    try:
        with engine.storage.read_batch():
            _same_generation(engine, originals, generation)
    except ProjectError:
        # Preparation used to precede this guard. Preserve its error priority
        # when stale originals and a damaged/missing cache occur together.
        _prepare(engine, originals, generation, cache)
        raise
    identity = cache.identity
    query_digest = json_digest({"query": normalized, "kinds": sorted(payload.kinds) if payload.kinds else None,
                                "module": payload.module, "status": payload.status, "archive": payload.archive,
                                "limit": payload.limit})
    # Keep this captured source view alive even if another operation replaces
    # the engine's cached index. Caller-owned outer read batches remain held.
    with _ready_snapshot(engine, originals, generation, cache) as (snapshot, changed):
        manifest, cache_info = snapshot.manifest, snapshot.cache
        offset = _offset(payload.cursor, identity, query_digest, manifest, generation)
        steps = 0

        def budget() -> int:
            nonlocal steps
            steps += 1000
            return int(steps > MAX_SQL_STEPS)

        def charge_sql(amount: int) -> None:
            nonlocal steps
            steps += amount
            if steps > MAX_SQL_STEPS:
                raise ProjectError("search_query_size", "검색 작업량 한도를 넘었습니다. 검색 범위를 좁혀 주세요.", 422)

        connection = snapshot.connection
        connection.set_progress_handler(budget, 1000)
        try:
            candidates = _candidates(connection, payload, terms, charge_sql=charge_sql)
            matches: list[tuple[SearchEntry, int, str]] = []
            retained_bytes = 0
            ordered_candidates = sorted(candidates)
            for start in range(0, len(ordered_candidates), 400):
                keys = ordered_candidates[start:start + 400]
                if len(terms) > 1 and all(len(term) >= 2 for term in terms):
                    charge_sql(SQL_STATEMENT_FLOOR)
                for entry in select_entries(connection, keys):
                    score = _score(entry, terms, normalized.replace(" ", ""))
                    if score is not None:
                        retained_bytes += _retained_size(entry)
                        if retained_bytes > MAX_RETAINED_MATCH_BYTES:
                            raise ProjectError("search_query_size", "검색 일치 자료의 메모리 한도를 넘었습니다. 검색 범위를 좁혀 주세요.", 422)
                        matches.append((entry, *score))
            matches.sort(key=lambda value: (value[0].status == "archived", -value[1], value[0].key))
            if trusted:
                # Independently rescore EVERY original, including entries
                # omitted from cache candidates by corrupt postings/norm.
                # Only the bounded actual matches are retained; expected
                # entries are compared and immediately discarded.
                actual = {item[0].key: item for item in matches}
                projected_count = verified_count = 0
                for entry in projection(originals):
                    projected_count += 1
                    if (payload.kinds is not None and entry.kind not in payload.kinds
                            or payload.module is not None and entry.module != payload.module
                            or payload.status is not None and entry.status != payload.status
                            or payload.archive == "current_only" and entry.status == "archived"
                            or payload.archive == "archived_only" and entry.status != "archived"):
                        continue
                    score = _score(entry, terms, normalized.replace(" ", ""))
                    if score is not None:
                        if actual.get(entry.key) != (entry, *score):
                            raise ProjectError("search_cache_corrupt", "검색 캐시의 일치 범위가 현재 원문과 다릅니다.", 503)
                        verified_count += 1
                if cache_info.indexed_count != projected_count or verified_count != len(matches):
                    raise ProjectError("search_cache_corrupt", "검색 캐시의 일치 범위가 현재 원문과 다릅니다.", 503)
            selected = matches[offset:offset + payload.limit]
            items: list[SearchHit] = []
            for entry, _, field in selected:
                reference = SearchReference.model_validate({"target_kind": entry.kind, "resource_id": entry.resource_id,
                    "block_id": entry.block_id, "row_id": entry.row_id, "column_id": entry.column_id,
                    "observed_digest": entry.digest, "digest_scope": entry.digest_scope})
                items.append(SearchHit.model_validate({"kind": entry.kind, "resource_id": entry.resource_id,
                    "title": entry.title, "module": entry.module, "status": entry.status,
                    "group": "archived" if entry.status == "archived" else "current",
                    "matched_field": "column_" + field.rsplit(":", 1)[-1] if field.startswith("column:") else "values" if field.startswith("cell:") else field,
                    "snippet": _snippet(entry.fields[field], terms), "observed_digest": entry.digest,
                    "digest_scope": entry.digest_scope, "reference": reference}))
        except sqlite3.OperationalError as error:
            if "interrupted" in str(error):
                raise ProjectError("search_query_size", "검색 작업량 한도를 넘었습니다. 검색 범위를 좁혀 주세요.", 422) from error
            raise
        except ValidationError as error:
            raise ProjectError("search_cache_corrupt", "검색 캐시의 위치 계약이 올바르지 않습니다.", 503) from error
        finally:
            connection.set_progress_handler(None, 0)
    # Close the SQLite reader before waiting for the workspace lock: a builder
    # can hold that lock while its commit waits for this read transaction.
    with engine.storage.read_batch():
        try:
            _same_generation(engine, originals, generation)
            next_offset = offset + len(items)
            has_more = next_offset < len(matches)
            current_count = sum(entry.status != "archived" for entry, _, _ in matches)
            result = SearchResult(query=payload.query, items=items, total_count=len(matches), returned_count=len(items),
                current_count=current_count, archived_count=len(matches) - current_count, has_more=has_more,
                next_cursor=_cursor(identity, query_digest, manifest, generation, next_offset) if has_more else None,
                manifest_digest=manifest, query_digest=query_digest, generation=generation,
                cache=cache_info.model_copy(update={"state": "rebuilt"}) if changed and cache_info.state == "ready" else cache_info)
            if len(result.model_dump_json().encode("utf-8")) > MAX_RESPONSE_BYTES:
                raise ProjectError("search_result_size", "검색 응답 한도를 넘었습니다. 페이지 크기를 줄여 주세요.", 422)
            return result
        except ValidationError as error:
            raise ProjectError("search_cache_corrupt", "검색 캐시의 위치 계약이 올바르지 않습니다.", 503) from error


def rebuild_search(engine: MutationEngine) -> SearchRebuildResult:
    engine.storage.require_current_write()
    with engine.storage.read_batch():
        index = engine._index()
        validate_search_sources(index)
        generation = engine._generation()
    cache = SearchIndex(engine.storage)
    changed = _prepare(engine, index, generation, cache, rebuild=True)
    with engine.storage.read_batch():
        _same_generation(engine, index, generation)
        with cache.snapshot(index, generation, prepared=True) as snapshot:
            return SearchRebuildResult(
                cache=snapshot.cache.model_copy(update={"state": "rebuilt"}) if changed and snapshot.cache.state == "ready" else snapshot.cache,
                manifest_digest=snapshot.manifest, generation=generation)


def search_status(engine: MutationEngine) -> SearchRebuildResult:
    with engine.storage.read_batch():
        index = engine._index()
        generation = engine._generation()
        result = SearchRebuildResult(cache=SearchIndex(engine.storage).status(index, generation),
                                     manifest_digest=source_manifest(index), generation=generation)
        if not index.is_current():
            raise ProjectError("stale_digest", "검색 상태 확인 중 원본이 변경되었습니다.", 412)
        return result
