"""Closed, read-only document history views derived from Git objects."""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, field_validator, model_validator

from gdp.contracts import Digest, Id, StrictModel, json_digest, require_prefix

GitOid = Annotated[str, Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")]
HistoryPath = Annotated[str, Field(min_length=1, max_length=4096)]
type HistoryJsonValue = (
    str | int | float | bool | None | list[HistoryJsonValue] | dict[str, HistoryJsonValue]
)
HistoryExclusion = Literal[
    "unkeyed_markdown", "sheet_cells", "media_versions", "restore", "uncommitted_changes",
]
HISTORY_EXCLUSIONS: list[HistoryExclusion] = [
    "unkeyed_markdown", "sheet_cells", "media_versions", "restore", "uncommitted_changes",
]


class HistoryModel(StrictModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class DocumentHistoryLimits(HistoryModel):
    max_page_commits: Literal[100] = 100
    max_tree_bytes: Literal[1048576] = 1048576
    max_document_paths: Literal[2000] = 2000
    max_document_bytes: Literal[262144] = 262144
    max_blocks_per_document: Literal[2000] = 2000
    max_snapshot_blocks: Literal[10000] = 10000
    max_snapshot_document_bytes: Literal[16777216] = 16777216
    max_request_object_bytes: Literal[33554432] = 33554432
    max_raw_diff_bytes: Literal[1048576] = 1048576
    max_commit_message_bytes: Literal[65536] = 65536
    request_timeout_seconds: Literal[20] = 20


class DocumentHistoryCommit(HistoryModel):
    commit_oid: GitOid
    parent_oids: list[GitOid] = Field(max_length=32)
    author_name: str = Field(max_length=4096)
    author_email: str = Field(max_length=4096)
    authored_at: str
    committer_name: str = Field(max_length=4096)
    committed_at: str
    message: str = Field(max_length=65536)
    subject: str = Field(max_length=65536)

    @field_validator("authored_at", "committed_at")
    @classmethod
    def utc_timestamp(cls, value: str) -> str:
        if not value.endswith("Z"):
            raise ValueError("history timestamps require UTC ISO 8601")
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
        if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
            raise ValueError("history timestamps require UTC")
        return value

    @model_validator(mode="after")
    def commit_shape(self) -> Self:
        if len(set(self.parent_oids)) != len(self.parent_oids) or self.commit_oid in self.parent_oids:
            raise ValueError("invalid commit parent identities")
        if len(self.message.encode("utf-8")) > 65536:
            raise ValueError("commit message byte budget exceeded")
        if self.subject != self.message.split("\n", 1)[0]:
            raise ValueError("commit subject must match the raw first message line")
        return self


class DocumentHistoryBlock(HistoryModel):
    block_id: Id
    document_id: Id
    path: HistoryPath
    position: int = Field(ge=0, le=2000)
    kind: str = Field(min_length=1, max_length=256)
    body: str = Field(max_length=262144)
    attrs: dict[str, str]
    digest: Digest
    source: str = Field(max_length=262144)
    start: int = Field(ge=0, le=262144)
    end: int = Field(ge=0, le=262144)
    body_start: int = Field(ge=0, le=262144)
    body_end: int = Field(ge=0, le=262144)
    editable: bool

    @model_validator(mode="after")
    def fixed_block(self) -> Self:
        require_prefix(self.block_id, "blk")
        require_prefix(self.document_id, "doc")
        validate_history_path(self.path)
        if not self.start <= self.body_start <= self.body_end <= self.end:
            raise ValueError("invalid historical source spans")
        raw = self.source.encode("utf-8")
        if len(raw) != self.end - self.start:
            raise ValueError("historical block source length differs from byte spans")
        if raw[self.body_start - self.start:self.body_end - self.start] != self.body.encode("utf-8"):
            raise ValueError("historical body differs from raw source spans")
        expected = json_digest({
            "id": self.block_id, "kind": self.kind,
            "body": self.body.replace("\r\n", "\n"), "attrs": self.attrs,
        })
        if self.digest != expected:
            raise ValueError("historical block digest differs from the codec projection")
        return self


class DocumentHistoryVersion(HistoryModel):
    document_id: Id
    path: HistoryPath
    blob_oid: GitOid
    digest: Digest
    source: str = Field(max_length=262144)
    metadata: dict[str, HistoryJsonValue]
    blocks: list[DocumentHistoryBlock] = Field(max_length=2000)
    diagnostics: list[str] = Field(max_length=10000)

    @model_validator(mode="after")
    def document_source(self) -> Self:
        require_prefix(self.document_id, "doc")
        validate_history_path(self.path)
        raw = self.source.encode("utf-8")
        if len(raw) > 262144 or hashlib.sha256(raw).hexdigest() != self.digest:
            raise ValueError("historical document digest differs from raw bytes")
        if self.metadata.get("id") != self.document_id:
            raise ValueError("historical metadata identity differs from the document")
        ids: set[str] = set()
        positions: set[int] = set()
        previous_end = 0
        for block in self.blocks:
            if block.block_id in ids or block.position in positions:
                raise ValueError("duplicate historical block identity or position")
            if block.document_id != self.document_id or block.path != self.path:
                raise ValueError("historical block owner differs from its document")
            if block.start < previous_end or block.end > len(raw):
                raise ValueError("overlapping historical block byte spans")
            if raw[block.start:block.end] != block.source.encode("utf-8"):
                raise ValueError("historical block differs from document source")
            ids.add(block.block_id)
            positions.add(block.position)
            previous_end = block.end
        return self


def validate_history_path(path: str) -> None:
    if "\\" in path or "\x00" in path or not path.startswith("docs/") or not path.endswith(".md"):
        raise ValueError("history paths require a document path under docs")
    if any(part in {"", ".", ".."} or part.startswith(".") for part in path.split("/")):
        raise ValueError("history paths cannot escape the document tree")


class DocumentHistoryMetadataChange(HistoryModel):
    field: str = Field(min_length=1, max_length=4096)
    before: HistoryJsonValue
    after: HistoryJsonValue


HistoryBlockChangeKind = Literal["added", "removed", "body", "kind", "attrs", "source", "reordered", "relocated"]


class DocumentHistoryBlockChange(HistoryModel):
    block_id: Id
    changes: list[HistoryBlockChangeKind] = Field(min_length=1, max_length=8)
    before: DocumentHistoryBlock | None
    after: DocumentHistoryBlock | None

    @model_validator(mode="after")
    def fixed_identity(self) -> Self:
        require_prefix(self.block_id, "blk")
        if len(set(self.changes)) != len(self.changes):
            raise ValueError("duplicate block change kind")
        if self.before is None and self.after is None:
            raise ValueError("a block change requires a historical version")
        for block in (self.before, self.after):
            if block is not None and block.block_id != self.block_id:
                raise ValueError("block change identity differs from its versions")
        if ("added" in self.changes) != (self.before is None):
            raise ValueError("block addition must have no before version")
        if ("removed" in self.changes) != (self.after is None):
            raise ValueError("block removal must have no after version")
        return self


class DocumentHistoryEntry(HistoryModel):
    commit: DocumentHistoryCommit
    before_path: HistoryPath | None
    after_path: HistoryPath | None
    source_changed: bool
    path_changed: bool

    @model_validator(mode="after")
    def actual_paths(self) -> Self:
        for path in (self.before_path, self.after_path):
            if path is not None:
                validate_history_path(path)
        if self.before_path is None and self.after_path is None:
            raise ValueError("history entry must affect the selected document")
        if not self.source_changed and not self.path_changed:
            raise ValueError("history entry must contain a document change")
        if self.path_changed != (self.before_path != self.after_path):
            raise ValueError("history path change differs from actual past paths")
        return self


class DocumentHistoryList(HistoryModel):
    format_version: Literal[1] = 1
    project_id: Id
    document_id: Id
    head_oid: GitOid | None
    scope: Literal["first_parent"] = "first_parent"
    items: list[DocumentHistoryEntry] = Field(max_length=100)
    offset: int = Field(ge=0)
    limit: int = Field(ge=1, le=100)
    scanned_commits: int = Field(ge=0, le=100)
    next_offset: int | None = Field(ge=0)
    has_more: bool
    shallow: bool
    limits: DocumentHistoryLimits = Field(default_factory=DocumentHistoryLimits)
    exclusions: list[HistoryExclusion] = Field(default_factory=lambda: list(HISTORY_EXCLUSIONS))

    @model_validator(mode="after")
    def bounded_page(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.document_id, "doc")
        if self.exclusions != HISTORY_EXCLUSIONS:
            raise ValueError("history exclusions must state the implemented scope")
        if len(self.items) > min(self.limit, self.scanned_commits):
            raise ValueError("history items exceed the observed commit page")
        if self.has_more != (self.next_offset is not None):
            raise ValueError("history continuation must match the scan coverage")
        if self.next_offset is not None and self.next_offset != self.offset + self.scanned_commits:
            raise ValueError("history continuation must use the scanned commit offset")
        if self.head_oid is None and (self.items or self.scanned_commits or self.has_more):
            raise ValueError("unborn Git history cannot contain committed entries")
        oids = [entry.commit.commit_oid for entry in self.items]
        if len(set(oids)) != len(oids):
            raise ValueError("duplicate history commit entry")
        return self


class DocumentHistoryDetail(HistoryModel):
    format_version: Literal[1] = 1
    project_id: Id
    document_id: Id
    head_oid: GitOid
    commit: DocumentHistoryCommit
    parent_oid: GitOid | None
    before: DocumentHistoryVersion | None
    after: DocumentHistoryVersion | None
    metadata_changes: list[DocumentHistoryMetadataChange] = Field(max_length=10000)
    block_changes: list[DocumentHistoryBlockChange] = Field(max_length=10000)
    raw_diff: str = Field(max_length=1048576)
    source_changed: bool
    path_changed: bool
    shallow: bool
    limits: DocumentHistoryLimits = Field(default_factory=DocumentHistoryLimits)
    exclusions: list[HistoryExclusion] = Field(default_factory=lambda: list(HISTORY_EXCLUSIONS))

    @model_validator(mode="after")
    def selected_document(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.document_id, "doc")
        if self.exclusions != HISTORY_EXCLUSIONS:
            raise ValueError("history exclusions must state the implemented scope")
        if len(self.raw_diff.encode("utf-8")) > 1048576:
            raise ValueError("raw diff byte budget exceeded")
        if self.commit.parent_oids:
            if self.parent_oid not in self.commit.parent_oids:
                raise ValueError("history comparison must select an actual direct parent")
        elif self.parent_oid is not None or self.before is not None:
            raise ValueError("root commit history compares against document absence")
        versions = [version for version in (self.before, self.after) if version is not None]
        if not versions or any(version.document_id != self.document_id for version in versions):
            raise ValueError("history versions must match the selected document")
        before_path = self.before.path if self.before else None
        after_path = self.after.path if self.after else None
        if self.path_changed != (before_path != after_path):
            raise ValueError("history path change differs from actual document versions")
        before_source = self.before.source if self.before else None
        after_source = self.after.source if self.after else None
        if self.source_changed != (before_source != after_source):
            raise ValueError("history source change differs from actual document versions")
        fields = [change.field for change in self.metadata_changes]
        ids = [change.block_id for change in self.block_changes]
        if len(set(fields)) != len(fields) or len(set(ids)) != len(ids):
            raise ValueError("duplicate semantic history change")
        before_blocks = {block.block_id: block for block in self.before.blocks} if self.before else {}
        after_blocks = {block.block_id: block for block in self.after.blocks} if self.after else {}
        for change in self.block_changes:
            selected = before_blocks.get(change.block_id) or after_blocks.get(change.block_id)
            if selected is None:
                raise ValueError("unrelated project block cannot appear in selected document history")
            if change.before is not None and change.before.document_id == self.document_id:
                if before_blocks.get(change.block_id) != change.before:
                    raise ValueError("before block differs from selected historical version")
            if change.after is not None and change.after.document_id == self.document_id:
                if after_blocks.get(change.block_id) != change.after:
                    raise ValueError("after block differs from selected historical version")
        return self


HISTORY_SCHEMAS = {
    "document-history-list": DocumentHistoryList,
    "document-history-detail": DocumentHistoryDetail,
}
