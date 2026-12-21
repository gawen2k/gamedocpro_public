"""Readable document file names: ``docs/<module>/<title>--<short ID>.md`` (ADR 0126).

The fixed ID inside the file is the document's identity. A file name is only a label for people:
nothing here, and nothing that uses it, finds a document by its file name. Files named
``<document ID>.md`` (the rule before ADR 0126) stay valid and keep working.
"""

from __future__ import annotations

import posixpath
import re
import unicodedata
from collections.abc import Iterable
from typing import Literal

from gdp.codec import parse_document

NameStyle = Literal["title", "id"]
UNTITLED = "제목 없음"  # i18n-ignore: stored default document title, not a displayed message
MAX_TITLE_BYTES = 120
_DOCUMENT_PATH = re.compile(r"docs/(?:[^/]+/)*[^/]+\.md\Z")
# Characters the portable archive rules, Windows or relative Markdown links cannot carry.
_FORBIDDEN = re.compile(r'[\\/:*?"<>|#%]')
_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?\Z", re.I)


def is_document_path(path: str) -> bool:
    """A document original, whatever its file name is."""
    return bool(_DOCUMENT_PATH.fullmatch(path))


def source_document_id(source: bytes | None) -> str | None:
    """The fixed document ID written in an original, or ``None`` when it cannot be read."""
    if source is None:
        return None
    try:
        value = parse_document(source, allow_tables=True).metadata.get("id")
    except (ValueError, TypeError, UnicodeDecodeError):
        return None
    return value if isinstance(value, str) and value.startswith("doc_") else None


def same_folder(left: str, right: str) -> bool:
    """Whether two paths differ at most by file name, so relative links keep their meaning."""
    return posixpath.dirname(left) == posixpath.dirname(right)


def _readable(title: str) -> str:
    text = unicodedata.normalize("NFC", title)
    # Control, surrogate and line/paragraph separator characters never reach a path.
    text = "".join(" " if unicodedata.category(char) in {"Cc", "Cs", "Zl", "Zp"} else char for char in text)
    text = " ".join(_FORBIDDEN.sub(" ", text).split()).strip(". ")
    if len(text.encode("utf-8")) > MAX_TITLE_BYTES:
        text = text.encode("utf-8")[:MAX_TITLE_BYTES].decode("utf-8", "ignore")
        # Do not leave half of a joined emoji or a base letter without its marks' joiner.
        text = text.rstrip("\u200d\ufe0f").strip(". ")
    if not text:
        return UNTITLED
    return "_" + text if _RESERVED.fullmatch(text) else text


def _candidates(document_id: str, title: str) -> list[str]:
    value = document_id.removeprefix("doc_")
    label = _readable(title)
    shorts = dict.fromkeys((value[:8], value[:13], value))
    return [f"{label}--{short}.md" for short in shorts]


def document_filename(document_id: str, title: str, taken: Iterable[str] = ()) -> str:
    """The readable file name, with a longer ID part only if ``taken`` already has the shorter one.

    ``taken`` holds the other file names of the same folder; they are compared without case, as
    Windows, macOS and the portable backup archive do."""
    used = {unicodedata.normalize("NFC", name).casefold() for name in taken}
    names = _candidates(document_id, title)
    return next((name for name in names if name.casefold() not in used), names[-1])


def names_in(folder: str, paths: Iterable[str], *, excluding: str | None = None) -> list[str]:
    """File names directly inside ``folder`` among ``paths`` (``excluding`` one's own path)."""
    return [posixpath.basename(path) for path in paths if path != excluding and posixpath.dirname(path) == folder]


def document_path(module: str, document_id: str, title: str, paths: Iterable[str]) -> str:
    """Where a new (or moved) document is written, given the project's current paths."""
    folder = f"docs/{module}"
    return f"{folder}/{document_filename(document_id, title, names_in(folder, paths))}"


def has_current_name(path: str, document_id: str, title: str) -> bool:
    """Whether the file already carries this title; any ID length counts, so names do not flap."""
    return posixpath.basename(path) in _candidates(document_id, title)


def aligned_path(path: str, document_id: str, title: str, paths: Iterable[str], style: NameStyle = "title") -> str:
    """The path with its file name brought to ``style``; the folder never changes."""
    folder = posixpath.dirname(path)
    if style == "id":
        return f"{folder}/{document_id}.md"
    if has_current_name(path, document_id, title):
        return path
    return f"{folder}/{document_filename(document_id, title, names_in(folder, paths, excluding=path))}"


def carries_issued_id(path: str, document_id: str) -> bool:
    """Whether a new file's name belongs to this issued ID, by either naming rule."""
    name = posixpath.basename(path)
    value = document_id.removeprefix("doc_")
    return name == f"{document_id}.md" or any(name.endswith(f"--{short}.md") for short in (value[:8], value[:13], value))


def is_new_document_path(path: str, module: str, document_id: str, title: str) -> bool:
    """A path this app may write a new document to. An import prepared before ADR 0126 kept the ID name."""
    return posixpath.dirname(path) == f"docs/{module}" and (
        posixpath.basename(path) == f"{document_id}.md" or has_current_name(path, document_id, title))
