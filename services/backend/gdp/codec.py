"""Conservative Markdown source-span codec, without whole-document reserialization.

Only explicit, supported gd-block/media/sheet containers are editable. Ordinary
unwrapped Markdown and unsupported syntax remain read-only raw source. This is
an M0 codec, not a complete CommonMark parser or an HTML renderer.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass, replace
from typing import cast

import yaml
from pydantic import ValidationError

from gdp.contracts import (
    MEDIA_ALIGNS, MEDIA_SECTION_TEXT_FIELDS, MEDIA_SECTION_TEXT_LIMIT, MEDIA_WIDTH_PATTERN,
    DocumentMetadata, json_digest,
)

_OPEN = re.compile(rb"^:::(?P<kind>[A-Za-z][A-Za-z0-9_-]*)\{(?P<attrs>[^\r\n]*)\}[ \t]*(?:\r?\n)?$")
_CONTAINER = re.compile(rb"^:::(?P<kind>[A-Za-z][A-Za-z0-9_-]*)[^\r\n]*(?:\r?\n)?$")
_CLOSE = re.compile(rb"^:::[ \t]*(?:\r?\n)?$")
_FENCE = re.compile(rb"^ {0,3}(`{3,}|~{3,})([^\r\n]*)")
_ALLOWED = {"gd-block": {"mode"}, "gd-media": {"asset", "align", "width", *MEDIA_SECTION_TEXT_FIELDS}, "gd-sheet": {"sheet", "view"}}
_BLOCK_MODES = frozenset({"loose"})
_ID = re.compile(r"^[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*$")

# Match whole shell-style attribute tokens, including quoted values. Rewriters use
# the byte spans so token-like text inside a quoted value stays untouched.
_ATTR_TOKEN = re.compile(rb"""(?:[^ \t\r\n"'\\]|\\.|"(?:\\.|[^"\\])*"|'[^']*')+""")


def media_attribute_spans(opening: bytes) -> dict[str, tuple[int, int]]:
    match = _OPEN.fullmatch(opening)
    if match is None:
        return {}
    offset = match.start("attrs")
    spans: dict[str, tuple[int, int]] = {}
    for token in _ATTR_TOKEN.finditer(match["attrs"]):
        name, separator, _ = token.group().partition(b"=")
        if separator and re.fullmatch(rb"[A-Za-z_][A-Za-z0-9_-]*", name):
            key = name.decode("ascii")
            spans[key] = offset + token.start(), offset + token.end()
    return spans


def media_layout_valid(attrs: dict[str, str]) -> bool:
    """Every present media layout attribute holds one of its allowed values (ADR 0117)."""
    return (
        ("align" not in attrs or attrs["align"] in MEDIA_ALIGNS)
        and ("width" not in attrs or re.fullmatch(MEDIA_WIDTH_PATTERN, attrs["width"]) is not None)
        and all(len(attrs.get(key, "")) <= MEDIA_SECTION_TEXT_LIMIT for key in MEDIA_SECTION_TEXT_FIELDS)
    )


class RevisionConflict(ValueError):  # noqa: N818 - public conflict contract
    """The selected semantic block version is stale."""


@dataclass(frozen=True)
class Block:
    id: str | None
    kind: str
    start: int
    end: int
    body_start: int
    body_end: int
    body: str
    attrs: dict[str, str]
    digest: str
    editable: bool


@dataclass(frozen=True)
class ParsedDocument:
    source: bytes
    digest: str
    metadata: dict[str, object]
    blocks: tuple[Block, ...]
    diagnostics: tuple[str, ...] = ()

    def to_bytes(self) -> bytes:
        return self.source


def serialize_document(document: ParsedDocument) -> bytes:
    """An unmodified document is exactly its original source, including BOM/CRLF."""
    return document.source


def _block(
    source: bytes,
    start: int,
    end: int,
    body_start: int,
    body_end: int,
    *,
    kind: str = "unsupported/raw",
    block_id: str | None = None,
    attrs: dict[str, str] | None = None,
    editable: bool = False,
) -> Block:
    body = source[body_start:body_end].decode("utf-8")
    attributes = attrs or {}
    digest = json_digest(
        {
            "id": block_id,
            "kind": kind,
            "body": body.replace("\r\n", "\n"),
            "attrs": dict(attributes),
        }
    )
    return Block(
        block_id, kind, start, end, body_start, body_end, body, attributes, digest, editable
    )


def _attrs(raw: bytes) -> tuple[str | None, dict[str, str], bool]:
    try:
        tokens = shlex.split(raw.decode("utf-8"), comments=False, posix=True)
    except ValueError:
        return None, {}, False
    block_id: str | None = None
    attrs: dict[str, str] = {}
    valid = True
    for token in tokens:
        if token.startswith("#"):
            if block_id is not None:
                valid = False
            block_id = token[1:]
            if not _ID.fullmatch(block_id) or not block_id.startswith("blk_"):
                valid = False
        elif "=" in token:
            key, value = token.split("=", 1)
            if not key or key in attrs:
                valid = False
            attrs[key] = value
        else:
            valid = False
    text_fields = attrs.keys() & set(MEDIA_SECTION_TEXT_FIELDS)
    if text_fields:
        values = {key: item.group().partition(b"=")[2]
                  for item in _ATTR_TOKEN.finditer(raw)
                  if (key := item.group().partition(b"=")[0].decode("utf-8")) in text_fields}
        if values.keys() != text_fields:
            return block_id, attrs, False
        for key, quoted in values.items():
            try:
                text = json.loads(quoted)
                if not isinstance(text, str):
                    raise ValueError("section text must be a JSON string")
                text.encode("utf-8")
            except (ValueError, UnicodeError):
                return block_id, attrs, False
            attrs[key] = text
    return block_id, attrs, valid and block_id is not None


def _fence_state(line: bytes, fence: tuple[int, int] | None) -> tuple[int, int] | None:
    match = _FENCE.match(line)
    if match is None:
        return fence
    marker = match.group(1)
    tail = match.group(2).strip()
    if fence is None:
        if marker[0] == ord("`") and b"`" in tail:
            return None
        return marker[0], len(marker)
    if marker[0] == fence[0] and len(marker) >= fence[1] and not tail:
        return None
    return fence


def _table_cells(line: bytes) -> list[bytes] | None:
    """Recognize pipe rows, retaining escaped pipes inside their cells."""
    if re.match(rb"^(?: {4,}|\t)", line):
        return None
    text = line.strip(b" \t\r\n")
    cells: list[bytes] = []
    delimiters: list[int] = []
    start = 0
    escaped = False
    for position, character in enumerate(text):
        if character == ord("\\"):
            escaped = not escaped
            continue
        if character == ord("|") and not escaped:
            cells.append(text[start:position].strip())
            delimiters.append(position)
            start = position + 1
        escaped = False
    if not delimiters:
        return None
    cells.append(text[start:].strip())
    if delimiters[0] == 0:
        cells.pop(0)
    if delimiters[-1] == len(text) - 1:
        cells.pop()
    return cells or None


@dataclass(frozen=True)
class MarkdownBodyIssue:
    rule: str
    line: int
    snippet: str = ""


_PROPOSAL_LINK = re.compile(r"\]\s*\(|\]\s*\[|\[\[|\b(?:https?|file|javascript|data):", re.IGNORECASE)
_TASK_ITEM = re.compile(rb"(?:^|\s)(?:[-*+]|[0-9]+[.)])\s+\[[ xX]\]")
_LIST_ITEM = re.compile(rb"^ *(?:[-*+]|[0-9]+[.)])\s+\S")
_NESTED_LIST_ITEM = re.compile(rb"^ {2,}(?:[-*+]|[0-9]+[.)])\s+\S")
_RAW_HTML = re.compile(
    rb"<(?:!|\?|/[A-Za-z]|[A-Za-z][A-Za-z0-9-]*(?:\s[^>\r\n]*=|[\s/]*>)"
    rb"|(?:[A-Za-z][A-Za-z0-9+.-]*:[^\s<>]*|[^\s<>@]+@[^\s<>@]+)>)"
    rb"|^\s*<[A-Za-z][A-Za-z0-9-]*\s*$"
)


def _strip_inline_code(line: bytes) -> bytes:
    """Replace single-line CommonMark inline code spans with spaces."""
    if b"`" not in line:
        return line
    out = bytearray()
    index = 0
    length = len(line)
    while index < length:
        if line[index] != ord("`"):
            out.append(line[index])
            index += 1
            continue
        end = index
        while end < length and line[end] == ord("`"):
            end += 1
        tick_len = end - index
        close = end
        matched = -1
        while close < length:
            next_tick = line.find(b"`", close)
            if next_tick < 0:
                break
            run_end = next_tick
            while run_end < length and line[run_end] == ord("`"):
                run_end += 1
            if run_end - next_tick == tick_len:
                matched = run_end
                break
            close = run_end
        if matched >= 0:
            out.extend(b" " * (matched - index))
            index = matched
        else:
            out.extend(line[index:end])
            index = end
    return bytes(out)


def _issue_snippet(line: bytes) -> str:
    text = line.decode("utf-8", errors="replace").rstrip("\r\n")
    return text if len(text) <= 120 else text[:117] + "..."


def markdown_body_issues(
    body: bytes,
    *,
    allow_tables: bool = False,
    proposal: bool = False,
    strict: bool = True,
    limit: int = 50,
) -> list[MarkdownBodyIssue]:
    """Collect unsupported Markdown lines using the codec's own fence and table rules.

    With ``strict=False``, only container-breaking directives (``:::`` / ``{{gd-``) and an
    unclosed code fence are rejected so ordinary Markdown (``<ID>``, ``[x, z]``, checklists,
    footnotes, HTML, math, etc.) can be saved verbatim (ADR 0125).
    """
    fence: tuple[int, int] | None = None
    fence_line = 0
    trailing_bracket_line = None
    in_list = False
    lines = body.splitlines(keepends=True)
    table_lines: set[int] = set()
    issues: list[MarkdownBodyIssue] = []

    def record(rule: str, line_no: int, raw_line: bytes) -> bool:
        issues.append(MarkdownBodyIssue(rule, line_no, _issue_snippet(raw_line)))
        return len(issues) >= limit

    for index, line in enumerate(lines):
        previous = fence
        fence = _fence_state(line, fence)
        if previous is None and fence is not None:
            fence_line = index + 1
        if previous is not None or fence is not None:
            trailing_bracket_line = None
            in_list = False
            continue
        if proposal and _FENCE.match(line):
            if record("invalid_code_fence", index + 1, line):
                return issues
            continue
        plain = _strip_inline_code(line)
        if b"{{gd-" in plain or re.match(rb"^\s*:::", line):
            if record("directive", index + 1, line):
                return issues
            continue
        if not strict:
            continue
        if _TASK_ITEM.search(plain):
            if record("task_list", index + 1, line):
                return issues
            continue
        if _RAW_HTML.search(plain):
            if record("html", index + 1, line):
                return issues
            continue
        if proposal:
            # Keep Unicode word boundaries used by previously accepted proposals.
            text = line.decode("utf-8").strip()
            if trailing_bracket_line is not None and text.startswith(("(", "[")):
                if record("link_or_reference", trailing_bracket_line, lines[trailing_bracket_line - 1]):
                    return issues
                continue
            if _PROPOSAL_LINK.search(text):
                if record("link_or_reference", index + 1, line):
                    return issues
                continue
            if text:
                trailing_bracket_line = index + 1 if text.endswith("]") else None
        if b"|" in plain and index not in table_lines:
            if not allow_tables or index + 1 >= len(lines):
                if record("table", index + 1, line):
                    return issues
                continue
            header = _table_cells(line)
            delimiter = _table_cells(lines[index + 1])
            if (
                not header
                or not delimiter
                or len(header) != len(delimiter)
                or any(not re.fullmatch(rb":?-{3,}:?", cell) for cell in delimiter)
            ):
                if record("table", index + 1, line):
                    return issues
                continue
            table_lines.update({index, index + 1})
            row_index = index + 2
            bad_table = False
            while row_index < len(lines) and b"|" in lines[row_index]:
                row = _table_cells(lines[row_index])
                if row is None or len(row) != len(header):
                    bad_table = True
                    if record("table", row_index + 1, lines[row_index]):
                        return issues
                    break
                table_lines.add(row_index)
                row_index += 1
            if bad_table:
                continue
        nested_list = in_list and bool(_NESTED_LIST_ITEM.match(line))
        if (
            re.search(rb"\[\^[^\]]+\]", plain)
            or re.match(rb"^\s*\$\$", line)
            or re.match(rb"^ {0,3}\[[^\]]+\]:", line)
            # Keep image/footnote/math/shortcut-ref/indented-code conservative so
            # unknown Markdown stays read-only instead of losing structure on edit.
            or b"![" in plain
            or re.search(rb"\[[^\]\r\n]*\](?!\()", plain)
            or (not nested_list and re.match(rb"^(?: {4,}|\t)\S", line))
            or b"$" in plain
            or re.search(rb"\\[([]", plain)
            or re.search(rb"\{[:.#]", plain)
        ):
            if record("unsupported_markdown", index + 1, line):
                return issues
            continue
        if not line.strip():
            continue
        if nested_list or (not re.match(rb"^(?: {4,}|\t)", line) and _LIST_ITEM.match(line)):
            in_list = True
        elif not re.match(rb"^ +", line):
            in_list = False
    if fence is not None and len(issues) < limit:
        issues.append(MarkdownBodyIssue("unclosed_code_fence", fence_line, _issue_snippet(lines[fence_line - 1])))
    return issues


def markdown_body_issue(
    body: bytes,
    *,
    allow_tables: bool = False,
    proposal: bool = False,
    strict: bool = True,
) -> MarkdownBodyIssue | None:
    """Locate the first unsupported line using the codec's own fence and table rules."""
    found = markdown_body_issues(body, allow_tables=allow_tables, proposal=proposal, strict=strict, limit=1)
    return found[0] if found else None


def _supported_body(body: bytes, *, allow_tables: bool = False, strict: bool = True) -> bool:
    return markdown_body_issue(body, allow_tables=allow_tables, strict=strict) is None


def _media_body(body: bytes) -> bool:
    # Media context is displayed as literal text, not interpreted as Markdown
    # or HTML. Preserve its punctuation and text while protecting the enclosing
    # directive from closing/nesting injection.
    return not any(re.match(rb"^\s*:::", line) for line in body.splitlines())


def _metadata(
    source: bytes, lines: list[bytes], offsets: list[int]
) -> tuple[dict[str, object], int, tuple[str, ...]]:
    if not lines or lines[0].removeprefix(b"\xef\xbb\xbf").strip() != b"---":
        return {}, 0, ("missing document front matter; raw source retained",)
    for index in range(1, len(lines)):
        if lines[index].strip() == b"---":
            end = offsets[index] + len(lines[index])
            try:
                raw = yaml.safe_load(b"".join(lines[1:index]))
                # Prevent duplicate keys being silently accepted by YAML loaders.
                node = yaml.compose(b"".join(lines[1:index]), Loader=yaml.SafeLoader)
                if isinstance(node, yaml.MappingNode):
                    keys = [key.value for key, _ in node.value]
                    if len(keys) != len(set(keys)):
                        raise ValueError("duplicate front matter key")
                value = DocumentMetadata.model_validate(raw)
                return cast("dict[str, object]", value.model_dump()), end, ()
            except (yaml.YAMLError, ValidationError, ValueError) as exc:
                return (
                    {},
                    end,
                    (f"invalid front matter ({type(exc).__name__}); raw source retained",),
                )
    return {}, len(source), ("unterminated front matter; raw source retained",)


def parse_document(source: bytes, *, allow_tables: bool = False) -> ParsedDocument:
    source.decode("utf-8")  # Invalid encoding is never guessed or rewritten.
    if len(source) > 8 * 1024 * 1024:
        raise ValueError("M0 document limit is 8 MiB")
    lines = source.splitlines(keepends=True)
    offsets: list[int] = []
    cursor = 0
    for line in lines:
        offsets.append(cursor)
        cursor += len(line)
    metadata, content_start, diagnostics = _metadata(source, lines, offsets)
    blocks: list[Block] = []
    raw_start = content_start
    index = 0
    fence: tuple[int, int] | None = None
    while index < len(lines):
        start = offsets[index]
        if start < content_start:
            index += 1
            continue
        line = lines[index]
        previous = fence
        fence = _fence_state(line, fence)
        opener = (
            (_OPEN.match(line) or _CONTAINER.match(line))
            if previous is None and fence is None
            else None
        )
        if opener is None:
            index += 1
            continue
        close_index = index + 1
        inner_fence: tuple[int, int] | None = None
        literal_media = opener.group("kind") == b"gd-media"
        nested = 0
        has_nested = False
        while close_index < len(lines):
            inner = lines[close_index]
            previous_inner = None if literal_media else inner_fence
            inner_fence = None if literal_media else _fence_state(inner, inner_fence)
            if previous_inner is None and inner_fence is None:
                if _CONTAINER.match(inner):
                    nested += 1
                    has_nested = True
                elif _CLOSE.match(inner):
                    if nested == 0:
                        break
                    nested -= 1
            close_index += 1
        if close_index == len(lines):
            # Keep an unclosed directive and everything after it opaque.
            break
        if raw_start < start:
            blocks.append(_block(source, raw_start, start, raw_start, start))
        body_start = start + len(line)
        body_end = offsets[close_index]
        end = body_end + len(lines[close_index])
        block_id, attrs, valid = _attrs(opener.groupdict().get("attrs", b""))
        kind = opener.group("kind").decode("ascii")
        supported = valid and kind in _ALLOWED and not has_nested
        if supported:
            loose = kind == "gd-block" and allow_tables and attrs.get("mode") == "loose"
            valid_block_attrs = (
                kind != "gd-block"
                or not attrs
                or (allow_tables and set(attrs) == {"mode"} and attrs.get("mode") in _BLOCK_MODES)
            )
            supported = (
                not bool(attrs.keys() - _ALLOWED[kind])
                and valid_block_attrs
                and (
                    _media_body(source[body_start:body_end]) if kind == "gd-media"
                    else _supported_body(source[body_start:body_end], allow_tables=allow_tables, strict=not loose)
                )
            )
            if kind == "gd-media":
                supported = supported and bool(
                    re.fullmatch(r"asset_[A-Za-z0-9][A-Za-z0-9_-]*", attrs.get("asset", ""))
                ) and media_layout_valid(attrs)
            elif kind == "gd-sheet":
                supported = supported and bool(
                    re.fullmatch(r"sheet_[A-Za-z0-9][A-Za-z0-9_-]*", attrs.get("sheet", ""))
                )
                if "view" in attrs:
                    supported = supported and bool(
                        re.fullmatch(r"view_[A-Za-z0-9][A-Za-z0-9_-]*", attrs["view"])
                    )
                supported = supported and not source[body_start:body_end].strip()
        blocks.append(
            _block(
                source,
                start,
                end,
                body_start,
                body_end,
                kind=kind if supported else "unsupported/raw",
                block_id=block_id,
                attrs=attrs,
                editable=supported and not diagnostics and kind != "gd-sheet",
            )
        )
        index = close_index + 1
        raw_start = end
    if raw_start < len(source):
        blocks.append(_block(source, raw_start, len(source), raw_start, len(source)))
    ids = [block.id for block in blocks if block.id is not None]
    if len(set(ids)) != len(ids):
        diagnostics += ("duplicate block ID; document is read-only",)
        blocks = [replace(block, editable=False) for block in blocks]
    return ParsedDocument(
        source, hashlib.sha256(source).hexdigest(), metadata, tuple(blocks), diagnostics
    )


def replace_block(
    source: bytes,
    block_id: str,
    expected_digest: str,
    body: str,
    *,
    allow_tables: bool = False,
    strict: bool = True,
) -> bytes:
    document = parse_document(source, allow_tables=allow_tables)
    targets = [block for block in document.blocks if block.id == block_id]
    if len(targets) != 1:
        raise ValueError("block ID must resolve uniquely")
    target = targets[0]
    if target.digest != expected_digest:
        raise RevisionConflict("block digest is stale")
    if not target.editable:
        raise ValueError("unsupported/raw block is read-only")
    if body == target.body:
        return source
    replacement = body.encode("utf-8")
    already_loose = target.kind == "gd-block" and allow_tables and target.attrs.get("mode") == "loose"
    use_loose = target.kind == "gd-block" and allow_tables and (not strict or already_loose)
    if target.kind == "gd-media":
        ok = _media_body(replacement)
    elif use_loose:
        ok = _supported_body(replacement, allow_tables=allow_tables, strict=False)
    else:
        ok = _supported_body(replacement, allow_tables=allow_tables, strict=True)
    if not ok:
        raise ValueError("replacement includes unsupported Markdown or directive syntax")
    if replacement and not replacement.endswith(b"\n"):
        replacement += b"\r\n" if b"\r\n" in source[target.start : target.body_start] else b"\n"
    opening = source[target.start : target.body_start]
    needs_loose_attr = (
        target.kind == "gd-block"
        and use_loose
        and not already_loose
        and not _supported_body(replacement, allow_tables=allow_tables, strict=True)
    )
    if needs_loose_attr:
        close = opening.rfind(b"}")
        opening = opening[:close] + b' mode="loose"' + opening[close:]
    result = source[: target.start] + opening + replacement + source[target.body_end :]
    reparsed = parse_document(result, allow_tables=allow_tables)
    updated = [block for block in reparsed.blocks if block.id == block_id]
    if len(updated) != 1 or not updated[0].editable:
        raise ValueError("replacement would corrupt block structure")
    return result
