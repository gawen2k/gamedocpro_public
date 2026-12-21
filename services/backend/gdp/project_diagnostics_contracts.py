"""Closed observations and a separate privacy allowlist for diagnostic exports."""
from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from gdp.contracts import Id, StrictModel, require_prefix
from gdp.history_contracts import GitOid

Count = Annotated[int, Field(ge=0, le=9007199254740991)]
SectionStatus = Literal["ready", "limited", "unavailable"]
DiagnosticCode = Literal[
    "uninitialized", "journal_invalid", "pending_recovery", "reconciliation_required",
    "pending_conflict", "git_unavailable", "git_changed", "source_invalid", "source_limit",
    "source_changed", "cache_missing", "cache_invalid", "cache_sidecars", "cache_changed",
    "cache_stale", "freshness_unknown", "budget_exceeded", "runtime_unverified",
]


class DiagnosticCoverage(StrictModel):
    complete: bool
    scope: Literal["journal_and_pending_paths", "local_tracked_git", "original_metadata", "cache_metadata", "registered_runtime"]
    codes: list[DiagnosticCode] = Field(max_length=24)

    @model_validator(mode="after")
    def codes_match(self) -> Self:
        if self.complete == bool(self.codes) or len(self.codes) != len(set(self.codes)):
            raise ValueError("incomplete coverage requires unique bounded reasons")
        return self


class DiagnosticSection(StrictModel):
    status: SectionStatus
    coverage: DiagnosticCoverage

    @model_validator(mode="after")
    def complete_ready(self) -> Self:
        if (self.status == "ready") != self.coverage.complete:
            raise ValueError("ready requires complete section coverage")
        expected = {
            "DiagnosticsStorage": "journal_and_pending_paths", "DiagnosticsGit": "local_tracked_git",
            "DiagnosticsExportGit": "local_tracked_git", "DiagnosticsSource": "original_metadata",
            "DiagnosticsExportSource": "original_metadata", "DiagnosticsCache": "cache_metadata",
            "DiagnosticsRuntime": "registered_runtime",
        }.get(type(self).__name__)
        if expected is not None and self.coverage.scope != expected:
            raise ValueError("section coverage scope mismatch")
        return self


class DiagnosticsStorage(DiagnosticSection):
    journal: Literal["initialized", "uninitialized", "unavailable"]
    generation: Count | None
    pending_count: Count | None
    saved: bool | None
    committed: bool | None
    recovery_required: bool | None
    reconciliation_required: bool | None
    pending_conflict_count: Count | None
    conflict_scope: Literal["pending_paths"] = "pending_paths"

    @model_validator(mode="after")
    def journal_shape(self) -> Self:
        fields = (self.generation, self.pending_count, self.saved, self.committed,
                  self.recovery_required, self.reconciliation_required, self.pending_conflict_count)
        if self.journal != "initialized" and any(value is not None for value in fields):
            raise ValueError("unknown journal requires unknown storage state")
        if self.journal == "initialized" and any(value is None for value in fields):
            raise ValueError("initialized journal requires observed storage state")
        if self.pending_count is not None and self.committed != (self.pending_count == 0):
            raise ValueError("committed describes the observed pending queue")
        return self


class DiagnosticsGit(DiagnosticSection):
    head_oid: GitOid | None
    branch: str | None = Field(max_length=4096)
    detached: bool | None
    remote_configured: bool | None
    remote_sync: Literal["unverified"] = "unverified"
    tracked_changed_count: Count | None
    staged_count: Count | None
    unstaged_count: Count | None


