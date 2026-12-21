"""Project-scoped originals, with one mutation path and deferred Git commits."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Annotated, Any, Literal
from uuid import NAMESPACE_URL, uuid5

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from gdp import base_world, document_file_names
from gdp.base_world import BaseWorldView
from gdp.codec import parse_document
from gdp.contracts import (
    BlockInput,
    CellPatch,
    Digest,
    DocumentMetadata,
    Id,
    MEDIA_SECTION_TEXT_FIELDS,
    MEDIA_SECTION_TEXT_LIMIT,
    MediaAlign,
    MediaWidth,
    MetadataPatch,
    SheetSchema,
    Status,
    json_digest,
    row_shard,
)
from gdp.document_file_names import FileNamesPreview
from gdp.git_changes import (
    DEFAULT_LOG_LIMIT, MAX_LOG_LIMIT, GitCommitDetail, GitCommitInput, GitCommitResult, GitFileDiff, GitLog,
    GitWorkingChanges, build_commit_detail, build_commit_diff, build_log, build_working_changes, build_working_diff,
)
from gdp.git_snapshot import GitAuthor
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.project_contracts import BaseWorldLink
from gdp.projects import ProjectStore
from gdp.recent_changes import (
    DEFAULT_RECENT_LIMIT,
    MAX_EXCLUDES,
    MAX_RECENT_LIMIT,
    Period,
    RecentChanges,
    RecentKind,
    build_recent_changes,
    parse_moment,
)
from gdp.resource_history import (
    DEFAULT_HISTORY_LIMIT,
    MAX_HISTORY_LIMIT,
    ResourceHistory,
    build_resource_history,
)
from gdp.sheet_codec import parse_rows, parse_schema
from gdp.storage import WorkspaceStorage
from gdp.history_api import history_routes


type WorkspaceJson = (
    str | int | float | bool | None | list[WorkspaceJson] | dict[str, WorkspaceJson]
)


class WorkspaceInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class IssueIdsInput(WorkspaceInput):
    kinds: list[Literal["doc", "blk", "sheet", "col", "row", "asset", "view", "settings"]] = Field(
        min_length=1, max_length=1000
    )


class ApplyChangesInput(WorkspaceInput):
    change_set: dict[str, WorkspaceJson]
    mode: Literal["change", "question"] = "change"


class LocalContributorInput(WorkspaceInput):
    name: str = Field(min_length=1, max_length=80)


class LocalContributorView(WorkspaceInput):
    name: str | None = Field(max_length=80)


class ProjectNameView(WorkspaceInput):
    """The saved project name and the ``project.yaml`` digest a rename sends back (ADR 0123)."""

    name: str
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class RenameProjectInput(WorkspaceInput):
    request_id: Id
    name: str = Field(min_length=1, max_length=200)  # the contract (1-80 after trim) is checked by the service
    expected_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class SetBaseWorldInput(WorkspaceInput):
    """``base`` null removes the link (ADR 0127)."""

    request_id: Id
    base: BaseWorldLink | None
    expected_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class EditCellsInput(WorkspaceInput):
    request_id: Id
    expected_schema_digest: Digest
    cells: list[CellPatch] = Field(min_length=1, max_length=10000)


class EditBlockInput(WorkspaceInput):
    request_id: Id
    expected_digest: Digest
    body: str = Field(max_length=1_048_576)


class ReplaceBodyBlock(WorkspaceInput):
    op: Literal["replace_block"]
    block_id: Id
    body: str = Field(max_length=1_048_576)


class NewBodyBlock(WorkspaceInput):
    id: Id
    body: str = Field(max_length=1_048_576)


class InsertBodyBlocks(WorkspaceInput):
    """New text blocks after a fixed block of this document (``None``: at the start)."""

    op: Literal["insert_blocks"]
    after_block_id: Id | None
    blocks: list[NewBodyBlock] = Field(min_length=1, max_length=200)


class DeleteBodyBlock(WorkspaceInput):
    op: Literal["delete_block"]
    block_id: Id


class EditDocumentBodyInput(WorkspaceInput):
    """One whole-document edit: only the blocks that changed, saved together or not at all."""

    request_id: Id
    expected_digest: Digest
    operations: list[Annotated[ReplaceBodyBlock | InsertBodyBlocks | DeleteBodyBlock, Field(discriminator="op")]] = Field(
        min_length=1, max_length=1000
    )


class MediaLayoutInput(WorkspaceInput):
    """``null`` removes an attribute; an omitted field keeps its current value (ADR 0117)."""

    request_id: Id
    expected_digest: Digest
    align: MediaAlign | None = None
    width: MediaWidth | None = None
    body: str = Field(default="", max_length=2000)
    text_above: str = Field(default="", max_length=MEDIA_SECTION_TEXT_LIMIT)
    text_below: str = Field(default="", max_length=MEDIA_SECTION_TEXT_LIMIT)


class CreateDocumentInput(WorkspaceInput):
    request_id: Id
    metadata: DocumentMetadata
    blocks: list[BlockInput] = Field(max_length=1000)


class EditDocumentMetadataInput(WorkspaceInput):
    request_id: Id
    expected_digest: Digest
    patch: MetadataPatch


class MoveDocumentModuleInput(WorkspaceInput):
    """Move one document to another module folder (ADR 0108 amendment): module and file path change."""

    request_id: Id
    expected_digest: Digest
    module: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")


class FileNameTarget(WorkspaceInput):
    document_id: Id
    expected_digest: Digest


class FileNamesPreviewInput(WorkspaceInput):
    """Which documents' file names to compare with their titles (``None``: the whole project)."""

    document_ids: list[Id] | None = Field(default=None, min_length=1, max_length=200)
    style: Literal["title", "id"] = "title"


class FileNamesInput(WorkspaceInput):
    """Rename the previewed documents' files as one save (ADR 0126)."""

    request_id: Id
    scope: Literal["project", "documents"]
    style: Literal["title", "id"] = "title"
    documents: list[FileNameTarget] = Field(min_length=1, max_length=200)


class FileNamesResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    saved: bool
    committed: bool
    operation_id: str | None
    document_ids: list[Id]


