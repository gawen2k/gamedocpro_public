"""Classify preserved UTF8 MD and add only a new document's metadata header."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Literal

import yaml

from gdp.codec import ParsedDocument, parse_document
from gdp.contracts import DocumentMetadata
from gdp.document_import_contracts import DocumentImportIssue, DocumentImportIssueCode
from gdp.document_import_source import MAX_DOCUMENT_BYTES
from gdp.project_config import ProjectError

TIMEOUT_SECONDS = 20
_BOM = b"\xef\xbb\xbf"


@dataclass
class ParsedDocumentImport:
    document: ParsedDocument | None = None
    errors: list[DocumentImportIssue] = field(default_factory=list)
    error_count: int = 0
    kind: Literal["plain", "parkd", "invalid"] = "invalid"


def _invalid(code: DocumentImportIssueCode, document: ParsedDocument | None = None) -> ParsedDocumentImport:
    return ParsedDocumentImport(document, [DocumentImportIssue(code=code)], 1, "invalid")


def _parkd_header(raw: bytes) -> bool:
    lines = raw.removeprefix(_BOM).splitlines()
    if not lines or lines[0].strip() != b"---":
        return False
    header = []
    for line in lines[1:]:
        if line.strip() == b"---":
            break
        header.append(line)
    # Inspect YAML nodes so quoted keys and flow mappings retain their identity.
    # Ordinary author/frontmatter remains plain body content.
    source = b"\n".join(header)
    try:
        node = yaml.compose(source.decode("utf-8"), Loader=yaml.SafeLoader)
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if isinstance(key, yaml.ScalarNode) and (key.value == "format_version" or
                        key.value == "id" and isinstance(value, yaml.ScalarNode) and value.value.startswith("doc_")):
                    return True
    except (yaml.YAMLError, ValueError, RecursionError):
        pass
    # Malformed YAML must not downgrade an apparent GameDocPro identity to plain MD.
    return bool(re.search(rb"(?m)(?:^|[,{])[ \t]*[\"']?(?:format_version[\"']?[ \t]*:|id[\"']?[ \t]*:[ \t]*[\"']?doc_)", source))



def parse_source(raw: bytes) -> ParsedDocumentImport:
    deadline = time.monotonic() + TIMEOUT_SECONDS
    if type(raw) is not bytes or len(raw) > MAX_DOCUMENT_BYTES:
        return _invalid("file_limit")
    if time.monotonic() >= deadline:
        return _invalid("operation_size")
    try:
        raw.decode("utf-8")
    except UnicodeError:
        return _invalid("invalid_utf8")
    try:
        parsed = parse_document(raw, allow_tables=True)
        if time.monotonic() >= deadline:
            return _invalid("operation_size")
        if any("duplicate block ID" in message for message in parsed.diagnostics):
            return _invalid("duplicate_block", parsed)
        if parsed.metadata:
            if parsed.diagnostics:
                return _invalid("invalid_metadata", parsed)
            return ParsedDocumentImport(parsed, kind="parkd")
        if _parkd_header(raw):
            return _invalid("invalid_metadata", parsed)
        return ParsedDocumentImport(parsed, kind="plain")
    except (ValueError, TypeError, RecursionError, OverflowError, yaml.YAMLError):
        return _invalid("invalid_metadata")


def materialize_new(raw: bytes, *, document_id: str, title: str, module: str, status: str) -> bytes:
    parsed = parse_source(raw)
    if parsed.errors:
        raise ProjectError("document_import_" + parsed.errors[0].code, "가져온 MD 원본의 형식과 한도를 확인해 주세요.", 422)
    assert parsed.document is not None
    if parsed.kind != "plain" or any(block.id for block in parsed.document.blocks):
        raise ProjectError("document_import_embedded_id", "고정 자료·블록 ID가 없는 일반 MD만 새 문서로 가져올 수 있습니다.", 422)
    if (not isinstance(title, str) or not title.strip() or len(title) > 200
            or not isinstance(module, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", module)):
        raise ProjectError("document_import_invalid_metadata", "새 문서의 제목·분류를 지정해 주세요.", 422)
    try:
        metadata = DocumentMetadata.model_validate({"format_version": 1, "id": document_id, "title": title,
            "module": module, "status": status, "summary": "", "tags": [], "aliases": [], "related_ids": []})
    except ValueError as error:
        raise ProjectError("document_import_invalid_metadata", "새 문서의 고정 ID와 메타데이터를 확인해 주세요.", 422) from error
    body = raw.removeprefix(_BOM)
    first_newline = re.search(rb"\r\n|\n", body)
    newline = first_newline.group() if first_newline else b"\n"
    front = yaml.safe_dump(metadata.model_dump(), allow_unicode=True, sort_keys=False).encode("utf-8")
    header = b"---\n" + front + b"---\n\n"
    if newline == b"\r\n":
        header = header.replace(b"\n", newline)
    result = (_BOM if raw.startswith(_BOM) else b"") + header + body
    if len(result) > MAX_DOCUMENT_BYTES:
        raise ProjectError("document_import_file_limit", "메타데이터를 포함한 새 문서가 8 MiB 한도를 넘었습니다.", 413)
    final = parse_source(result)
    if final.kind != "parkd" or final.errors:
        raise ProjectError("document_import_invalid_metadata", "원문을 보존한 새 문서의 메타데이터를 확인하지 못했습니다.", 422)
    return result
