"""MD interpretation never normalizes original body, BOM, EOL or EOF bytes."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from gdp.codec import parse_document
from gdp.document_import_codec import materialize_new, parse_source
from gdp.project_config import ProjectError


def new(raw: bytes, **kwargs) -> bytes:
    return materialize_new(raw, document_id="doc_issued", title="명시 제목", module="design", status=kwargs.get("status", "draft"))


@pytest.mark.parametrize("raw", [b"", b"# title\nlast", b"\xef\xbb\xbf# title\r\nlast", b"a\r\nb\nc\rno-final-newline",
    b'<script>opaque()</script>\n![raw](image.png)\n{{gd-unknown}}', b"---\nauthor: Writer\ntitle: ordinary\n---\nbody"])
def test_plain_new_header_insertion_keeps_the_complete_body_byte_sequence(raw) -> None:
    parsed = parse_source(raw)
    assert parsed.kind == "plain" and not parsed.errors and parsed.document.source == raw
    result = new(raw)
    final = parse_document(result, allow_tables=True)
    assert final.metadata["id"] == "doc_issued" and final.metadata["module"] == "design"
    assert final.metadata["title"] == "명시 제목" and result.endswith(raw.removeprefix(b"\xef\xbb\xbf"))
    assert result.startswith(b"\xef\xbb\xbf") == raw.startswith(b"\xef\xbb\xbf")
    first = result.removeprefix(b"\xef\xbb\xbf").find(b"---", 3)
    header = result.removeprefix(b"\xef\xbb\xbf")[:first]
    if b"\r\n" in raw and raw.find(b"\r\n") == raw.find(b"\n") - 1:
        assert b"\n" not in header.replace(b"\r\n", b"")


def test_valid_parkd_source_stays_exact_and_cannot_be_copied_as_a_new_document() -> None:
    raw = new(b"<div>unsupported</div>\r\nlast")
    parsed = parse_source(raw)
    assert parsed.kind == "parkd" and parsed.document.source == raw and not parsed.errors
    with pytest.raises(ProjectError) as failure:
        new(raw)
    assert failure.value.code == "document_import_embedded_id"


@pytest.mark.parametrize("raw,code", [(b"\xff", "invalid_utf8"), (b"---\nformat_version: 1\nid: doc_stolen\n---\nbody", "invalid_metadata"),
    (b"---\nid: doc_stolen\ninvalid header", "invalid_metadata"), (b"---\nformat_version: 1\nformat_version: 2\n---", "invalid_metadata")])
def test_parkd_looking_invalid_headers_are_not_silently_imported_as_plain(raw, code) -> None:
    parsed = parse_source(raw)
    assert parsed.kind == "invalid" and [error.code for error in parsed.errors] == [code]


def test_plain_source_with_app_block_identity_requires_an_explicit_existing_document() -> None:
    raw = b":::gd-block{#blk_existing}\nbody\n:::\n"
    assert parse_source(raw).kind == "plain"
    with pytest.raises(ProjectError) as failure:
        new(raw)
    assert failure.value.code == "document_import_embedded_id"


def test_duplicate_block_ids_are_reported_even_when_the_source_is_plain() -> None:
    raw = b":::gd-block{#blk_duplicate}\na\n:::\n" * 2
    assert parse_source(raw).errors[0].code == "duplicate_block"


def test_exact_raw_limit_and_larger_projection_are_distinct_and_budget_failure_is_safe() -> None:
    assert parse_source(b"x" * 8388608).kind == "plain"
    assert parse_source(b"x" * 8388609).errors[0].code == "file_limit"
    with pytest.raises(ProjectError) as failure:
        new(b"x" * 8388608)
    assert failure.value.status == 413
    with patch("gdp.document_import_codec.TIMEOUT_SECONDS", 0):
        assert parse_source(b"body").errors[0].code == "operation_size"


@pytest.mark.parametrize("raw", [b'---\n"format_version": 2\n"id": doc_invalid\n---\nbody',
    b"---\n{format_version: 2, id: doc_invalid}\n---\nbody"])
def test_quoted_and_flow_parkd_identity_cannot_be_downgraded_to_plain(raw) -> None:
    parsed = parse_source(raw)
    assert parsed.kind == "invalid" and [item.code for item in parsed.errors] == ["invalid_metadata"]