class DeleteDocumentTarget(WorkspaceInput):
    document_id: Id
    expected_digest: Digest


class DeleteAssetTarget(WorkspaceInput):
    asset_id: Id
    expected_digest: Digest | None = None


class DeleteResourcesInput(WorkspaceInput):
    """Delete whole documents and assets as one save (ADR 0120), or only check it (``dry_run``)."""

    request_id: Id
    dry_run: bool = False
    documents: list[DeleteDocumentTarget] = Field(default_factory=list, max_length=20)
    assets: list[DeleteAssetTarget] = Field(default_factory=list, max_length=100)


class RestoreTarget(WorkspaceInput):
    kind: Literal["document", "media"]
    id: Id


class RestoreResourcesInput(WorkspaceInput):
    """Restore documents and assets deleted before a commit from HEAD as one save (ADR 0120)."""

    request_id: Id
    dry_run: bool = False
    items: list[RestoreTarget] = Field(min_length=1, max_length=120)


class ResourceSummary(WorkspaceInput):
    id: Id
    kind: Literal["doc", "sheet", "asset"]
    path: str
    digest: Digest
    title: str
    module: str
    status: Status
    summary: str
    tags: list[str]
    aliases: list[str]
    related_ids: list[Id]


class ResourceDiagnostic(WorkspaceInput):
    path: str
    code: str


class ResourceList(WorkspaceInput):
    items: list[ResourceSummary]
    digest: Digest
    generation: int
    total: int
    offset: int
    limit: int
    diagnostics: list[ResourceDiagnostic]


class DocumentOpenProblem(WorkspaceInput):
    code: str = Field(min_length=1, max_length=100)
    message: str = Field(max_length=16384)
    status: int = Field(ge=400, le=599)


class DocumentOpenError(WorkspaceInput):
    status: Literal["error"]
    problem: DocumentOpenProblem


class DocumentOpenCatalog(WorkspaceInput):
    status: Literal["ok"]
    value: ResourceList


class DocumentOpenDocument(WorkspaceInput):
    metadata: dict[str, WorkspaceJson]
    source: str
    blocks: list[dict[str, WorkspaceJson]]
    digest: Digest
    diagnostics: list[WorkspaceJson]
    generation: int = Field(ge=0)


class DocumentOpenDocumentResult(WorkspaceInput):
    status: Literal["ok"]
    value: DocumentOpenDocument


class DocumentOpenNotRequested(WorkspaceInput):
    status: Literal["not_requested"]
    reason: Literal["catalog_failed"]


class DocumentOpenGitStatus(WorkspaceInput):
    generation: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    pending_file_count: int = Field(ge=0)
    saved: bool
    committed: bool
    head: str | None
    synced: bool
    recovery_required: bool
    reconciliation_required: bool
    external_changes: list[str]
    initial_dirty_paths: list[str]


class DocumentOpenGitResult(WorkspaceInput):
    status: Literal["ok"]
    value: DocumentOpenGitStatus


class DocumentOpenSections(WorkspaceInput):
    catalog: Annotated[DocumentOpenCatalog | DocumentOpenError, Field(discriminator="status")]
    document: Annotated[
        DocumentOpenDocumentResult | DocumentOpenError | DocumentOpenNotRequested,
        Field(discriminator="status"),
    ]
    git_status: Annotated[DocumentOpenGitResult | DocumentOpenError, Field(discriminator="status")]


class DocumentOpenSnapshot(WorkspaceInput):
    format_version: Literal[1]
    document_id: Id
    generation: int = Field(ge=0)
    sections: DocumentOpenSections

    @model_validator(mode="after")
    def consistent_sections(self) -> DocumentOpenSnapshot:
        catalog, document, git = self.sections.catalog, self.sections.document, self.sections.git_status
        if isinstance(catalog, DocumentOpenCatalog):
            value = catalog.value
            if (value.generation != self.generation or value.limit != 100 or value.offset != 0
                    or len(value.items) > 100 or any(item.kind != "doc" for item in value.items)):
                raise ValueError("Document catalog must use the same observation and fixed first page")
        if isinstance(catalog, DocumentOpenError) != isinstance(document, DocumentOpenNotRequested):
            raise ValueError("Only a failed catalog prevents the document projection")
        if isinstance(document, DocumentOpenDocumentResult):
            if document.value.generation != self.generation or document.value.metadata.get("id") != self.document_id:
                raise ValueError("Document ID and generation must match the observation")
        elif isinstance(document, DocumentOpenError):
            if document.problem.code != "resource_missing" or document.problem.status != 404:
                raise ValueError("Only an observed missing document is a partial document error")
        if isinstance(git, DocumentOpenGitResult):
            if git.value.generation != self.generation:
                raise ValueError("Git status must use the same observation")
        elif git.problem.status != 503 or git.problem.code not in {"git_failed", "git_unavailable"}:
            raise ValueError("Only auxiliary Git availability errors are partial")
        if isinstance(catalog, DocumentOpenError) and catalog.problem.status in {401, 403}:
            raise ValueError("Authorization failure cannot expose partial sections")
        return self


class RevertOriginalInput(WorkspaceInput):
    request_id: Id
    commit_oid: str = Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")
    resource_id: Id
    row_id: Id | None = None
    column_id: Id | None = None
    block_id: Id | None = None

    @model_validator(mode="after")
    def target(self) -> RevertOriginalInput:
        if not (
            (self.block_id is not None and self.row_id is None and self.column_id is None)
            or (self.block_id is None and self.row_id is not None and self.column_id is not None)
        ):
            raise ValueError("Select one document block or one sheet cell")
        return self


def changes(request_id: str, summary: str, operations: list[dict[str, Any]]) -> dict[str, Any]:
    if not request_id.startswith("req_"):
        raise ProjectError("invalid_request_id", "유효한 요청 식별자가 필요합니다.", 422)
    return {
        "format_version": 1,
        "change_set_id": f"changeset_{uuid5(NAMESPACE_URL, request_id)}",
        "request_id": request_id,
        "summary": summary,
        "reason": None,
        "read_set": [],
        "operations": operations,
        "warnings": [],
    }


