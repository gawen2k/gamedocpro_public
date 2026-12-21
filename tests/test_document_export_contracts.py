"""Closed raw download metadata never accepts a caller path or unsafe size."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from gdp.document_export_contracts import DocumentExportInfo


def info() -> dict:
    return {"format_version": 1, "project_id": "proj_export", "document_id": "doc_export",
            "sha256": "a" * 64, "size_bytes": 100, "storage_state": "uninitialized"}


@pytest.mark.parametrize("storage_state", ["uninitialized", "saved", "saved_pending"])
def test_document_info_distinguishes_observed_storage_state(storage_state: str) -> None:
    assert DocumentExportInfo.model_validate({**info(), "storage_state": storage_state}).storage_state == storage_state


@pytest.mark.parametrize("change", [{"path": "/private"}, {"filename": "user.md"}, {"project_id": "doc_wrong"},
    {"document_id": "sheet_wrong"}, {"document_id": "doc_x/../../private"}, {"size_bytes": True}, {"size_bytes": 8388609},
    {"size_bytes": -1}, {"storage_mode": "remote"}, {"sha256": "raw error"}, {"storage_state": "synced"}, {"format_version": 2}])
def test_document_info_rejects_extra_fields_wrong_identity_and_unsafe_metadata(change: dict) -> None:
    with pytest.raises(ValidationError):
        DocumentExportInfo.model_validate({**info(), **change})
