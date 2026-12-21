"""Closed, deterministic review and decision contracts for one historical body undo."""

from __future__ import annotations

import hashlib
from typing import Annotated, Literal, Self

from pydantic import Field, RootModel, model_validator

from gdp.contracts import Digest, Id, StrictModel, require_prefix
from gdp.history_contracts import DocumentHistoryBlock, DocumentHistoryDetail, GitOid, validate_history_path
from gdp.decision_contracts import ProposalDecisionInput, ProposalError, ProposalReceipt

BlockHistoryRevertId = Annotated[str, Field(pattern=r"^hrevert_[a-f0-9]{32}$")]


class BlockHistoryRevertPrepareInput(StrictModel):
    request_id: Id
    head_oid: GitOid
    commit_oid: GitOid
    block_id: Id = Field(max_length=128)
    expected_document_digest: Digest

    @model_validator(mode="after")
    def fixed_ids(self) -> Self:
        require_prefix(self.request_id, "req")
        require_prefix(self.block_id, "blk")
        return self


class BlockHistoryRevertDecisionInput(ProposalDecisionInput):
    """An exact decision grants no client-written body or ChangeSet authority."""


class BlockHistoryRevertLocation(StrictModel):
    project_id: Id
    document_id: Id
    block_id: Id
    title: str = Field(max_length=1000)
    path: str = Field(max_length=4096)

    @model_validator(mode="after")
    def fixed_location(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.document_id, "doc")
        require_prefix(self.block_id, "blk")
        validate_history_path(self.path)
        return self


BlockHistoryRevertUnavailableReason = Literal[
    "moved_owner", "unsupported_commit", "unsupported_change", "target_missing",
    "changed_block", "unsupported_target", "ambiguous_references", "no_change",
]


class BlockHistoryRevertUnavailable(StrictModel):
    available: Literal[False] = False
    project_id: Id
    document_id: Id
    block_id: Id
    reason: BlockHistoryRevertUnavailableReason
    current_location: BlockHistoryRevertLocation | None = None

    @model_validator(mode="after")
    def same_project(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.document_id, "doc")
        require_prefix(self.block_id, "blk")
        if self.current_location is not None and (
            self.current_location.project_id != self.project_id or self.current_location.block_id != self.block_id
        ):
            raise ValueError("unavailable location must prove the same project and block")
        return self


class BlockHistoryRevertEnvelope(StrictModel):
    format_version: Literal[1] = 1
    project_id: Id
    document_id: Id
    input: BlockHistoryRevertPrepareInput
    history: DocumentHistoryDetail
    current_path: str = Field(max_length=4096)
    current_source: str = Field(max_length=262144)
    source_digest: Digest
    current_block: DocumentHistoryBlock

    @model_validator(mode="after")
    def original_binding(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.document_id, "doc")
        validate_history_path(self.current_path)
        raw = self.current_source.encode("utf-8")
        if len(raw) > 262144 or hashlib.sha256(raw).hexdigest() != self.source_digest:
            raise ValueError("revert envelope must bind the full current raw source")
        if self.source_digest != self.input.expected_document_digest:
            raise ValueError("revert request must bind the full current document digest")
        if (self.history.project_id != self.project_id or self.history.document_id != self.document_id
                or self.history.head_oid != self.input.head_oid or self.history.commit.commit_oid != self.input.commit_oid):
            raise ValueError("historical commit identity differs from the fixed request")
        if (self.current_block.block_id != self.input.block_id or self.current_block.document_id != self.document_id
                or self.current_block.path != self.current_path
                or raw[self.current_block.start:self.current_block.end] != self.current_block.source.encode("utf-8")):
            raise ValueError("current block identity or source differs from its current owner")
        return self


class BlockHistoryRevertPreview(StrictModel):
    digest: Digest
    document_id: Id
    block_id: Id
    path: str = Field(max_length=4096)
    title: str = Field(max_length=1000)
    head_oid: GitOid
    commit_oid: GitOid
    parent_oid: GitOid
    source_digest: Digest
    projected_source_digest: Digest
    target_digest: Digest
    current_source: str = Field(max_length=262144)
    projected_source: str = Field(max_length=262144)
    current_block: DocumentHistoryBlock
    before: str = Field(max_length=65536)
    after: str = Field(max_length=65536)
    diff: str = Field(min_length=1, max_length=131072)
    changed_files: Literal[1] = 1
    changed_resources: Literal[1] = 1
    read_count: Literal[2] = 2
    warnings: list[str] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def body_only(self) -> Self:
        require_prefix(self.document_id, "doc")
        require_prefix(self.block_id, "blk")
        validate_history_path(self.path)
        if self.before == self.after or self.source_digest == self.projected_source_digest:
            raise ValueError("a historical body undo must change exactly one existing document")
        current = self.current_source.encode("utf-8")
        projected = self.projected_source.encode("utf-8")
        block = self.current_block
        if (len(current) > 262144 or len(projected) > 262144
                or hashlib.sha256(current).hexdigest() != self.source_digest
                or hashlib.sha256(projected).hexdigest() != self.projected_source_digest
                or block.document_id != self.document_id or block.block_id != self.block_id
                or block.path != self.path or block.digest != self.target_digest or block.body != self.before
                or current[block.start:block.end] != block.source.encode("utf-8")
                or projected != current[:block.body_start] + self.after.encode("utf-8") + current[block.body_end:]):
            raise ValueError("undo preview must preserve current raw bytes outside the selected body")
        if any(len(value.encode("utf-8")) > limit for value, limit in (
            (self.before, 65536), (self.after, 65536), (self.diff, 131072),
        )):
            raise ValueError("historical undo review byte budget exceeded")
        return self


