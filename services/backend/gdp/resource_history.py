"""Read-only change history of one resource: its commits and its queued saves (ADR 0130).

The commits come from the same scan as the recent changes (ADR 0109): every commit that
touched the resource's original files inside the scanned window, following file renames.
Each commit carries the app receipts of the saves it recorded: their save time
(``ParkD-Saved-At``), generation and editor. A commit records every save of its files
together, so its saves may also have changed other resources of the same commit.

Saves still waiting for a commit are listed from the queue with their own save time and
editor; they are exact for this resource. Nothing here writes originals, the queue or Git.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
from typing import Annotated, Literal

from pydantic import Field

from gdp.contracts import Id, StrictModel
from gdp.git_changes import visible_message
from gdp.history_contracts import GitOid
from gdp.history_git import HistoryGitReader
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.recent_changes import (
    RECENT_KINDS,
    CreatedState,
    RecentKind,
    Touch,
    TouchChange,
    _key,
    _timestamp,
    observe,
    resource_facts,
)
from gdp.storage import WorkspaceStorage, commit_via, trailer_groups, valid_saved_at

MAX_HISTORY_LIMIT = 100
DEFAULT_HISTORY_LIMIT = 20
MAX_PENDING_SAVES = 100
MAX_SAVE_PATHS = 10
_RECEIPT = {"Operation-ID", "Request-ID", "ParkD-Idempotency-Key", "ParkD-Fingerprint", "ParkD-Generation"}


class HistorySave(StrictModel):
    operation_id: str | None
    generation: Annotated[int, Field(ge=0)] | None
    saved_at: str | None = Field(description="저장 시각(UTC)입니다. 시각을 기록하기 전의 저장이면 null입니다.")  # i18n-ignore: OpenAPI field description, not a response message
    contributor: str | None = Field(description="저장 당시 기록된 수정자 이름입니다. 확인할 수 없으면 null입니다.")  # i18n-ignore: OpenAPI field description, not a response message


class HistoryCommit(StrictModel):
    oid: GitOid
    committed_at: str = Field(description="커밋 시각(UTC)입니다.")  # i18n-ignore: OpenAPI field description, not a response message
    subject: str
    author_name: str = Field(description="Git 커밋 작성자입니다. 수정자는 saves의 contributor입니다(ADR 0112).")  # i18n-ignore: OpenAPI field description, not a response message
    committed_via: Literal["mcp"] | None
    change: TouchChange = Field(
        description="이 커밋에서 이 자료의 변화입니다. moved는 파일명·모듈 이동과 함께 내용도 바뀐 것입니다.")  # i18n-ignore: OpenAPI field description, not a response message
    path: str = Field(description="이 커밋 당시 자료의 원본 파일 경로입니다(시트는 바뀐 파일 하나).")  # i18n-ignore: OpenAPI field description, not a response message
    generation: Annotated[int, Field(ge=0)] | None = Field(description="이 커밋에 기록된 저장 작업의 가장 큰 세대입니다.")  # i18n-ignore: OpenAPI field description, not a response message
    saves: list[HistorySave] = Field(
        description="이 커밋이 기록한 저장 작업 전체입니다(저장 순서). 한 커밋은 고른 파일의 저장을 함께 기록하므로 다른 "  # i18n-ignore: OpenAPI field description, not a response message
                    "자료를 바꾼 저장도 섞일 수 있습니다.")
    saves_unknown: bool = Field(description="앱 영수증이 없거나 읽지 못한 커밋입니다(앱 밖에서 만든 커밋 등).")  # i18n-ignore: OpenAPI field description, not a response message


class PendingSave(StrictModel):
    operation_id: str
    generation: Annotated[int, Field(ge=0)]
    saved_at: str | None = Field(description="저장 시각(UTC)입니다. 시각을 기록하기 전의 저장이면 null입니다.")  # i18n-ignore: OpenAPI field description, not a response message
    contributor: str | None
    contributor_unknown: bool
    saved: bool = Field(description="원본 파일까지 쓰기를 마쳤는지입니다.")  # i18n-ignore: OpenAPI field description, not a response message
    file_count: Annotated[int, Field(ge=0)] = Field(description="이 저장이 바꾼 이 자료의 파일 수입니다.")  # i18n-ignore: OpenAPI field description, not a response message
    paths: list[str] = Field(description=f"이 저장이 바꾼 이 자료의 파일입니다(최대 {MAX_SAVE_PATHS}개).")  # i18n-ignore: OpenAPI field description, not a response message


class HistoryResource(StrictModel):
    id: Id
    kind: RecentKind
    title: str
    module: str


class ResourceHistoryCoverage(StrictModel):
    partial: bool
    total_commits: Annotated[int, Field(ge=0)] = Field(description="조회한 이력 안에서 이 자료를 바꾼 커밋 수입니다.")  # i18n-ignore: OpenAPI field description, not a response message
    returned_commits: Annotated[int, Field(ge=0)]
    offset: Annotated[int, Field(ge=0)]
    next_offset: Annotated[int, Field(ge=0)] | None = Field(description="더 오래된 커밋을 읽을 다음 offset입니다.")  # i18n-ignore: OpenAPI field description, not a response message
    total_pending: Annotated[int, Field(ge=0)]
    returned_pending: Annotated[int, Field(ge=0)]
    omitted_reason: Literal["limit", "char_budget", "byte_budget"] | None
    history_complete: bool = Field(
        description="true면 첫 커밋까지 확인했습니다. false면 조회 범위보다 오래된 커밋은 목록에 없습니다.")  # i18n-ignore: OpenAPI field description, not a response message
    scanned_commits: Annotated[int, Field(ge=0)]


class ResourceHistory(StrictModel):
    generation: Annotated[int, Field(ge=0)]
    head: GitOid | None
    resource: HistoryResource
    created_at: str | None = Field(description="처음 만든 시각(UTC)입니다. 커밋이면 커밋 시각, 커밋 전이면 첫 저장 시각입니다.")  # i18n-ignore: OpenAPI field description, not a response message
    created_commit_oid: GitOid | None
    created_state: CreatedState
    pending: list[PendingSave] = Field(description="이 자료를 바꾼 커밋 전 저장입니다(최근 순).")  # i18n-ignore: OpenAPI field description, not a response message
    commits: list[HistoryCommit] = Field(description="이 자료를 바꾼 커밋입니다(최근 순).")  # i18n-ignore: OpenAPI field description, not a response message
    coverage: ResourceHistoryCoverage


RESOURCE_HISTORY_SCHEMAS = {"resource-history": ResourceHistory}


def _contributor(group: dict[str, str]) -> str | None:
    raw = group.get("ParkD-Contributor")
    if raw is None or raw == "unknown":
        return None
    try:
        name = base64.b64decode(raw.encode("ascii"), altchars=b"-_", validate=True).decode("utf-8")
        return WorkspaceStorage._contributor_name(name)
    except (ValueError, UnicodeError, binascii.Error):
        return None


def receipt_saves(message: str) -> tuple[list[HistorySave], bool]:
    """The saves a commit message's receipts name; ``True`` when there are none to read."""
    try:
        groups = trailer_groups(message)
    except ProjectError:
        return [], True
    saves: list[HistorySave] = []
    unknown = not groups
    for group in groups:
        if not group.keys() >= _RECEIPT or not group["ParkD-Generation"].isdigit():
            unknown = True
            continue
        saved_at = group.get("ParkD-Saved-At")
        try:
            saved_at = valid_saved_at(saved_at) if saved_at is not None else None
        except ValueError:
            saved_at = None
        saves.append(HistorySave(operation_id=group["Operation-ID"], generation=int(group["ParkD-Generation"]),
                                 saved_at=saved_at, contributor=_contributor(group)))
    return saves, unknown


