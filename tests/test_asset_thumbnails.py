"""Thumbnail cache, single generation per key and worker processes (ADR 0117 stage 5).

The cache and service logic run with a fake runner. The process runner runs real worker
processes: a scripted worker checks the time limit and handshake on every platform, and the
installed ``gdp-thumbnails`` extension (aarch64 locks) makes real thumbnails where present.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from gdp.asset_thumbnails import (
    CachedThumbnail,
    CacheKey,
    ProcessRunner,
    ThumbnailCache,
    ThumbnailPending,
    ThumbnailService,
    ThumbnailSettings,
    _Transient,
    api_reason,
)
from gdp.project_config import ProjectError
from gdp.thumbnail_native import Thumbnail, ThumbnailUnavailable
from test_thumbnail_native import png

SHA = "ab" * 32
INSTALLED = importlib.util.find_spec("gdp_thumbnails") is not None


class FakeRunner:
    def __init__(self, status: tuple[str, str] = ("ready", "9.9.9"), *, fail: str | None = None,
                 gate: threading.Event | None = None) -> None:
        self._status, self.fail, self.gate = status, fail, gate
        self.calls: list[int] = []
        self.closed = False

    def status(self) -> tuple[str, str]:
        return self._status

    def generate(self, data: bytes, width: int, *, wait: float | None) -> Thumbnail:
        self.calls.append(width)
        if self.gate is not None:
            assert self.gate.wait(10)
        if self.fail == "timeout":
            raise _Transient("too_large", "time limit")
        if self.fail is not None:
            raise ThumbnailUnavailable(self.fail)
        return Thumbnail("jpeg", b"\xff\xd8" + data[:4] + bytes([width % 256]), width, width // 2,
                         4000, 2000, False)

    def reap(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def key(width: int = 320, version: str = "9.9.9") -> CacheKey:
    return CacheKey("prj_test", SHA, width, version)


def service(tmp_path: Path, runner: FakeRunner) -> ThumbnailService:
    return ThumbnailService(ThumbnailSettings(root=tmp_path / "cache", pregenerate=False), runner)


def test_cache_key_rejects_paths_and_unknown_widths() -> None:
    for bad in [("../x", SHA, 320), ("prj", "zz", 320), ("prj", SHA, 300)]:
        with pytest.raises(ValueError):
            CacheKey(*bad, "1.0.0")  # type: ignore[arg-type]
    assert key().etag == f'"thumb-{SHA}-w320-g9.9.9-c1"'


def test_cache_round_trip_verifies_bytes_and_keeps_failures(tmp_path: Path) -> None:
    cache = ThumbnailCache(tmp_path / "cache")
    assert cache.read(key()) is None and not cache.known(key())
    made = Thumbnail("webp", b"RIFFdata", 320, 100, 640, 200, True)
    written = cache.write_ready(key(), made)
    found = cache.read(key())
    assert isinstance(found, CachedThumbnail) and found == written
    assert found.media_type == "image/webp" and found.animated and found.etag == key().etag
    folder = tmp_path / "cache" / "prj_test" / SHA[:2]
    assert sorted(path.name for path in folder.iterdir()) == [f"{key().name}.json", f"{key().name}.webp"]
    assert (folder.stat().st_mode & 0o777) == 0o700
    # A damaged image is a miss, never served.
    (folder / f"{key().name}.webp").write_bytes(b"RIFFdatX")
    assert cache.read(key()) is None
    cache.write_failed(key(640), "too_large")
    assert cache.read(key(640)) == "too_large" and cache.known(key(640))
    # A different generator version is a different entry.
    assert cache.read(key(640, "9.9.10")) is None


def test_settings_default_outside_project_state_and_validate(monkeypatch: pytest.MonkeyPatch,
                                                             tmp_path: Path) -> None:
    for name in ("GDP_THUMBNAIL_CACHE_DIR", "GDP_THUMBNAIL_WORKERS", "GDP_THUMBNAIL_PREGENERATE"):
        monkeypatch.delenv(name, raising=False)
    settings = ThumbnailSettings.from_env(tmp_path / "registry")
    assert settings.root == tmp_path / "registry" / "thumbnail-cache"
    assert settings.workers == 2 and settings.pregenerate
    monkeypatch.setenv("GDP_THUMBNAIL_WORKERS", "-1")
    with pytest.raises(ProjectError):
        ThumbnailSettings.from_env(tmp_path)
    monkeypatch.setenv("GDP_THUMBNAIL_WORKERS", "0")
    monkeypatch.setenv("GDP_THUMBNAIL_CACHE_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("GDP_THUMBNAIL_PREGENERATE", "0")
    settings = ThumbnailSettings.from_env(tmp_path)
    assert settings.root == tmp_path / "elsewhere" and settings.workers == 0 and not settings.pregenerate
    assert ProcessRunner(0, 1, 1).status() == ("disabled", "")


def test_concurrent_requests_for_one_key_generate_once(tmp_path: Path) -> None:
    gate = threading.Event()
    runner = FakeRunner(gate=gate)
    thumbnails = service(tmp_path, runner)
    results: list[CachedThumbnail] = []

    def request() -> None:
        results.append(thumbnails._make(key(), lambda: b"\x89PNG", None))

    threads = [threading.Thread(target=request) for _ in range(4)]
    for thread in threads:
        thread.start()
    deadline = time.monotonic() + 5
    while not runner.calls and time.monotonic() < deadline:
        time.sleep(0.01)
    gate.set()
    for thread in threads:
        thread.join(5)
    assert runner.calls == [320]
    assert len(results) == 4 and len({result.data for result in results}) == 1
    # Later requests read the cache.
    assert thumbnails._make(key(), lambda: b"unused", None) == results[0]
    assert runner.calls == [320]


def test_waiting_request_reports_pending_instead_of_blocking(tmp_path: Path) -> None:
    gate = threading.Event()
    runner = FakeRunner(gate=gate)
    thumbnails = service(tmp_path, runner)
    producer = threading.Thread(target=lambda: thumbnails._make(key(), lambda: b"x", None))
    producer.start()
    while not runner.calls:
        time.sleep(0.01)
    with pytest.raises(ThumbnailPending):
        thumbnails._make(key(), lambda: b"x", 0.05)
    gate.set()
    producer.join(5)


def test_permanent_failures_are_cached_and_transient_ones_only_in_memory(tmp_path: Path) -> None:
    runner = FakeRunner(fail="decode_failed")
    thumbnails = service(tmp_path, runner)
    for _ in range(2):
        with pytest.raises(ThumbnailUnavailable) as failed:
            thumbnails._make(key(), lambda: b"x", None)
        assert failed.value.reason == "decode_failed"
    assert runner.calls == [320]
    assert thumbnails.cache.read(key()) == "decode_failed"

    slow = FakeRunner(fail="timeout")
    first = service(tmp_path / "t", slow)
    for _ in range(2):
        with pytest.raises(ThumbnailUnavailable) as failed:
            first._make(key(), lambda: b"x", None)
        assert failed.value.reason == "too_large"
    assert slow.calls == [320] and first.cache.read(key()) is None
    # A restarted service tries again.
    again = service(tmp_path / "t", FakeRunner())
    assert isinstance(again._make(key(), lambda: b"x", None), CachedThumbnail)


def test_missing_content_is_not_cached_and_reasons_map_to_the_contract(tmp_path: Path) -> None:
    runner = FakeRunner()
    thumbnails = service(tmp_path, runner)

    def missing() -> bytes:
        raise ThumbnailUnavailable("content_missing")

    with pytest.raises(ThumbnailUnavailable):
        thumbnails._make(key(), missing, None)
    assert thumbnails.cache.read(key()) is None and runner.calls == []
    assert isinstance(thumbnails._make(key(), lambda: b"x", None), CachedThumbnail)
    assert api_reason("encode_failed") == "decode_failed" and api_reason("too_large") == "too_large"


def test_unavailable_generator_and_unsupported_assets(tmp_path: Path) -> None:
    thumbnails = service(tmp_path, FakeRunner(("not_installed", "")))
    with pytest.raises(ThumbnailUnavailable) as missing:
        thumbnails.version()
    assert missing.value.reason == "generator_unavailable"
    audio = SimpleNamespace(kind="audio", blob=SimpleNamespace(mime_type="audio/wav", sha256=SHA))
    index = SimpleNamespace(get=lambda *_: SimpleNamespace(raw=audio))
    engine = SimpleNamespace(storage=SimpleNamespace(read_batch=threading.Lock), _index=lambda: index)
    import gdp.asset_thumbnails as module

    original = module.Asset
    module.Asset = SimpleNamespace(model_validate=lambda raw: raw)  # type: ignore[assignment]
    try:
        with pytest.raises(ThumbnailUnavailable) as unsupported:
            ThumbnailService(ThumbnailSettings(root=tmp_path / "c"), FakeRunner()).get(
                engine, "prj_test", "asset_1", 320)
    finally:
        module.Asset = original  # type: ignore[assignment]
    assert unsupported.value.reason == "unsupported_type"
    with pytest.raises(ThumbnailUnavailable) as width:
        thumbnails.get(engine, "prj_test", "asset_1", 300)
    assert width.value.reason == "invalid_width"


HANDSHAKE = """
import json, struct, sys, time
out = sys.stdout.buffer
def send(header):
    raw = json.dumps(header).encode()
    out.write(struct.pack(">IQ", len(raw), 0) + raw)
    out.flush()
