"""Markdown adapters preserve the shared spool's bytes and isolate authority."""
from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from gdp.document_import_source import DocumentImportSourceStore
from gdp.project_config import ProjectError
from gdp.sheet_import_source import SheetImportSourceStore
from gdp.storage import WorkspaceStorage


@pytest.fixture
def source_store(tmp_path: Path) -> DocumentImportSourceStore:
    repo = tmp_path / "repo"
    repo.mkdir()
    return DocumentImportSourceStore(WorkspaceStorage(repo, tmp_path / "state"), "proj_md")


def test_exact_bytes_and_request_retry_have_document_identity_without_a_kind_field(source_store) -> None:
    raw = b"\xef\xbb\xbf# heading\r\n<div>raw</div>\nno final newline"
    view = source_store.save(raw, key="md-key", request_id="req_md")
    assert view.id.startswith("idsource_") and "kind" not in view.model_dump()
    assert view.sha256 == hashlib.sha256(raw).hexdigest() and view.preview is None
    assert source_store.read(view.id) == (raw, view) and source_store.by_request("req_md") == view
    assert source_store.save(raw, key="md-key", request_id="req_md") == view
    with pytest.raises(ProjectError) as failure:
        source_store.save(raw + b"changed", key="md-key", request_id="req_md")
    assert failure.value.code == "document_import_source_conflict"
    assert source_store.read(view.id)[0] == raw


def test_cold_lookup_and_current_denial_make_no_state(source_store) -> None:
    assert source_store.by_request("req_absent") is None and not source_store.storage.state.exists()
    def denied():
        raise ProjectError("forbidden", "denied", 403)
    with pytest.raises(ProjectError, match="denied"):
        source_store.save(b"raw", key="md-key", request_id="req_md", authorize=denied)
    assert not source_store.storage.state.exists()


def test_eight_mib_is_preserved_before_utf8_interpretation_and_over_limit_creates_nothing(source_store) -> None:
    with pytest.raises(ProjectError) as failure:
        source_store.save(b"x" * (8388608 + 1), key="large", request_id="req_large")
    assert failure.value.code == "document_import_source_limit" and not source_store.storage.state.exists()
    raw = b"\xff" * 8388608
    view = source_store.save(raw, key="exact", request_id="req_exact")
    assert source_store.read(view.id)[0] == raw


def test_shared_sheet_and_document_stores_have_distinct_ids_keys_directories_and_signed_domains(source_store) -> None:
    sheet = SheetImportSourceStore(source_store.storage, "proj_md")
    raw = b"a,b\n1,2"
    md_view = source_store.save(raw, key="same-key", request_id="req_same")
    sheet_view = sheet.save(raw, key="same-key", request_id="req_same", kind="csv")
    assert source_store.root != sheet.root and source_store.key_path != sheet.key_path
    assert md_view.id.removeprefix("idsource_") != sheet_view.id.removeprefix("isource_")
    assert source_store.read(md_view.id)[0] == sheet.read(sheet_view.id)[0] == raw
    with pytest.raises(ProjectError):
        source_store.read(sheet_view.id)
    shutil.copyfile(sheet.key_path, source_store.key_path)
    shutil.copyfile(sheet.root / sheet_view.id / "metadata.json", source_store.root / md_view.id / "metadata.json")
    with pytest.raises(ProjectError):
        source_store.read(md_view.id)


@pytest.mark.parametrize("fault", ["bytes", "symlink", "permissions"])
def test_document_adapter_keeps_private_nofollow_and_sha_checks(source_store, tmp_path, fault) -> None:
    view = source_store.save(b"original", key="md-key", request_id="req_md")
    path = source_store.root / view.id / "source"
    if fault == "bytes":
        path.write_bytes(b"changed")
    elif fault == "symlink":
        outside = tmp_path / "outside"
        outside.write_bytes(b"original")
        path.unlink()
        path.symlink_to(outside)
    else:
        path.chmod(0o644)
    with pytest.raises(ProjectError):
        source_store.read(view.id)


def test_document_deadline_preserves_uncertain_status503(source_store) -> None:
    with patch("gdp.sheet_import_source.TIMEOUT_SECONDS", 0), pytest.raises(ProjectError) as failure:
        source_store.save(b"raw", key="md-key", request_id="req_md")
    assert failure.value.code == "document_import_source_budget" and failure.value.status == 503