def _messages(engine: MutationEngine, oids: list[str]) -> dict[str, tuple[str, str]]:
    """Author name and full message of some commits in one Git call."""
    if not oids:
        return {}
    reader = HistoryGitReader(engine.storage)
    raw, _ = reader._git("log", "--no-walk=unsorted", "--format=%x1e%H%x00%an%x00%B", *oids, "--",
                         limit=16 * 1024 * 1024)
    found: dict[str, tuple[str, str]] = {}
    for record in raw.split(b"\x1e")[1:]:
        parts = record.split(b"\0", 2)
        if len(parts) == 3:
            found[parts[0].decode("ascii", "replace")] = (parts[1].decode("utf-8", "replace"),
                                                         parts[2].decode("utf-8", "replace"))
    return found


def _commit(touch: Touch, generation: int | None, messages: dict[str, tuple[str, str]]) -> HistoryCommit:
    author, message = messages.get(touch.oid, ("", ""))
    subject, _ = visible_message(message)
    saves, unknown = receipt_saves(message)
    return HistoryCommit(oid=touch.oid, committed_at=_timestamp(touch.epoch), subject=subject or "(메시지 없음)",
                         author_name=author, committed_via=commit_via(message), change=touch.change, path=touch.path,
                         generation=generation, saves=saves, saves_unknown=unknown)


