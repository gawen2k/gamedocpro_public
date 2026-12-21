"""Test helper: find document originals by the fixed ID inside them, never by file name (ADR 0126)."""
from __future__ import annotations

from pathlib import Path

from gdp.document_names import source_document_id


def document_files(repo: Path, document_id: str | None = None) -> list[Path]:
    """Readable originals under ``docs/``, only ``document_id``'s when given."""
    found = []
    for path in sorted((repo / "docs").rglob("*.md")):
        value = source_document_id(path.read_bytes())
        if value is not None and document_id in {None, value}:
            found.append(path)
    return found


def document_file(repo: Path, document_id: str) -> Path:
    [path] = document_files(repo, document_id)
    return path


def document_relative(repo: Path, document_id: str) -> str:
    return document_file(repo, document_id).relative_to(repo).as_posix()
