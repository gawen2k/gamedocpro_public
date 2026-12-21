"""Deterministic Markdown splitting by top-level heading level (ADR 0125).

Uses the same heading scanner as ``get_document_outline`` (``gdp.markdown_outline``), so
headings inside fenced code blocks, blockquotes and lists never trigger a block split.
"""

from __future__ import annotations

from itertools import pairwise

from gdp.markdown_outline import markdown_headings
from gdp.project_config import ProjectError


def split_markdown_by_heading(
    markdown: str,
    *,
    max_level: int | None = 2,
    max_blocks: int = 200,
) -> list[str]:
    """Split ``markdown`` before every top-level heading whose level is ``<= max_level``.

    When ``max_level`` is ``None``, the document stays a single block. A leading empty slice
    before a heading on line 1 is dropped; internal whitespace and newlines inside every
    resulting block are preserved. Raises ``too_many_blocks`` (422) if the split exceeds
    ``max_blocks``.
    """
    normalized = markdown.removeprefix("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if max_level is None:
        return [normalized]
    if not 1 <= max_level <= 6:
        raise ProjectError("invalid_request", "split_heading_level은 1~6 또는 null이어야 합니다.", 422)
    lines = normalized.splitlines(keepends=True)
    if not lines:
        return [""]
    headings = markdown_headings(normalized.encode("utf-8"))
    cut_lines = sorted({
        heading.line - 1
        for heading in headings
        if heading.level <= max_level and 0 < heading.line - 1 < len(lines)
    })
    if not cut_lines:
        return [normalized]
    boundaries = [0, *cut_lines, len(lines)]
    chunks: list[str] = []
    for start, end in pairwise(boundaries):
        chunk = "".join(lines[start:end]).rstrip("\n")
        if start == 0 and not chunk.strip():
            continue
        chunks.append(chunk)
    if not chunks:
        return [""]
    if len(chunks) > max_blocks:
        raise ProjectError(
            "too_many_blocks",
            f"제목을 기준으로 나눈 블록이 {len(chunks)}개로 한도({max_blocks}개)를 넘습니다. "
            "split_heading_level을 더 상위 단계로 낮추거나 문서를 나누어 주세요.",
            422,
            details={"block_count": len(chunks), "max_blocks": max_blocks},
        )
    return chunks
