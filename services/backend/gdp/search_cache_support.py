"""Explicit resource bounds and compact SQLite encoding for search cache v2."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from gdp.contracts import json_digest
from gdp.project_backup_job_lease import JobLease
from gdp.project_config import ProjectError
from gdp.search_projection import SearchEntry

APPLICATION_ID = 0x50445332
USER_VERSION = 2
BATCH_BYTES = 4 * 1024 * 1024
# A normal 8MiB Markdown source can contain one searchable block. It remains
# supported as an exclusive oversized batch, never multiplied by project size.
MAX_ENTRY_BYTES = 256 * 1024 * 1024
MAX_DB_BYTES = 12 * 1024**3
MAX_AGGREGATE_BYTES = 24 * 1024**3
HEADROOM_BYTES = 512 * 1024**2
BUILD_SECONDS = 1800.0


def failure(code: str, message: str, status: int = 503) -> ProjectError:
    return ProjectError(code, message, status)


@dataclass(frozen=True)
class BuildLimits:
    entries: int
    text: int
    postings: int
    batch: int = BATCH_BYTES
    single: int = MAX_ENTRY_BYTES
    database: int = MAX_DB_BYTES
    aggregate: int = MAX_AGGREGATE_BYTES
    headroom: int = HEADROOM_BYTES
    seconds: float = BUILD_SECONDS


class BuildBudget:
    def __init__(self, root: Path, database: Path, limits: BuildLimits, cancel: Callable[[], bool] | None = None) -> None:
        self.root, self.database, self.limits, self.cancel = root, database, limits, cancel
        self.deadline = time.monotonic() + limits.seconds
        self.next_disk = 0.0
        self.error: ProjectError | None = None
        self.peak_batch_bytes = 0

    def check(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if self.cancel is not None and self.cancel():
            raise failure("search_build_cancelled", "검색 인덱스 구축을 취소했습니다. 기존 캐시와 원본은 보존했습니다.", 409)
        if now >= self.deadline:
            raise failure("search_build_timeout", "검색 인덱스 구축 시간 한도를 넘었습니다. 기존 캐시와 원본은 보존했습니다.")
        if force or now >= self.next_disk:
            total = 0
            for item in self.root.iterdir():
                info = item.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or getattr(info, "st_file_attributes", 0) & 0x400):
                    raise failure("search_cache_path", "검색 캐시에는 전용 일반 파일만 사용할 수 있습니다.")
                total += info.st_size
            size = self.database.stat().st_size if self.database.exists() else 0
            if size > self.limits.database or total > self.limits.aggregate or shutil.disk_usage(self.root).free < self.limits.headroom:
                raise failure("search_cache_space", "검색 캐시의 디스크 한도 또는 여유 공간이 부족합니다. 원본은 보존했습니다.")
            self.next_disk = now + 0.1

    def progress(self) -> int:
        try:
            self.check()
            return 0
        except ProjectError as error:
            self.error = error
            return 1

    def install(self, connection: sqlite3.Connection) -> None:
        connection.execute("PRAGMA cache_size=-8192")
        connection.execute("PRAGMA mmap_size=0")
        # Builder SQL uses only indexed lookups and bounded persistent seen rows;
        # it performs no unbounded sort or temporary materialized projection.
        connection.execute("PRAGMA temp_store=MEMORY")
        page_size = connection.execute("PRAGMA page_size").fetchone()[0]
        connection.execute(f"PRAGMA max_page_count={max(1, self.limits.database // page_size)}")
        # JSON escaping can expand a normal 8MiB source up to sixfold.
        connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 64 * 1024 * 1024)
        connection.set_progress_handler(self.progress, 1000)


class BuilderLease:
    def __init__(self, root: Path) -> None:
        self.lease = JobLease(root / "worker.lock")

    def __enter__(self) -> BuilderLease:
        try:
            acquired = self.lease.acquire()
        except ProjectError as error:
            raise failure("search_cache_path", "검색 캐시의 전용 실행 잠금을 확인할 수 없습니다.") from error
        if not acquired:
            raise failure("search_cache_busy", "다른 실행기가 검색 인덱스를 갱신하고 있습니다. 다시 시도해 주세요.", 409)
        return self

    def __exit__(self, *_args: object) -> None:
        self.lease.release()


def create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(f"""
        PRAGMA application_id={APPLICATION_ID}; PRAGMA user_version={USER_VERSION};
        CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE owners(owner_id INTEGER PRIMARY KEY,path TEXT UNIQUE NOT NULL,digest TEXT NOT NULL,
            dependency TEXT NOT NULL,entry_count INTEGER NOT NULL,text_bytes INTEGER NOT NULL,posting_count INTEGER NOT NULL);
        CREATE TABLE contexts(context_id INTEGER PRIMARY KEY,key TEXT UNIQUE NOT NULL,owner_id INTEGER NOT NULL,
            resource_id TEXT NOT NULL,title TEXT NOT NULL,module TEXT NOT NULL,status TEXT NOT NULL,digest TEXT NOT NULL,
            digest_scope TEXT NOT NULL,block_id TEXT,row_id TEXT);
        CREATE INDEX contexts_owner ON contexts(owner_id);
        CREATE INDEX contexts_scope ON contexts(module,status,context_id);
        CREATE TABLE entries(entry_id INTEGER PRIMARY KEY,key TEXT UNIQUE NOT NULL,owner_id INTEGER NOT NULL,
            context_id INTEGER NOT NULL,kind TEXT NOT NULL,column_id TEXT,fields TEXT NOT NULL,
            fingerprint TEXT NOT NULL,norm TEXT NOT NULL);
        CREATE INDEX entries_owner ON entries(owner_id,entry_id);
        CREATE INDEX entries_context ON entries(context_id,entry_id);
        CREATE INDEX entries_scope ON entries(kind,context_id);
        CREATE VIRTUAL TABLE entries_fts USING fts5(norm,content='entries',content_rowid='entry_id',tokenize='unicode61');
        CREATE TABLE postings(gram TEXT NOT NULL,entry_id INTEGER NOT NULL,PRIMARY KEY(gram,entry_id)) WITHOUT ROWID;
        CREATE INDEX postings_entry ON postings(entry_id,gram);
        CREATE TABLE seen(entry_id INTEGER PRIMARY KEY);
    """)


ENTRY_SELECT = """SELECT e.entry_id,e.key,e.kind,e.column_id,e.fields,e.fingerprint,
    c.resource_id,c.title,c.module,c.status,c.digest,c.digest_scope,c.block_id,c.row_id
    FROM entries e JOIN contexts c ON c.context_id=e.context_id"""


def decode_entry(row: sqlite3.Row) -> SearchEntry:
    try:
        fields = json.loads(row["fields"])
        if not isinstance(fields, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in fields.items()):
            raise ValueError("fields")
        entry = SearchEntry(**{name: row[name] for name in (
            "key", "kind", "resource_id", "title", "module", "status", "digest", "digest_scope", "block_id", "row_id", "column_id")}, fields=fields)
        expected = (f"block:{entry.block_id}" if entry.kind == "block" else f"row:{entry.row_id}" if entry.kind == "row"
                    else f"cell:{entry.row_id}:{entry.column_id}" if entry.kind == "cell" else f"{entry.kind}:{entry.resource_id}")
        if (entry.kind not in {"doc", "block", "sheet", "row", "cell", "asset", "view"} or entry.key != expected
                or json_digest(asdict(entry)) != row["fingerprint"]):
            raise ValueError("fingerprint/identity")
        return entry
    except (ValueError, TypeError, KeyError, IndexError, RecursionError) as error:
        raise failure("search_cache_corrupt", "검색 캐시의 자료 또는 고정 위치가 손상되었습니다. 인덱스를 다시 만드세요.") from error


def select_entries(connection: sqlite3.Connection, keys: Sequence[str]) -> Iterator[SearchEntry]:
    for start in range(0, len(keys), 400):
        selected = keys[start:start + 400]
        if selected:
            for row in connection.execute(ENTRY_SELECT + " WHERE e.key IN (" + ",".join("?" for _ in selected) + ")", selected):
                yield decode_entry(row)
