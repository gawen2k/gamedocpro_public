"""Response headers of the built web screen and the fingerprint of its current build."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from html.parser import HTMLParser
from pathlib import Path
from typing import TypedDict

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'self'; object-src 'none'",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
}
_UI_INDEX_LIMIT = 1024 * 1024
_UI_ASSET_LIMIT = 128
_UI_ASSET_PATH_LIMIT = 512
_UI_ASSET_PATH = re.compile(
    r"/assets/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)*[A-Za-z0-9_-][A-Za-z0-9_.-]*"
)


class UIVersion(TypedDict):
    schema_version: int
    assets: list[str]
    fingerprint: str


class _UIIndex(HTMLParser):
    """Match only the initial root-relative module and stylesheet references."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.assets: set[str] = set()
        self.modules: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # Browsers keep the first occurrence of a duplicated HTML attribute.
        values: dict[str, str | None] = {}
        for name, value in attrs:
            values.setdefault(name, value)
        module = tag == "script" and (values.get("type") or "").strip().lower() == "module"
        stylesheet = tag == "link" and "stylesheet" in (values.get("rel") or "").lower().split()
        if not module and not stylesheet:
            return
        value = values.get("src" if module else "href")
        if value is None:
            return
        path = value.strip()
        if not path.startswith("/assets/"):
            return
        if (
            len(path) > _UI_ASSET_PATH_LIMIT
            or not _UI_ASSET_PATH.fullmatch(path)
            or not path.endswith(".js" if module else ".css")
        ):
            raise ValueError("Invalid initial UI asset reference")
        self.assets.add(path)
        if module:
            self.modules.add(path)
        if len(self.assets) > _UI_ASSET_LIMIT:
            raise ValueError("Too many initial UI asset references")


def _ui_asset_exists(directory: Path, path: str) -> None:
    candidate = directory
    for part in path.removeprefix("/").split("/"):
        candidate /= part
        if candidate.is_symlink():
            raise ValueError("UI assets must not be symlinks")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_relative_to(directory) or not resolved.is_file():
        raise ValueError("UI assets must be regular files inside the current build")


def ui_version(directory: Path) -> UIVersion:
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("The current UI build is unavailable")
    descriptor = os.open(directory / "index.html", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or not 0 < metadata.st_size <= _UI_INDEX_LIMIT:
            raise ValueError("Invalid current UI index")
        raw = source.read(_UI_INDEX_LIMIT + 1)
    if len(raw) > _UI_INDEX_LIMIT:
        raise ValueError("The current UI index is too large")
    parsed = _UIIndex()
    parsed.feed(raw.decode("utf-8"))
    parsed.close()
    if not parsed.modules:
        raise ValueError("The current UI index has no initial module")
    assets = sorted(parsed.assets)
    for path in assets:
        _ui_asset_exists(directory, path)
    # ASCII-only paths make this byte-for-byte equivalent to JSON.stringify.
    canonical = json.dumps(assets, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
    return {"schema_version": 1, "assets": assets, "fingerprint": hashlib.sha256(canonical).hexdigest()}
