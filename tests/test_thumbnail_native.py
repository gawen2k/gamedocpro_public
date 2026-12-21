"""Server-side thumbnail generator loading (ADR 0117 section 4, stage 4).

Without an installed extension the app has no generator and shows originals. On aarch64 hosts the
locked ``gdp-thumbnails`` wheel may be installed and must match this checkout. With a
wheel built in this worktree (``GDP_THUMBNAILS_WHEEL``), the temporary loader checks the build
identity and makes JPEG/WebP thumbnails. Those parts run only where the extension exists.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import struct
import zipfile
import zlib
from pathlib import Path

import pytest
from gdp import thumbnail_native
from gdp.thumbnail_native import (
    NATIVE_VERSION,
    SOURCE_DIR,
    Generator,
    ThumbnailUnavailable,
    load,
    load_wheel,
    source_digest,
)

WHEEL = os.environ.get("GDP_THUMBNAILS_WHEEL", "")
native = pytest.mark.skipif(
    not WHEEL, reason="set GDP_THUMBNAILS_WHEEL to a wheel built in this worktree"
)


def png(width: int, height: int, *, alpha: bool = False) -> bytes:
    """A real PNG built with the standard library (red left half, blue right half)."""
    rows = bytearray()
    for _ in range(height):
        rows.append(0)
        for x in range(width):
            pixel = (200, 20, 20) if x < width // 2 else (20, 20, 200)
            rows.extend(pixel + ((0 if alpha and x == 0 else 255,) if alpha else ()))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", width, height, 8, 6 if alpha else 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows)))
        + chunk(b"IEND", b"")
    )


INSTALLED = importlib.util.find_spec("gdp_thumbnails") is not None


def test_without_an_installed_extension_there_is_no_generator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def missing(name: str) -> object:
        raise ImportError(name)

    monkeypatch.setattr(thumbnail_native.importlib, "import_module", missing)
    assert load() == (None, "not_installed")


@pytest.mark.skipif(not INSTALLED, reason="the locked extension is supplied on aarch64 hosts only")
def test_the_locked_extension_matches_this_checkout() -> None:
    generator, reason = load()
    assert reason == "ready" and generator is not None
    assert generator.info["version"] == NATIVE_VERSION
    assert generator.info["source_sha256"] == source_digest()
    made = generator.generate(png(1000, 500), 640)
    assert (made.format, made.width, made.height) == ("jpeg", 640, 320)


@native
def test_built_wheel_loads_and_makes_jpeg_and_webp_thumbnails(tmp_path: Path) -> None:
    generator, reason = load_wheel(Path(WHEEL), tmp_path)
    assert reason == "ready" and isinstance(generator, Generator)
    assert generator.info["version"] == NATIVE_VERSION
    assert generator.info["source_sha256"] == source_digest()

    opaque = generator.generate(png(1000, 500), 320)
    assert (opaque.format, opaque.media_type, opaque.width, opaque.height) == (
        "jpeg",
        "image/jpeg",
        320,
        160,
    )
    assert opaque.data.startswith(b"\xff\xd8") and not opaque.animated
    transparent = generator.generate(png(400, 200, alpha=True), 640)
    assert (transparent.format, transparent.width, transparent.height) == ("webp", 400, 200)
    assert transparent.data[:4] == b"RIFF" and transparent.data[8:12] == b"WEBP"
    example = next((Path(__file__).resolve().parents[1] / "examples/assets/blobs").rglob("*.png"))
    assert generator.generate(example.read_bytes(), 1280).width >= 1

    for data, width, expected in (
        (b"<svg/>", 320, "unsupported_type"),
        (png(10, 10)[:40], 320, "decode_failed"),
        (png(10, 10), 500, "invalid_width"),
    ):
        with pytest.raises(ThumbnailUnavailable) as caught:
            generator.generate(data, width)
        assert caught.value.reason == expected
    with pytest.raises(ThumbnailUnavailable) as caught:
        generator.generate(png(1000, 500), 320, max_pixels=1000)
    assert caught.value.reason == "too_large"


@native
def test_a_wheel_from_other_sources_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = tmp_path / "crate"
    shutil.copytree(SOURCE_DIR, copy, ignore=shutil.ignore_patterns("target"))
    (copy / "build.rs").write_text((copy / "build.rs").read_text() + "\n// other checkout\n")
    (tmp_path / "load").mkdir()
    generator, reason = load_wheel(Path(WHEEL), tmp_path / "load", sources=copy)
    assert generator is None and reason == "source_mismatch"
    monkeypatch.setattr(thumbnail_native, "NATIVE_VERSION", "9.9.9")
    (tmp_path / "again").mkdir()
    assert load_wheel(Path(WHEEL), tmp_path / "again", sources=None) == (None, "version_mismatch")


def test_wheel_loader_refuses_archives_without_one_extension(tmp_path: Path) -> None:
    fake = tmp_path / "fake.whl"
    with zipfile.ZipFile(fake, "w") as archive:
        archive.writestr("gdp_thumbnails/__init__.py", "")
    with pytest.raises(ValueError):
        load_wheel(fake, tmp_path)
