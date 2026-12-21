"""Top-level headings of a text block body, exactly as the web block viewer draws them.

The viewer (``apps/web/src/DocumentBlock.tsx``) renders block bodies with ``marked.lexer``
(marked 4.3, GFM). marked differs from CommonMark in places that matter for an outline: a
Setext heading takes every non-empty line before its ``===``/``---`` underline (even list,
quote or fence lines), a bare ``#`` does not interrupt a paragraph, and list items end by
rules of their own. This module ports marked's top-level block loop with the same regular
expressions (JS ``$`` without the multiline flag becomes ``\\Z``) so the outline names what
the screen shows. HTML blocks and link reference definitions are not ported: the codec
refuses both in text blocks, the only blocks this is used for.

``tests/fixtures/markdown-headings.json`` pins the behaviour; ``tests/test_codec.py`` checks
this module and ``apps/web/src/markdownHeadings.test.ts`` checks marked against it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class MarkdownHeading:
    level: int
    text: str
    line: int


_HR = r" {0,3}(?:(?:-[\t ]*){3,}|(?:_[ \t]*){3,}|(?:\*[ \t]*){3,})(?:\n+|\Z)"
_TABLE = (r" *([^\n ].*\|.*)\n {0,3}(?:\| *)?(:?-+:? *(?:\| *:?-+:? *)*)(?:\| *)?"
          r"(?:\n((?:(?! *\n|" + _HR + r"| {0,3}#{1,6} | {0,3}>| {4}[^\n]"
          r"| {0,3}(?:`{3,}(?=[^`\n]*\n)|~{3,})[^\n]*\n| {0,3}(?:[*+-]|1[.)]) ).*(?:\n|\Z))*)\n*|\Z)")
_INTERRUPT = (_HR + r"| {0,3}#{1,6} | {0,3}>| {0,3}(?:`{3,}(?=[^`\n]*\n)|~{3,})[^\n]*\n"
              r"| {0,3}(?:[*+-]|1[.)]) | +\n")
# The quote's lazy continuation uses the normal paragraph (no table interruption); the top level uses GFM's.
_PARAGRAPH = r"[^\n]+(?:\n(?!" + _INTERRUPT + r")[^\n]+)*"
_GFM_PARAGRAPH = re.compile(r"([^\n]+(?:\n(?!" + _INTERRUPT + "|" + _TABLE + r")[^\n]+)*)")

_NEWLINE = re.compile(r"(?: *(?:\n|\Z))+")
_CODE = re.compile(r"(?: {4}[^\n]+(?:\n(?: *(?:\n|\Z))*)?)+")
_FENCES = re.compile(r" {0,3}(`{3,}(?=[^`\n]*(?:\n|\Z))|~{3,})([^\n]*)(?:\n|\Z)(?:|([\s\S]*?)(?:\n|\Z))"
                     r"(?: {0,3}\1[~`]* *(?=\n|\Z)|\Z)")
_HEADING = re.compile(r" {0,3}(#{1,6})(?=\s|\Z)(.*)(?:\n+|\Z)")
_HR_RE = re.compile(_HR)
_BLOCKQUOTE = re.compile(r"(?: {0,3}> ?(?:" + _PARAGRAPH + r"|[^\n]*)(?:\n|\Z))+")
_LIST = re.compile(r"( {0,3}(?:[*+-]|\d{1,9}[.)]))([ \t][^\n]+?)?(?:\n|\Z)")
_TABLE_RE = re.compile(_TABLE)
_LHEADING = re.compile(r"((?:.|\n(?!\n))+?)\n {0,3}(=+|-+) *(?:\n+|\Z)")
_TEXT = re.compile(r"[^\n]+")


def _cells(row: str) -> int:
    """Number of header cells, as marked's ``splitCells`` counts them."""
    spaced = re.sub(r"(\\*)\|", lambda match: match.group(0) if len(match.group(1)) % 2 else match.group(1) + " |", row)
    cells = spaced.split(" |")
    if not cells[0].strip():
        cells.pop(0)
    if cells and not cells[-1].strip():
        cells.pop()
    return len(cells)


def _first_non_space(text: str) -> int:
    match = re.search(r"[^ ]", text)
    return -1 if match is None else match.start()


