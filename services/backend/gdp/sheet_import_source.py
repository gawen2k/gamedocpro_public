"""Private immutable upload bytes, with signed scope and exact retry identity."""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import stat
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from gdp.blob_files import regular_file
from gdp.contracts import canonical_json, require_prefix
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.sheet_codec import load_json
from gdp.sheet_import_contracts import SheetImportSourceView
from gdp.storage import WorkspaceStorage
from gdp.project_backup_evidence import evidence_scope

MAX_TEXT_BYTES = 32 * 1024 * 1024
MAX_ZIP_BYTES = 64 * 1024 * 1024
MAX_SOURCES = 64
MAX_SOURCE_BYTES = 256 * 1024 * 1024
TIMEOUT_SECONDS = 20
_CHUNK_BYTES = 1024 * 1024
_SOURCE_ID = re.compile(r"isource_[a-f0-9]{32}\Z")
_META_BYTES = 16384


def _error(code: str = "invalid", status: int = 409) -> ProjectError:
    return ProjectError("sheet_import_source_" + code, "보존된 가져오기 원본과 요청 정보를 확인해 주세요.", status)


def _check(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise ProjectError("sheet_import_source_budget", "원본 보존·검증 시간 한도를 넘었습니다. 보관 파일을 삭제하지 않았으니 원래 요청의 저장된 결과를 확인해 주세요.", 503)


def _digest(raw: bytes, deadline: float) -> str:
    digest = hashlib.sha256()
    for offset in range(0, len(raw), _CHUNK_BYTES):
        _check(deadline)
        digest.update(raw[offset:offset + _CHUNK_BYTES])
    _check(deadline)
    return digest.hexdigest()


class SheetImportSourceStore:
    """No caller path, interpretation, recovery, Git or cache side effects.

    A source directory is published only after both exact bytes and its signed
    descriptor have been fsynced. Neither replay nor a read rewrites that pair.
    Failed/denied interpretation and discarded reviews never delete sources.
    """

    source_prefix = "isource_"
    source_pattern = _SOURCE_ID
    root_name = "sheet-import-sources"
    key_name = "sheet-import-source.key"
    view_model: Any = SheetImportSourceView
    fixed_kind: str | None = None
    allowed_kinds = frozenset({"csv", "tsv", "parkd_zip"})
    max_file_bytes: int | None = None
    source_family: str | None = None

    def __init__(self, storage: WorkspaceStorage, project_id: str) -> None:
        require_prefix(project_id, "proj")
        self.storage, self.project_id = storage, project_id
        self.root = storage.state / self.root_name
        self.key_path = storage.state / self.key_name
        self.scope = {"project_id": project_id, **evidence_scope(storage)}
        if self.source_family is not None:
            self.scope["source_family"] = self.source_family

    def _kind(self, view: Any) -> str:
        return self.fixed_kind if self.fixed_kind is not None else str(view.kind)

    def _limit(self, kind: str) -> int:
        return self.max_file_bytes if self.max_file_bytes is not None else MAX_ZIP_BYTES if kind == "parkd_zip" else MAX_TEXT_BYTES

    def _id(self, request_id: str) -> str:
        require_prefix(request_id, "req")
        return self.source_prefix + hashlib.sha256(canonical_json({**self.scope, "request_id": request_id})).hexdigest()[:32]

    def _directory(self, path: Path, *, create: bool = False) -> None:
        if create:
            private_directory(path)
        info = safe_path(path).lstat()
        if (not stat.S_ISDIR(info.st_mode) or (os.name != "nt" and
                (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise _error()

    def _key(self, *, create: bool = False) -> bytes:
        if create:
            try:
                fd = os.open(self.key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(os.urandom(32))
                    handle.flush()
                    os.fsync(handle.fileno())
        with regular_file(self.key_path, private=True) as handle:
            key = handle.read(33)
        if len(key) != 32:
            raise _error()
        return key

    def _read(self, source_id: str, *, deadline: float) -> tuple[bytes, SheetImportSourceView, str]:
        _check(deadline)
        if not self.source_pattern.fullmatch(source_id):
            raise _error()
        self._directory(self.storage.state)
        self._directory(self.root)
        folder = self.root / source_id
        self._directory(folder)
        with regular_file(folder / "metadata.json", private=True) as handle:
            metadata = handle.read(_META_BYTES + 1)
        if len(metadata) > _META_BYTES:
            raise _error()
        payload = load_json(metadata)
        if not isinstance(payload, dict) or set(payload) != {"format_version", "scope", "view", "key_sha256", "signature"}:
            raise _error()
        signature = payload.pop("signature")
        if (not isinstance(signature, str) or not hmac.compare_digest(signature, hmac.new(
                self._key(), canonical_json(payload), hashlib.sha256).hexdigest())
                or payload["format_version"] != 1 or payload["scope"] != self.scope):
            raise _error()
        view = self.view_model.model_validate(payload["view"])
        key_hash = payload["key_sha256"]
        if (view.id != source_id or view.id != self._id(view.request_id) or view.project_id != self.project_id
                or view.preview is not None
                or not isinstance(key_hash, str) or not re.fullmatch(r"[a-f0-9]{64}", key_hash)):
            raise _error()
        limit = self._limit(self._kind(view))
        if view.size_bytes > limit:
            raise _error()
        with regular_file(folder / "source", private=True) as handle:
            before = os.fstat(handle.fileno())
            output = bytearray()
            digest = hashlib.sha256()
            while chunk := handle.read(min(_CHUNK_BYTES, limit + 1 - len(output))):
                _check(deadline)
                output.extend(chunk)
                digest.update(chunk)
                if len(output) > limit:
                    raise _error()
            after = os.fstat(handle.fileno())
        _check(deadline)
        raw = bytes(output)
        if (len(raw) != view.size_bytes or digest.hexdigest() != view.sha256
                or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise _error()
        # A replacement after opening must not silently select different bytes.
        current = safe_path(folder / "source").lstat()
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise _error()
        _check(deadline)
        return raw, view, key_hash

    def _records(self, *, deadline: float) -> tuple[list[tuple[SheetImportSourceView, str]], int, int]:
        records: list[tuple[SheetImportSourceView, str]] = []
        count = total = 0
        with os.scandir(self.root) as entries:
            for entry in entries:
                _check(deadline)
                count += 1
                if count > MAX_SOURCES:
                    raise _error("capacity")
                if self.source_pattern.fullmatch(entry.name):
                    raw, view, key_hash = self._read(entry.name, deadline=deadline)
                    total += len(raw)
                    records.append((view, key_hash))
                elif re.fullmatch(r"\.upload_[a-f0-9]{32}", entry.name):
                    self._directory(Path(entry.path))
                    # Interrupted publications remain private and count toward
                    # capacity; an upload retry cannot evade the byte ceiling.
                    try:
                        with regular_file(Path(entry.path) / "source", private=True) as handle:
                            size = os.fstat(handle.fileno()).st_size
                        if size > (self.max_file_bytes if self.max_file_bytes is not None else MAX_ZIP_BYTES):
                            raise _error()
                        total += size
                    except FileNotFoundError:
                        pass
                else:
                    raise _error()
                if total > MAX_SOURCE_BYTES:
                    raise _error("capacity")
        return records, count, total

    def save(self, raw: bytes, *, key: str, request_id: str, kind: str,
             authorize: Callable[[], None] | None = None) -> SheetImportSourceView:
        check = authorize or (lambda: None)
        deadline = time.monotonic() + TIMEOUT_SECONDS
        check()
        try:
            _check(deadline)
            if (type(raw) is not bytes or kind not in self.allowed_kinds
                    or not isinstance(key, str) or not 1 <= len(key) <= 256
                    or any(ord(char) < 32 or ord(char) == 127 for char in key)):
                raise _error()
            source_id = self._id(request_id)
            if len(request_id) > 1024:
                raise _error()
            limit = self._limit(kind)
            if len(raw) > limit:
                raise _error("limit", 413)
            digest, key_hash = _digest(raw, deadline), hashlib.sha256(key.encode("utf-8")).hexdigest()
            with self.storage.locked():
                self.storage.require_current_write()
                _check(deadline)
                self._directory(self.storage.state)
                self._directory(self.root, create=True)
                signing_key = self._key(create=True)
                records, count, total = self._records(deadline=deadline)
                for view, previous_key in records:
                    if view.id == source_id or view.request_id == request_id or previous_key == key_hash:
                        if (view.request_id != request_id or previous_key != key_hash or self._kind(view) != kind
                                or view.sha256 != digest or view.size_bytes != len(raw)):
                            raise _error("conflict")
                        return view
                if count >= MAX_SOURCES or total + len(raw) > MAX_SOURCE_BYTES:
                    raise _error("capacity")
                view = self.view_model(id=source_id, project_id=self.project_id, storage_mode="local",
                    request_id=request_id, **({"kind": kind} if self.fixed_kind is None else {}), sha256=digest, size_bytes=len(raw),
                    created_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"))
                payload: dict[str, Any] = {"format_version": 1, "scope": self.scope,
                    "view": view.model_dump(mode="json"), "key_sha256": key_hash}
                payload["signature"] = hmac.new(signing_key, canonical_json(payload), hashlib.sha256).hexdigest()
                metadata = canonical_json(payload)
                if len(metadata) > _META_BYTES:
                    raise _error()
                check()
                _check(deadline)
                # Hold a nofollow directory descriptor throughout publication.
                root_fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
                temp = ".upload_" + uuid4().hex
                try:
                    os.mkdir(temp, mode=0o700, dir_fd=root_fd)
                    folder_fd = os.open(temp, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=root_fd)
                    try:
                        for name, content in (("source", raw), ("metadata.json", metadata)):
                            _check(deadline)
                            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, dir_fd=folder_fd)
                            with os.fdopen(fd, "wb") as handle:
                                for offset in range(0, len(content), _CHUNK_BYTES):
                                    _check(deadline)
                                    handle.write(content[offset:offset + _CHUNK_BYTES])
                                _check(deadline)
                                handle.flush()
                                os.fsync(handle.fileno())
                                _check(deadline)
                        os.fsync(folder_fd)
                        _check(deadline)
                    finally:
                        os.close(folder_fd)
                    self.storage.require_current_write()
                    os.rename(temp, source_id, src_dir_fd=root_fd, dst_dir_fd=root_fd)
                    os.fsync(root_fd)
                    _check(deadline)
                finally:
                    os.close(root_fd)
                return self._read(source_id, deadline=deadline)[1]
        except ProjectError:
            raise
        except (OSError, ValueError, TypeError, OverflowError) as error:
            raise _error("unavailable", 503) from error
        finally:
            check()

    def read(self, source_id: str, *, authorize: Callable[[], None] | None = None) -> tuple[bytes, SheetImportSourceView]:
        check = authorize or (lambda: None)
        deadline = time.monotonic() + TIMEOUT_SECONDS
        check()
        try:
            with self.storage._lock.mutex:
                raw, view, _ = self._read(source_id, deadline=deadline)
                return raw, view
        except FileNotFoundError as error:
            raise _error("missing", 404) from error
        except ProjectError:
            raise
        except (OSError, ValueError, TypeError) as error:
            raise _error() from error
        finally:
            check()

    def by_request(self, request_id: str, *, authorize: Callable[[], None] | None = None) -> SheetImportSourceView | None:
        check = authorize or (lambda: None)
        deadline = time.monotonic() + TIMEOUT_SECONDS
        check()
        try:
            with self.storage._lock.mutex:
                _check(deadline)
                try:
                    _, view, _ = self._read(self._id(request_id), deadline=deadline)
                except FileNotFoundError:
                    return None
                return view if view.request_id == request_id else None
        except ProjectError:
            raise
        except (OSError, ValueError, TypeError) as error:
            raise _error() from error
        finally:
            check()