send({{"status": "ready", "version": "{version}"}})
size = struct.unpack(">IQ", sys.stdin.buffer.read(12))
sys.stdin.buffer.read(size[0] + size[1])
{after}
"""


def scripted(tmp_path: Path, after: str, version: str = "t") -> ProcessRunner:
    script = tmp_path / "worker.py"
    script.write_text(HANDSHAKE.format(version=version, after=after))
    generator = SimpleNamespace(info={"version": "t"})
    return ProcessRunner(1, 0.5, 60, command=[sys.executable, "-I", str(script)],
                         load=lambda: (generator, "ready"))  # type: ignore[arg-type, return-value]


def test_worker_time_limit_kills_the_process(tmp_path: Path) -> None:
    runner = scripted(tmp_path, "time.sleep(60)")
    started = time.monotonic()
    with pytest.raises(_Transient) as stopped:
        runner.generate(b"x", 320, wait=1)
    assert stopped.value.reason == "too_large" and time.monotonic() - started < 10
    assert not runner._all and not runner._idle
    runner.close()


def test_worker_exit_and_mismatched_generator_are_handled(tmp_path: Path) -> None:
    exits = scripted(tmp_path, "sys.exit(3)")
    with pytest.raises(_Transient) as failed:
        exits.generate(b"x", 320, wait=1)
    assert failed.value.reason == "decode_failed"
    exits.close()
    other = tmp_path / "other"
    other.mkdir()
    mismatch = scripted(other, "", version="older")
    with pytest.raises(ThumbnailUnavailable) as unavailable:
        mismatch.generate(b"x", 320, wait=1)
    assert unavailable.value.reason == "generator_unavailable"
    assert mismatch.status()[0] != "ready"
    mismatch.close()


@pytest.mark.skipif(not INSTALLED, reason="gdp-thumbnails is installed only with the aarch64 locks")
def test_installed_generator_in_worker_processes(tmp_path: Path) -> None:
    runner = ProcessRunner(1, 30, 0)
    assert runner.status()[0] == "ready"
    opaque = runner.generate(png(800, 400), 320, wait=10)
    assert opaque.format == "jpeg" and (opaque.width, opaque.height) == (320, 160)
    assert opaque.data.startswith(b"\xff\xd8")
    transparent = runner.generate(png(64, 32, alpha=True), 1280, wait=10)
    assert transparent.format == "webp" and (transparent.width, transparent.height) == (64, 32)
    # One process served both; a bad image fails without stopping it.
    assert len(runner._all) == 1
    with pytest.raises(ThumbnailUnavailable) as bad:
        runner.generate(b"\x89PNG\r\n\x1a\n broken", 320, wait=10)
    assert bad.value.reason in {"decode_failed", "unsupported_type"} and len(runner._all) == 1
    runner.reap()
    assert not runner._all
    runner.close()
