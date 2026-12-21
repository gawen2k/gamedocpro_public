"""Independent bytes-preserving projection and closed public review contracts."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from gdp.document_import_contracts import DocumentImportPrepareInput, DocumentImportSourceView
from gdp.document_import_logic import project_source
from gdp.document_import_api import source_preview

EXAMPLES=Path(__file__).resolve().parents[1]/"examples"


def payload(**fields):
    return DocumentImportPrepareInput.model_validate({"request_id":"req_prepare","source_id":"idsource_"+"a"*32,
        "expected_source_sha256":"a"*64,"mode":"new","title":"가져온 문서","module":"imported","status":"draft",**fields})


@pytest.mark.parametrize("raw",[b"",b"# ordinary\n\nraw paragraph",b"\xef\xbb\xbf# BOM\r\nlast",b"first\r\nsecond\nlast",b"<script>alert(1)</script>\n",b"'quotes' \\\nno EOF"])
def test_new_preserves_every_body_byte_and_declares_only_new_metadata(raw):
    result=project_source(payload(),raw,issued_id="doc_issued")
    assert not result.error_count and result.document_id=="doc_issued" and result.path=="docs/imported/가져온 문서--issued.md"
    assert result.projected.endswith(raw.removeprefix(b"\xef\xbb\xbf"))
    assert result.projected.startswith(b"\xef\xbb\xbf")==raw.startswith(b"\xef\xbb\xbf")
    assert result.mutation["sha256"]==hashlib.sha256(result.projected).hexdigest()


def test_existing_parkd_id_never_silently_becomes_new_document():
    raw=(EXAMPLES/"documents/reference.md").read_bytes()
    result=project_source(payload(),raw,issued_id="doc_issued")
    assert result.error_count and result.errors[0].code=="embedded_id" and result.mutation is None


@pytest.mark.parametrize("change,code",[("id","identity_conflict"),("module","module_mismatch"),("block","block_set")])
def test_replace_preserves_document_identity_module_and_block_id_set(change,code):
    raw=(EXAMPLES/"documents/reference.md").read_bytes()
    new=raw.replace(b"doc_example",b"doc_other",1) if change=="id" else raw.replace(b"module: exploration",b"module: other",1) if change=="module" else raw.replace(b"blk_overview",b"blk_other",1)
    result=project_source(payload(mode="replace",target_document_id="doc_example"),new,issued_id=None,current_path="docs/renamed/original.md",current_raw=raw)
    assert result.error_count and result.errors[0].code==code


def test_replace_retains_raw_bytes_and_actual_renamed_path():
    raw=(EXAMPLES/"documents/reference.md").read_bytes()
    new=raw.replace("120".encode(),"140".encode())
    result=project_source(payload(mode="replace",target_document_id="doc_example"),new,issued_id=None,current_path="docs/renamed/원문.md",current_raw=raw)
    assert not result.error_count and result.projected==new and result.path=="docs/renamed/원문.md"
    assert result.mutation["expected_digest"]==hashlib.sha256(raw).hexdigest()


def test_plain_source_cannot_replace_fixed_metadata_document():
    result=project_source(payload(mode="replace",target_document_id="doc_example"),b"ordinary",issued_id=None,current_path="docs/a.md",current_raw=(EXAMPLES/"documents/reference.md").read_bytes())
    assert result.errors[0].code=="invalid_metadata"


def test_source_preview_preserves_raw_escape_bounds_and_metadata_truncation():
    raw=(EXAMPLES/"documents/reference.md").read_bytes().replace(b"title:",b"title: "+b"t"*900+b" #",1)
    source=DocumentImportSourceView(id="idsource_"+"a"*32,project_id="proj_import",storage_mode="local",request_id="req_source",
        sha256=hashlib.sha256(raw).hexdigest(),size_bytes=len(raw),created_at="2026-10-15T00:00:00Z")
    result=source_preview(raw,source)
    assert len(result.model_dump_json().encode())<1048576
    assert result.preview.metadata_truncated and len(result.preview.title)==512
