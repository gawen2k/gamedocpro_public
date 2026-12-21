"""Disposable, bounded SQLite search cache over immutable original snapshots."""
from __future__ import annotations

import os
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from gdp.contracts import json_digest
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.resource_index import ResourceIndex
from gdp.search_cache_support import (
    APPLICATION_ID, USER_VERSION, BuildBudget, BuilderLease, BuildLimits, create_schema,
    decode_entry, failure, select_entries,
)
from gdp.search_cache_writer import write_projection
from gdp.search_contracts import SearchCacheInfo
from gdp.search_projection import (
    INDEX_VERSION, SearchEntry, compact_text, grams, normalize_text, projection,
    source_manifest, validate_search_sources,
)
from gdp.storage import WorkspaceStorage

# Project capacity and per-request query work remain independent. These bounds
# accommodate the exact 3,106,025-entry corpus without retaining that projection.
MAX_ENTRIES = 4_000_000
MAX_TEXT_BYTES = 2 * 1024**3
MAX_POSTINGS = 256_000_000

__all__ = [
    "INDEX_VERSION", "MAX_ENTRIES", "MAX_TEXT_BYTES", "MAX_POSTINGS", "APPLICATION_ID", "USER_VERSION",
    "SearchEntry", "SearchSnapshot", "SearchIndex", "BuildLimits", "compact_text", "normalize_text", "grams",
    "projection", "source_manifest", "validate_search_sources", "select_entries", "decode_entry", "fts5_available",
]


def fts5_available() -> bool:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE VIRTUAL TABLE capability USING fts5(text)")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        connection.close()


@dataclass
class SearchSnapshot:
    connection: sqlite3.Connection
    manifest: str
    cache: SearchCacheInfo


Finalize = Callable[[Callable[[], None]], None]


class _StageFile:
    """Pin the exclusively-created file; a replacement pathname is never ours."""
    def __init__(self, root: Path) -> None:
        self.root = root
        self.name = f"building-{uuid4().hex}.sqlite3"
        self.path = root / self.name
        self.parent: int | None = None
        self.fd: int | None = None
        self.published = False
        try:
            if os.name != "nt":
                self.parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            self.fd = os.open(self.name if self.parent is not None else self.path,
                os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=self.parent)
            info = os.fstat(self.fd)
            self.identity = (info.st_dev, info.st_ino)
            self.require_owned()
        except BaseException:
            self.close()
            raise

    def _stat(self, suffix: str = "") -> os.stat_result:
        return os.stat(self.name + suffix if self.parent is not None else Path(str(self.path) + suffix),
                       dir_fd=self.parent, follow_symlinks=False)

    def owned(self) -> bool:
        if self.fd is None:
            return False
        try:
            opened, current = os.fstat(self.fd), self._stat()
            if self.parent is not None:
                parent, actual = os.fstat(self.parent), self.root.lstat()
                if (parent.st_dev, parent.st_ino) != (actual.st_dev, actual.st_ino) or not stat.S_ISDIR(actual.st_mode):
                    return False
            return all((info.st_dev, info.st_ino) == self.identity and stat.S_ISREG(info.st_mode)
                and info.st_nlink == 1 and not getattr(info, "st_file_attributes", 0) & 0x400
                and (os.name == "nt" or info.st_uid == os.geteuid() and not info.st_mode & 0o077)
                for info in (opened, current))
        except OSError:
            return False

    def require_owned(self) -> None:
        if not self.owned():
            raise failure("search_cache_path", "검색 구축 파일이 교체되었거나 전용 파일이 아닙니다. 교체된 파일은 보존했습니다.")

    def publish(self, target: Path) -> None:
        self.require_owned()
        assert self.fd is not None
        os.fsync(self.fd)
        self.require_owned()
        if os.name == "nt":
            # The CRT descriptor may not share delete access. Keep its identity
            # proof through fsync and the final path check, then release it.
            os.close(self.fd)
            self.fd = None
            os.replace(self.path, target)
        else:
            os.replace(self.name, target.name, src_dir_fd=self.parent, dst_dir_fd=self.parent)
        self.published = True
        if self.parent is not None:
            os.fsync(self.parent)

    def cleanup(self) -> None:
        if self.published or not self.owned():
            return
        try:
            self._stat("-journal")
        except FileNotFoundError:
            # SQLite removes its own successful/rolled-back journal. There is
            # no proof that any remaining pathname belongs to this invocation;
            # preserve the database/journal pair rather than deleting either.
            self.require_owned()
            os.unlink(self.name if self.parent is not None else self.path, dir_fd=self.parent)

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self.parent is not None:
            os.close(self.parent)
            self.parent = None