class DiagnosticsSourceIssue(StrictModel):
    path: str = Field(min_length=1, max_length=4096)
    code: Literal["source_invalid", "source_changed", "source_limit"]

    @field_validator("path")
    @classmethod
    def relative_original(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts or "\\" in value or any(ord(char) < 32 for char in value):
            raise ValueError("issues require a safe project relative original path")
        return value


class DiagnosticsExportSource(DiagnosticSection):
    validated_files: Count
    document_count: Count
    sheet_count: Count
    asset_count: Count
    diagnostic_count: Count
    bytes_read: Count
    media_bytes_verified: Literal[False] = False


class DiagnosticsSource(DiagnosticsExportSource):
    issues: list[DiagnosticsSourceIssue] = Field(max_length=100)
    issues_truncated: bool


class DiagnosticsCache(DiagnosticSection):
    state: Literal["missing", "current", "stale", "unknown", "invalid", "sidecars", "changed"]
    generation: Count | None
    indexed_count: Count | None
    source_generation: Count | None


class DiagnosticsRuntime(DiagnosticSection):
    app_version: str = Field(max_length=64, pattern=r"^[0-9][0-9A-Za-z.+_-]*$")
    format_version: Literal[1] = 1
    python_version: str = Field(max_length=64, pattern=r"^[0-9][0-9A-Za-z.+_-]*$")
    sqlite_version: str = Field(max_length=64, pattern=r"^[0-9][0-9A-Za-z.+_-]*$")
    sqlite_fts5: bool
    git_version: str | None = Field(max_length=256, pattern=r"^git version [0-9][0-9A-Za-z.+_-]{0,100}$")
    lfs_version: str | None = Field(max_length=256, pattern=r"^git-lfs/[0-9][0-9A-Za-z.+_-]{0,80}(?: \([A-Za-z0-9.; /_-]{1,100}\))?$")
    registered_providers: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]] = Field(max_length=32)
    ai_execution: Literal["unverified"] = "unverified"
    ai_authentication: Literal["unverified"] = "unverified"
    ai_cli_versions: Literal["unverified"] = "unverified"


class ProjectDiagnosticsLimits(StrictModel):
    max_original_bytes: Literal[134217728] = 134217728
    max_paths: Literal[20000] = 20000
    max_response_bytes: Literal[1048576] = 1048576
    request_timeout_seconds: Literal[20] = 20


class ProjectDiagnosticsView(StrictModel):
    format_version: Literal[1] = 1
    project_id: Id
    observed_at: str = Field(max_length=32)
    project_path: str | None = Field(max_length=4096)
    storage: DiagnosticsStorage
    git: DiagnosticsGit
    source: DiagnosticsSource
    cache: DiagnosticsCache
    runtime: DiagnosticsRuntime
    limits: ProjectDiagnosticsLimits = Field(default_factory=ProjectDiagnosticsLimits)

    @field_validator("project_id")
    @classmethod
    def project_identity(cls, value: str) -> str:
        require_prefix(value, "proj")
        return value

    @field_validator("observed_at")
    @classmethod
    def utc_time(cls, value: str) -> str:
        if not value.endswith("Z") or datetime.fromisoformat(value).utcoffset().total_seconds() != 0:
            raise ValueError("diagnostics require UTC ISO 8601")
        return value


class DiagnosticsExportGit(DiagnosticSection):
    head_oid: GitOid | None
    detached: bool | None
    remote_configured: bool | None
    remote_sync: Literal["unverified"] = "unverified"
    tracked_changed_count: Count | None
    staged_count: Count | None
    unstaged_count: Count | None


class ProjectDiagnosticsExport(StrictModel):
    format_version: Literal[1] = 1
    observed_at: str = Field(max_length=32)
    project_id: Id
    storage: DiagnosticsStorage
    git: DiagnosticsExportGit
    source: DiagnosticsExportSource
    cache: DiagnosticsCache
    runtime: DiagnosticsRuntime
    limits: ProjectDiagnosticsLimits = Field(default_factory=ProjectDiagnosticsLimits)

    _utc_time = field_validator("observed_at")(ProjectDiagnosticsView.utc_time.__func__)
    _project_identity = field_validator("project_id")(ProjectDiagnosticsView.project_identity.__func__)


PROJECT_DIAGNOSTICS_SCHEMAS = {
    "project-diagnostics-view": ProjectDiagnosticsView,
    "project-diagnostics-export": ProjectDiagnosticsExport,
}