class WorkspaceHub:
    """Own per-project engines; originals and durable pending work live in storage.

    Saved work stays in the durable queue until the user commits selected files
    (ADR 0111); there are no automatic commit timers.
    """

    def __init__(
        self, *, on_open: Callable[[MutationEngine, str], None] | None = None,
    ) -> None:
        # Called once per engine when the project is opened in this process, outside the lock.
        # Read-only observations (diagnostics, exports, history) do not open it:
        # the callback may initialize or recover storage, which those reads promise not to do.
        self.on_open = on_open
        self.unopened: set[MutationEngine] = set()
        self.engines: dict[tuple[str, str], MutationEngine] = {}
        self.lock = threading.RLock()
        self.closed = False

    def get(self, store: ProjectStore, project_id: str, *, manage_local: bool = True) -> MutationEngine:
        repo, state = store.workspace_paths(project_id)
        key = (str(repo), str(state))
        binding = store.verified_state_binding(project_id)
        with self.lock:
            current = self.engines.get(key)
            if current is not None and current.storage.proof_identity != binding:
                self.unopened.discard(current)
                self.engines.pop(key)
            if key not in self.engines:
                # App commits name the app; the contributor line names the person.
                self.engines[key] = MutationEngine(
                    WorkspaceStorage(repo, state, author=GitAuthor("GameDocPro", "parkd@localhost"),
                                     proof_identity=binding)
                )
                self.unopened.add(self.engines[key])
            if self.engines[key].storage.restore_stopped:
                raise ProjectError("restored_project_stopped", "복원 원본을 보존한 중지 상태입니다. 복원 결과에서 작업 시작을 명시해 주세요.", 409)
            engine = self.engines[key]
            opened = engine in self.unopened and manage_local
            if opened:
                self.unopened.discard(engine)
        if opened and self.on_open is not None:
            self.on_open(engine, project_id)
        return engine

    def schedule(self, engine: MutationEngine, *, reset: bool = True) -> None:
        """Check that a save may continue; saved work is never committed automatically.

        ADR 0111 stops the former idle/max commit timers. Saved operations stay
        in the durable queue until the user commits selected files. The method is
        kept so every save path still runs the same current-write checks.
        """
        with self.lock:
            engine.storage.require_current_write()
            if engine.storage.restore_stopped:
                raise ProjectError("restored_project_stopped", "복원된 프로젝트의 작업 시작을 먼저 확인해 주세요.", 409)

    def close(self) -> None:
        """Stop accepting work. Shutdown does not commit saved work (ADR 0111)."""
        with self.lock:
            self.closed = True


