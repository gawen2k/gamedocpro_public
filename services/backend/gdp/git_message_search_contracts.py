"""Closed Git message searches, distinct from current planning resources."""
from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from gdp.contracts import Digest, Id
from gdp.history_contracts import DocumentHistoryCommit, GitOid, HistoryModel
from gdp.search_contracts import normalized_query


class GitMessageSearchInput(HistoryModel):
    query: Annotated[str, Field(min_length=1, max_length=256)]
    limit: Annotated[int, Field(ge=1, le=100)] = 20
    cursor: Annotated[str, Field(min_length=1, max_length=4096)] | None = None

    @field_validator("query")
    @classmethod
    def query_text(cls, value: str) -> str:
        return normalized_query(value)


class GitMessageSearchLimits(HistoryModel):
    max_commits: Literal[20000] = 20000
    max_commit_bytes: Literal[65536] = 65536
    max_request_object_bytes: Literal[33554432] = 33554432
    max_normalized_bytes: Literal[67108864] = 67108864
    max_response_bytes: Literal[16777216] = 16777216
    request_timeout_seconds: Literal[20] = 20


class GitMessageSearchReference(HistoryModel):
    commit_oid: GitOid
    head_oid: GitOid
    manifest_digest: Digest


class GitMessageSearchHit(HistoryModel):
    kind: Literal["git_commit"] = "git_commit"
    commit_oid: GitOid
    title: Annotated[str, Field(min_length=1, max_length=160)]
    snippet: Annotated[str, Field(max_length=600)]
    author_name: Annotated[str, Field(max_length=4096)]
    authored_at: str
    reference: GitMessageSearchReference

    @model_validator(mode="after")
    def identity(self) -> Self:
        if self.commit_oid != self.reference.commit_oid:
            raise ValueError("Git result and reference identities differ")
        DocumentHistoryCommit.utc_timestamp(self.authored_at)
        return self


class GitMessageSearchResult(HistoryModel):
    project_id: Id
    scope: Literal["reachable_head"] = "reachable_head"
    head_oid: GitOid | None
    shallow: bool
    scanned_commits: Annotated[int, Field(ge=0, le=20000)]
    query: Annotated[str, Field(min_length=1, max_length=256)]
    limit: Annotated[int, Field(ge=1, le=100)]
    items: list[GitMessageSearchHit] = Field(max_length=100)
    total_count: Annotated[int, Field(ge=0, le=20000)]
    returned_count: Annotated[int, Field(ge=0, le=100)]
    has_more: bool
    next_cursor: Annotated[str, Field(min_length=1, max_length=4096)] | None
    manifest_digest: Digest
    query_digest: Digest
    limits: GitMessageSearchLimits = Field(default_factory=GitMessageSearchLimits)

    @model_validator(mode="after")
    def page(self) -> Self:
        ids = [item.commit_oid for item in self.items]
        if (len(ids) != len(set(ids)) or self.returned_count != len(ids)
                or not self.returned_count <= self.limit
                or not self.returned_count <= self.total_count <= self.scanned_commits
                or self.has_more != (self.next_cursor is not None)
                or self.has_more and (not ids or self.total_count <= self.returned_count)
                or self.head_oid is None and (self.scanned_commits or self.total_count or self.shallow)
                or self.head_oid is not None and not self.scanned_commits
                or any(item.reference.head_oid != self.head_oid
                       or item.reference.manifest_digest != self.manifest_digest for item in self.items)):
            raise ValueError("invalid pinned Git message search page")
        return self


class GitMessageSourceView(HistoryModel):
    project_id: Id
    scope: Literal["reachable_head"] = "reachable_head"
    head_oid: GitOid
    shallow: bool
    manifest_digest: Digest
    commit: DocumentHistoryCommit
    limits: GitMessageSearchLimits = Field(default_factory=GitMessageSearchLimits)