class SearchIndex:
    def __init__(self, storage: WorkspaceStorage, *, limits: BuildLimits | None = None) -> None:
        self.storage = storage
        self.root = safe_path(storage.state / "search-cache")
        self.path = self.root / "index.sqlite3"
        self.identity = json_digest({"repo": str(storage.repo), "state": str(storage.state)})
        self.limits = limits
        self.last_build_stats: dict[str, int] | None = None

    def _files_safe(self) -> None:
        safe_path(self.root)
        for name in (self.path.name, self.path.name + "-journal", self.path.name + "-wal", self.path.name + "-shm", "worker.lock"):
            path = safe_path(self.root / name)
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or getattr(info, "st_file_attributes", 0) & 0x400
                    or os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.geteuid())):
                raise failure("search_cache_path", "검색 캐시에는 이 프로젝트의 전용 일반 파일만 사용할 수 있습니다.")

    def _open(self, *, create: bool, path: Path | None = None) -> sqlite3.Connection:
        self._files_safe()
        target = path or self.path
        if create:
            private_directory(self.root)
        connection = sqlite3.connect(str(target) if create else target.as_uri() + "?mode=ro", uri=not create, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA cache_size=-8192")
        connection.execute("PRAGMA mmap_size=0")
        if create:
            if str(connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0]).lower() != "delete":
                connection.close()
                raise failure("search_cache_mode", "검색 캐시의 독립 journal 방식을 확인할 수 없습니다.")
            connection.execute("PRAGMA synchronous=FULL")
        else:
            connection.execute("PRAGMA query_only=ON")
        return connection

    def _metadata(self, connection: sqlite3.Connection) -> dict[str, str]:
        rows = connection.execute("SELECT key,value FROM metadata").fetchall()
        metadata = {row["key"]: row["value"] for row in rows}
        if metadata.get("version") != INDEX_VERSION:
            raise failure("search_cache_schema", "검색 캐시 형식이 다릅니다. 명시적으로 인덱스를 다시 만드세요.")
        if metadata.get("identity") != self.identity:
            raise failure("search_cache_identity", "다른 프로젝트의 검색 캐시입니다. 명시적으로 다시 만드세요.")
        if (set(metadata) != {"version", "identity", "manifest", "indexed_count", "generation"}
                or not metadata["indexed_count"].isdigit() or not metadata["generation"].isdigit()
                or len(metadata["indexed_count"]) > 16 or len(metadata["generation"]) > 16
                or len(metadata["manifest"]) != 64 or any(char not in "0123456789abcdef" for char in metadata["manifest"])):
            raise failure("search_cache_corrupt", "검색 캐시 버전 상태를 확인할 수 없습니다.")
        if (connection.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
                or connection.execute("PRAGMA user_version").fetchone()[0] != USER_VERSION):
            raise failure("search_cache_schema", "검색 캐시의 SQLite 형식이 다릅니다. 명시적으로 다시 만드세요.")
        count = int(metadata["indexed_count"])
        # FTS external-content count(*) reads entries; docsize checks the actual
        # indexed documents instead. Trusted context additionally checks content.
        if (connection.execute("SELECT count(*) FROM entries").fetchone()[0] != count
                or connection.execute("SELECT count(*) FROM entries_fts_docsize").fetchone()[0] != count):
            raise failure("search_cache_corrupt", "검색 캐시의 자료 수가 서로 다릅니다.")
        connection.execute("SELECT entry_id,key,owner_id,context_id,kind,column_id,fields,fingerprint,norm FROM entries LIMIT 0")
        connection.execute("SELECT context_id,key,owner_id,resource_id,title,module,status,digest,digest_scope,block_id,row_id FROM contexts LIMIT 0")
        connection.execute("SELECT owner_id,path,digest,dependency,entry_count,text_bytes,posting_count FROM owners LIMIT 0")
        connection.execute("SELECT gram,entry_id FROM postings LIMIT 0")
        connection.execute("SELECT norm FROM entries_fts LIMIT 0")
        owner_counts = connection.execute("SELECT coalesce(sum(entry_count),0),coalesce(min(entry_count),0),coalesce(min(text_bytes),0),coalesce(min(posting_count),0) FROM owners").fetchone()
        if owner_counts[0] != count or any(value < 0 for value in owner_counts[1:]):
            raise failure("search_cache_corrupt", "검색 캐시의 원본별 자료 수가 서로 다릅니다.")
        return metadata

    def status(self, index: ResourceIndex, generation: int) -> SearchCacheInfo:
        available = fts5_available()
        if index.diagnostics:
            return SearchCacheInfo(state="limited", index_version=INDEX_VERSION, indexed_count=0,
                fts5=available, korean_2gram=False, reason="search_source_invalid")
        connection: sqlite3.Connection | None = None
        try:
            self._files_safe()
            if not self.path.exists():
                return SearchCacheInfo(state="limited", index_version=INDEX_VERSION, indexed_count=0,
                    fts5=available, korean_2gram=False, reason="index_missing")
            connection = self._open(create=False)
            connection.execute("BEGIN")
            metadata = self._metadata(connection)
            fresh = metadata["manifest"] == source_manifest(index) and int(metadata["generation"]) == generation
            return SearchCacheInfo(state="ready" if fresh and available else "limited", index_version=INDEX_VERSION,
                indexed_count=int(metadata["indexed_count"]), fts5=available, korean_2gram=True,
                reason=None if fresh and available else "index_stale" if available else "fts5_unavailable")
        except (sqlite3.Error, ProjectError) as error:
            return SearchCacheInfo(state="limited", index_version=INDEX_VERSION, indexed_count=0, fts5=available,
                korean_2gram=False, reason=error.code if isinstance(error, ProjectError) else "search_cache_corrupt")
        finally:
            if connection is not None:
                connection.close()

    def quarantine(self) -> None:
        self._files_safe()
        token = uuid4().hex
        for suffix in ("", "-journal", "-wal", "-shm"):
            source = self.root / (self.path.name + suffix)
            if source.exists():
                os.replace(source, self.root / f"quarantine-{token}-{source.name}")

    def _existing(self, *, rebuild: bool) -> tuple[dict[str, str] | None, bool]:
        self._files_safe()
        if not self.path.exists():
            return None, False
        connection: sqlite3.Connection | None = None
        try:
            connection = self._open(create=False)
            connection.execute("BEGIN")
            return self._metadata(connection), False
        except ProjectError as error:
            if not rebuild or error.code not in {"search_cache_schema", "search_cache_identity", "search_cache_corrupt"}:
                raise
            return None, True
        except sqlite3.Error as error:
            code = getattr(error, "sqlite_errorcode", None)
            if not rebuild or (code not in {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}
                    and not str(error).startswith(("no such table:", "no such column:"))):
                raise
            return None, True
        finally:
            if connection is not None:
                connection.close()

    def _finalize(self, index: ResourceIndex, generation: int, manifest: str, publish: Callable[[], None]) -> None:
        with self.storage.read_batch():
            if (not index.is_current() or source_manifest(index) != manifest
                    or int(self.storage.status()["generation"]) != generation):
                raise failure("stale_digest", "검색 구축 중 원본이 변경되었습니다. 다시 시도해 주세요.", 412)
            publish()

    def prepare(self, index: ResourceIndex, generation: int, *, rebuild: bool = False,
                cancel: Callable[[], bool] | None = None, finalize: Finalize | None = None) -> bool:
        """Build outside the workspace lock; publish only inside caller's final check."""
        validate_search_sources(index)
        if not fts5_available():
            raise failure("search_unavailable", "현재 SQLite에서 FTS5를 사용할 수 없습니다. 검색을 구성하지 못했습니다.")
        connection: sqlite3.Connection | None = None
        stage: _StageFile | None = None
        budget: BuildBudget | None = None
        try:
            manifest = source_manifest(index)
            metadata, invalid = self._existing(rebuild=rebuild)
            if not rebuild and metadata is not None and metadata["manifest"] == manifest and int(metadata["generation"]) == generation:
                return False
            private_directory(self.root)
            with BuilderLease(self.root):
                metadata, invalid = self._existing(rebuild=rebuild)
                if not rebuild and metadata is not None and metadata["manifest"] == manifest and int(metadata["generation"]) == generation:
                    return False
                fresh = metadata is None
                prior_identity = None if not self.path.exists() else (self.path.stat().st_dev, self.path.stat().st_ino)
                target = self.path
                if fresh:
                    stage = _StageFile(self.root)
                    target = stage.path
                budget = BuildBudget(self.root, target, self.limits or BuildLimits(MAX_ENTRIES, MAX_TEXT_BYTES, MAX_POSTINGS), cancel)
                budget.check(force=True)
                connection = self._open(create=True, path=target)
                budget.install(connection)
                if fresh:
                    create_schema(connection)
                connection.execute("BEGIN IMMEDIATE")
                if rebuild or metadata is None or metadata["manifest"] != manifest:
                    stats = write_projection(connection, index, budget, fresh=fresh, force=rebuild)
                else:
                    stats = {"entries": int(metadata["indexed_count"]), "owners_changed": 0}
                values = {"version": INDEX_VERSION, "identity": self.identity, "manifest": manifest,
                          "indexed_count": str(stats["entries"]), "generation": str(generation)}
                connection.executemany("INSERT OR REPLACE INTO metadata VALUES(?,?)", values.items())
                self._metadata(connection)
                published = False

                def publish() -> None:
                    nonlocal published, connection
                    if published or connection is None:
                        raise failure("search_cache_corrupt", "검색 캐시 발행을 중복할 수 없습니다.")
                    budget.check(force=True)
                    self._files_safe()
                    current = None if not self.path.exists() else (self.path.stat().st_dev, self.path.stat().st_ino)
                    if current != prior_identity:
                        raise failure("stale_digest", "다른 실행기가 검색 캐시를 교체했습니다. 다시 시도해 주세요.", 412)
                    if stage is not None:
                        stage.require_owned()
                    connection.commit()
                    if stage is not None:
                        connection.close()
                        connection = None
                        stage.require_owned()
                        if invalid:
                            self.quarantine()
                        stage.publish(self.path)
                    published = True

                if finalize is None:
                    self._finalize(index, generation, manifest, publish)
                else:
                    finalize(publish)
                if not published:
                    raise failure("stale_digest", "검색 원본의 최종 확인 없이 캐시를 발행할 수 없습니다.", 412)
                self.last_build_stats = stats
                return True
        except sqlite3.Error as error:
            if budget is not None and budget.error is not None:
                raise budget.error from error
            if getattr(error, "sqlite_errorcode", None) in {sqlite3.SQLITE_FULL, sqlite3.SQLITE_NOMEM}:
                raise failure("search_cache_space", "검색 캐시의 저장 공간 또는 메모리 한도가 부족합니다. 원본은 보존했습니다.") from error
            raise failure("search_cache_corrupt", "검색 캐시를 읽거나 갱신하지 못했습니다. 원본은 보존했습니다.") from error
        except OSError as error:
            raise failure("search_cache_space", "검색 캐시를 발행할 공간 또는 파일 접근 권한이 부족합니다. 원본은 보존했습니다.") from error
        finally:
            if connection is not None:
                connection.set_progress_handler(None, 0)
                connection.close()  # Rolls back every unfinished healthy-cache update.
            if stage is not None:
                try:
                    stage.cleanup()
                finally:
                    stage.close()

    @contextmanager
    def snapshot(self, index: ResourceIndex, generation: int, *, rebuild: bool = False,
                 prepared: bool = False) -> Iterator[SearchSnapshot]:
        validate_search_sources(index)
        connection: sqlite3.Connection | None = None
        changed = False
        try:
            if not prepared:
                changed = self.prepare(index, generation, rebuild=rebuild)
            elif not fts5_available():
                raise failure("search_unavailable", "현재 SQLite에서 FTS5를 사용할 수 없습니다.")
            self._files_safe()
            if not self.path.exists():
                raise failure("stale_digest", "준비된 검색 캐시가 없습니다. 다시 시도해 주세요.", 412)
            connection = self._open(create=False)
            connection.execute("BEGIN")
            metadata = self._metadata(connection)
            manifest = source_manifest(index)
            if metadata["manifest"] != manifest or int(metadata["generation"]) != generation:
                raise failure("stale_digest", "검색 캐시와 현재 원본 세대가 다릅니다. 다시 검색해 주세요.", 412)
            yield SearchSnapshot(connection, manifest, SearchCacheInfo(state="rebuilt" if changed else "ready",
                index_version=INDEX_VERSION, indexed_count=int(metadata["indexed_count"]), fts5=True,
                korean_2gram=True, reason=None))
        except sqlite3.Error as error:
            raise failure("search_cache_corrupt", "검색 캐시를 읽지 못했습니다. 원본은 보존했습니다.") from error
        finally:
            if connection is not None:
                connection.close()
