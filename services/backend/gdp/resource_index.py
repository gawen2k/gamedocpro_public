"""Rebuildable stable-ID locations derived from current project originals."""

from __future__ import annotations

import logging
import os
import re
import stat
import sys
import threading
import weakref
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from types import MethodType
from typing import TYPE_CHECKING, Any, Literal, cast

from pydantic import ValidationError

from gdp.codec import Block, ParsedDocument, parse_document
from gdp.contracts import Asset, Id, StrictModel, View, json_digest
from gdp.index_gc import index_build
from gdp.project_config import ProjectError
from gdp.sheet_codec import (
    RowRecord,
    SchemaRecord,
    file_digest,
    load_json,
    parse_rows,
    parse_schema,
)

if TYPE_CHECKING:
    from gdp.storage import WorkspaceStorage

SOURCE_DIGEST_MAX_ENTRIES = 20_000
SOURCE_DIGEST_MAX_RAW_BYTES = 128 * 1024 * 1024
SOURCE_DIGEST_MAX_METADATA_BYTES = 8 * 1024 * 1024
_DIGEST_MEMO_BASE_BYTES = 1024
_MANIFEST_PREFIXES = ("docs/", "sheets/", "assets/meta/", "views/")
# Exceptions an original itself can cause; the fallback full scan reports them.
_SOURCE_ERRORS: tuple[type[BaseException], ...] = (ValueError, OSError)
_LOGGER = logging.getLogger(__name__)


# Every original a scan reads, by directory; the JSON-object kinds in scan order.
# Planning records under captures/ and conversations/ are no longer read (ADR 0111):
# existing files stay in the repository untouched until they are deleted by a commit.
_SOURCE_DIRECTORIES: tuple[tuple[str, str | tuple[str, ...]], ...] = (
    ("docs", ".md"),
    ("sheets", ("schema.json", ".jsonl")),
    ("assets/meta", ".json"),
    ("views", ".json"),
    ("settings", ".json"),
    ("redirects", ".json"),
)
_JSON_KINDS: tuple[tuple[str, str], ...] = (
    ("assets/meta", "asset"),
    ("views", "view"),
    ("settings", "settings"),
)


@dataclass(frozen=True, slots=True)
class _SourceDigestEntry:
    owner: weakref.ReferenceType[ResourceIndex]
    path: str
    source: bytes
    digest: str


@dataclass(frozen=True, slots=True)
class _SourceManifestRecord:
    owner: weakref.ReferenceType[ResourceIndex]
    memo: weakref.ReferenceType[_SourceDigestMemo]
    version: str
    digest: str
    entries: tuple[_SourceDigestEntry, ...]
    all_entries: tuple[_SourceDigestEntry, ...]
    entries_map: dict[str, _SourceDigestEntry]
    raw_bytes: int
    metadata_bytes: int
    metadata_charge: int


def _manifest_record_metadata(record: _SourceManifestRecord) -> int:
    # Entry/path/source/digest objects are already charged to the SAME entries
    # dictionary. Charge the additional record, tuple slots and owned strings.
    return (sys.getsizeof(record) + sys.getsizeof(record.entries)
            + (0 if record.all_entries is record.entries else sys.getsizeof(record.all_entries)) + sys.getsizeof(record.owner)
            + sys.getsizeof(record.memo) + sys.getsizeof(record.version)
            + sys.getsizeof(record.digest) + 1024)


def _digest_entry_metadata(entry: _SourceDigestEntry) -> int:
    # Conservatively include key/text/weakref references and dictionary growth.
    # Payload bytes are the SAME object already in files, charged separately as
    # pinned raw bytes; no source copy or per-version history is constructed.
    return (sys.getsizeof(entry) + sys.getsizeof(entry.path) + sys.getsizeof(entry.digest)
            + sys.getsizeof(entry.owner) + sys.getsizeof(b"") + 128)


