"""Closed diagnostics and export privacy contracts."""
from __future__ import annotations

import copy

import pytest
from pydantic import ValidationError

from gdp.project_diagnostics_contracts import (
    DiagnosticCoverage, DiagnosticsRuntime, DiagnosticsStorage, ProjectDiagnosticsExport, ProjectDiagnosticsView,
)
from gdp.project_diagnostics_service import ProjectDiagnosticsService


def storage() -> dict:
    return {"status": "limited", "coverage": {"complete": False, "scope": "journal_and_pending_paths", "codes": ["uninitialized"]},
            "journal": "uninitialized", "generation": None, "pending_count": None, "saved": None, "committed": None,
            "recovery_required": None, "reconciliation_required": None, "pending_conflict_count": None}


@pytest.mark.parametrize("change", [
    {"saved": True}, {"generation": 2 ** 53}, {"status": "ready"}, {"secret": "secret"},
    {"journal": "initialized"}, {"generation": True},
])
def test_storage_rejects_unknown_fields_fake_success_and_unsafe_counters(change: dict) -> None:
    with pytest.raises(ValidationError):
        DiagnosticsStorage.model_validate({**storage(), **change})


@pytest.mark.parametrize("change", [{"complete": True, "codes": ["source_invalid"]},
    {"complete": False, "codes": []}, {"codes": ["raw_secret"]}, {"scope": "filesystem"}])
def test_coverage_requires_closed_reasons_and_truthful_complete(change: dict) -> None:
    with pytest.raises(ValidationError):
        DiagnosticCoverage.model_validate({"complete": False, "scope": "original_metadata", "codes": ["source_invalid"], **change})


def test_runtime_rejects_error_paths_as_version_and_provider() -> None:
    base = {"status": "limited", "coverage": {"complete": False, "scope": "registered_runtime", "codes": ["runtime_unverified"]},
            "app_version": "0.1.0a0", "python_version": "3.12.3", "sqlite_version": "3.45.1", "sqlite_fts5": True,
            "git_version": "git version 2.43.0", "lfs_version": None, "registered_providers": ["codex"]}
    DiagnosticsRuntime.model_validate(base)
    for field, value in (("git_version", "/private/secret"), ("app_version", "secret error text"),
                         ("registered_providers", ["https://private.invalid/token"])):
        with pytest.raises(ValidationError):
            DiagnosticsRuntime.model_validate({**base, field: value})


def test_export_allowlist_removes_project_path_branch_source_issues_and_raw_unknown_data() -> None:
    payload = {
        "project_id": "proj_fixture", "observed_at": "2026-10-15T03:00:00Z", "project_path": "/private/secret",
        "storage": storage(),
        "git": {"status": "ready", "coverage": {"complete": True, "scope": "local_tracked_git", "codes": []}, "head_oid": "a" * 40,
                "branch": "private-branch-secret", "detached": False, "remote_configured": True,
                "tracked_changed_count": 1, "staged_count": 0, "unstaged_count": 1},
        "source": {"status": "limited", "coverage": {"complete": False, "scope": "original_metadata", "codes": ["source_invalid"]},
                   "validated_files": 1, "document_count": 1, "sheet_count": 0, "asset_count": 0, "diagnostic_count": 1, "bytes_read": 100,
                   "issues": [{"path": "docs/private-secret.md", "code": "source_invalid"}], "issues_truncated": False},
        "cache": {"status": "limited", "coverage": {"complete": False, "scope": "cache_metadata", "codes": ["cache_missing"]},
                  "state": "missing", "generation": None, "indexed_count": None, "source_generation": None},
        "runtime": {"status": "limited", "coverage": {"complete": False, "scope": "registered_runtime", "codes": ["runtime_unverified"]},
                    "app_version": "0.1.0a0", "python_version": "3.12.3", "sqlite_version": "3.45.1", "sqlite_fts5": True,
                    "git_version": None, "lfs_version": None, "registered_providers": []},
    }
    view = ProjectDiagnosticsView.model_validate(payload)
    exported = ProjectDiagnosticsService.export(view)
    assert "private" not in exported.model_dump_json() and exported.project_id == view.project_id
    assert exported.git.head_oid == view.git.head_oid
    assert "branch" not in type(exported.git).model_fields and "issues" not in type(exported.source).model_fields
    with pytest.raises(ValidationError):
        ProjectDiagnosticsExport.model_validate({**exported.model_dump(mode="json"), "project_path": "/secret"})
    for bad in ({"observed_at": "2026-10-15T12:00:00+09:00"}, {"storage_mode": "local"}):
        with pytest.raises(ValidationError):
            ProjectDiagnosticsView.model_validate({**copy.deepcopy(payload), **bad})
