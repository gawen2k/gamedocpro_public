"""Closed disk-streamed complete project backup and local restore jobs."""
from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from gdp.contracts import Digest, Id, StrictModel, require_prefix
from gdp.project_contracts import ProjectView

MAX_ARCHIVE_BYTES = 32 * 1024 * 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024 * 1024
MAX_CHUNK_BYTES = 8 * 1024 * 1024
MAX_FILES = 200000
MAX_MANIFEST_BYTES = 32 * 1024 * 1024
PHASE_TIMEOUT_SECONDS = 300
CHUNK_TIMEOUT_SECONDS = 60
MAX_JOBS = 8
MAX_JOB_DISK_BYTES = 128 * 1024 * 1024 * 1024

ProjectBackupId = Annotated[str, Field(pattern=r"^pbackup_[a-f0-9]{32}$")]
ProjectRestoreId = Annotated[str, Field(pattern=r"^prestore_[a-f0-9]{32}$")]
Count = Annotated[int, Field(ge=0, le=9007199254740991)]
BackupBytes = Annotated[int, Field(ge=0, le=MAX_ARCHIVE_BYTES)]
BackupErrorCode = Literal["invalid_archive", "source_changed", "missing_history", "limit", "storage_unavailable",
    "cancelled", "interrupted", "destination_conflict", "registration_conflict", "authorization_changed", "invalid_job"]


class ProjectBackupError(StrictModel):
    code: BackupErrorCode
    message: str = Field(max_length=300)


class ProjectBackupProgress(StrictModel):
    phase: Literal["queued", "upload", "collect", "git", "state", "archive", "verify", "extract", "review", "publish", "complete", "stopped"]
    processed_bytes: Count = 0
    total_bytes: Count | None = None


class ProjectBackupArtifact(StrictModel):
    sha256: Digest
    size_bytes: BackupBytes
    manifest_digest: Digest
    file_count: Annotated[int, Field(ge=0, le=MAX_FILES)]


class ProjectBackupStartInput(StrictModel):
    request_id: Id

    @model_validator(mode="after")
    def identity(self) -> Self:
        require_prefix(self.request_id, "req")
        return self


class ProjectBackupActionInput(ProjectBackupStartInput):
    pass


class ProjectBackupView(StrictModel):
    format_version: Literal[1] = 1
    id: ProjectBackupId
    project_id: Id
    storage_mode: Literal["local"] = "local"
    request_id: Id
    status: Literal["queued", "collecting", "ready", "failed", "cancelled", "interrupted"]
    progress: ProjectBackupProgress
    artifact: ProjectBackupArtifact | None = None
    error: ProjectBackupError | None = None
    created_at: str = Field(max_length=32)
    updated_at: str = Field(max_length=32)
    revision: Annotated[int, Field(ge=1, le=9007199254740991)] = 1

    @model_validator(mode="after")
    def identity(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.request_id, "req")
        if (self.status == "ready") != (self.artifact is not None):
            raise ValueError("complete artifact required only for a ready backup")
        return self


class ProjectRestoreStartInput(ProjectBackupStartInput):
    size_bytes: Annotated[int, Field(gt=0, le=MAX_ARCHIVE_BYTES)]
    sha256: Digest


class ProjectRestoreReviewInput(ProjectBackupStartInput):
    parent_path: str = Field(min_length=1, max_length=4096)
    # i18n-ignore: regex character class 가-힣, not a message
    folder_name: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9가-힣][A-Za-z0-9가-힣._ -]{0,79}$")


class ProjectRestoreApplyInput(ProjectBackupStartInput):
    expected_review_digest: Digest


class ProjectRestoreReview(StrictModel):
    digest: Digest
    parent_path: str = Field(min_length=1, max_length=4096)
    folder_name: str = Field(min_length=1, max_length=80)
    destination_path: str = Field(min_length=1, max_length=4096)
    project_id: Id
    project_name: str = Field(min_length=1, max_length=80)
    source_sha256: Digest
    file_count: Annotated[int, Field(ge=0, le=MAX_FILES)]


class ProjectRestoreResult(StrictModel):
    project: ProjectView
    readonly: Literal[True] = True
    paused: Literal[True] = True
    source_sha256: Digest
    restored_at: str = Field(max_length=32)


