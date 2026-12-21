"""Thumbnail cache, on-request generation and pre-generation (ADR 0117 section 4, stage 5).

Thumbnails are a derived cache, never an original. They live in the app cache path
``<registry state>/thumbnail-cache/<project id>`` (or ``GDP_THUMBNAIL_CACHE_DIR``),
outside each project's repository and state, so originals, Git/LFS, backups, transfers and
storage usage stay unchanged and the cache can be deleted at any time.

A cache entry's key is the blob's content hash, the width step and the generator version.
Images are made in separate low-priority worker processes (``gdp.thumbnail_worker``) that
are stopped at the time limit; the number of processes bounds concurrent work.

- **Upload and replacement:** a completed upload queues its three widths in the background.
  The upload response does not wait and a failed thumbnail is not a failed upload.
- **Backfill:** opening a project (its first engine in this process) queues a scan that fills
  missing thumbnails at a lower priority. Progress is the cache itself, so a restart resumes
  with only the missing ones.
- **On request:** a missing thumbnail is made by the request; concurrent requests for the same
  key share one generation.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import functools
import hashlib
import itertools
import json
import logging
import os
import queue
import re
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Protocol

from gdp import thumbnail_native
from gdp.contracts import Asset
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.thumbnail_native import (
    MAX_ALLOC,
    MAX_PIXELS,
    MEDIA_TYPES,
    WIDTHS,
    Thumbnail,
    ThumbnailUnavailable,
)
from gdp.thumbnail_worker import read_frame, write_frame

LOG = logging.getLogger(__name__)
CACHE_FORMAT = 1
IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
# The HTTP contract's reasons (ADR 0117 section 4).
REASONS = (
    "unsupported_type",
    "too_large",
    "decode_failed",
    "content_missing",
    "generator_unavailable",
)
# Failures that depend only on the image bytes and the generator; they are cached.
PERMANENT = frozenset({"unsupported_type", "too_large", "decode_failed"})
EXTENSIONS = {"jpeg": "jpg", "webp": "webp"}
MAX_THUMBNAIL_BYTES = 32 * 1024 * 1024
MAX_META_BYTES = 4096
PRIORITY_STOP, PRIORITY_UPLOAD, PRIORITY_SCAN, PRIORITY_BACKFILL = 0, 1, 2, 3
_PROJECT = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_VERSION = re.compile(r"[0-9A-Za-z.+-]{1,64}\Z")


def api_reason(reason: str) -> str:
    """Map generator details (``encode_failed``…) onto the HTTP contract's reasons."""
    return reason if reason in REASONS else "decode_failed"


class ThumbnailPending(Exception):  # noqa: N818 - public state, not an error
    """The thumbnail is still being made or every worker is busy; retry shortly."""


class _Transient(ThumbnailUnavailable):
    """A failure of this process's attempt (time limit, worker exit); not cached on disk."""


@dataclass(frozen=True)
class ThumbnailSettings:
    root: Path
    workers: int = 2
    timeout: float = 30.0
    wait: float = 20.0
    idle: float = 60.0
    pregenerate: bool = True

    @classmethod
    def from_env(cls, state_dir: Path) -> ThumbnailSettings:
        root = os.environ.get("GDP_THUMBNAIL_CACHE_DIR")
        workers = os.environ.get("GDP_THUMBNAIL_WORKERS", "2")
        if not workers.isdigit() or int(workers) > 16:
            raise ProjectError(
                "invalid_configuration", "GDP_THUMBNAIL_WORKERS must be an integer from 0 to 16."
            )
        pregenerate = os.environ.get("GDP_THUMBNAIL_PREGENERATE", "1")
        if pregenerate not in {"0", "1"}:
            raise ProjectError("invalid_configuration", "GDP_THUMBNAIL_PREGENERATE must be 0 or 1.")
        return cls(
            root=Path(root) if root else state_dir.absolute() / "thumbnail-cache",
            workers=int(workers),
            pregenerate=pregenerate == "1",
        )


@dataclass(frozen=True)
class CachedThumbnail:
    data: bytes
    format: str
    width: int
    height: int
    animated: bool
    etag: str

    @property
    def media_type(self) -> str:
        return MEDIA_TYPES[self.format]