class _SourceDigestMemo:
    def __init__(self, owner: ResourceIndex) -> None:
        self.owner = weakref.ref(owner)
        self.entries: dict[str, _SourceDigestEntry] = {}
        self.lock = threading.RLock()
        self.retired = False
        self.raw_bytes = 0
        self.metadata_bytes = _DIGEST_MEMO_BASE_BYTES
        self.manifest: _SourceManifestRecord | None = None

    def _owns(self, owner: ResourceIndex) -> bool:
        return (self.owner() is owner and not self.retired
                and not getattr(owner, "_source_digest_retired", False)
                and getattr(owner, "_source_digest_memo", None) is self)

    def _entry_current(self, owner: ResourceIndex, path: str, entry: object) -> bool:
        return (type(entry) is _SourceDigestEntry and entry.owner() is owner
                and entry.path == path and type(entry.source) is bytes
                and owner.files.get(path) is entry.source)

    def _clear_manifest(self) -> None:
        record = self.manifest
        self.manifest = None
        if (type(record) is _SourceManifestRecord and record.memo() is self
                and type(self.metadata_bytes) is int):
            self.metadata_bytes = max(_DIGEST_MEMO_BASE_BYTES, self.metadata_bytes - record.metadata_charge)

    def _selected_current(self, owner: ResourceIndex, items: list[tuple[str, bytes]]) -> bool:
        if type(owner.files) is not dict:
            return False
        try:
            count = 0
            for path in owner.files:
                if type(path) is not str:
                    return False
                count += path.startswith(_MANIFEST_PREFIXES)
            return count == len(items) and all(
                type(path) is str and type(source) is bytes and owner.files.get(path) is source
                for path, source in items)
        except RuntimeError:
            return False  # A concurrent public-files edit must not publish a record.

    def _record_current(self, owner: ResourceIndex, version: str, items: list[tuple[str, bytes]],
                        record: _SourceManifestRecord, *, published: bool) -> bool:
        if (not self._owns(owner) or type(record) is not _SourceManifestRecord
                or type(record.owner) is not weakref.ReferenceType or type(record.memo) is not weakref.ReferenceType
                or type(record.version) is not str or type(record.digest) is not str or len(record.digest) != 64
                or any(char not in "0123456789abcdef" for char in record.digest)
                or type(record.entries) is not tuple or type(record.all_entries) is not tuple
                or type(record.raw_bytes) is not int or type(record.metadata_bytes) is not int
                or type(record.metadata_charge) is not int or record.metadata_charge != _manifest_record_metadata(record)
                or record.owner() is not owner or record.memo() is not self or record.version != version
                or type(self.entries) is not dict or self.entries is not record.entries_map
                or type(self.raw_bytes) is not int or type(self.metadata_bytes) is not int
                or self.raw_bytes != record.raw_bytes
                or self.metadata_bytes != record.metadata_bytes - (0 if published else record.metadata_charge)
                or len(self.entries) != len(record.all_entries)
                or len(items) != len(record.entries)
                or len(self.entries) > SOURCE_DIGEST_MAX_ENTRIES
                or not 0 <= record.raw_bytes <= SOURCE_DIGEST_MAX_RAW_BYTES
                or not _DIGEST_MEMO_BASE_BYTES <= record.metadata_bytes <= SOURCE_DIGEST_MAX_METADATA_BYTES):
            return False
        # Validate the entire sealed map, which contains only selected entries.
        # A copied map, changed entry or forged counter cannot hide
        # behind a manifest hit and bypass the next independent prune/recount.
        if not all(type(entry) is _SourceDigestEntry and self.entries.get(entry.path) is entry
                   and self._entry_current(owner, entry.path, entry)
                   for entry in record.all_entries):
            return False
        return self._selected_current(owner, items) and all(
            type(entry) is _SourceDigestEntry and entry.path == path and entry.source is source
            for entry, (path, source) in zip(record.entries, items, strict=True))

    def manifest_get(self, owner: ResourceIndex, version: str, items: list[tuple[str, bytes]]) -> str | None:
        with self.lock:
            record = self.manifest
            if (type(record) is _SourceManifestRecord
                    and self._record_current(owner, version, items, record, published=True)):
                return record.digest
            self._clear_manifest()
        return None

    def manifest_prepare(self, owner: ResourceIndex, version: str, items: list[tuple[str, bytes]],
                         sources: list[dict[str, str]]) -> _SourceManifestRecord | None:
        with self.lock:
            self._clear_manifest()
            if (not self._owns(owner) or type(version) is not str or type(self.entries) is not dict
                    or len(self.entries) > SOURCE_DIGEST_MAX_ENTRIES or not self._selected_current(owner, items)
                    or len(self.entries) != len(items)
                    or len(sources) != len(items)):
                return None
            selected: list[_SourceDigestEntry] = []
            for (path, source), observed in zip(items, sources, strict=True):
                entry = self.entries.get(path)
                if (not self._entry_current(owner, path, entry) or type(entry) is not _SourceDigestEntry
                        or entry.source is not source or observed != {"path": path, "digest": entry.digest}):
                    return None
                selected.append(entry)
            raw_bytes = 0
            metadata_bytes = _DIGEST_MEMO_BASE_BYTES
            for path, entry in self.entries.items():
                if type(path) is not str or not self._entry_current(owner, path, entry):
                    return None
                raw_bytes += len(entry.source)
                metadata_bytes += _digest_entry_metadata(entry)
            if (type(self.raw_bytes) is not int or type(self.metadata_bytes) is not int
                    or self.raw_bytes != raw_bytes or self.metadata_bytes != metadata_bytes
                    or raw_bytes > SOURCE_DIGEST_MAX_RAW_BYTES or metadata_bytes > SOURCE_DIGEST_MAX_METADATA_BYTES):
                return None
            # All retained entries must belong to captured items. A separate
            # all-files digest user can retain ignored-prefix entries; that
            # optional case simply uses the original manifest computation.
            selected_entries = tuple(selected)
            record = _SourceManifestRecord(weakref.ref(owner), weakref.ref(self), version, "0" * 64,
                selected_entries, selected_entries, self.entries, raw_bytes, metadata_bytes, 0)
            charge = _manifest_record_metadata(record)
            if metadata_bytes + charge > SOURCE_DIGEST_MAX_METADATA_BYTES:
                return None
            return replace(record, metadata_bytes=metadata_bytes + charge, metadata_charge=charge)

    def manifest_store(self, owner: ResourceIndex, version: str, items: list[tuple[str, bytes]], digest: str, *,
                       prepared: _SourceManifestRecord | None = None) -> None:
        with self.lock:
            if (type(prepared) is not _SourceManifestRecord or type(digest) is not str
                    or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest)
                    or self.manifest is not None
                    or not self._record_current(owner, version, items, prepared, published=False)):
                return
            self.manifest = replace(prepared, digest=digest)
            self.metadata_bytes = prepared.metadata_bytes

    def prune(self, owner: ResourceIndex) -> None:
        """One batch sweep; independently recount copied/untrusted counters.

        Replace rather than edit the entry dictionary, so an internal map
        borrowed from another owner is never changed by this owner's cleanup.
        """
        with self.lock:
            if not self._owns(owner):
                return
            self._clear_manifest()
            kept: dict[str, _SourceDigestEntry] = {}
            raw_bytes = 0
            metadata_bytes = _DIGEST_MEMO_BASE_BYTES
            entries = self.entries if type(self.entries) is dict else {}
            for path, entry in entries.items():
                if type(path) is not str or not self._entry_current(owner, path, entry):
                    continue
                raw = len(entry.source)
                metadata = _digest_entry_metadata(entry)
                if (len(kept) >= SOURCE_DIGEST_MAX_ENTRIES
                        or raw_bytes + raw > SOURCE_DIGEST_MAX_RAW_BYTES
                        or metadata_bytes + metadata > SOURCE_DIGEST_MAX_METADATA_BYTES):
                    continue
                kept[path] = entry
                raw_bytes += raw
                metadata_bytes += metadata
            self.entries = kept
            self.raw_bytes, self.metadata_bytes = raw_bytes, metadata_bytes

    def retire(self, owner: ResourceIndex) -> None:
        with self.lock:
            if self.owner() is owner:
                self._clear_manifest()
                self.retired = True
                self.entries = {}
                self.raw_bytes = 0
                self.metadata_bytes = _DIGEST_MEMO_BASE_BYTES

    def digest(self, owner: ResourceIndex, path: str, source: bytes) -> str | None:
        with self.lock:
            entry = self.entries.get(path) if type(self.entries) is dict else None
            if (type(entry) is _SourceDigestEntry and self._owns(owner)
                    and self._entry_current(owner, path, entry)
                    and entry.source is source):
                return entry.digest
        # Hashing may release the GIL. Never hold the memo or workspace lock
        # here merely to memoize a caller's already captured immutable bytes.
        value = file_digest(source)
        with self.lock:
            if (not self._owns(owner) or owner.files.get(path) is not source
                    or type(value) is not str or type(self.entries) is not dict):
                return value
            prior = self.entries.get(path)
            if prior is not None:
                if (type(prior) is not _SourceDigestEntry or prior.owner() is not owner
                        or prior.path != path):
                    return value
                # Another batch may have stored this same immutable value.
                if self._entry_current(owner, path, prior) and prior.source is source:
                    return value
                # A concurrent files replacement must not retain the old bytes.
                self._clear_manifest()
                self.entries.pop(path)
                self.raw_bytes -= len(prior.source)
                self.metadata_bytes -= _digest_entry_metadata(prior)
            entry = _SourceDigestEntry(self.owner, path, source, value)
            metadata = _digest_entry_metadata(entry)
            self._clear_manifest()
            if (len(self.entries) < SOURCE_DIGEST_MAX_ENTRIES
                    and self.raw_bytes + len(source) <= SOURCE_DIGEST_MAX_RAW_BYTES
                    and self.metadata_bytes + metadata <= SOURCE_DIGEST_MAX_METADATA_BYTES):
                self.entries[path] = entry
                self.raw_bytes += len(source)
                self.metadata_bytes += metadata
        return value


