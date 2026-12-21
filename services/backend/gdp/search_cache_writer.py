"""Bounded SQLite projection updates, with ownership and exact content fingerprints."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass

from gdp.contracts import json_digest
from gdp.search_cache_support import BuildBudget, failure
from gdp.search_projection import ProjectionOwner, SearchEntry, normalize_text, owner_entries, owners
from gdp.resource_index import ResourceIndex


@dataclass(frozen=True)
class Prepared:
    entry: SearchEntry
    fields: str
    fingerprint: str
    norm: str
    normalized: tuple[str, ...]
    size: int


def batches(entries: Iterable[SearchEntry], budget: BuildBudget) -> Iterator[list[Prepared]]:
    batch: list[Prepared] = []
    size = 0
    for entry in entries:
        budget.check()
        fields = json.dumps(entry.fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        normalized = tuple(normalize_text(value) for value in entry.fields.values())
        norm = " ".join(normalized)
        # Include references and Python Unicode's worst-case storage, not just
        # unescaped UTF8. A single normal large entry is processed exclusively.
        count = 1024 + 4 * (len(fields) + len(norm) + sum(map(len, normalized)) + len(entry.title)
                           + sum(map(len, entry.fields.values())))
        if count > budget.limits.single:
            raise failure("search_project_size", "검색 단일 항목의 메모리 한도를 넘었습니다.", 422)
        if batch and size + count > budget.limits.batch:
            budget.peak_batch_bytes = max(budget.peak_batch_bytes, size)
            yield batch
            batch, size = [], 0
        batch.append(Prepared(entry, fields, json_digest(asdict(entry)), norm, normalized, count))
        size += count
        if size >= budget.limits.batch:
            budget.peak_batch_bytes = max(budget.peak_batch_bytes, size)
            yield batch
            batch, size = [], 0
    if batch:
        budget.peak_batch_bytes = max(budget.peak_batch_bytes, size)
        yield batch


def _postings(connection: sqlite3.Connection, entry_id: int, values: tuple[str, ...], budget: BuildBudget,
              charge: Callable[[int], None]) -> int:
    count = 0
    seen: set[str] = set()
    pending: list[tuple[str, int]] = []
    for value in values:
        compact = value.replace(" ", "")
        for offset in range(len(compact) - 1):
            pair = compact[offset:offset + 2]
            if pair in seen:
                continue
            seen.add(pair)
            pending.append((pair, entry_id))
            if len(pending) >= 4096:
                budget.check()
                before = connection.total_changes
                connection.executemany("INSERT OR IGNORE INTO postings VALUES(?,?)", pending)
                inserted = connection.total_changes - before
                count += inserted
                charge(inserted)
                pending.clear()
            if len(seen) >= 32768:
                seen.clear()
    if pending:
        before = connection.total_changes
        connection.executemany("INSERT OR IGNORE INTO postings VALUES(?,?)", pending)
        inserted = connection.total_changes - before
        count += inserted
        charge(inserted)
    return count


def _delete(connection: sqlite3.Connection, entry_id: int) -> None:
    row = connection.execute("SELECT norm FROM entries WHERE entry_id=?", (entry_id,)).fetchone()
    if row is None:
        raise failure("search_cache_corrupt", "검색 캐시에서 삭제할 항목을 확인할 수 없습니다.")
    norm = row["norm"]
    connection.execute("INSERT INTO entries_fts(entries_fts,rowid,norm) VALUES('delete',?,?)", (entry_id, norm))
    connection.execute("DELETE FROM postings WHERE entry_id=?", (entry_id,))
    connection.execute("DELETE FROM entries WHERE entry_id=?", (entry_id,))


def _remove_owner(connection: sqlite3.Connection, owner_id: int, budget: BuildBudget) -> None:
    while True:
        rows = connection.execute("SELECT entry_id FROM entries WHERE owner_id=? LIMIT 400", (owner_id,)).fetchall()
        if not rows:
            break
        for row in rows:
            budget.check()
            _delete(connection, row["entry_id"])
    connection.execute("DELETE FROM contexts WHERE owner_id=?", (owner_id,))
    connection.execute("DELETE FROM owners WHERE owner_id=?", (owner_id,))


def _context(connection: sqlite3.Connection, owner_id: int, item: Prepared,
             cache: dict[str, tuple[int, tuple[object, ...]]]) -> int:
    entry = item.entry
    key = f"row:{entry.row_id}" if entry.kind in {"row", "cell"} else entry.key
    values = (owner_id, entry.resource_id, entry.title, entry.module, entry.status, entry.digest, entry.digest_scope,
              entry.block_id, entry.row_id)
    cached = cache.get(key)
    if cached is not None and cached[1] == values:
        return cached[0]
    row = connection.execute("SELECT * FROM contexts WHERE key=?", (key,)).fetchone()
    if row is None:
        cursor = connection.execute("INSERT INTO contexts(key,owner_id,resource_id,title,module,status,digest,digest_scope,block_id,row_id) VALUES(?,?,?,?,?,?,?,?,?,?)", (key, *values))
        context_id = int(cursor.lastrowid)
    else:
        context_id = int(row["context_id"])
        prior = tuple(row[name] for name in ("owner_id", "resource_id", "title", "module", "status", "digest", "digest_scope", "block_id", "row_id"))
        if prior != values:
            connection.execute("UPDATE contexts SET owner_id=?,resource_id=?,title=?,module=?,status=?,digest=?,digest_scope=?,block_id=?,row_id=? WHERE context_id=?", (*values, context_id))
    # Entries for one row are consecutive. Retain only that context, so a long
    # schema title cannot be multiplied by 1024 retained row-title copies.
    if cache:
        cache.clear()
    cache[key] = (context_id, values)
    return context_id


def _put(connection: sqlite3.Connection, owner_id: int, context_id: int, item: Prepared, budget: BuildBudget,
         charge: Callable[[int], None],
         *, fresh: bool, force: bool) -> int:
    entry = item.entry
    prior = None if fresh else connection.execute("SELECT entry_id,owner_id,context_id,fingerprint,fields,norm FROM entries WHERE key=?", (entry.key,)).fetchone()
    if prior is not None and not force and prior["fingerprint"] == item.fingerprint and prior["owner_id"] == owner_id and prior["context_id"] == context_id:
        charge(int(connection.execute("SELECT count(*) FROM postings WHERE entry_id=?", (prior["entry_id"],)).fetchone()[0]))
        return int(prior["entry_id"])
    values = (entry.key, owner_id, context_id, entry.kind, entry.column_id, item.fields, item.fingerprint, item.norm)
    rewrite = prior is None or force or prior["fields"] != item.fields or prior["norm"] != item.norm
    if prior is None:
        cursor = connection.execute("INSERT INTO entries(key,owner_id,context_id,kind,column_id,fields,fingerprint,norm) VALUES(?,?,?,?,?,?,?,?)", values)
        entry_id = int(cursor.lastrowid)
    else:
        entry_id = int(prior["entry_id"])
        if rewrite:
            connection.execute("INSERT INTO entries_fts(entries_fts,rowid,norm) VALUES('delete',?,?)", (entry_id, prior["norm"]))
            connection.execute("DELETE FROM postings WHERE entry_id=?", (entry_id,))
        connection.execute("UPDATE entries SET key=?,owner_id=?,context_id=?,kind=?,column_id=?,fields=?,fingerprint=?,norm=? WHERE entry_id=?", (*values, entry_id))
    if rewrite:
        connection.execute("INSERT INTO entries_fts(rowid,norm) VALUES(?,?)", (entry_id, item.norm))
        _postings(connection, entry_id, item.normalized, budget, charge)
    else:
        charge(int(connection.execute("SELECT count(*) FROM postings WHERE entry_id=?", (entry_id,)).fetchone()[0]))
    return entry_id


def write_projection(connection: sqlite3.Connection, index: ResourceIndex, budget: BuildBudget,
                     *, fresh: bool, force: bool) -> dict[str, int]:
    # Only the bounded original-file catalog is materialized, never all entry IDs.
    current = {owner.path: owner for owner in owners(index)}
    for row in connection.execute("SELECT owner_id,path FROM owners").fetchall():
        if row["path"] not in current:
            _remove_owner(connection, row["owner_id"], budget)
    totals = list(connection.execute("SELECT coalesce(sum(entry_count),0),coalesce(sum(text_bytes),0),coalesce(sum(posting_count),0) FROM owners").fetchone())
    # Reserve the final projected contents, not an ordering-dependent mixture
    # of old and new owners. A block moving into an earlier owner must not be
    # counted there while its later old owner is still included in the budget.
    changed: dict[str, tuple[ProjectionOwner, sqlite3.Row | None]] = {}
    for owner in current.values():
        prior = connection.execute("SELECT * FROM owners WHERE path=?", (owner.path,)).fetchone()
        if prior is None or force or (prior["digest"], prior["dependency"]) != (owner.digest, owner.dependency):
            changed[owner.path] = (owner, prior)
            if prior is not None:
                totals = [total - int(prior[name]) for total, name in zip(totals, ("entry_count", "text_bytes", "posting_count"), strict=True)]
    touched = 0
    for owner, prior in changed.values():
        budget.check(force=True)
        touched += 1
        if prior is None:
            cursor = connection.execute("INSERT INTO owners(path,digest,dependency,entry_count,text_bytes,posting_count) VALUES(?,?,?,0,0,0)", (owner.path, owner.digest, owner.dependency))
            owner_id = int(cursor.lastrowid)
        else:
            owner_id = int(prior["owner_id"])
        connection.execute("DELETE FROM seen")
        count = text = postings = 0

        def charge(size: int) -> None:
            nonlocal postings
            postings += size
            # Inserts are chunked at 4096 pairs. The last rejected chunk may
            # temporarily exceed this logical bound by <=4096, within the
            # independent database/aggregate disk bounds, and is rolled back.
            if totals[2] + postings > budget.limits.postings:
                raise failure("search_project_size", "검색 보조 인덱스의 작업량 한도를 넘었습니다.", 422)
        context_cache: dict[str, tuple[int, tuple[object, ...]]] = {}
        for batch in batches(owner_entries(index, owner), budget):
            budget.check(force=True)
            for item in batch:
                count += 1
                text += sum(len(value.encode("utf-8")) for value in item.entry.fields.values())
                if totals[0] + count > budget.limits.entries or totals[1] + text > budget.limits.text:
                    raise failure("search_project_size", "검색 인덱스의 자료 수 또는 원문 용량 한도를 넘었습니다.", 422)
                context_id = _context(connection, owner_id, item, context_cache)
                entry_id = _put(connection, owner_id, context_id, item, budget, charge, fresh=fresh, force=force)
                if not fresh:
                    connection.execute("INSERT INTO seen VALUES(?)", (entry_id,))
            budget.check(force=True)
        if not fresh:
            while True:
                removed = connection.execute("SELECT e.entry_id FROM entries e LEFT JOIN seen s ON s.entry_id=e.entry_id WHERE e.owner_id=? AND s.entry_id IS NULL LIMIT 400", (owner_id,)).fetchall()
                if not removed:
                    break
                for row in removed:
                    budget.check()
                    _delete(connection, row["entry_id"])
        connection.execute("DELETE FROM contexts WHERE owner_id=? AND NOT EXISTS(SELECT 1 FROM entries e WHERE e.context_id=contexts.context_id)", (owner_id,))
        totals = [totals[0] + count, totals[1] + text, totals[2] + postings]
        if totals[2] > budget.limits.postings:
            raise failure("search_project_size", "검색 보조 인덱스의 작업량 한도를 넘었습니다.", 422)
        connection.execute("UPDATE owners SET digest=?,dependency=?,entry_count=?,text_bytes=?,posting_count=? WHERE owner_id=?", (owner.digest, owner.dependency, count, text, postings, owner_id))
    connection.execute("DELETE FROM seen")
    budget.check(force=True)
    return {"entries": totals[0], "text_bytes": totals[1], "postings": totals[2], "owners_changed": touched,
            "peak_batch_bytes": budget.peak_batch_bytes}