class ProjectRestoreActivateInput(ProjectBackupStartInput):
    expected_restore_id: ProjectRestoreId


class ProjectRestoreActivation(StrictModel):
    project: ProjectView
    restore_id: ProjectRestoreId
    activated: Literal[True] = True


class ProjectRestoreView(StrictModel):
    format_version: Literal[1] = 1
    id: ProjectRestoreId
    request_id: Id
    storage_mode: Literal["local"] = "local"
    status: Literal["uploading", "verifying", "verified", "reviewed", "restoring", "restored", "failed", "cancelled", "interrupted"]
    expected_sha256: Digest
    size_bytes: Annotated[int, Field(gt=0, le=MAX_ARCHIVE_BYTES)]
    uploaded_bytes: BackupBytes
    project_id: Id | None = None
    project_name: str | None = Field(default=None, max_length=80)
    manifest_digest: Digest | None = None
    file_count: Annotated[int, Field(ge=0, le=MAX_FILES)] | None = None
    progress: ProjectBackupProgress
    review: ProjectRestoreReview | None = None
    result: ProjectRestoreResult | None = None
    activation: ProjectRestoreActivation | None = None
    error: ProjectBackupError | None = None
    created_at: str = Field(max_length=32)
    updated_at: str = Field(max_length=32)
    revision: Annotated[int, Field(ge=1, le=9007199254740991)] = 1

    @model_validator(mode="after")
    def identity(self) -> Self:
        require_prefix(self.request_id, "req")
        if self.project_id is not None:
            require_prefix(self.project_id, "proj")
        if self.uploaded_bytes > self.size_bytes:
            raise ValueError("uploaded bytes exceed immutable source size")
        if self.status == "reviewed" and self.review is None:
            raise ValueError("reviewed destination required")
        if (self.status == "restored") != (self.result is not None):
            raise ValueError("restored project receipt required")
        if self.review is not None and (self.review.project_id != self.project_id or self.review.source_sha256 != self.expected_sha256):
            raise ValueError("source and destination review identity differ")
        if self.result is not None and (self.result.project.id != self.project_id or self.result.source_sha256 != self.expected_sha256):
            raise ValueError("restore receipt identity differs")
        if self.activation is not None and (self.status != "restored" or self.activation.restore_id != self.id or self.activation.project.id != self.project_id):
            raise ValueError("activation scope differs")
        return self


PROJECT_BACKUP_SCHEMAS = {
    "project-backup-start": ProjectBackupStartInput,
    "project-backup-action": ProjectBackupActionInput,
    "project-backup-view": ProjectBackupView,
    "project-restore-start": ProjectRestoreStartInput,
    "project-restore-review-input": ProjectRestoreReviewInput,
    "project-restore-apply": ProjectRestoreApplyInput,
    "project-restore-view": ProjectRestoreView,
    "project-restore-activate": ProjectRestoreActivateInput,
    "project-restore-activation": ProjectRestoreActivation,
}


class ProjectRestoreApplyContinuation(StrictModel):
    action: Literal["apply"]
    key: str = Field(min_length=16, max_length=100, pattern=r"^[A-Za-z0-9_-]{16,100}$")
    body: ProjectRestoreApplyInput


class ProjectRestoreActivateContinuation(StrictModel):
    action: Literal["activate"]
    key: str = Field(min_length=16, max_length=100, pattern=r"^[A-Za-z0-9_-]{16,100}$")
    body: ProjectRestoreActivateInput


ProjectRestoreContinuation = Annotated[ProjectRestoreApplyContinuation | ProjectRestoreActivateContinuation, Field(discriminator="action")]


class ProjectRestoreResumeView(StrictModel):
    view: ProjectRestoreView
    continuation: ProjectRestoreContinuation | None

    @model_validator(mode="after")
    def same_restore(self) -> Self:
        if self.continuation is not None:
            if self.continuation.action == "activate":
                if self.continuation.body.expected_restore_id != self.view.id or self.view.status != "restored":
                    raise ValueError("activation continuation identity")
            elif (self.view.review is None or self.continuation.body.expected_review_digest != self.view.review.digest
                    or self.view.status == "restored"):
                raise ValueError("publication continuation identity")
        return self


PROJECT_BACKUP_SCHEMAS["project-restore-resume"] = ProjectRestoreResumeView