def workspace_routes(
    router: APIRouter,
    store: ProjectStore,
    local: Callable[[Request], None],
    write_guard: Callable[[Request], None],
    *, content_local: Callable[[Request], None],
    upload_guard: Callable[[Request], None],
) -> None:
    from gdp.asset_thumbnails import ThumbnailService, ThumbnailSettings

    thumbnails = ThumbnailService(ThumbnailSettings.from_env(store.settings.state_dir))

    def open_project(engine: MutationEngine, project_id: str) -> None:
        # Opening a project fills its missing thumbnails in the background (ADR 0117).
        try:
            thumbnails.backfill(engine, project_id)
        except Exception:  # a derived cache never blocks opening a project
            logging.getLogger(__name__).debug("thumbnail backfill not queued", exc_info=True)

    hub = WorkspaceHub(on_open=open_project)
    from gdp.planning_local import planning_local_routes

    def local_planning_engine(project_id: str, write: bool) -> MutationEngine:
        return hub.get(store, project_id, manage_local=write)

    _gateway, run_grants = planning_local_routes(router, projects=store, local=local, write_guard=write_guard,
                                                 engine_for=local_planning_engine, schedule=hub.schedule)
    from gdp.local_assistant import assistant_routes
    assistant_routes(router, projects=store, grants=run_grants, local=local, write_guard=write_guard)
    router.add_event_handler("shutdown", hub.close)
    router.add_event_handler("shutdown", thumbnails.close)

    def engine_for(
        request: Request, project_id: str, *, write: bool = False,
        content: bool = False, schedule_pending: bool = True,
        manage_local: bool | None = None,
    ) -> MutationEngine:
        if write:
            write_guard(request)
        elif content:
            content_local(request)
        else:
            local(request)
        engine = hub.get(store, project_id,
                         manage_local=write or schedule_pending if manage_local is None else manage_local)
        if write:
            engine.storage.require_current_write()
        # Reads no longer arm commit timers (ADR 0111); ``schedule_pending`` only
        # keeps its effect on whether a read counts as opening the project.
        return engine

    def current_workspace(project_id: str, engine: MutationEngine | None = None) -> None:
        repo, state = store.workspace_paths(project_id)
        if engine is None:
            WorkspaceStorage(repo, state).require_current_write()
        elif repo != engine.storage.repo or state != engine.storage.state:
            raise ProjectError("project_context", "작업 중 프로젝트 저장 위치가 변경되었습니다.", 409)

    def authorizer(request: Request, project_id: str) -> Callable[[], None]:
        def check() -> None:
            write_guard(request)
            current_workspace(project_id)

        return check

    def apply(
        request: Request, project_id: str, payload: ApplyChangesInput
    ) -> dict[str, Any]:
        engine = engine_for(request, project_id, write=True)
        result = engine.apply(
            payload.change_set,
            idempotency_key=request.headers["idempotency-key"],
            mode=payload.mode,
            authorize=authorizer(request, project_id),
        )
        if result.get("saved") and not result.get("committed"):
            hub.schedule(engine)
        return result

    from gdp.asset_api import asset_routes

    def upload_authorizer(request: Request, project_id: str) -> Callable[[], None]:
        def check() -> None:
            upload_guard(request)
            current_workspace(project_id)

        return check

    asset_routes(router, engine_for=engine_for, authorizer=authorizer, upload_authorizer=upload_authorizer,
                 upload_guard=upload_guard, content_guard=content_local,
                 apply=apply, schedule=hub.schedule, thumbnails=thumbnails)

    from gdp.sheet_api import sheet_routes

    sheet_routes(router, engine_for=engine_for, apply=apply)

    from gdp.view_api import view_routes

    view_routes(router, engine_for=engine_for, apply=apply)

    from gdp.search_api import search_routes

    search_routes(router, engine_for=engine_for)

    from gdp.reference_api import reference_routes

    reference_routes(router, engine_for=engine_for)

    def read_authorizer(request: Request, project_id: str, engine: MutationEngine) -> Callable[[], None]:
        def check() -> None:
            local(request)
            current_workspace(project_id, engine)

        return check

    from gdp.git_message_search_api import git_message_search_routes
    from gdp.summary_api import summary_routes
    from gdp.workspace_status_api import workspace_status_routes

    git_message_search_routes(router, engine_for=engine_for, read_authorizer=read_authorizer)
    summary_routes(router, engine_for=engine_for, read_authorizer=read_authorizer)
    workspace_status_routes(router, engine_for=engine_for, read_authorizer=read_authorizer)

    from gdp.project_diagnostics_api import project_diagnostics_routes

    project_diagnostics_routes(router, engine_for=engine_for, read_authorizer=read_authorizer)

    from gdp.sheet_export_api import sheet_export_routes

    sheet_export_routes(router, engine_for=engine_for, read_authorizer=read_authorizer)

    from gdp.document_export_api import document_export_routes

    document_export_routes(router, engine_for=engine_for, read_authorizer=read_authorizer)

    history_routes(router, engine_for=engine_for, read_authorizer=read_authorizer)

    from gdp.sheet_history_api import sheet_history_routes

    sheet_history_routes(router, engine_for=engine_for, read_authorizer=read_authorizer)

    def history_content_authorizer(request: Request, project_id: str, engine: MutationEngine) -> Callable[[], None]:
        def check() -> None:
            content_local(request)
            repo, state = store.workspace_paths(project_id)
            if repo != engine.storage.repo or state != engine.storage.state:
                raise ProjectError("history_context", "미디어 이력의 프로젝트 저장 위치가 변경되었습니다.", 409)
        return check

    from gdp.asset_history_api import asset_history_routes

    asset_history_routes(router, engine_for=engine_for, read_authorizer=read_authorizer,
                         content_authorizer=history_content_authorizer)

    from gdp.block_history_revert_api import block_history_revert_routes

    block_history_revert_routes(router, engine_for=engine_for, operation_guard=write_guard,
                               read_authorizer=read_authorizer, write_authorizer=authorizer)

    from gdp.cell_history_revert_api import cell_history_revert_routes

    cell_history_revert_routes(router, engine_for=engine_for, operation_guard=write_guard,
                              read_authorizer=read_authorizer, write_authorizer=authorizer)

    from gdp.sheet_import_api import sheet_import_routes

    sheet_import_routes(router, engine_for=engine_for, operation_guard=write_guard,
                        read_authorizer=read_authorizer, write_authorizer=authorizer, upload_guard=upload_guard)

    from gdp.document_import_api import document_import_routes

    document_import_routes(router, engine_for=engine_for, operation_guard=write_guard,
                           read_authorizer=read_authorizer, write_authorizer=authorizer, upload_guard=upload_guard)

    from gdp.project_backup_api import project_backup_routes

    def backup_storage(project_id: str) -> WorkspaceStorage:
        repo, state = store.workspace_paths(project_id)
        binding = store.verified_state_binding(project_id)
        with hub.lock:
            existing = hub.engines.get((str(repo), str(state)))
            if existing is not None and existing.storage.proof_identity == binding:
                return existing.storage  # Preserve no-op ACKs held by this coordinator.
        return WorkspaceStorage(repo, state, proof_identity=binding)

    project_backup_routes(router, store=store, local=local, write_guard=write_guard,
                          content_local=content_local, storage_for=backup_storage)

    from gdp.sheet_schema_review_api import sheet_schema_review_routes
    sheet_schema_review_routes(router, engine_for=engine_for, operation_guard=write_guard,
                               read_authorizer=read_authorizer, write_authorizer=authorizer, schedule=hub.schedule)

    @router.post("/projects/{project_id}/ids")
    def issue_ids(
        project_id: str,
        payload: IssueIdsInput,
        request: Request,
    ) -> dict[str, Any]:
        engine = engine_for(request, project_id, write=True)
        return {
            "ids": engine.issue_ids(
                list(payload.kinds), idempotency_key=request.headers["idempotency-key"]
            )
        }

    @router.get("/projects/{project_id}/resources", response_model=ResourceList)
    def resources(
        project_id: str,
        request: Request,
        response: Response,
        kind: Literal["doc", "sheet", "asset"] | None = None,
        module: str | None = Query(None, max_length=100),
        status: Status | None = None,
        limit: int = Query(100, ge=1, le=1000),
        offset: int = Query(0, ge=0),
        expected_digest: str | None = Query(None, pattern=r"^[a-f0-9]{64}$"),
    ) -> ResourceList:
        result = engine_for(request, project_id).resources(
            kind=kind,
            module=module,
            status=status,
            limit=limit,
            offset=offset,
            expected_digest=expected_digest,
        )
        response.headers["ETag"] = '"' + json_digest(result) + '"'
        return ResourceList.model_validate(result)

    # Declared before /resources/{resource_id}, which would otherwise take "recent" as an ID.
    @router.get("/projects/{project_id}/resources/recent", response_model=RecentChanges)
    def recent_resources(
        project_id: str,
        request: Request,
        response: Response,
        kind: RecentKind | None = None,
        module: str | None = Query(None, min_length=1, max_length=100),
        limit: int = Query(DEFAULT_RECENT_LIMIT, ge=1, le=MAX_RECENT_LIMIT),
        since: str | None = Query(None, min_length=16, max_length=40),
        until: str | None = Query(None, min_length=16, max_length=40),
        since_generation: int | None = Query(None, ge=0),
        exclude_tags: Annotated[list[str] | None, Query(max_length=MAX_EXCLUDES)] = None,
        exclude_modules: Annotated[list[str] | None, Query(max_length=MAX_EXCLUDES)] = None,
    ) -> RecentChanges:
        # Same facts as the planning read tool list_recent_changes (ADR 0109, ADR 0130).
        period = Period(parse_moment(since, "since"), parse_moment(until, "until"), since_generation)
        result = build_recent_changes(engine_for(request, project_id), kind=kind, module=module, limit=limit,
                                      period=period, exclude_tags=exclude_tags, exclude_modules=exclude_modules)
        response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
        return result

    @router.get("/projects/{project_id}/resources/{resource_id}/change-history", response_model=ResourceHistory)
    def resource_change_history(
        project_id: str,
        resource_id: str,
        request: Request,
        limit: int = Query(DEFAULT_HISTORY_LIMIT, ge=1, le=MAX_HISTORY_LIMIT),
        offset: int = Query(0, ge=0, le=1_000_000),
    ) -> ResourceHistory:
        # Same facts as the planning read tool get_resource_history (ADR 0130).
        return build_resource_history(engine_for(request, project_id), resource_id, limit=limit, offset=offset)

    @router.get("/projects/{project_id}/resources/{resource_id}")
    def resource(
        project_id: str,
        resource_id: str,
        request: Request,
    ) -> dict[str, Any]:
        return engine_for(request, project_id).resource(resource_id)

    @router.get("/projects/{project_id}/documents/{resource_id}")
    def document(
        project_id: str,
        resource_id: str,
        request: Request,
        response: Response,
    ) -> dict[str, Any]:
        result = engine_for(request, project_id).document(resource_id)
        response.headers["ETag"] = '"' + result["digest"] + '"'
        return result

    @router.get("/projects/{project_id}/documents/{resource_id}/open", response_model=DocumentOpenSnapshot)
    def document_open(
        project_id: str,
        resource_id: Id,
        request: Request,
        response: Response,
    ) -> DocumentOpenSnapshot:
        if request.query_params:
            raise ProjectError("document_open_query", "지원하지 않는 요청 항목이 있습니다.", 422)
        engine = engine_for(request, project_id)

        def check() -> None:
            local(request)
            repo, state = store.workspace_paths(project_id)
            if repo != engine.storage.repo or state != engine.storage.state:
                raise ProjectError("document_open_context", "문서를 여는 동안 프로젝트 저장 위치가 변경됐습니다.", 409)

        check()
        try:
            result = DocumentOpenSnapshot.model_validate(engine.document_open(resource_id))
            response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
            response.headers["Cache-Control"] = "no-store"
            response.headers["Vary"] = "Origin, X-GDP-Session, Cookie"
            return result
        finally:
            check()

    @router.post("/projects/{project_id}/documents")
    def create_document(
        project_id: str,
        payload: CreateDocumentInput,
        request: Request,
    ) -> dict[str, Any]:
        change = changes(
            payload.request_id,
            "새 문서 생성",  # i18n-ignore: change-set summary stored in history, not a response message
            [
                {
                    "op": "create_document",
                    "metadata": payload.metadata.model_dump(mode="json"),
                    "blocks": [block.model_dump(mode="json") for block in payload.blocks],
                }
            ],
        )
        return apply(request, project_id, ApplyChangesInput(change_set=change))

    @router.patch("/projects/{project_id}/documents/{resource_id}/metadata")
    def edit_document_metadata(
        project_id: str,
        resource_id: str,
        payload: EditDocumentMetadataInput,
        request: Request,
    ) -> dict[str, Any]:
        # Resolve the declared document kind before delegating the mutation.
        # The shared metadata operation also supports sheets and assets.
        engine = engine_for(request, project_id, write=True)
        location = engine.resource(resource_id)
        if location["kind"] != "doc":
            raise ProjectError("target_type", "문서 메타데이터만 수정할 수 있습니다.", 422)
        change = changes(
            payload.request_id,
            "직접 문서 정보 편집",  # i18n-ignore: change-set summary stored in history, not a response message
            [
                {
                    "op": "patch_metadata",
                    "resource_id": resource_id,
                    "expected_digest": payload.expected_digest,
                    "patch": payload.patch.model_dump(mode="json", exclude_unset=True),
                }
            ],
        )
        return apply(request, project_id, ApplyChangesInput(change_set=change))

    @router.patch("/projects/{project_id}/documents/{resource_id}/module")
    def move_document_module(
        project_id: str,
        resource_id: str,
        payload: MoveDocumentModuleInput,
        request: Request,
    ) -> dict[str, Any]:
        # The same shared edit as the MCP `edit_document` metadata `module` update: the document's
        # module and file path change as one ordinary save (not committed). Fixed IDs and fixed-ID
        # links stay; relative links refuse the move (409 `relative_links`).
        from gdp import document_edit_mutation

        engine = engine_for(request, project_id, write=True)
        if engine.resource(resource_id)["kind"] != "doc":
            raise ProjectError("target_type", "문서만 다른 모듈로 옮길 수 있습니다.", 422)
        receipt, _ = document_edit_mutation.edit_document(engine, project_id, {
            "request_id": payload.request_id, "summary": "문서 모듈 이동", "document_id": resource_id,  # i18n-ignore: change-set summary stored in history, not a response message
            "expected_digest": payload.expected_digest,
            "operations": [{"op": "update_metadata", "patch": {"module": payload.module}}],
        }, idempotency_key=request.headers["idempotency-key"], authorize=authorizer(request, project_id))
        if receipt.get("saved") and not receipt.get("committed"):
            hub.schedule(engine)
        return receipt

    @router.patch("/projects/{project_id}/documents/{resource_id}/body")
    def edit_document_body(
        project_id: str,
        resource_id: str,
        payload: EditDocumentBodyInput,
        request: Request,
    ) -> dict[str, Any]:
        # The whole-document editor saves through the same shared edit as the MCP `edit_document`:
        # every changed block in one uncommitted save, unchanged blocks and fixed IDs kept as they
        # are. Deleting a block that is still referenced refuses the whole save (409 `block_referenced`).
        from gdp import document_edit_mutation

        engine = engine_for(request, project_id, write=True)
        if engine.resource(resource_id)["kind"] != "doc":
            raise ProjectError("target_type", "문서의 본문만 편집할 수 있습니다.", 422)
        receipt, _ = document_edit_mutation.edit_document(engine, project_id, {
            "request_id": payload.request_id, "summary": "직접 문서 편집", "document_id": resource_id,  # i18n-ignore: change-set summary stored in history, not a response message
            "expected_digest": payload.expected_digest,
            "operations": [item.model_dump(mode="json") for item in payload.operations],
        }, idempotency_key=request.headers["idempotency-key"], authorize=authorizer(request, project_id))
        if receipt.get("saved") and not receipt.get("committed"):
            hub.schedule(engine)
        return receipt

    @router.post("/projects/{project_id}/file-names/preview")
    def preview_file_names(
        project_id: str,
        payload: FileNamesPreviewInput,
        request: Request,
    ) -> FileNamesPreview:
        engine = engine_for(request, project_id, write=True)
        return document_file_names.preview(engine, document_ids=payload.document_ids, style=payload.style,
                                           authorize=authorizer(request, project_id))

    @router.post("/projects/{project_id}/file-names")
    def rename_files(
        project_id: str,
        payload: FileNamesInput,
        request: Request,
    ) -> FileNamesResult:
        # The same shared rename as the MCP `edit_documents` sync_file_name (ADR 0126): one ordinary
        # save (not committed). Content, fixed IDs and folders stay.
        documents = [item.document_id for item in payload.documents]
        if len(set(documents)) != len(documents):
            raise ProjectError("invalid_request", "같은 자료를 두 번 고를 수 없습니다.", 422)
        engine = engine_for(request, project_id, write=True)
        receipt, _ = document_file_names.apply(
            engine, project_id, scope=payload.scope, style=payload.style,
            documents=[item.model_dump(mode="json") for item in payload.documents], request_id=payload.request_id,
            idempotency_key=request.headers["idempotency-key"], authorize=authorizer(request, project_id))
        if receipt.get("saved") and not receipt.get("committed"):
            hub.schedule(engine)
        return FileNamesResult(saved=bool(receipt.get("saved")), committed=bool(receipt.get("committed")),
                               operation_id=receipt.get("operation_id"), document_ids=documents)

    @router.post("/projects/{project_id}/deletions")
    def delete_resources(
        project_id: str,
        payload: DeleteResourcesInput,
        request: Request,
    ) -> dict[str, Any]:
        # The same shared deletion as the MCP `edit_documents` delete_document·delete_media (ADR 0120):
        # one ordinary save (not committed); references refuse with document_referenced·media_in_use.
        from gdp import document_edit_mutation

        if not payload.documents and not payload.assets:
            raise ProjectError("invalid_request", "지울 문서나 미디어를 하나 이상 골라 주세요.", 422)
        documents = [item.document_id for item in payload.documents]
        assets = [item.asset_id for item in payload.assets]
        if len(set(documents)) != len(documents) or len(set(assets)) != len(assets):
            raise ProjectError("invalid_request", "같은 자료를 두 번 고를 수 없습니다.", 422)
        engine = engine_for(request, project_id, write=True)
        parts = [text for text in (f"문서 {len(documents)}개 삭제" if documents else "",  # i18n-ignore: change-set summary stored in history, not a response message
                                   f"미디어 {len(assets)}개 삭제" if assets else "") if text]  # i18n-ignore: change-set summary stored in history, not a response message
        receipt, _, outcome = document_edit_mutation.edit_documents(engine, project_id, {
            "request_id": payload.request_id, "summary": " · ".join(parts),
            "documents": [{"document_id": item.document_id, "expected_digest": item.expected_digest,
                           "operations": [{"op": "delete_document"}]} for item in payload.documents],
            "delete_media": [item.model_dump(mode="json") for item in payload.assets],
        }, idempotency_key=request.headers["idempotency-key"], authorize=authorizer(request, project_id),
            dry_run=payload.dry_run, temporary_ids=set())
        deleted_paths: dict[str, bool] = outcome.get("deleted_paths", {})
        result: dict[str, Any] = dict(receipt) if receipt is not None else {
            "saved": False, "committed": False, "operation_id": None}
        result.update({
            "dry_run": payload.dry_run, "deleted_document_ids": documents, "deleted_asset_ids": assets,
            "unused_asset_ids": outcome.get("unused_asset_ids", []),
            "deleted_paths": [{"path": path, "in_head": committed} for path, committed in sorted(deleted_paths.items())],
        })
        if receipt is not None and receipt.get("saved") and not receipt.get("committed"):
            hub.schedule(engine)
        return result

    @router.post("/projects/{project_id}/restorations")
    def restore_resources(
        project_id: str,
        payload: RestoreResourcesInput,
        request: Request,
    ) -> dict[str, Any]:
        # The same restore as the MCP `edit_documents` restore_deleted (ADR 0120 되살리기): HEAD's
        # bytes saved as one ordinary uncommitted save; the changes screen then shows them as unchanged.
        from gdp import resource_restore

        items = [item.model_dump(mode="json") for item in payload.items]
        engine = engine_for(request, project_id, write=True)
        receipt, outcome = resource_restore.restore_deleted(engine, project_id, {
            "request_id": payload.request_id, "summary": resource_restore.restore_summary(items), "items": items,
        }, idempotency_key=request.headers["idempotency-key"], authorize=authorizer(request, project_id),
            dry_run=payload.dry_run)
        result: dict[str, Any] = dict(receipt) if receipt is not None else {
            "saved": False, "committed": False, "operation_id": None}
        result.update({
            "dry_run": payload.dry_run,
            "restored_document_ids": [item["id"] for item in items if item["kind"] == "document"],
            "restored_asset_ids": [item["id"] for item in items if item["kind"] == "media"],
            "restored_paths": outcome.get("restored_paths"),
        })
        if receipt is not None and receipt.get("saved") and not receipt.get("committed"):
            hub.schedule(engine)
        return result

    @router.post("/projects/{project_id}/changes/preview")
    def preview(
        project_id: str,
        payload: ApplyChangesInput,
        request: Request,
    ) -> dict[str, Any]:
        engine = engine_for(request, project_id)
        with engine.storage.locked():
            return engine.preview(payload.change_set, mode=payload.mode)

    @router.post("/projects/{project_id}/changes/apply")
    def apply_changes(
        project_id: str,
        payload: ApplyChangesInput,
        request: Request,
    ) -> dict[str, Any]:
        return apply(request, project_id, payload)

    @router.patch("/projects/{project_id}/documents/{resource_id}/blocks/{block_id}")
    def edit_block(
        project_id: str,
        resource_id: str,
        block_id: str,
        payload: EditBlockInput,
        request: Request,
    ) -> dict[str, Any]:
        change = changes(
            payload.request_id,
            "직접 문서 블록 편집",  # i18n-ignore: change-set summary stored in history, not a response message
            [
                {
                    "op": "replace_block",
                    "resource_id": resource_id,
                    "block_id": block_id,
                    "expected_digest": payload.expected_digest,
                    "body": payload.body,
                }
            ],
        )
        return apply(request, project_id, ApplyChangesInput(change_set=change))

    @router.patch("/projects/{project_id}/documents/{resource_id}/blocks/{block_id}/media-layout")
    def edit_media_layout(
        project_id: str,
        resource_id: str,
        block_id: str,
        payload: MediaLayoutInput,
        request: Request,
    ) -> dict[str, Any]:
        layout = payload.model_dump(include={"align", "width", "body", *MEDIA_SECTION_TEXT_FIELDS}, exclude_unset=True)
        if not layout:
            raise ProjectError("invalid_layout", "바꿀 배치, 크기 또는 텍스트가 필요합니다.", 422)
        change = changes(
            payload.request_id,
            "미디어 블록 편집",  # i18n-ignore: change-set summary stored in history, not a response message
            [{"op": "set_media_layout", "resource_id": resource_id, "block_id": block_id,
              "expected_digest": payload.expected_digest, **layout}],
        )
        return apply(request, project_id, ApplyChangesInput(change_set=change))

    @router.get("/projects/{project_id}/git/status")
    @router.get("/projects/{project_id}/health")
    def status(
        project_id: str, request: Request
    ) -> dict[str, Any]:
        return engine_for(request, project_id).storage.status()

    # Git-style working changes, selected-file commits and the commit log (ADR 0111).
    @router.get("/projects/{project_id}/local-contributor", response_model=LocalContributorView)
    def get_local_contributor(project_id: str, request: Request) -> LocalContributorView:
        engine = engine_for(request, project_id)
        return LocalContributorView(name=engine.storage.local_contributor())

    @router.put("/projects/{project_id}/local-contributor", response_model=LocalContributorView)
    def set_local_contributor(project_id: str, payload: LocalContributorInput, request: Request) -> LocalContributorView:
        engine = engine_for(request, project_id, write=True)
        return LocalContributorView(name=engine.storage.set_local_contributor(
            payload.name, authorize=authorizer(request, project_id)))

    # Project rename (ADR 0123): project.yaml saved as one ordinary uncommitted change.
    @router.get("/projects/{project_id}/name", response_model=ProjectNameView)
    def project_name(project_id: str, request: Request) -> ProjectNameView:
        from gdp import project_rename

        return ProjectNameView(**project_rename.current(engine_for(request, project_id)))

    @router.put("/projects/{project_id}/name")
    def rename_project(project_id: str, payload: RenameProjectInput, request: Request) -> dict[str, Any]:
        from gdp import project_rename

        engine = engine_for(request, project_id, write=True)
        result = project_rename.rename_project(engine, project_id, payload.model_dump(),
                                               idempotency_key=request.headers["idempotency-key"],
                                               authorize=authorizer(request, project_id))
        if result.get("saved") and not result.get("committed"):
            hub.schedule(engine)
        return result

    # Base world (ADR 0127): a link in project.yaml to another project on this computer.
    def base_engine_for(request: Request) -> Callable[[str], MutationEngine]:
        return lambda base_id: engine_for(request, base_id, schedule_pending=False)

    @router.get("/projects/{project_id}/base-world", response_model=BaseWorldView)
    def read_base_world(project_id: str, request: Request) -> BaseWorldView:
        return base_world.view(engine_for(request, project_id), base_engine_for(request))

    @router.put("/projects/{project_id}/base-world")
    def set_base_world(project_id: str, payload: SetBaseWorldInput, request: Request) -> dict[str, Any]:
        engine = engine_for(request, project_id, write=True)
        result = base_world.set_link(engine, project_id, payload.base, request_id=payload.request_id,
                                     expected_digest=payload.expected_digest,
                                     idempotency_key=request.headers["idempotency-key"],
                                     authorize=authorizer(request, project_id),
                                     base_engine=base_engine_for(request))
        if result.get("saved") and not result.get("committed"):
            hub.schedule(engine)
        return result

    @router.get("/projects/{project_id}/git/changes", response_model=GitWorkingChanges)
    def working_changes(
        project_id: str, request: Request,
    ) -> GitWorkingChanges:
        return build_working_changes(engine_for(request, project_id))

    @router.get("/projects/{project_id}/git/changes/diff", response_model=GitFileDiff)
    def working_diff(
        project_id: str, request: Request,
        path: str = Query(min_length=1, max_length=4096),
    ) -> GitFileDiff:
        return build_working_diff(engine_for(request, project_id), path)

    @router.post("/projects/{project_id}/git/commit", response_model=GitCommitResult)
    def commit_changes(
        project_id: str, payload: GitCommitInput, request: Request,
    ) -> GitCommitResult:
        engine = engine_for(request, project_id, write=True)
        permission = authorizer(request, project_id)
        result = engine.storage.commit_selected(
            payload.paths, payload.message, expected_generation=payload.expected_generation,
            idempotency_key=request.headers["idempotency-key"], authorize=permission)
        return GitCommitResult.model_validate(result)

    @router.get("/projects/{project_id}/git/log", response_model=GitLog)
    def commit_log(
        project_id: str, request: Request,
        limit: int = Query(DEFAULT_LOG_LIMIT, ge=1, le=MAX_LOG_LIMIT),
        cursor: str | None = Query(None, min_length=1, max_length=200),
    ) -> GitLog:
        return build_log(engine_for(request, project_id), limit=limit, cursor=cursor)

    @router.get("/projects/{project_id}/git/commits/{commit_oid}", response_model=GitCommitDetail)
    def commit_detail(
        project_id: str, commit_oid: str, request: Request,
    ) -> GitCommitDetail:
        return build_commit_detail(engine_for(request, project_id), commit_oid)

    @router.get("/projects/{project_id}/git/commits/{commit_oid}/diff", response_model=GitFileDiff)
    def commit_diff(
        project_id: str, commit_oid: str, request: Request,
        path: str = Query(min_length=1, max_length=4096),
    ) -> GitFileDiff:
        return build_commit_diff(engine_for(request, project_id), commit_oid, path)

    @router.post("/projects/{project_id}/git/revert/preview")
    def revert_preview(
        project_id: str,
        payload: RevertOriginalInput,
        request: Request,
    ) -> dict[str, Any]:
        engine = engine_for(request, project_id)
        with engine.storage.locked():
            parent_commit = engine.storage.parent_commit(payload.commit_oid)
            if payload.block_id is not None:
                current = engine.document(payload.resource_id)
                location = engine.resource(payload.resource_id)
                source = engine.storage.read_at_commit(parent_commit, location["path"])
                applied_source = engine.storage.read_at_commit(payload.commit_oid, location["path"])
                if source is None or applied_source is None:
                    raise ProjectError("past_resource_missing", "해당 버전에 자료가 없습니다.", 404)
                previous = parse_document(source, allow_tables=True)
                applied_document = parse_document(applied_source, allow_tables=True)
                past_block = next((b for b in previous.blocks if b.id == payload.block_id), None)
                applied_block = next(
                    (b for b in applied_document.blocks if b.id == payload.block_id), None
                )
                present = next((b for b in current["blocks"] if b["id"] == payload.block_id), None)
                if (
                    past_block is None
                    or applied_block is None
                    or present is None
                    or not past_block.editable
                    or not present["editable"]
                ):
                    raise ProjectError(
                        "revert_target_missing", "이 블록의 부분 복원은 지원하지 않습니다.", 409
                    )
                if present["digest"] != applied_block.digest:
                    raise ProjectError(
                        "revert_conflict",
                        "이후에 수정된 블록입니다. 최신 변경을 확인해 주세요.",
                        409,
                    )
                operations = [
                    {
                        "op": "replace_block",
                        "resource_id": payload.resource_id,
                        "block_id": payload.block_id,
                        "expected_digest": present["digest"],
                        "body": past_block.body,
                    }
                ]
            else:
                current_schema = engine.sheet_schema(payload.resource_id)
                # Resolve a single shard directly for large sheets, never by a page position.
                shard = row_shard(payload.row_id or "")
                path = f"sheets/{payload.resource_id}/rows/{shard}.jsonl"
                source = engine.storage.read_at_commit(parent_commit, path)
                applied_source = engine.storage.read_at_commit(payload.commit_oid, path)
                old_schema = engine.storage.read_at_commit(
                    parent_commit, f"sheets/{payload.resource_id}/schema.json"
                )
                applied_schema = engine.storage.read_at_commit(
                    payload.commit_oid, f"sheets/{payload.resource_id}/schema.json"
                )
                current_source = engine.storage.read_file(path)
                if (
                    source is None
                    or old_schema is None
                    or applied_source is None
                    or applied_schema is None
                    or current_source is None
                ):
                    raise ProjectError("past_resource_missing", "해당 버전에 행이 없습니다.", 404)
                try:
                    past_row = parse_rows(source, parse_schema(old_schema).schema, shard).get(
                        payload.row_id or ""
                    )
                    applied_row = parse_rows(
                        applied_source, parse_schema(applied_schema).schema, shard
                    ).get(payload.row_id or "")
                    current_row = parse_rows(
                        current_source, SheetSchema.model_validate(current_schema["schema"]), shard
                    ).get(payload.row_id or "")
                except ValueError as error:
                    raise ProjectError(
                        "invalid_past_original", "복원할 원본의 형식이 올바르지 않습니다.", 422
                    ) from error
                if (
                    past_row is None
                    or applied_row is None
                    or current_row is None
                    or payload.column_id not in past_row.row.values
                    or payload.column_id not in applied_row.row.values
                ):
                    raise ProjectError(
                        "revert_target_missing", "부분 복원할 셀을 찾을 수 없습니다.", 409
                    )
                current_value = current_row.row.values.get(payload.column_id)
                applied_value = applied_row.row.values[payload.column_id]
                if type(current_value) is not type(applied_value) or current_value != applied_value:
                    raise ProjectError(
                        "revert_conflict", "이후에 수정된 셀입니다. 최신 변경을 확인해 주세요.", 409
                    )
                operations = [
                    {
                        "op": "patch_cells",
                        "sheet_id": payload.resource_id,
                        "expected_schema_digest": current_schema["digest"],
                        "cells": [
                            {
                                "row_id": payload.row_id,
                                "column_id": payload.column_id,
                                "expected_row_digest": current_row.digest,
                                "value": past_row.row.values[payload.column_id],
                            }
                        ],
                    }
                ]
            change = changes(payload.request_id, "Git 과거 값 부분 복원", operations)  # i18n-ignore: change-set summary stored in history, not a response message
            previewed = engine.preview(change)
            return {
                "change_set": change,
                "preview": previewed,
                "source_commit": parent_commit,
                "reverted_commit": payload.commit_oid,
            }

    @router.post("/projects/{project_id}/git/revert/apply")
    def revert_apply(
        project_id: str,
        payload: ApplyChangesInput,
        request: Request,
    ) -> dict[str, Any]:
        return apply(request, project_id, payload)

    from gdp.media_history_revert_api import media_history_revert_routes

    media_history_revert_routes(router, engine_for=engine_for, operation_guard=write_guard,
                               read_authorizer=read_authorizer, write_authorizer=authorizer)