class BlockHistoryRevertCheckpoint(StrictModel):
    initial_head_oid: GitOid
    commit_oid: GitOid
    document_id: Id
    path: str = Field(max_length=4096)
    digest: Digest
    committed: Literal[True] = True
    verified_at: str

    @model_validator(mode="after")
    def fixed_document(self) -> Self:
        require_prefix(self.document_id, "doc")
        validate_history_path(self.path)
        return self


class BlockHistoryRevertExecution(StrictModel):
    kind: Literal["deterministic_block_history_revert"] = "deterministic_block_history_revert"
    provider: Literal["none"] = "none"
    model_invoked: Literal[False] = False
    real_cli_blocked: Literal[True] = True


class BlockHistoryRevertLimits(StrictModel):
    max_jobs: Literal[64] = 64
    max_actions: Literal[32] = 32
    max_record_bytes: Literal[8388608] = 8388608
    max_total_record_bytes: Literal[134217728] = 134217728
    max_public_bytes: Literal[1048576] = 1048576
    max_document_bytes: Literal[262144] = 262144
    max_block_body_bytes: Literal[65536] = 65536
    max_diff_bytes: Literal[131072] = 131072


class BlockHistoryRevertView(StrictModel):
    available: Literal[True] = True
    id: BlockHistoryRevertId
    project_id: Id
    document_id: Id
    block_id: Id
    request_id: Id
    preview_digest: Digest
    revision: int = Field(ge=1, le=1000000)
    status: Literal["ready", "applied", "discarded", "conflicted"]
    freshness: Literal["current", "historical", "conflicted"]
    created_at: str
    finished_at: str | None = None
    preview: BlockHistoryRevertPreview
    checkpoint_status: Literal["not_started", "pending", "recorded"] = "not_started"
    checkpoint: BlockHistoryRevertCheckpoint | None = None
    receipt: ProposalReceipt | None = None
    error: ProposalError | None = None
    execution: BlockHistoryRevertExecution = Field(default_factory=BlockHistoryRevertExecution)
    limits: BlockHistoryRevertLimits = Field(default_factory=BlockHistoryRevertLimits)

    @model_validator(mode="after")
    def closed_lifecycle(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.document_id, "doc")
        require_prefix(self.block_id, "blk")
        require_prefix(self.request_id, "req")
        if (self.preview.document_id != self.document_id or self.preview.block_id != self.block_id
                or self.preview.digest != self.preview_digest):
            raise ValueError("revert view and immutable preview identity differ")
        if (self.checkpoint_status == "recorded") != (self.checkpoint is not None):
            raise ValueError("a recorded original checkpoint requires actual Git evidence")
        if self.checkpoint is not None and (
            self.checkpoint.document_id != self.document_id or self.checkpoint.path != self.preview.path
            or self.checkpoint.digest != self.preview.source_digest or self.checkpoint.initial_head_oid != self.preview.head_oid
        ):
            raise ValueError("original checkpoint differs from the reviewed raw source")
        if (self.status == "applied") != (self.receipt is not None):
            raise ValueError("applied state requires an actual mutation receipt")
        if self.status in {"applied", "discarded", "conflicted"} and self.finished_at is None:
            raise ValueError("a terminal undo requires a finish time")
        return self


BlockHistoryRevertPrepareResult = Annotated[
    BlockHistoryRevertView | BlockHistoryRevertUnavailable, Field(discriminator="available"),
]


class BlockHistoryRevertPrepareResponse(RootModel[BlockHistoryRevertPrepareResult]):
    """A closed prepare result; unsupported cases create no successful review."""


BLOCK_HISTORY_REVERT_SCHEMAS = {
    "block-history-revert-prepare": BlockHistoryRevertPrepareInput,
    "block-history-revert-decision": BlockHistoryRevertDecisionInput,
    "block-history-revert-preview": BlockHistoryRevertPreview,
    "block-history-revert-view": BlockHistoryRevertView,
    "block-history-revert-prepare-result": BlockHistoryRevertPrepareResponse,
}
