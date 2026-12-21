"""Closed immutable Markdown sources, bounded whole-source reviews and decisions."""
from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from gdp.contracts import Digest, Id, Status, StrictModel, require_prefix
from gdp.decision_contracts import ProposalDecisionInput, ProposalError, ProposalReceipt
from gdp.history_contracts import GitOid

DocumentImportSourceId = Annotated[str, Field(pattern=r"^idsource_[a-f0-9]{32}$")]
DocumentImportId = Annotated[str, Field(pattern=r"^dimport_[a-f0-9]{32}$")]
DocumentImportMode = Literal["new", "replace"]
Count = Annotated[int, Field(ge=0, le=9007199254740991)]
DocumentImportIssueCode = Literal["invalid_utf8", "file_limit", "invalid_metadata", "embedded_id", "unsupported_mode",
    "target_missing", "identity_conflict", "module_mismatch", "block_set", "duplicate_block", "unissued_block",
    "reference_missing", "invalid_original", "operation_size", "source_changed"]
MAX_PUBLIC_BYTES = 1048576
MAX_RECORD_BYTES = 160 * 1024 * 1024
MAX_TOTAL_RECORD_BYTES = 512 * 1024 * 1024


class DocumentImportIssue(StrictModel):
    code: DocumentImportIssueCode


class DocumentImportSourcePreview(StrictModel):
    excerpt: str = Field(max_length=4096)
    excerpt_truncated: bool
    document_id: Id | None
    title: str | None = Field(max_length=512)
    module: str | None = Field(max_length=64)
    metadata_truncated: bool = False
    status: Status | None
    block_count: Count
    unsupported_count: Count
    bom: bool
    newline: Literal["lf", "crlf", "mixed", "none"]
    ends_with_newline: bool
    errors: list[DocumentImportIssue] = Field(max_length=100)
    error_count: Count


class DocumentImportSourceView(StrictModel):
    format_version: Literal[1] = 1
    id: DocumentImportSourceId
    project_id: Id
    storage_mode: Literal["local"]
    request_id: Id
    sha256: Digest
    size_bytes: Annotated[int, Field(ge=0, le=8388608)]
    created_at: str = Field(max_length=32)
    preview: DocumentImportSourcePreview | None = None


class DocumentImportPrepareInput(StrictModel):
    request_id: Id
    source_id: DocumentImportSourceId
    expected_source_sha256: Digest
    mode: DocumentImportMode
    target_document_id: Id | None = None
    title: str = Field(default="", max_length=200)
    module: str = Field(default="imported", pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
    status: Status = "draft"

    @model_validator(mode="after")
    def identity(self) -> Self:
        require_prefix(self.request_id, "req")
        if self.target_document_id is not None:
            require_prefix(self.target_document_id, "doc")
        return self


class DocumentImportDecisionInput(ProposalDecisionInput):
    pass


class DocumentImportRawPreview(StrictModel):
    sha256: Digest
    size_bytes: Annotated[int, Field(ge=0, le=8388608)]
    excerpt: str = Field(max_length=8192)
    excerpt_truncated: bool


class DocumentImportCounts(StrictModel):
    source_bytes: Count
    projected_bytes: Count
    block_count: Count
    unsupported_count: Count
    changed_blocks: Count
    error_count: Count


class DocumentImportPreview(StrictModel):
    digest: Digest
    counts: DocumentImportCounts
    before: DocumentImportRawPreview | None
    after: DocumentImportRawPreview | None
    reference_coverage: Literal["supported_only"] = "supported_only"
    opaque_references_unverified: Literal[True] = True
    errors: list[DocumentImportIssue] = Field(max_length=100)
    errors_truncated: bool
    read_digest: Digest
    head_oid: GitOid | None


class DocumentImportCheckpoint(StrictModel):
    """Legacy evidence of the pre-ADR 0111 checkpoint commit; new applies record none."""
    initial_head_oid: GitOid
    commit_oid: GitOid
    document_id: Id
    path: str = Field(min_length=1, max_length=4096)
    digest: Digest | None
    committed: Literal[True] = True
    verified_at: str = Field(max_length=32)


class DocumentImportView(StrictModel):
    format_version: Literal[1] = 1
    id: DocumentImportId
    project_id: Id
    request_id: Id
    source_id: DocumentImportSourceId
    source_sha256: Digest
    mode: DocumentImportMode
    document_id: Id | None
    target_title: str = Field(max_length=512)
    status: Literal["invalid", "ready", "no_changes", "applied", "discarded", "conflicted"]
    preview_digest: Digest
    preview: DocumentImportPreview
    created_at: str = Field(max_length=32)
    finished_at: str | None = Field(default=None, max_length=32)
    revision: Annotated[int, Field(ge=1, le=9007199254740991)] = 1
    checkpoint_status: Literal["not_started", "pending", "recorded"] = "not_started"
    checkpoint: DocumentImportCheckpoint | None = None
    receipt: ProposalReceipt | None = None
    error: ProposalError | None = None

    @model_validator(mode="after")
    def consistency(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.request_id, "req")
        if self.document_id is not None:
            require_prefix(self.document_id, "doc")
        if self.preview.digest != self.preview_digest:
            raise ValueError("review digest differs")
        if self.status == "invalid" and not self.preview.counts.error_count:
            raise ValueError("invalid review requires errors")
        if self.status in {"ready", "no_changes", "applied"} and self.preview.counts.error_count:
            raise ValueError("errors prohibit application")
        if self.status == "applied" and self.receipt is None:
            raise ValueError("actual receipt required")
        if (self.checkpoint_status == "recorded") != (self.checkpoint is not None):
            raise ValueError("checkpoint state differs")
        return self


class DocumentImportTarget(StrictModel):
    document_id: Id
    title: str = Field(max_length=512)
    module: str = Field(max_length=64)
    status: Status
    sha256: Digest
    size_bytes: Annotated[int, Field(ge=0, le=8388608)]
    block_count: Count


class DocumentImportTargets(StrictModel):
    project_id: Id
    storage_mode: Literal["local"]
    targets: list[DocumentImportTarget] = Field(max_length=128)
    truncated: bool


DOCUMENT_IMPORT_SCHEMAS = {
    "document-import-source": DocumentImportSourceView,
    "document-import-prepare": DocumentImportPrepareInput,
    "document-import-decision": DocumentImportDecisionInput,
    "document-import-view": DocumentImportView,
    "document-import-targets": DocumentImportTargets,
}
