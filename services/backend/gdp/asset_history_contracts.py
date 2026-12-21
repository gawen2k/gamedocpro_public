"""Closed, source-proven media Git views; content bytes are verified separately."""

from __future__ import annotations

from typing import Literal, Self

from pydantic import Field, model_validator

from gdp.asset_history_projection import (
    MAX_METADATA_BYTES, MAX_METADATA_PATHS, MAX_PUBLIC_BYTES, MAX_REFERENCES,
    asset_change, asset_version, git_blob_oid, metadata_path,
)
from gdp.contracts import Asset, Digest, Id, SafeInteger, canonical_json, require_prefix
from gdp.history_contracts import DocumentHistoryBlock, DocumentHistoryCommit, DocumentHistoryVersion, GitOid, HistoryModel
from gdp.history_projection import document_version
from gdp.project_config import ProjectError
from gdp.sheet_history_contracts import SheetHistoryMetadataChange

AssetHistoryExclusion = Literal["sheet_asset_ref_history", "capture_attachment_history", "chat_attachment_history",
                                "restore", "remote_fetch", "uncommitted_changes", "content_verification"]
ASSET_HISTORY_EXCLUSIONS: list[AssetHistoryExclusion] = ["sheet_asset_ref_history", "capture_attachment_history",
    "chat_attachment_history", "restore", "remote_fetch", "uncommitted_changes", "content_verification"]


class AssetHistoryLimits(HistoryModel):
    max_page_commits: Literal[100] = 100
    max_tree_bytes: Literal[1048576] = 1048576
    max_tree_paths: Literal[8192] = 8192
    max_metadata_bytes: Literal[1048576] = 1048576
    max_metadata_paths: Literal[128] = 128
    max_metadata_index_bytes: Literal[4194304] = 4194304
    max_document_bytes: Literal[262144] = 262144
    max_document_paths: Literal[2000] = 2000
    max_document_snapshot_bytes: Literal[16777216] = 16777216
    max_references: Literal[10000] = 10000
    max_projected_source_bytes: Literal[16777216] = 16777216
    max_projected_blocks: Literal[20000] = 20000
    max_request_object_bytes: Literal[33554432] = 33554432
    max_raw_diff_bytes: Literal[1048576] = 1048576
    max_public_bytes: Literal[33554432] = MAX_PUBLIC_BYTES
    max_commit_message_bytes: Literal[65536] = 65536
    max_plain_content_bytes: Literal[8388608] = 8388608
    max_lfs_content_bytes: Literal[134217728] = 134217728
    request_timeout_seconds: Literal[20] = 20


class AssetHistoryVersion(HistoryModel):
    asset_id: Id
    path: str = Field(max_length=4096)
    metadata_blob_oid: GitOid
    digest: Digest
    source: str = Field(max_length=MAX_METADATA_BYTES)
    asset: Asset
    blob_path: str = Field(max_length=4096)
    content_blob_oid: GitOid | None
    content_git_size: SafeInteger | None = Field(ge=0, le=134217728)

    @model_validator(mode="after")
    def exact_source(self) -> Self:
        require_prefix(self.asset_id, "asset")
        try:
            expected = asset_version(self.path, self.metadata_blob_oid, self.source.encode("utf-8"),
                                     self.content_blob_oid, self.content_git_size)
        except ProjectError as error:
            raise ValueError("historical asset cannot prove its complete metadata source") from error
        if canonical_json(self.model_dump(mode="json")) != canonical_json(expected):
            raise ValueError("historical asset projection differs from its exact Git metadata")
        return self


class AssetHistoryReference(HistoryModel):
    document_id: Id
    path: str = Field(max_length=4096)
    block_id: Id
    asset_id: Id
    block: DocumentHistoryBlock

    @model_validator(mode="after")
    def exact_fixed_block(self) -> Self:
        require_prefix(self.asset_id, "asset")
        if (self.block.document_id != self.document_id or self.block.path != self.path
                or self.block.block_id != self.block_id or self.block.kind != "gd-media"
                or self.block.attrs.get("asset") != self.asset_id):
            raise ValueError("historical media reference differs from its fixed source block")
        return self


class AssetHistoryReferenceChange(HistoryModel):
    block_id: Id
    changes: list[Literal["added", "removed", "replaced", "relocated", "context", "attributes", "reordered", "source"]] = Field(min_length=1, max_length=8)
    before: AssetHistoryReference | None
    after: AssetHistoryReference | None

    @model_validator(mode="after")
    def same_fixed_block(self) -> Self:
        require_prefix(self.block_id, "blk")
        if (len(set(self.changes)) != len(self.changes) or self.before is None and self.after is None
                or any(side.block_id != self.block_id for side in (self.before, self.after) if side is not None)):
            raise ValueError("media reference changes require one actual fixed block")
        return self


class AssetHistoryEntry(HistoryModel):
    commit: DocumentHistoryCommit
    before_path: str | None
    after_path: str | None
    source_changed: bool
    blob_changed: bool
    path_changed: bool
    reference_changed: bool

    @model_validator(mode="after")
    def actual_change(self) -> Self:
        for path in (self.before_path, self.after_path):
            if path is not None:
                metadata_path(path)
        if (not any((self.source_changed, self.blob_changed, self.path_changed, self.reference_changed))
                or self.path_changed != (self.before_path != self.after_path)):
            raise ValueError("media history entry must represent an actual source or direct-reference change")
        return self


