"""Heading-addressed section lookup, reading and edit planning (ADR 0125).

Sections are derived deterministically from a document's text blocks (``gd-block``) using
``gdp.markdown_outline`` so heading boundaries match ``get_document_outline`` and the web
block viewer. Fixed block IDs remain the authoritative identity: section edits compile into
standard block operations (``replace_block``, ``insert_blocks``, ``delete_block``) and pass
through the Mutation Engine with ``expected_digest`` and reference protection.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from gdp.codec import Block, ParsedDocument
from gdp.markdown_outline import markdown_headings
from gdp.markdown_split import split_markdown_by_heading
from gdp.project_config import ProjectError

_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class IndexedHeading:
    level: int
    text: str
    path: str
    block_index: int
    block_id: str
    line: int  # 1-based line inside block.body


@dataclass(frozen=True)
class SectionSlice:
    heading: IndexedHeading
    end_block_index: int
    end_line: int | None  # 1-based exclusive line inside end_block.body, or None for whole block
    block_indices: tuple[int, ...]
    text: str
    section_digest: str


def _normalize_heading(text: str) -> str:
    return _WS.sub(" ", text.strip()).casefold()


def _normalize_path(text: str) -> str:
    return " > ".join(_normalize_heading(part) for part in text.split(">"))


def index_document_headings(document: ParsedDocument) -> list[IndexedHeading]:
    """All top-level headings in text blocks, each annotated with its ``Parent > Child`` path."""
    headings: list[IndexedHeading] = []
    stack: list[tuple[int, str]] = []
    for block_index, block in enumerate(document.blocks):
        if block.kind != "gd-block" or block.id is None:
            continue
        for item in markdown_headings(block.body.encode("utf-8")):
            while stack and stack[-1][0] >= item.level:
                stack.pop()
            stack.append((item.level, item.text))
            path = " > ".join(label for _, label in stack)
            headings.append(
                IndexedHeading(
                    level=item.level,
                    text=item.text,
                    path=path,
                    block_index=block_index,
                    block_id=block.id,
                    line=item.line,
                )
            )
    return headings


def _available_summary(headings: list[IndexedHeading]) -> list[dict[str, object]]:
    return [
        {
            "level": item.level,
            "text": item.text,
            "path": item.path,
            "block_id": item.block_id,
            "line": item.line,
        }
        for item in headings[:50]
    ]


def find_heading(
    document: ParsedDocument,
    query: str,
    *,
    level: int | None = None,
) -> tuple[list[IndexedHeading], int]:
    """Locate one heading index by exact text/path or normalized match.

    Raises 404 ``section_missing`` when absent or 409 ``ambiguous_heading`` when multiple
    headings match equally.
    """
    headings = index_document_headings(document)
    candidates = [(idx, item) for idx, item in enumerate(headings) if level is None or item.level == level]
    raw = query.strip()
    is_path = ">" in raw

    tiers: tuple[list[tuple[int, IndexedHeading]], ...]
    if is_path:
        exact = [(idx, item) for idx, item in candidates if item.path == raw]
        norm_q = _normalize_path(raw)
        folded = [(idx, item) for idx, item in candidates if _normalize_path(item.path) == norm_q]
        suffix = [
            (idx, item)
            for idx, item in candidates
            if _normalize_path(item.path).endswith(" > " + norm_q)
        ]
        tiers = (exact, folded, suffix)
    else:
        exact = [(idx, item) for idx, item in candidates if item.text.strip() == raw]
        norm_q = _normalize_heading(raw)
        folded = [(idx, item) for idx, item in candidates if _normalize_heading(item.text) == norm_q]
        tiers = (exact, folded)

    for matches in tiers:
        if len(matches) == 1:
            return headings, matches[0][0]
        if len(matches) > 1:
            raise ProjectError(
                "ambiguous_heading",
                f"제목 '{raw}'과 일치하는 장이 {len(matches)}개 있습니다. '상위 > 하위' 경로나 level로 좁혀 주세요.",
                409,
                details={
                    "heading": raw,
                    "matches": [
                        {
                            "level": item.level,
                            "text": item.text,
                            "path": item.path,
                            "block_id": item.block_id,
                            "line": item.line,
                        }
                        for _, item in matches[:20]
                    ],
                },
            )
    raise ProjectError(
        "section_missing",
        f"문서에서 제목 '{raw}'을 찾을 수 없습니다.",
        404,
        details={"heading": raw, "headings": _available_summary(headings)},
    )


def _body_lines(block: Block) -> list[str]:
    return block.body.replace("\r\n", "\n").splitlines(keepends=True)


def resolve_section(
    document: ParsedDocument,
    query: str,
    *,
    level: int | None = None,
    include_subsections: bool = True,
) -> SectionSlice:
    """Compute the exact block/line span and concatenated Markdown text of one section."""
    headings, position = find_heading(document, query, level=level)
    target = headings[position]
    stop: IndexedHeading | None = None
    for nxt in headings[position + 1 :]:
        if not include_subsections or nxt.level <= target.level:
            stop = nxt
            break

    if stop is None:
        end_block_index = len(document.blocks) - 1
        end_line: int | None = None
    elif stop.block_index == target.block_index or stop.line > 1:
        end_block_index = stop.block_index
        end_line = stop.line
    else:
        end_block_index = stop.block_index - 1
        end_line = None

    indices: list[int] = []
    pieces: list[str] = []
    for idx in range(target.block_index, end_block_index + 1):
        block = document.blocks[idx]
        if block.id is None and not block.body.strip():
            continue
        indices.append(idx)
        lines = _body_lines(block)
        start_zero = target.line - 1 if idx == target.block_index else 0
        end_zero = (end_line - 1) if (idx == end_block_index and end_line is not None) else len(lines)
        piece = "".join(lines[start_zero:end_zero])
        pieces.append(piece.rstrip("\n"))

    text = "\n\n".join(piece for piece in pieces if piece)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return SectionSlice(
        heading=target,
        end_block_index=end_block_index,
        end_line=end_line,
        block_indices=tuple(indices),
        text=text,
        section_digest=digest,
    )


def _leading_heading_line(block: Block, line_no: int) -> str:
    lines = _body_lines(block)
    idx = max(0, line_no - 1)
    if idx >= len(lines):
        return ""
    first = lines[idx].rstrip("\n")
    # Preserve Setext underline if present on the next line.
    if idx + 1 < len(lines) and re.fullmatch(r" {0,3}(?:=+|-+) *", lines[idx + 1].rstrip("\n")):
        return first + "\n" + lines[idx + 1].rstrip("\n")
    return first


def _starts_with_heading(text: str) -> bool:
    stripped = text.lstrip("\r\n")
    if not stripped:
        return False
    headings = markdown_headings(stripped.encode("utf-8"))
    return bool(headings and headings[0].line == 1)


def _join_segments(parts: list[str]) -> str:
    cleaned = [part.rstrip("\n") for part in parts if part.strip()]
    return ("\n\n".join(cleaned) + "\n") if cleaned else ""


def plan_replace_section(
    document: ParsedDocument,
    query: str,
    body: str,
    *,
    level: int | None = None,
    include_subsections: bool = True,
    preserve_heading: bool = True,
    split_heading_level: int | None = None,
    strict: bool = True,
) -> tuple[SectionSlice, list[dict[str, object]], int]:
    """Compile a section replacement into standard ``edit_document`` operations.

    Returns ``(section_slice, raw_operations_needing_ids, new_block_count)``.
    The first block's fixed ID is preserved via ``replace_block``. Any trailing blocks inside
    the section are removed via ``delete_block`` (subject to ``block_referenced`` protection),
    refusing to drop non-text/read-only blocks implicitly.
    """
    section = resolve_section(document, query, level=level, include_subsections=include_subsections)
    start_block = document.blocks[section.heading.block_index]
    assert start_block.id is not None
    if start_block.kind != "gd-block" or not start_block.editable:
        raise ProjectError("readonly_block", "대상 장의 시작 블록은 편집할 수 없는 블록입니다.", 409,
                           details={"block_id": start_block.id})

    normalized_body = body.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if preserve_heading and not _starts_with_heading(normalized_body):
        original_heading = _leading_heading_line(start_block, section.heading.line)
        normalized_body = (original_heading + "\n\n" + normalized_body) if normalized_body else original_heading

    chunks = (
        split_markdown_by_heading(normalized_body, max_level=split_heading_level)
        if split_heading_level is not None
        else [normalized_body]
    )

    start_lines = _body_lines(start_block)
    prefix = "".join(start_lines[: section.heading.line - 1])
    same_block = section.end_block_index == section.heading.block_index
    suffix_in_start = "".join(start_lines[section.end_line - 1 :]) if (same_block and section.end_line is not None) else ""

    operations: list[dict[str, object]] = []
    new_block_count = 0

    if same_block:
        if len(chunks) == 1:
            combined = _join_segments([prefix, chunks[0], suffix_in_start])
            operations.append({
                "op": "replace_block",
                "block_id": start_block.id,
                "body": combined,
                "strict": strict,
            })
        else:
            first_body = _join_segments([prefix, chunks[0]])
            operations.append({
                "op": "replace_block",
                "block_id": start_block.id,
                "body": first_body,
                "strict": strict,
            })
            trailing_chunks = list(chunks[1:])
            if suffix_in_start.strip():
                trailing_chunks[-1] = _join_segments([trailing_chunks[-1], suffix_in_start])
            operations.append({
                "op": "insert_blocks",
                "after_block_id": start_block.id,
                "bodies": trailing_chunks,
                "strict": strict,
            })
            new_block_count += len(trailing_chunks)
        return section, operations, new_block_count

    # Multi-block section: replace start block, insert extra chunks, handle tail blocks.
    first_body = _join_segments([prefix, chunks[0]])
    operations.append({
        "op": "replace_block",
        "block_id": start_block.id,
        "body": first_body,
        "strict": strict,
    })
    if len(chunks) > 1:
        extra = list(chunks[1:])
        operations.append({
            "op": "insert_blocks",
            "after_block_id": start_block.id,
            "bodies": extra,
            "strict": strict,
        })
        new_block_count += len(extra)

    for idx in range(section.heading.block_index + 1, section.end_block_index + 1):
        block = document.blocks[idx]
        if block.id is None:
            continue
        is_partial_end = idx == section.end_block_index and section.end_line is not None
        if is_partial_end:
            assert section.end_line is not None
            if block.kind != "gd-block" or not block.editable:
                raise ProjectError("readonly_block", "장의 끝 블록이 편집할 수 없는 블록입니다.", 409,
                                   details={"block_id": block.id})
            tail = "".join(_body_lines(block)[section.end_line - 1 :])
            operations.append({
                "op": "replace_block",
                "block_id": block.id,
                "body": tail,
                "strict": strict,
            })
        else:
            if block.kind in {"gd-media", "gd-sheet"}:
                raise ProjectError(
                    "non_text_block",
                    "이 장 안에 미디어·시트 삽입 블록이 있어 replace_section으로 덮어쓸 수 없습니다. "
                    "edit_document로 명시적으로 수정해 주세요.",
                    409,
                    details={"block_id": block.id},
                )
            if block.kind != "gd-block" or not block.editable:
                raise ProjectError(
                    "readonly_block",
                    "이 장 안에 읽기 전용 원문 블록이 있어 replace_section으로 덮어쓸 수 없습니다.",
                    409,
                    details={"block_id": block.id},
                )
            operations.append({"op": "delete_block", "block_id": block.id})
    return section, operations, new_block_count


def plan_append_to_section(
    document: ParsedDocument,
    query: str,
    body: str,
    *,
    level: int | None = None,
    include_subsections: bool = True,
    as_new_block: bool = True,
    strict: bool = True,
) -> tuple[SectionSlice, list[dict[str, object]], int]:
    """Compile appending content to the end of a section into standard block operations."""
    section = resolve_section(document, query, level=level, include_subsections=include_subsections)
    addition = body.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not addition:
        raise ProjectError("invalid_request", "추가할 본문(body)을 입력해 주세요.", 422)

    # Find the last block containing the section.
    end_block = document.blocks[section.end_block_index]
    partial_end = section.end_line is not None

    if partial_end:
        assert end_block.id is not None and section.end_line is not None
        if end_block.kind != "gd-block" or not end_block.editable:
            raise ProjectError("readonly_block", "장의 끝 블록은 편집할 수 없는 블록입니다.", 409,
                               details={"block_id": end_block.id})
        lines = _body_lines(end_block)
        before = "".join(lines[: section.end_line - 1])
        after = "".join(lines[section.end_line - 1 :])
        combined = _join_segments([before, addition, after])
        return section, [{
            "op": "replace_block",
            "block_id": end_block.id,
            "body": combined,
            "strict": strict,
        }], 0

    # Whole block ends the section.
    last_identified = next(
        (document.blocks[idx] for idx in reversed(section.block_indices) if document.blocks[idx].id is not None),
        None,
    )
    assert last_identified is not None and last_identified.id is not None

    if as_new_block or last_identified.kind != "gd-block" or not last_identified.editable:
        return section, [{
            "op": "insert_blocks",
            "after_block_id": last_identified.id,
            "bodies": [addition],
            "strict": strict,
        }], 1

    combined = _join_segments([last_identified.body, addition])
    return section, [{
        "op": "replace_block",
        "block_id": last_identified.id,
        "body": combined,
        "strict": strict,
    }], 0