def _list_length(src: str) -> int:
    """Characters of one list starting at ``src``, following marked's ``list`` tokenizer."""
    start = _LIST.match(src)
    assert start is not None
    bullet = start.group(1).strip()
    ordered = len(bullet) > 1
    item_bullet = r"\d{1,9}" + re.escape(bullet[-1]) if ordered else re.escape(bullet)
    item_re = re.compile(r"( {0,3}" + item_bullet + r")((?:[\t ][^\n]*)?(?:\n|\Z))")
    consumed = 0
    rest = src
    while rest:
        item = item_re.match(rest)
        if item is None or _HR_RE.match(rest):
            break
        raw = item.group(0)
        rest = rest[len(raw):]
        content = item.group(2)
        line = re.sub(r"^\t+", lambda tabs: "   " * len(tabs.group(0)), content.split("\n", 1)[0])
        next_line = rest.split("\n", 1)[0]
        indent = _first_non_space(content)
        indent = 1 if indent > 4 else indent
        indent += len(item.group(1))
        consumed += len(raw)
        if not line and re.fullmatch(r" *", next_line):  # an item begins with at most one blank line
            taken = min(len(next_line) + 1, len(rest))
            consumed += taken
            rest = rest[taken:]
            continue
        limit = " {0," + str(min(3, indent - 1)) + "}" if indent >= 1 else r" \{0,-1\}"
        next_bullet = re.compile(limit + r"(?:[*+-]|\d{1,9}[.)])(?:(?:[ \t][^\n]*)?(?:\n|\Z))")
        hr = re.compile(limit + r"(?:(?:- *){3,}|(?:_ *){3,}|(?:\* *){3,})(?:\n+|\Z)")
        fences = re.compile(limit + r"(?:```|~~~)")
        heading = re.compile(limit + "#")
        blank = False
        while rest:
            raw_line = rest.split("\n", 1)[0]
            if fences.match(raw_line) or heading.match(raw_line) or next_bullet.match(raw_line) or hr.match(rest):
                break
            lazy = _first_non_space(raw_line) < indent and bool(raw_line.strip())
            if lazy and (blank or _first_non_space(line) >= 4 or fences.match(line) or heading.match(line)
                         or hr.match(line)):
                break
            if not blank and not raw_line.strip():
                blank = True
            taken = min(len(raw_line) + 1, len(rest))
            consumed += taken
            rest = rest[taken:]
            line = raw_line[indent:]
    return consumed


def markdown_headings(body: bytes) -> tuple[MarkdownHeading, ...]:
    """Top-level ATX and Setext headings of ``body`` as marked draws them, in order.

    ``line`` is the 1-based line where the heading starts; ``text`` keeps its inline Markdown
    with each line trimmed. Headings inside fences, quotes and list items are not listed."""
    src = body.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    src = re.sub(r"^( *)(\t+)", lambda match: match.group(1) + "    " * len(match.group(2)), src, flags=re.M)
    headings: list[MarkdownHeading] = []
    position = counted = 0
    line = 1

    def line_at(offset: int) -> int:
        nonlocal counted, line
        line += src.count("\n", counted, offset)
        counted = offset
        return line

    skipped = (_CODE, _FENCES)
    while position < len(src):
        if (match := _NEWLINE.match(src, position)) and match.end() > position:
            position = match.end()
        elif any(match := pattern.match(src, position) for pattern in skipped):
            assert match is not None
            position = match.end()
        elif match := _HEADING.match(src, position):
            text = match.group(2).strip()
            if text.endswith("#"):
                trimmed = text.rstrip("#")
                if not trimmed or trimmed.endswith(" "):
                    text = trimmed.strip()
            headings.append(MarkdownHeading(len(match.group(1)), text, line_at(position)))
            position = match.end()
        elif (match := _HR_RE.match(src, position)) or (match := _BLOCKQUOTE.match(src, position)):
            position = match.end()
        elif _LIST.match(src, position):
            position += max(1, _list_length(src[position:]))
        elif (match := _TABLE_RE.match(src, position)) and _cells(match.group(1)) == len(
                re.split(r" *\| *", re.sub(r"^ *|\| *$", "", match.group(2)))):
            position = match.end()
        elif match := _LHEADING.match(src, position):
            text = "\n".join(item.strip() for item in match.group(1).split("\n"))
            headings.append(MarkdownHeading(1 if match.group(2).startswith("=") else 2, text, line_at(position)))
            position = match.end()
        else:
            match = _GFM_PARAGRAPH.match(src, position) or _TEXT.match(src, position)
            position = max(position + 1, match.end()) if match is not None else position + 1
    return tuple(headings)
