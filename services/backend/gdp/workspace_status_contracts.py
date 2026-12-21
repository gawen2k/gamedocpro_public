"""Closed project status projections and reconnectable event envelopes."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from gdp.contracts import Digest, Id, StrictModel
from gdp.project_diagnostics_contracts import DiagnosticsGit, DiagnosticsStorage

EventKind = Literal[
    "workspace.snapshot", "workspace.reset", "workspace.external_change", "workspace.recovery_required",
    "resource.saved", "catalog.updated", "search.updated", "summary.stale",
    "job.started", "job.progress", "job.answer_delta", "job.awaiting_review", "job.completed",
    "job.failed", "job.cancelled", "git.commit_queued", "git.committed", "git.sync_failed",
]
EventCursor = Annotated[str, Field(pattern=r"^[a-f0-9]{32}:[0-9]{1,16}$", max_length=49)]


class WorkspaceJobStatus(StrictModel):
    id: Id
    kind: Annotated[str, Field(min_length=1, max_length=64)]
    request_id: Id
    revision: Annotated[int, Field(ge=1, le=9007199254740991)]
    status: Annotated[str, Field(min_length=1, max_length=64)]
    operation_id: Id | None = None


class WorkspaceStatusSnapshot(StrictModel):
    project_id: Id
    epoch: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
    sequence: Annotated[int, Field(ge=0, le=9007199254740991)]
    cursor: EventCursor
    observed_at: str
    storage: DiagnosticsStorage
    git: DiagnosticsGit
    synced: Literal[False] = False
    jobs: list[WorkspaceJobStatus] = Field(max_length=512)
    source_manifest: Digest | None
    external_change: bool | None
    issues: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(max_length=64)


class WorkspaceEvent(StrictModel):
    project_id: Id
    epoch: Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
    sequence: Annotated[int, Field(ge=1, le=9007199254740991)]
    cursor: EventCursor
    type: EventKind
    occurred_at: str
    request_id: Id | None = None
    operation_id: Id | None = None
    resource_ids: list[Id] = Field(default_factory=list, max_length=256)
    generation: Annotated[int, Field(ge=0, le=9007199254740991)] | None = None
    job: WorkspaceJobStatus | None = None
    snapshot: WorkspaceStatusSnapshot | None = None
    preview_text: Annotated[str, Field(max_length=4096)] | None = None


WORKSPACE_STATUS_SCHEMAS = {
    "workspace-status-snapshot": WorkspaceStatusSnapshot,
    "workspace-event": WorkspaceEvent,
}
