"""Exact local backup, resumable chunk upload and explicit restore routes."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Callable

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import TypeAdapter

from gdp.contracts import Digest, Id, require_prefix
from gdp.project_backup_contracts import (CHUNK_TIMEOUT_SECONDS, MAX_ARCHIVE_BYTES, MAX_CHUNK_BYTES,
    ProjectBackupActionInput, ProjectBackupId, ProjectBackupStartInput, ProjectBackupView, ProjectRestoreActivateInput,
    ProjectRestoreActivation, ProjectRestoreApplyInput, ProjectRestoreId, ProjectRestoreReviewInput,
    ProjectRestoreStartInput, ProjectRestoreView)
from gdp.project_backup_contracts import ProjectRestoreResumeView
from gdp.project_backup_service import ProjectBackupService
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.storage import WorkspaceStorage


def project_backup_routes(router: APIRouter, *, store: ProjectStore, local: Callable[[Request], None],
    write_guard: Callable[[Request], None], content_local: Callable[[Request], None],
    storage_for: Callable[[str], WorkspaceStorage]) -> None:
    jobs = ProjectBackupService(store, storage_for=storage_for)
    router.add_event_handler("shutdown", jobs.close)
    backup = "/projects/{project_id}/backups"
    restore = "/project-restores"

    def query(request: Request, names: set[str]) -> None:
        actual = [key for key, _ in request.query_params.multi_items()]
        if len(actual) != len(set(actual)) or set(actual) - names:
            raise ProjectError("project_backup_query", "지원하는 조회 항목만 한 번 지정해 주세요.", 422)

    def request_id_prefix(value: str) -> None:
        try:
            require_prefix(value, "req")
        except ValueError as error:
            raise ProjectError("project_backup_request", "원래 요청 ID를 지정해 주세요.", 422) from error

    def project_auth(request: Request, project_id: str, *, write: bool = False, native: bool = False) -> Callable[[], None]:
        def allowed() -> None:
            if write:
                write_guard(request)
            elif native:
                content_local(request)
            else:
                local(request)
        allowed()
        bound = store.workspace_paths(project_id)
        def check() -> None:
            allowed()
            if store.workspace_paths(project_id) != bound:
                raise ProjectError("project_backup_source_changed", "프로젝트의 현재 연결이 바뀌었습니다.", 409)
        return check

    @router.get("/projects/{project_id}/restore", response_model=ProjectRestoreResumeView)
    def restore_project(project_id: str, request: Request) -> ProjectRestoreResumeView:
        from gdp.project_backup_resume import restore_for_project
        query(request, set())
        return restore_for_project(jobs, store, project_id, authorize=project_auth(request, project_id))

    def restore_auth(request: Request, *, write: bool = False, binary: bool = False) -> Callable[[], None]:
        def check() -> None:
            local(request)
            if write and not binary:
                write_guard(request)
            elif binary:
                if request.headers.get("origin") not in {f"http://{host}:{port}" for host in ("localhost", "127.0.0.1") for port in (5173, 8765)}:
                    raise ProjectError("origin_required", "GameDocPro 화면에서 다시 시도해 주세요.", 403)
                if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", request.headers.get("idempotency-key", "")):
                    raise ProjectError("request_key_required", "원래 요청 식별자가 필요합니다.", 422)
                if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/octet-stream":
                    raise ProjectError("binary_required", "원본 청크 bytes로 전송해 주세요.", 415)
        check()
        return check

    @router.post(backup, response_model=ProjectBackupView)
    def start_backup(project_id: str, payload: ProjectBackupStartInput, request: Request) -> ProjectBackupView:
        query(request, set())
        check = project_auth(request, project_id, write=True)
        try:
            return jobs.start_backup(project_id, payload, request.headers["idempotency-key"], authorize=check)
        finally:
            check()

    @router.get(backup, response_model=ProjectBackupView)
    def backup_request(project_id: str, request: Request, request_id: Id = Query(...)) -> ProjectBackupView:
        query(request, {"request_id"})
        request_id_prefix(request_id)
        return jobs.by_request(request_id, authorize=project_auth(request, project_id), project_id=project_id)

    @router.get(backup + "/{job_id}", response_model=ProjectBackupView)
    def backup_view(project_id: str, job_id: ProjectBackupId, request: Request) -> ProjectBackupView:
        query(request, set())
        return jobs.get(job_id, authorize=project_auth(request, project_id), project_id=project_id)

    @router.post(backup + "/{job_id}/cancel", response_model=ProjectBackupView)
    def cancel_backup(project_id: str, job_id: ProjectBackupId, payload: ProjectBackupActionInput, request: Request) -> ProjectBackupView:
        query(request, set())
        check = project_auth(request, project_id, write=True)
        jobs.get(job_id, authorize=check, project_id=project_id)
        try:
            return jobs.cancel(job_id, payload, request.headers["idempotency-key"], authorize=check)
        finally:
            check()

    @router.get(backup + "/{job_id}/content", response_class=StreamingResponse)
    def backup_content(project_id: str, job_id: ProjectBackupId, request: Request) -> Response:
        query(request, set())
        check = project_auth(request, project_id, native=True)
        view, stream = jobs.download(job_id, project_id, authorize=check)
        assert view.artifact is not None
        return StreamingResponse(stream, media_type="application/zip", headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'attachment; filename="parkd-project-backup.zip"', "Content-Length": str(view.artifact.size_bytes),
            "X-GDP-Project-ID": project_id, "X-GDP-Backup-ID": job_id,
            "X-GDP-Backup-SHA256": view.artifact.sha256, "X-GDP-Backup-Version": "1", "Accept-Ranges": "none"})

    @router.post(restore, response_model=ProjectRestoreView)
    def start_restore(payload: ProjectRestoreStartInput, request: Request) -> ProjectRestoreView:
        query(request, set())
        check = restore_auth(request, write=True)
        try:
            return jobs.start_restore(payload, request.headers["idempotency-key"], authorize=check)
        finally:
            check()

    @router.get(restore, response_model=ProjectRestoreView)
    def restore_request(request: Request, request_id: Id = Query(...)) -> ProjectRestoreView:
        query(request, {"request_id"})
        request_id_prefix(request_id)
        return jobs.by_request(request_id, authorize=restore_auth(request))

    @router.get(restore + "/{job_id}", response_model=ProjectRestoreView)
    def restore_view(job_id: ProjectRestoreId, request: Request) -> ProjectRestoreView:
        query(request, set())
        return jobs.get(job_id, authorize=restore_auth(request))

    @router.put(restore + "/{job_id}/chunks", response_model=ProjectRestoreView)
    async def restore_chunk(job_id: ProjectRestoreId, request: Request, offset: int = Query(ge=0, le=MAX_ARCHIVE_BYTES)) -> ProjectRestoreView:
        query(request, {"offset"})
        check = restore_auth(request, binary=True)
        try:
            request_id = request.headers.get("x-gdp-request-id", "")
            try:
                TypeAdapter(Id).validate_python(request_id)
                require_prefix(request_id, "req")
                digest = TypeAdapter(Digest).validate_python(request.headers.get("x-gdp-chunk-sha256", ""))
            except ValueError as error:
                raise ProjectError("project_backup_chunk_identity", "청크 요청 ID와 SHA-256을 지정해 주세요.", 422) from error
            declared = request.headers.get("content-length")
            if declared is not None and (not declared.isascii() or not declared.isdecimal() or len(declared) > 20 or not 0 < int(declared) <= MAX_CHUNK_BYTES):
                raise ProjectError("project_backup_chunk_limit", "청크 전송 크기를 확인해 주세요.", 413)
            body = bytearray()
            try:
                async with asyncio.timeout(CHUNK_TIMEOUT_SECONDS):
                    async for chunk in request.stream():
                        check()
                        if len(body) + len(chunk) > MAX_CHUNK_BYTES:
                            raise ProjectError("project_backup_chunk_limit", "청크 전송 크기 한도를 넘었습니다.", 413)
                        body.extend(chunk)
            except TimeoutError as error:
                raise ProjectError("project_backup_chunk_timeout", "청크 전송 시간이 지났습니다. 원래 요청의 상태를 확인해 주세요.", 503) from error
            if declared is not None and len(body) != int(declared):
                raise ProjectError("project_backup_chunk_length", "청크 전송이 완료되지 않았습니다.", 422)
            return jobs.chunk(job_id, offset, bytes(body), digest, request_id, request.headers["idempotency-key"], authorize=check)
        finally:
            check()

    @router.post(restore + "/{job_id}/verify", response_model=ProjectRestoreView)
    def verify_restore(job_id: ProjectRestoreId, payload: ProjectBackupActionInput, request: Request) -> ProjectRestoreView:
        query(request, set())
        check = restore_auth(request, write=True)
        try:
            return jobs.action(job_id, "verify", payload, request.headers["idempotency-key"], authorize=check)
        finally:
            check()

    @router.post(restore + "/{job_id}/review", response_model=ProjectRestoreView)
    def review_restore(job_id: ProjectRestoreId, payload: ProjectRestoreReviewInput, request: Request) -> ProjectRestoreView:
        query(request, set())
        check = restore_auth(request, write=True)
        try:
            return jobs.review(job_id, payload, request.headers["idempotency-key"], authorize=check)
        finally:
            check()

    @router.post(restore + "/{job_id}/apply", response_model=ProjectRestoreView)
    def apply_restore(job_id: ProjectRestoreId, payload: ProjectRestoreApplyInput, request: Request) -> ProjectRestoreView:
        query(request, set())
        check = restore_auth(request, write=True)
        try:
            return jobs.action(job_id, "apply", payload, request.headers["idempotency-key"], authorize=check)
        finally:
            check()

    @router.post(restore + "/{job_id}/cancel", response_model=ProjectRestoreView)
    def cancel_restore(job_id: ProjectRestoreId, payload: ProjectBackupActionInput, request: Request) -> ProjectRestoreView:
        query(request, set())
        check = restore_auth(request, write=True)
        jobs.get(job_id, authorize=check)
        try:
            return jobs.cancel(job_id, payload, request.headers["idempotency-key"], authorize=check)
        finally:
            check()

    @router.post("/projects/{project_id}/restore/activate", response_model=ProjectRestoreActivation)
    def activate_restore(project_id: str, payload: ProjectRestoreActivateInput, request: Request) -> ProjectRestoreActivation:
        query(request, set())
        check = project_auth(request, project_id, write=True)
        try:
            return jobs.activate(project_id, payload, request.headers["idempotency-key"], authorize=check)
        finally:
            check()