def build_resource_history(engine: MutationEngine, resource_id: str, *, limit: int = DEFAULT_HISTORY_LIMIT,
                           offset: int = 0) -> ResourceHistory:
    """One document, sheet or media item's commits (newest first) and its saves waiting for a commit."""
    if (type(limit) is not int or not 1 <= limit <= MAX_HISTORY_LIMIT or type(offset) is not int
            or not 0 <= offset <= 1_000_000):
        raise ProjectError("resource_range", "자료 이력 조회 범위가 올바르지 않습니다.", 422)
    with engine.storage.read_observation() as observation:
        index = engine._index()
        resource = index.resources.get(resource_id)
        if resource is None or resource.kind not in RECENT_KINDS:
            raise ProjectError("resource_missing", "현재 프로젝트에서 대상 자료를 찾을 수 없습니다.", 404)
        observed = observe(engine, observation)
        facts = resource_facts(engine, observed, resource)
        shown = facts.touches[offset:offset + limit]
        messages = _messages(engine, [touch.oid for touch in shown])
        commits = [_commit(touch, observed.scan.generations.get(touch.oid), messages) for touch in shown]
        newest = list(reversed(facts.pending))[:MAX_PENDING_SAVES]
        pending = []
        for operation in newest:
            paths = sorted(path for path in operation.files if _key(path) in facts.keys)
            pending.append(PendingSave(
                operation_id=operation.operation_id, generation=operation.generation, saved_at=operation.saved_at,
                contributor=operation.contributor, contributor_unknown=not operation.contributor_known,
                saved=operation.saved, file_count=len(paths), paths=paths[:MAX_SAVE_PATHS]))
        if not index.is_current():
            raise ProjectError("stale_digest", "자료 이력 조회 중 원본이 변경되었습니다. 다시 시도해 주세요.", 412)
    total = len(facts.touches)
    more = offset + len(commits) < total
    raw = resource.raw
    return ResourceHistory(
        generation=observed.generation, head=observed.head,
        resource=HistoryResource(id=resource.id, kind=resource.kind,
                                 title=str(raw.get("title", "")), module=str(raw.get("module", ""))),
        created_at=facts.created_at, created_commit_oid=facts.created.oid if facts.created is not None else None,
        created_state=facts.created_state, pending=pending, commits=commits,
        coverage=ResourceHistoryCoverage(
            partial=more or len(pending) < len(facts.pending), total_commits=total, returned_commits=len(commits),
            offset=offset, next_offset=offset + len(commits) if more else None,
            total_pending=len(facts.pending), returned_pending=len(pending),
            omitted_reason="limit" if more or len(pending) < len(facts.pending) else None,
            history_complete=observed.scan.complete, scanned_commits=observed.scan.commits),
    )


def bounded_history(result: ResourceHistory, fits: Callable[[ResourceHistory], bool | str]) -> ResourceHistory:
    """Drop the oldest commits, then the oldest pending saves, until ``fits`` accepts the result."""
    current = result
    verdict = fits(current)
    while verdict is not True and (current.commits or current.pending):
        reason: Literal["char_budget", "byte_budget"] = "byte_budget" if verdict == "byte_budget" else "char_budget"
        commits, pending = list(current.commits), list(current.pending)
        if commits:
            commits = commits[:max(0, min(len(commits) - 1, len(commits) * 9 // 10))]
        else:
            pending = pending[:max(0, min(len(pending) - 1, len(pending) * 9 // 10))]
        coverage = current.coverage
        current = current.model_copy(update={"commits": commits, "pending": pending, "coverage": coverage.model_copy(update={
            "partial": True, "returned_commits": len(commits), "returned_pending": len(pending),
            "next_offset": coverage.offset + len(commits) if coverage.offset + len(commits) < coverage.total_commits else None,
            "omitted_reason": reason})})
        verdict = fits(current)
    return current