def _source_digest_cache(owner: ResourceIndex) -> _SourceDigestMemo | None:
    if getattr(owner, "_source_digest_retired", False):
        return None
    memo = getattr(owner, "_source_digest_memo", None)
    if type(memo) is not _SourceDigestMemo or memo.owner() is not owner:
        memo = _SourceDigestMemo(owner)
        owner._source_digest_memo = memo
    return memo


def _canonical_source_digests(owner: ResourceIndex) -> bool:
    method = owner.source_digests
    return ("source_digests" not in vars(owner) and type(method) is MethodType
            and method.__self__ is owner and method.__func__ is _SOURCE_DIGEST_PRODUCER)


@dataclass(frozen=True)
class Resource:
    id: str
    kind: str
    path: str
    digest: str
    raw: dict[str, Any]


class _Redirect(StrictModel):
    format_version: Literal[1]
    id: Id
    redirect_id: Id


class ResourceIndex:
    """A disposable read view, built under the workspace coordinator lock.

    ``previous`` seeds reuse only while this view is built. Afterwards the
    reference is dropped, so a chain of rebuilt views cannot keep every older
    view (and its per-row objects) alive for the life of the process.

    A view built from ``previous`` is incremental (ADR 0104). When the source
    path set is unchanged and every changed original keeps its exact ID order,
    the predecessor's maps are copied and only those entries are replaced
    (``fast``). Otherwise the full scan order is replayed while reusing the
    predecessor's unchanged objects (``general``). Any exception rebuilds with
    the original full scan, which therefore owns every error and order; its
    type is kept in ``incremental_fallback``.
    Built maps are never edited afterwards; unchanged values are shared.
    """

    build_mode: Literal["full", "general", "fast"]
    # Diagnostic only: the exception type that made an incremental build fall
    # back to the full scan, or None. Never part of a response or contract.
    incremental_fallback: str | None

    def __init__(self, storage: WorkspaceStorage, previous: ResourceIndex | None = None) -> None:
        self.storage = storage
        self.previous: ResourceIndex | None = previous
        self._source_digest_memo: _SourceDigestMemo | None = None
        self._source_digest_retired = False
        # The only reuse needed after the build: the predecessor's own verified
        # blob (stamp, digest) pairs, exactly as file_digest() consulted them.
        self._prior_blob_digests: dict[str, tuple[tuple[int, int, int, int], str]] = (
            {path: (previous.stamps[path], value) for path, value in previous.blob_digests.items()
             if path in previous.stamps}
            if previous
            else {}
        )
        self.build_mode = "full"
        self.incremental_fallback = None
        self._reset()
        # The view is released by reference counting; automatic cyclic GC
        # during the build would only re-traverse it (ADR 0103).
        with index_build(), storage.read_batch():
            self._scan()
        if previous is not None:
            previous._retire_source_digests()
        self.previous = None

    def _reset(self) -> None:
        self.files: dict[str, bytes] = {}
        self.blob_digests: dict[str, str] = {}
        self.stamps: dict[str, tuple[int, int, int, int]] = {}
        self.verified_assets: set[str] = set()
        self.resources: dict[str, Resource] = {}
        self.documents: dict[str, ParsedDocument] = {}
        self.schemas: dict[str, SchemaRecord] = {}
        self.rows: dict[str, dict[str, RowRecord]] = {}
        self.row_data: dict[str, dict[str, dict[str, Any]]] = {}
        self.shards: dict[str, dict[str, RowRecord]] = {}
        self.row_sheets: dict[str, str] = {}
        self.blocks: dict[str, tuple[str, Block]] = {}
        self.redirects: dict[str, Resource] = {}
        self.diagnostics: list[dict[str, str]] = []
        # Every scanned original in full-scan order -> the ID it contributes
        # (the sheet ID for a shard, None for an unparsed document). Strings
        # only, so retaining it keeps no predecessor object alive.
        self._path_ids: dict[str, str | None] = {}

    def _retire_source_digests(self) -> None:
        self._source_digest_retired = True
        memo = getattr(self, "_source_digest_memo", None)
        if type(memo) is _SourceDigestMemo:
            memo.retire(self)
        self._source_digest_memo = None

    def source_digests(self, items: Iterable[tuple[str, bytes]], *,
                       use_cache: bool = True) -> Iterator[tuple[str, bytes, str]]:
        """Hash captured originals; reuse only owner-bound current exact bytes.

        Files remains mutable. Every batch prunes removed/replaced sources and
        every hit checks current mapping and object identity, not generation or
        bytes equality. Bypass/nonbytes/retired readers use the original SHA.
        """
        memo = _source_digest_cache(self) if use_cache else None
        if memo is not None:
            memo.prune(self)
        for path, source in items:
            digest = (memo.digest(self, path, source)
                      if memo is not None and type(path) is str and type(source) is bytes
                      else file_digest(source))
            # Normal typed callers supply bytes, for which file_digest is a
            # string. Preserve its runtime fallback for untyped foreign input.
            yield path, source, cast(str, digest)

    def _stamp(self, path: str) -> tuple[int, int, int, int]:
        info = os.lstat(os.path.join(self.storage.repo, path))
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ProjectError("linked_path", "연결된 원본 경로는 사용할 수 없습니다.", 409)
        return info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino

    def is_current(self) -> bool:
        """Use metadata only for the watcher fast path; digests still guard writes."""
        try:
            paths: set[str] = set()
            for directory, suffix in _SOURCE_DIRECTORIES:
                paths.update(self._paths(directory, suffix))
            known = {
                path for path in self.files if not path.startswith("assets/blobs/")
            }
            if paths != known:
                return False
            # Observe stamps AFTER the full inventory, rather than reusing
            # earlier DirEntry metadata. A same-size edit with restored mtime
            # still invalidates the read view through ctime.
            return all(self._stamp(path) == stamp for path, stamp in self.stamps.items())
        except FileNotFoundError:
            return False

    def _paths(self, directory: str, suffix: str | tuple[str, ...]) -> list[str]:
        base = os.fspath(self.storage.repo)
        for component in directory.split("/"):
            base = os.path.join(base, component)
            try:
                base_info = os.lstat(base)
            except FileNotFoundError:
                return []
            if stat.S_ISLNK(base_info.st_mode) or getattr(base_info, "st_file_attributes", 0) & 0x400:
                raise ProjectError("linked_path", "연결된 원본 폴더는 사용할 수 없습니다.", 409)
            if not stat.S_ISDIR(base_info.st_mode):
                return []
        paths: list[str] = []
        directories = [(base, directory)]
        while directories:
            parent, relative = directories.pop()
            # Recheck a child directory immediately before descent: a rename
            # into a symlink must not make scandir follow an external tree.
            info = base_info if parent == base else os.lstat(parent)
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ProjectError("linked_path", "연결된 원본 경로는 사용할 수 없습니다.", 409)
            with os.scandir(parent) as entries:
                for entry in entries:
                    # Inspect ALL entries, including ignored suffixes. DirEntry
                    # uses the directory's type information without allocating
                    # a Path and performing another lstat for every child.
                    linked = entry.is_symlink()
                    if os.name == "nt":
                        linked = linked or bool(getattr(entry.stat(follow_symlinks=False),
                                                        "st_file_attributes", 0) & 0x400)
                    if linked:
                        raise ProjectError("linked_path", "연결된 원본 경로는 사용할 수 없습니다.", 409)
                    child = relative + "/" + entry.name
                    if entry.is_dir(follow_symlinks=False):
                        directories.append((entry.path, child))
                    elif entry.name.endswith(suffix):
                        # As with os.walk's names, keep FIFOs/sockets and other
                        # non-directories visible to the normal read guards.
                        paths.append(child)
                    else:
                        # An ignored regular DirEntry can have been replaced
                        # since scandir cached its type. It has no later file
                        # stamp check, so retain a fresh nofollow alias check.
                        ignored = os.lstat(entry.path)
                        if stat.S_ISLNK(ignored.st_mode) or getattr(ignored, "st_file_attributes", 0) & 0x400:
                            raise ProjectError("linked_path", "연결된 원본 경로는 사용할 수 없습니다.", 409)
        return sorted(paths)

    def read(self, path: str) -> bytes:
        if path not in self.files:
            try:
                stamp = self._stamp(path)
            except FileNotFoundError as exc:
                raise ProjectError("resource_missing", "원본 파일이 없습니다.", 404) from exc
            previous = self.previous
            source = (
                previous.files[path]
                if previous is not None and path in previous.files and previous.stamps.get(path) == stamp
                else self.storage.read_file(path)
            )
            if source is None:
                raise ProjectError("resource_missing", "원본 파일이 없습니다.", 404)
            self.files[path] = source
            self.stamps[path] = stamp
        return self.files[path]

    def file_digest(self, path: str) -> str | None:
        """Expected original digest; blob cache stores only hashes and stamps."""
        if not path.startswith("assets/blobs/"):
            return file_digest(self.read(path))
        try:
            before = self._stamp(path)
        except FileNotFoundError:
            return None
        if self.stamps.get(path) == before and path in self.blob_digests:
            return self.blob_digests[path]
        prior = self._prior_blob_digests.get(path)
        if prior is not None and prior[0] == before:
            value = prior[1]
        else:
            value = self.storage.file_digest(path)
            if value is None:
                return None
        if self._stamp(path) != before:
            raise ProjectError("revision_conflict", "미디어 원본이 검증 중 변경되었습니다.", 412)
        self.stamps[path] = before
        self.blob_digests[path] = value
        return value

    def verify_asset(self, asset_id: str) -> None:
        """Verify completed blob bytes incrementally, retaining no media payload."""
        item = self.get(asset_id, "asset")
        asset = Asset.model_validate(item.raw)
        blob = asset.blob
        path = f"assets/blobs/{blob.sha256[:2]}/{blob.sha256}.{blob.extension}"
        current = self.file_digest(path)
        if current is None:
            raise ProjectError("asset_incomplete", "업로드 완료 파일이 없습니다.", 409)
        if current != blob.sha256 or self.stamps[path][2] != blob.size_bytes:
            raise ProjectError("asset_incomplete", "업로드 완료 파일의 해시·크기가 다릅니다.", 409)
        self.verified_assets.add(asset_id)

    def _add(self, resource: Resource) -> None:
        if resource.id in self.resources:
            raise ProjectError("duplicate_id", "자료 ID가 여러 원본에 중복되어 있습니다.", 409)
        self.resources[resource.id] = resource

    def _scan(self) -> None:
        previous = self.previous
        if previous is None:
            self._scan_full(reuse=False)
            return
        try:
            if self._scan_changed(previous):
                self.build_mode = "fast"
                return
            self._reset()
            self._scan_full(reuse=True)
            self.build_mode = "general"
        except Exception as exc:
            # The incremental paths never decide an error: the original full
            # scan below raises it with the same code and the same priority.
            # Anything an original cannot cause is an incremental defect that
            # would otherwise only show up as a slower build, so record it.
            self.incremental_fallback = type(exc).__name__
            if not isinstance(exc, _SOURCE_ERRORS):
                _LOGGER.warning("ResourceIndex incremental build fell back to the full scan",
                                exc_info=exc)
            self._reset()
            self.build_mode = "full"
            self._scan_full(reuse=False)

    def _prior(self, path: str, kind: str, source: bytes) -> Resource | None:
        """The predecessor's resource for this exact unchanged original."""
        previous = self.previous
        if previous is None or previous.files.get(path) is not source:
            return None
        resource_id = previous._path_ids.get(path)
        item = previous.resources.get(resource_id) if resource_id is not None else None
        return item if item is not None and item.kind == kind and item.path == path else None

    def _json_resource(self, path: str, kind: str, source: bytes, prior: Resource | None) -> Resource:
        raw = prior.raw if prior else load_json(source)
        if not isinstance(raw, dict):
            raise ProjectError("invalid_original", "JSON 원본은 객체여야 합니다.", 409)
        resource_id = raw.get("id")
        if not isinstance(resource_id, str) or not resource_id.startswith(kind + "_"):
            raise ProjectError(
                "invalid_original", "JSON 원본의 ID 종류가 올바르지 않습니다.", 409
            )
        if kind == "asset" and prior is None:
            Asset.model_validate(raw)
        elif kind == "view" and prior is None:
            View.model_validate(raw)
        digest = prior.digest if prior else file_digest(source)
        assert digest is not None
        return Resource(resource_id, kind, path, digest, raw)

    def _carry_verified(self, resource_id: str, raw: dict[str, Any]) -> None:
        """Inherit a verified asset only while its blob stamp is unchanged."""
        previous = self.previous
        assert previous is not None
        blob = raw["blob"]
        blob_path = f"assets/blobs/{blob['sha256'][:2]}/{blob['sha256']}.{blob['extension']}"
        try:
            if self._stamp(blob_path) == previous.stamps.get(blob_path):
                if blob_path in previous.blob_digests:
                    self.blob_digests[blob_path] = previous.blob_digests[blob_path]
                self.stamps[blob_path] = previous.stamps[blob_path]
                self.verified_assets.add(resource_id)
        except FileNotFoundError:
            pass

    def _redirect(self, path: str, source: bytes) -> Resource:
        if len(source) > 65536:
            raise ProjectError("invalid_redirect", "문서 연결 원본이 허용 크기를 넘습니다.", 409)
        try:
            model = _Redirect.model_validate(load_json(source))
        except (ValueError, UnicodeError, ValidationError) as exc:
            raise ProjectError("invalid_redirect", "보관 자료 연결 원본 형식을 확인해 주세요.", 409) from exc
        if path != f"redirects/{model.id}.json":
            raise ProjectError("invalid_redirect", "보관 자료 ID와 연결 원본 위치가 다릅니다.", 409)
        digest = file_digest(source)
        assert digest is not None
        return Resource(model.id, "redirect", path, digest, model.model_dump())

    def _scan_changed(self, previous: ResourceIndex) -> bool:
        """Copy the predecessor and replace only changed originals' entries.

        Applies only when the scanned path set is unchanged and each changed
        original contributes exactly the same IDs in the same order, so the
        global ID set (hence duplicate checks) and every map's order are those
        of a full scan. Otherwise returns False, possibly after filling some
        maps; the caller then resets every map before the next scan.
        """
        prior_ids = previous._path_ids
        listed: set[str] = set()
        for directory, suffix in _SOURCE_DIRECTORIES:
            listed.update(self._paths(directory, suffix))
        if listed != prior_ids.keys():
            return False
        changed: list[str] = []
        for path in prior_ids:
            if previous.files.get(path) is not self.read(path):
                changed.append(path)
        if any(path.startswith("sheets/") and not path.endswith(".jsonl") for path in changed):
            return False  # A schema change re-parses every shard of its sheet.
        self.resources = dict(previous.resources)
        self.documents = dict(previous.documents)
        self.schemas = dict(previous.schemas)
        self.rows = dict(previous.rows)
        self.row_data = dict(previous.row_data)
        self.shards = dict(previous.shards)
        self.row_sheets = dict(previous.row_sheets)
        self.blocks = dict(previous.blocks)
        self.redirects = dict(previous.redirects)
        self.diagnostics = [dict(item) for item in previous.diagnostics]
        self._path_ids = dict(prior_ids)
        copied_sheets: set[str] = set()
        for path in changed:
            prior_id = prior_ids[path]
            source = self.files[path]
            if path.startswith("docs/"):
                try:
                    document: ParsedDocument | None = parse_document(source, allow_tables=True)
                except (ValueError, UnicodeError) as exc:
                    if isinstance(exc, ProjectError):
                        raise
                    document = None
                if document is None or not document.metadata:
                    if prior_id is None:
                        continue  # Still unparsed: the same diagnostic remains.
                    return False
                resource_id = str(document.metadata["id"])
                if prior_id is None or resource_id != prior_id:
                    return False
                old_blocks = [block.id for block in previous.documents[prior_id].blocks if block.id is not None]
                if [block.id for block in document.blocks if block.id is not None] != old_blocks:
                    return False
                self.resources[resource_id] = Resource(resource_id, "doc", path, document.digest, document.metadata)
                self.documents[resource_id] = document
                for block in document.blocks:
                    if block.id is not None:
                        self.blocks[block.id] = resource_id, block
            elif path.startswith("sheets/"):
                if prior_id is None:
                    return False
                rows = parse_rows(source, self.schemas[prior_id].schema, Path(path).stem)
                if list(rows) != list(previous.shards[path]):
                    return False
                if prior_id not in copied_sheets:
                    self.rows[prior_id] = dict(self.rows[prior_id])
                    self.row_data[prior_id] = dict(self.row_data[prior_id])
                    copied_sheets.add(prior_id)
                self.shards[path] = rows
                sheet_rows, sheet_data = self.rows[prior_id], self.row_data[prior_id]
                for row_id, record in rows.items():
                    sheet_rows[row_id] = record
                    sheet_data[row_id] = record.raw
                    self.resources[row_id] = Resource(row_id, "row", path, record.digest, record.raw)
            elif path.startswith("redirects/"):
                item = self._redirect(path, source)
                if item.id != prior_id:
                    return False
                self.redirects[item.id] = item
            else:
                kind = next(kind for directory, kind in _JSON_KINDS if path.startswith(directory + "/"))
                item = self._json_resource(path, kind, source, None)
                if item.id != prior_id:
                    return False
                self.resources[item.id] = item
        for asset_id in previous.verified_assets:
            asset = self.resources.get(asset_id)
            if asset is not None and asset.kind == "asset" and asset is previous.resources.get(asset_id):
                self._carry_verified(asset_id, asset.raw)
        return True

    def _scan_full(self, *, reuse: bool) -> None:
        """The full scan; ``reuse`` also shares the predecessor's unchanged objects."""
        previous = self.previous
        for path in self._paths("docs", ".md"):
            self._path_ids[path] = None
            try:
                source = self.read(path)
                prior_resource = self._prior(path, "doc", source)
                document = (
                    previous.documents[prior_resource.id]
                    if previous and prior_resource
                    else parse_document(source, allow_tables=True)
                )
                if not document.metadata:
                    self.diagnostics.append({"path": path, "code": "invalid_document"})
                    continue
                resource_id = str(document.metadata["id"])
                self._add(
                    prior_resource
                    if reuse and prior_resource
                    else Resource(resource_id, "doc", path, document.digest, document.metadata)
                )
                self.documents[resource_id] = document
                self._path_ids[path] = resource_id
                prior_blocks = previous.blocks if reuse and previous and prior_resource else None
                for block in document.blocks:
                    if block.id is not None:
                        if block.id in self.blocks:
                            raise ProjectError("duplicate_id", "블록 ID가 중복되어 있습니다.", 409)
                        entry = prior_blocks.get(block.id) if prior_blocks is not None else None
                        self.blocks[block.id] = (
                            entry if entry is not None and entry[1] is block and entry[0] == resource_id
                            else (resource_id, block)
                        )
            except (ValueError, UnicodeError) as exc:
                if isinstance(exc, ProjectError):
                    raise
                self.diagnostics.append({"path": path, "code": "invalid_document"})
        for path in self._paths("sheets", "schema.json"):
            source = self.read(path)
            prior_resource = self._prior(path, "sheet", source)
            previous_schema = previous.schemas[prior_resource.id] if previous and prior_resource else None
            schema = previous_schema or parse_schema(source)
            resource_id = schema.schema.id
            if path != f"sheets/{resource_id}/schema.json":
                raise ProjectError("invalid_layout", "시트 ID와 원본 위치가 다릅니다.", 409)
            self._add(
                prior_resource
                if reuse and prior_resource
                else Resource(resource_id, "sheet", path, schema.digest, schema.raw)
            )
            self._path_ids[path] = resource_id
            self.schemas[resource_id] = schema
            self.rows[resource_id] = {}
            self.row_data[resource_id] = {}
            prior_resources = previous.resources if reuse and previous and previous_schema else None
            for column in schema.schema.columns:
                if column.id in self.resources:
                    raise ProjectError("duplicate_id", "열 ID가 중복되어 있습니다.", 409)
                item = prior_resources.get(column.id) if prior_resources is not None else None
                if (item is None or item.kind != "col" or item.path != path
                        or item.raw.get("sheet_id") != resource_id):
                    item = Resource(
                        column.id,
                        "col",
                        path,
                        json_digest(
                            next(raw for raw in schema.raw["columns"] if raw["id"] == column.id)
                        ),
                        {"sheet_id": resource_id},
                    )
                self._add(item)
            sheet_rows, sheet_data = self.rows[resource_id], self.row_data[resource_id]
            for row_path in self._paths(f"sheets/{resource_id}/rows", ".jsonl"):
                shard = Path(row_path).stem
                if not re.fullmatch(r"[0-9a-f]{2}", shard):
                    raise ProjectError(
                        "invalid_layout", "JSONL shard 위치가 올바르지 않습니다.", 409
                    )
                row_source = self.read(row_path)
                self._path_ids[row_path] = resource_id
                reused_shard = bool(previous_schema and previous and previous.files.get(row_path) is row_source)
                if reused_shard:
                    assert previous is not None
                    rows = previous.shards[row_path]
                else:
                    rows = parse_rows(row_source, schema.schema, shard)
                self.shards[row_path] = rows
                reusable = prior_resources if reused_shard else None
                for row_id, record in rows.items():
                    if row_id in self.row_sheets:
                        raise ProjectError(
                            "duplicate_id", "행 ID가 여러 시트에 중복되어 있습니다.", 409
                        )
                    self.row_sheets[row_id] = resource_id
                    sheet_rows[row_id] = record
                    sheet_data[row_id] = record.raw
                    row_item = reusable.get(row_id) if reusable is not None else None
                    if row_item is None or row_item.raw is not record.raw:
                        row_item = Resource(row_id, "row", row_path, record.digest, record.raw)
                    self._add(row_item)
        for directory, kind in _JSON_KINDS:
            for path in self._paths(directory, ".json"):
                source = self.read(path)
                previous_resource = self._prior(path, kind, source)
                item = (
                    previous_resource
                    if reuse and previous_resource
                    else self._json_resource(path, kind, source, previous_resource)
                )
                self._add(item)
                self._path_ids[path] = item.id
                if (
                    kind == "asset"
                    and previous_resource
                    and previous
                    and item.id in previous.verified_assets
                ):
                    self._carry_verified(item.id, item.raw)
        for path in self._paths("redirects", ".json"):
            source = self.read(path)
            redirect_id = previous._path_ids.get(path) if reuse and previous else None
            prior_redirect = previous.redirects.get(redirect_id) if previous and redirect_id else None
            if (
                prior_redirect is not None
                and previous is not None
                and prior_redirect.path == path
                and previous.files.get(path) is source
            ):
                redirect = prior_redirect
            else:
                redirect = self._redirect(path, source)
            self._path_ids[path] = redirect.id
            self.redirects[redirect.id] = redirect

    def get(self, resource_id: str, kind: str | None = None) -> Resource:
        item = self.resources.get(resource_id)
        if item is None:
            raise ProjectError("resource_missing", f"자료를 찾을 수 없습니다: {resource_id}", 404)
        if kind is not None and item.kind != kind:
            raise ProjectError("target_type", "변경 대상의 자료 종류가 올바르지 않습니다.")
        return item

    def block(self, resource_id: str, block_id: str) -> Block:
        self.get(resource_id, "doc")
        entry = self.blocks.get(block_id)
        if entry is None or entry[0] != resource_id:
            raise ProjectError("target_missing", "문서에서 지정한 블록을 찾을 수 없습니다.", 404)
        return entry[1]


# Preserve the implementation identity across instance/class producer overrides.
_SOURCE_DIGEST_PRODUCER = ResourceIndex.source_digests