class AssetHistoryList(HistoryModel):
    format_version: Literal[1] = 1
    project_id: Id
    asset_id: Id
    head_oid: GitOid | None
    scope: Literal["first_parent"] = "first_parent"
    reference_coverage: Literal["complete_gd_media_document_references"] = "complete_gd_media_document_references"
    items: list[AssetHistoryEntry] = Field(max_length=100)
    offset: int = Field(ge=0, le=1000000)
    limit: int = Field(ge=1, le=100)
    scanned_commits: int = Field(ge=0, le=100)
    next_offset: int | None = Field(ge=0, le=1000100)
    has_more: bool
    shallow: bool
    limits: AssetHistoryLimits = Field(default_factory=AssetHistoryLimits)
    exclusions: list[AssetHistoryExclusion] = Field(default_factory=lambda: list(ASSET_HISTORY_EXCLUSIONS))

    @model_validator(mode="after")
    def complete_page(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.asset_id, "asset")
        if self.exclusions != ASSET_HISTORY_EXCLUSIONS or len(self.items) > min(self.limit, self.scanned_commits):
            raise ValueError("media history page exceeds its explicit observed scope")
        if (self.has_more != (self.next_offset is not None)
                or self.next_offset is not None and self.next_offset != self.offset + self.scanned_commits
                or self.head_oid is None and (self.items or self.scanned_commits or self.has_more)):
            raise ValueError("media history continuation requires an exact scanned offset")
        if len({item.commit.commit_oid for item in self.items}) != len(self.items):
            raise ValueError("duplicate historical media commit")
        return self


class AssetHistoryDetail(HistoryModel):
    format_version: Literal[1] = 1
    project_id: Id
    asset_id: Id
    head_oid: GitOid
    commit: DocumentHistoryCommit
    parent_oid: GitOid | None
    reference_coverage: Literal["complete_gd_media_document_references"] = "complete_gd_media_document_references"
    before: AssetHistoryVersion | None
    after: AssetHistoryVersion | None
    metadata_changes: list[SheetHistoryMetadataChange] = Field(max_length=100)
    before_documents: list[DocumentHistoryVersion] = Field(max_length=2000)
    after_documents: list[DocumentHistoryVersion] = Field(max_length=2000)
    before_related_assets: list[AssetHistoryVersion] = Field(max_length=MAX_METADATA_PATHS)
    after_related_assets: list[AssetHistoryVersion] = Field(max_length=MAX_METADATA_PATHS)
    reference_changes: list[AssetHistoryReferenceChange] = Field(max_length=MAX_REFERENCES)
    raw_diff: str = Field(max_length=1048576)
    source_changed: bool
    blob_changed: bool
    path_changed: bool
    reference_changed: bool
    shallow: bool
    limits: AssetHistoryLimits = Field(default_factory=AssetHistoryLimits)
    exclusions: list[AssetHistoryExclusion] = Field(default_factory=lambda: list(ASSET_HISTORY_EXCLUSIONS))

    @model_validator(mode="after")
    def exact_comparison(self) -> Self:
        require_prefix(self.project_id, "proj")
        require_prefix(self.asset_id, "asset")
        if (self.exclusions != ASSET_HISTORY_EXCLUSIONS or len(self.raw_diff.encode("utf-8")) > 1048576
                or self.before is None and self.after is None):
            raise ValueError("media history requires actual selected metadata and exact read exclusions")
        if self.commit.parent_oids:
            if self.parent_oid not in self.commit.parent_oids:
                raise ValueError("media history must compare an actual direct parent")
        elif self.parent_oid is not None or self.before is not None or self.before_documents or self.before_related_assets:
            raise ValueError("root media history compares against absence")
        for version in [*self.before_documents, *self.after_documents]:
            source = version.source.encode("utf-8")
            if (git_blob_oid(source, len(version.blob_oid)) != version.blob_oid
                    or canonical_json(document_version(version.path, version.blob_oid, source)) != canonical_json(version.model_dump(mode="json"))):
                raise ValueError("historical document evidence differs from its complete original Git bytes")
        dump = lambda value: value.model_dump(mode="json") if value is not None else None
        try:
            expected = asset_change(self.asset_id, dump(self.before), dump(self.after),
                [dump(value) for value in self.before_documents], [dump(value) for value in self.after_documents],
                [dump(value) for value in self.before_related_assets], [dump(value) for value in self.after_related_assets])
        except ProjectError as error:
            raise ValueError("historical media references cannot be proven from the supplied complete sources") from error
        if canonical_json(self.model_dump(mode="json", include=set(expected))) != canonical_json(expected):
            raise ValueError("historical media comparison differs from exact fixed-ID source evidence")
        if len(canonical_json(self.model_dump(mode="json"))) > MAX_PUBLIC_BYTES:
            raise ValueError("media history exceeds its actual UTF-8 JSON public budget")
        return self


ASSET_HISTORY_SCHEMAS = {"asset-history-list": AssetHistoryList, "asset-history-detail": AssetHistoryDetail}