@dataclass(frozen=True)
class CacheKey:
    project_id: str
    sha256: str
    width: int
    version: str

    def __post_init__(self) -> None:
        if (
            not _PROJECT.match(self.project_id)
            or not _SHA256.match(self.sha256)
            or self.width not in WIDTHS
            or not _VERSION.match(self.version)
        ):
            raise ValueError("invalid thumbnail cache key")

    @property
    def name(self) -> str:
        return f"{self.sha256}-w{self.width}-g{self.version}-c{CACHE_FORMAT}"

    @property
    def etag(self) -> str:
        return f'"thumb-{self.name}"'


def _read_private(path: Path, limit: int) -> bytes | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except (FileNotFoundError, NotADirectoryError):
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            return None
        chunks: list[bytes] = []
        while chunk := os.read(descriptor, 1024 * 1024):
            chunks.append(chunk)
        data = b"".join(chunks)
        return data if len(data) <= limit else None
    finally:
        os.close(descriptor)


def _write_atomic(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    descriptor = os.open(
        temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


class ThumbnailCache:
    """Files ``<key>.json`` (written last) and ``<key>.jpg|webp`` per entry."""

    def __init__(self, root: Path) -> None:
        self.root = safe_path(root)

    def folder(self, key: CacheKey) -> Path:
        return self.root / key.project_id / key.sha256[:2]

    def _meta(self, key: CacheKey) -> dict[str, Any] | None:
        raw = _read_private(self.folder(key) / f"{key.name}.json", MAX_META_BYTES)
        if raw is None:
            return None
        try:
            meta = json.loads(raw)
        except ValueError:
            return None
        return (
            meta if isinstance(meta, dict) and meta.get("format_version") == CACHE_FORMAT else None
        )

    def known(self, key: CacheKey) -> bool:
        """Whether a ready or failed entry exists (without verifying the image)."""
        return self._meta(key) is not None

    def read(self, key: CacheKey) -> CachedThumbnail | str | None:
        """The verified thumbnail, a cached failure reason, or ``None`` when missing."""
        meta = self._meta(key)
        if meta is None:
            return None
        if meta.get("status") == "failed" and meta.get("reason") in PERMANENT:
            return str(meta["reason"])
        if meta.get("status") != "ready" or meta.get("format") not in EXTENSIONS:
            return None
        data = _read_private(
            self.folder(key) / f"{key.name}.{EXTENSIONS[meta['format']]}", MAX_THUMBNAIL_BYTES
        )
        if data is None or hashlib.sha256(data).hexdigest() != meta.get("sha256"):
            return None
        return CachedThumbnail(
            data,
            str(meta["format"]),
            int(meta["width"]),
            int(meta["height"]),
            bool(meta["animated"]),
            key.etag,
        )

    def _prepare(self, key: CacheKey) -> Path:
        folder = self.folder(key)
        for directory in (self.root, folder.parent.parent, folder.parent, folder):
            private_directory(directory)
        return folder

    def write_ready(self, key: CacheKey, made: Thumbnail) -> CachedThumbnail:
        cached = CachedThumbnail(
            made.data, made.format, made.width, made.height, made.animated, key.etag
        )
        if made.format not in EXTENSIONS or len(made.data) > MAX_THUMBNAIL_BYTES:
            return cached
        meta = {
            "format_version": CACHE_FORMAT,
            "status": "ready",
            "format": made.format,
            "width": made.width,
            "height": made.height,
            "animated": made.animated,
            "source_width": made.source_width,
            "source_height": made.source_height,
            "sha256": hashlib.sha256(made.data).hexdigest(),
        }
        try:
            folder = self._prepare(key)
            _write_atomic(folder / f"{key.name}.{EXTENSIONS[made.format]}", made.data)
            _write_atomic(folder / f"{key.name}.json", json.dumps(meta).encode())
        except (OSError, ProjectError):
            # A cache that cannot be written still serves this response.
            LOG.warning("thumbnail cache write failed", exc_info=True)
        return cached

    def write_failed(self, key: CacheKey, reason: str) -> None:
        meta = {"format_version": CACHE_FORMAT, "status": "failed", "reason": reason}
        try:
            _write_atomic(self._prepare(key) / f"{key.name}.json", json.dumps(meta).encode())
        except (OSError, ProjectError):
            LOG.warning("thumbnail cache write failed", exc_info=True)


class Runner(Protocol):
    def status(self) -> tuple[str, str]: ...

    def generate(self, data: bytes, width: int, *, wait: float | None) -> Thumbnail: ...

    def reap(self) -> None: ...

    def close(self) -> None: ...


class _WorkerFailedError(Exception):
    pass


class _Worker:
    def __init__(self, command: list[str]) -> None:
        self.process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        self.used = time.monotonic()

    def exchange(
        self, header: dict[str, Any] | None, data: bytes, timeout: float
    ) -> tuple[dict[str, Any], bytes]:
        """Send one frame (unless ``header`` is ``None``) and read one, within ``timeout``."""
        stdin, stdout = self.process.stdin, self.process.stdout
        assert stdin is not None and stdout is not None
        result: dict[str, Any] = {}

        def run(writer: IO[bytes], reader: IO[bytes]) -> None:
            try:
                if header is not None:
                    write_frame(writer, header, data)
                result["frame"] = read_frame(reader, MAX_THUMBNAIL_BYTES)
            except BaseException as error:
                result["error"] = error

        thread = threading.Thread(target=run, args=(stdin, stdout), daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            self.kill()
            thread.join(5)
            raise TimeoutError
        frame = result.get("frame")
        if frame is None:
            self.kill()
            raise _WorkerFailedError
        self.used = time.monotonic()
        return frame  # type: ignore[no-any-return]

    def alive(self) -> bool:
        return self.process.poll() is None

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.process.wait(5)
        for stream in (self.process.stdin, self.process.stdout):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


class ProcessRunner:
    """At most ``workers`` low-priority worker processes, each killed at the time limit."""

    def __init__(
        self,
        workers: int,
        timeout: float,
        idle: float,
        *,
        command: list[str] | None = None,
        load: Callable[[], tuple[thumbnail_native.Generator | None, str]] = thumbnail_native.load,
    ) -> None:
        self.workers, self.timeout, self.idle = workers, timeout, idle
        self.command = command or [sys.executable, "-P", "-m", "gdp.thumbnail_worker"]
        self._load = load
        self._slots = threading.BoundedSemaphore(max(workers, 1))
        self._lock = threading.Lock()
        self._idle: list[_Worker] = []
        self._all: set[_Worker] = set()
        self._status: tuple[str, str] | None = None
        self._closed = False

    def status(self) -> tuple[str, str]:
        """``("ready", version)`` or ``(reason, "")``; checked once in this process."""
        with self._lock:
            if self._status is None:
                if self.workers == 0:
                    self._status = ("disabled", "")
                else:
                    generator, status = self._load()
                    version = generator.info.get("version", "") if generator is not None else ""
                    self._status = (status, version) if generator is not None else (status, "")
            return self._status

    def _start(self) -> _Worker:
        worker = _Worker(self.command)
        with self._lock:
            self._all.add(worker)
        try:
            header, _ = worker.exchange(None, b"", self.timeout)
        except (TimeoutError, _WorkerFailedError) as error:
            self._discard(worker)
            raise _Transient("generator_unavailable", "worker did not start") from error
        if header.get("status") != "ready" or header.get("version") != self.status()[1]:
            # The worker's environment differs from the server's: stop using the generator.
            self._discard(worker)
            with self._lock:
                status = str(header.get("status") or "")
                self._status = (status if status not in {"", "ready"} else "worker_mismatch", "")
            raise ThumbnailUnavailable("generator_unavailable", "worker generator differs")
        return worker

    def _discard(self, worker: _Worker) -> None:
        worker.kill()
        with self._lock:
            self._all.discard(worker)

    def generate(self, data: bytes, width: int, *, wait: float | None) -> Thumbnail:
        if self.status()[0] != "ready":
            raise ThumbnailUnavailable("generator_unavailable")
        if not self._slots.acquire(timeout=wait):
            raise ThumbnailPending
        try:
            with self._lock:
                if self._closed:
                    raise _Transient("generator_unavailable", "stopping")
                worker = None
                while self._idle and worker is None:
                    candidate = self._idle.pop()
                    if candidate.alive():
                        worker = candidate
                    else:
                        self._all.discard(candidate)
            if worker is None:
                worker = self._start()
            request = {"width": width, "max_pixels": MAX_PIXELS, "max_alloc": MAX_ALLOC}
            try:
                header, made = worker.exchange(request, data, self.timeout)
            except TimeoutError as error:
                self._discard(worker)
                raise _Transient("too_large", "time limit") from error
            except _WorkerFailedError as error:
                self._discard(worker)
                raise _Transient("decode_failed", "worker exited") from error
            with self._lock:
                if self._closed:
                    self._all.discard(worker)
                    worker.kill()
                else:
                    self._idle.append(worker)
            if not header.get("ok"):
                raise ThumbnailUnavailable(
                    str(header.get("reason") or "decode_failed"), str(header.get("detail") or "")
                )
            return Thumbnail(
                str(header["format"]),
                made,
                int(header["width"]),
                int(header["height"]),
                int(header["source_width"]),
                int(header["source_height"]),
                bool(header["animated"]),
            )
        finally:
            self._slots.release()

    def reap(self) -> None:
        """Stop worker processes that stayed idle longer than ``idle`` seconds."""
        now = time.monotonic()
        with self._lock:
            stale = [worker for worker in self._idle if now - worker.used > self.idle]
            self._idle = [worker for worker in self._idle if worker not in stale]
            for worker in stale:
                self._all.discard(worker)
        for worker in stale:
            worker.kill()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            workers = list(self._all)
            self._all.clear()
            self._idle.clear()
        for worker in workers:
            worker.kill()


def image_asset(engine: Any, asset_id: str) -> Asset:
    """The asset, or ``unsupported_type`` when it is not one of the four image formats."""
    with engine.storage.read_batch():
        asset = Asset.model_validate(engine._index().get(asset_id, "asset").raw)
    if asset.kind != "image" or asset.blob.mime_type not in IMAGE_TYPES:
        raise ThumbnailUnavailable("unsupported_type")
    return asset


def read_blob(engine: Any, asset: Asset) -> bytes:
    """The verified original bytes, or ``content_missing`` (missing LFS object, damaged file)."""
    from gdp.asset_api import open_blob

    try:
        with engine.storage.read_batch():
            descriptor, _ = open_blob(engine, asset)
    except FileNotFoundError as error:
        raise ThumbnailUnavailable("content_missing") from error
    except ProjectError as error:
        if error.code in {"attachment_incomplete", "invalid_file"}:
            raise ThumbnailUnavailable("content_missing") from error
        raise
    try:
        chunks: list[bytes] = []
        while chunk := os.read(descriptor, 1024 * 1024):
            chunks.append(chunk)
    finally:
        os.close(descriptor)
    return b"".join(chunks)


Job = Callable[[], None]


class ThumbnailService:
    def __init__(self, settings: ThumbnailSettings, runner: Runner | None = None) -> None:
        self.settings = settings
        self.cache = ThumbnailCache(settings.root)
        self.runner: Runner = runner or ProcessRunner(
            settings.workers, settings.timeout, settings.idle
        )
        self._lock = threading.Lock()
        self._inflight: dict[CacheKey, concurrent.futures.Future[CachedThumbnail]] = {}
        self._transient: dict[CacheKey, str] = {}
        self._queue: queue.PriorityQueue[tuple[int, int, Job | None]] = queue.PriorityQueue()
        self._order = itertools.count()
        self._queued: set[tuple[str, str]] = set()
        self._thread: threading.Thread | None = None
        self._active = 0
        self._closed = False

    # Reading ---------------------------------------------------------------------------------

    def version(self) -> str:
        status, version = self.runner.status()
        if status != "ready":
            raise ThumbnailUnavailable("generator_unavailable", status)
        return version

    def get(
        self, engine: Any, project_id: str, asset_id: str, width: int
    ) -> CachedThumbnail:
        """The thumbnail for an authorized request, made now when missing.

        Raises ``ThumbnailUnavailable`` (with a contract reason) or ``ThumbnailPending``.
        """
        if width not in WIDTHS:
            raise ThumbnailUnavailable("invalid_width")
        asset = image_asset(engine, asset_id)
        key = CacheKey(project_id, asset.blob.sha256, width, self.version())
        return self._make(key, lambda: read_blob(engine, asset), self.settings.wait)

    def _claim(self, key: CacheKey) -> tuple[concurrent.futures.Future[CachedThumbnail], bool]:
        with self._lock:
            future = self._inflight.get(key)
            if future is not None:
                return future, False
            future = concurrent.futures.Future()
            self._inflight[key] = future
            return future, True

    def _cached(self, key: CacheKey) -> CachedThumbnail | None:
        found = self.cache.read(key)
        if isinstance(found, str):
            raise ThumbnailUnavailable(found)
        if found is None and key in self._transient:
            raise ThumbnailUnavailable(self._transient[key], "earlier attempt in this process")
        return found

    def _make(
        self, key: CacheKey, load: Callable[[], bytes], wait: float | None
    ) -> CachedThumbnail:
        found = self._cached(key)
        if found is not None:
            return found
        future, mine = self._claim(key)
        if not mine:
            try:
                return future.result(timeout=wait)
            except concurrent.futures.TimeoutError as error:
                raise ThumbnailPending from error
        try:
            # Another producer may have finished between the read and the claim.
            made = self._cached(key) or self._generate(key, load, wait)
        except BaseException as error:
            future.set_exception(error)
            raise
        else:
            future.set_result(made)
            return made
        finally:
            with self._lock:
                self._inflight.pop(key, None)

    def _generate(
        self, key: CacheKey, load: Callable[[], bytes], wait: float | None
    ) -> CachedThumbnail:
        data = load()
        try:
            made = self.runner.generate(data, key.width, wait=wait)
        except _Transient as error:
            if error.reason != "generator_unavailable":
                self._transient[key] = error.reason
            raise
        except ThumbnailUnavailable as error:
            if error.reason in PERMANENT:
                self.cache.write_failed(key, error.reason)
            raise
        return self.cache.write_ready(key, made)

    # Pre-generation --------------------------------------------------------------------------

    def enqueue(self, engine: Any, project_id: str, asset_id: str) -> None:
        """Queue all widths of a just uploaded or replaced image (does not wait)."""
        self._submit(
            PRIORITY_UPLOAD,
            (project_id, asset_id),
            lambda: self._pregenerate(engine, project_id, asset_id),
        )

    def backfill(self, engine: Any, project_id: str) -> None:
        """Queue a low-priority scan that fills the project's missing thumbnails."""
        self._submit(
            PRIORITY_SCAN,
            (project_id, ""),
            lambda: self._scan(engine, project_id),
        )

    def _submit(self, priority: int, marker: tuple[str, str], job: Job) -> None:
        if not self.settings.pregenerate or self.runner.status()[0] != "ready":
            return
        with self._lock:
            if self._closed or marker in self._queued:
                return
            self._queued.add(marker)
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._run, name="gdp-thumbnails", daemon=True
                )
                self._thread.start()

        def run() -> None:
            with self._lock:
                self._queued.discard(marker)
                self._active += 1
            try:
                job()
            finally:
                with self._lock:
                    self._active -= 1

        self._queue.put((priority, next(self._order), run))

    def _run(self) -> None:
        while True:
            try:
                _, _, job = self._queue.get(timeout=max(self.settings.idle / 2, 0.1))
            except queue.Empty:
                self.runner.reap()
                continue
            if job is None or self._closed:
                return
            try:
                job()
            except Exception:
                LOG.debug("thumbnail pre-generation skipped", exc_info=True)

    def _pregenerate(self, engine: Any, project_id: str, asset_id: str) -> None:
        try:
            asset = image_asset(engine, asset_id)
            version = self.version()
        except ThumbnailUnavailable:
            return
        loaded: list[bytes] = []

        def load() -> bytes:
            if not loaded:
                loaded.append(read_blob(engine, asset))
            return loaded[0]

        for width in WIDTHS:
            if self._closed:
                return
            try:
                self._make(
                    CacheKey(project_id, asset.blob.sha256, width, version), load, None
                )
            except ThumbnailUnavailable as error:
                if error.reason in {"content_missing", "generator_unavailable"}:
                    return
            except ThumbnailPending:
                return

    def _scan(self, engine: Any, project_id: str) -> None:
        version = self.version()
        with engine.storage.read_batch():
            index = engine._index()
            assets = [
                Asset.model_validate(resource.raw)
                for resource in list(index.resources.values())
                if resource.kind == "asset"
            ]
        for asset in assets:
            if asset.kind != "image" or asset.blob.mime_type not in IMAGE_TYPES:
                continue
            keys = [
                CacheKey(project_id, asset.blob.sha256, width, version) for width in WIDTHS
            ]
            if all(self.cache.known(key) or key in self._transient for key in keys):
                continue
            asset_id = asset.id
            self._submit(
                PRIORITY_BACKFILL,
                (project_id, asset_id),
                functools.partial(self._pregenerate, engine, project_id, asset_id),
            )

    def drain(self, timeout: float = 30.0) -> bool:
        """Wait until queued pre-generation is done (tests and diagnostics)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                busy = (
                    bool(self._queued or self._inflight or self._active) or not self._queue.empty()
                )
            if not busy:
                return True
            time.sleep(0.02)
        return False

    def close(self) -> None:
        """Stop with the app; missing thumbnails resume on the next run."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            thread = self._thread
        self._queue.put((PRIORITY_STOP, -1, None))
        self.runner.close()
        if thread is not None:
            thread.join(5)
