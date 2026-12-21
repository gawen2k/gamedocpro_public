"""Load the server-side Rust thumbnail generator (ADR 0117 section 4).

Thumbnails are made only on the server; browsers just receive them. The generator is the
``gdp_thumbnails`` extension built from ``native/gdp-thumbnails``. The app uses an installed
extension only when its version matches and, in a source checkout, its embedded source digest
matches this checkout. Otherwise there is no generator (``generator_unavailable``) and the web
shows originals as before (ADR 0117 amendment 2) instead of stopping.

``load_wheel`` is a temporary loader for tests and development: it loads a wheel built in the
worktree without installing it into the managed ``.venv``.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.machinery
import importlib.util
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

NATIVE_VERSION = "0.1.0"
SOURCE_DIR = Path(__file__).resolve().parents[3] / "native" / "gdp-thumbnails"
WIDTHS = (320, 640, 1280)
MAX_PIXELS = 50_000_000
MAX_ALLOC = 512 * 1024 * 1024
MEDIA_TYPES = {"jpeg": "image/jpeg", "webp": "image/webp"}
_MODULE = "gdp_thumbnails"
# An extension initializes once per process; a wheel loaded again reuses its module.
_LOADED: dict[str, ModuleType] = {}


class ThumbnailUnavailable(Exception):  # noqa: N818 - public reason contract
    """No thumbnail for this image; ``reason`` is the HTTP contract's reason code."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class Thumbnail:
    format: str
    data: bytes
    width: int
    height: int
    source_width: int
    source_height: int
    animated: bool

    @property
    def media_type(self) -> str:
        return MEDIA_TYPES[self.format]


def source_digest(root: Path = SOURCE_DIR) -> str | None:
    """The digest ``build.rs`` embeds, or ``None`` when this install has no crate sources."""
    if not (root / "Cargo.toml").is_file():
        return None
    names = ["Cargo.toml", "Cargo.lock", "build.rs"]
    names += [
        path.relative_to(root).as_posix() for path in (root / "src").rglob("*.rs") if path.is_file()
    ]
    digest = hashlib.sha256()
    for name in sorted(names):
        path = root / name
        data = path.read_bytes() if path.is_file() else b""
        digest.update(f"{name}\n{len(data)}\n".encode())
        digest.update(data)
    return digest.hexdigest()


class Generator:
    """A verified extension module."""

    def __init__(self, module: ModuleType, info: dict[str, str]) -> None:
        self._module = module
        self.info = info

    def generate(
        self, data: bytes, width: int, *, max_pixels: int = MAX_PIXELS, max_alloc: int = MAX_ALLOC
    ) -> Thumbnail:
        if width not in WIDTHS:
            raise ThumbnailUnavailable("invalid_width")
        try:
            made: dict[str, Any] = self._module.generate(data, width, max_pixels, max_alloc)
        except ValueError as error:
            reason, _, detail = str(error).partition(": ")
            raise ThumbnailUnavailable(reason or "decode_failed", detail) from error
        return Thumbnail(
            str(made["format"]),
            bytes(made["data"]),
            int(made["width"]),
            int(made["height"]),
            int(made["source_width"]),
            int(made["source_height"]),
            bool(made["animated"]),
        )


def _verified(module: ModuleType, sources: Path | None) -> tuple[Generator | None, str]:
    info = {str(key): str(value) for key, value in module.build_info().items()}
    if info.get("version") != NATIVE_VERSION:
        return None, "version_mismatch"
    expected = source_digest(sources) if sources is not None else None
    if expected is not None and info.get("source_sha256") != expected:
        return None, "source_mismatch"
    return Generator(module, info), "ready"


def load(sources: Path | None = SOURCE_DIR) -> tuple[Generator | None, str]:
    """The installed generator and ``"ready"``, or ``None`` and why it is unavailable."""
    try:
        module = importlib.import_module(_MODULE)
    except ImportError:
        return None, "not_installed"
    return _verified(module, sources)


def load_wheel(
    wheel: Path, into: Path, sources: Path | None = SOURCE_DIR
) -> tuple[Generator | None, str]:
    """Load a worktree-built wheel from ``into`` (a fresh directory) without installing it."""
    with zipfile.ZipFile(wheel) as archive:
        members = [
            name
            for name in archive.namelist()
            if PurePosixPath(name).parts[:1] == (_MODULE,) and name.endswith(".so")
        ]
        if len(members) != 1 or ".." in PurePosixPath(members[0]).parts:
            raise ValueError("wheel must hold exactly one gdp_thumbnails extension")
        data = archive.read(members[0])
    key = hashlib.sha256(data).hexdigest()
    module = _LOADED.get(key)
    if module is None:
        target = into / PurePosixPath(members[0]).name
        target.write_bytes(data)
        spec = importlib.util.spec_from_file_location(
            _MODULE, target, loader=importlib.machinery.ExtensionFileLoader(_MODULE, str(target))
        )
        if spec is None or spec.loader is None:
            raise ValueError("cannot load the extension")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _LOADED[key] = module
    return _verified(module, sources)
