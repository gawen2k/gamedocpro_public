"""Closed binary source preservation and opaque deterministic import actions."""
from __future__ import annotations

import asyncio
from collections.abc import Callable

from fastapi import APIRouter, Query, Request, Response
from pydantic import TypeAdapter

from gdp.contracts import Id, require_prefix
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_import_codec import parse_source
from gdp.sheet_import_contracts import (SheetImportDecisionInput, SheetImportId, SheetImportPrepareInput,
    SheetImportSourceId, SheetImportSourceKind, SheetImportSourcePreview, SheetImportSourceView, SheetImportTargets, SheetImportView)
from gdp.sheet_import_service import SheetImportService
from gdp.sheet_import_targets import targets


def source_preview(raw: bytes, view: SheetImportSourceView) -> SheetImportSourceView:
    parsed = parse_source(raw, view.kind, True, project_id=view.project_id)
    truncated = len(parsed.headers) > 256 or len(parsed.rows) > 10 or not parsed.complete
    def sample(value: str) -> str:
        nonlocal truncated
        if len(value) > 256:
            truncated = True
            return value[:256]
        return value
    headers = [sample(value) for value in parsed.headers[:256]]
    rows = [[sample(value) for value in row[:256]] for row in parsed.rows[:10]]
    truncated |= any(len(row) > 256 for row in parsed.rows[:10])
    # 11*256*256 Unicode codepoints remain below 1MiB UTF8 in the common case;
    # shrink actual bytes further for wide text, keeping full counts independent.
    while sum(len(value.encode()) for row in [headers, *rows] for value in row) > 600000:
        truncated = True
        headers = [value[:max(1, len(value) // 2)] for value in headers]
        rows = [[value[:max(1, len(value) // 2)] for value in row] for row in rows]
    while True:
        preview = SheetImportSourcePreview(row_count=len(parsed.rows), column_count=len(parsed.headers), headers=headers,
            rows=rows, samples_truncated=truncated, errors=parsed.errors, error_count=parsed.error_count,
            manifest_project_id=parsed.manifest.project_id if parsed.manifest else None,
            manifest_sheet_id=parsed.manifest.sheet_id if parsed.manifest else None)
        value = view.model_copy(update={"preview": preview})
        if len(value.model_dump_json().encode()) <= 1048576:
            return value
        truncated = True
        headers = [value[:len(value) // 2] for value in headers]
        rows = [[value[:len(value) // 2] for value in row] for row in rows]


def sheet_import_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine],
    operation_guard: Callable[[Request], None], read_authorizer: Callable[..., Callable[[], None]],
    write_authorizer: Callable[..., Callable[[], None]], upload_guard: Callable[[Request], None]) -> None:
    prefix = "/projects/{project_id}/sheet-imports"
    def query(request: Request, allowed: set[str]) -> None:
        names = [name for name, _ in request.query_params.multi_items()]
        if len(names) != len(set(names)) or set(names) - allowed:
            raise ProjectError("sheet_import_query", "지원하는 가져오기 조회 항목만 한 번 지정해 주세요.", 422)

    def service(request: Request, project_id: str, *, operation: bool = False,
                write: bool = False, binary: bool = False) -> tuple[SheetImportService, Callable[[], None]]:
        if binary:
            upload_guard(request)
        if operation:
            operation_guard(request)
        engine = engine_for(request, project_id, write=write, schedule_pending=False, manage_local=False)
        bound = read_authorizer(request, project_id, engine)
        permitted = (lambda: upload_guard(request)) if binary else write_authorizer(request, project_id) if write else lambda: None
        def check() -> None:
            bound()
            permitted()
        check()
        return SheetImportService(engine, project_id), check

    def finish(response: Response) -> None:
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"

    @router.get(prefix + "/targets", response_model=SheetImportTargets)
    def target_list(project_id: str, request: Request, response: Response) -> SheetImportTargets:
        query(request, set())
        reviews, check = service(request, project_id)
        try:
            value = targets(reviews.engine.storage, project_id)
            finish(response)
            return value
        finally:
            check()

    @router.post(prefix + "/sources", response_model=SheetImportSourceView)
    async def upload(project_id: str, request: Request, response: Response,
                     kind: SheetImportSourceKind = Query(...)) -> SheetImportSourceView:
        query(request, {"kind"})
        reviews, check = service(request, project_id, binary=True)
        try:
            request_id = request.headers.get("x-gdp-request-id", "")
            try:
                TypeAdapter(Id).validate_python(request_id)
                require_prefix(request_id, "req")
            except ValueError as error:
                raise ProjectError("sheet_import_request", "원본 업로드 요청 ID를 지정해 주세요.", 422) from error
            if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/octet-stream":
                raise ProjectError("sheet_import_content_type", "원본 bytes로 업로드해 주세요.", 415)
            limit = (64 if kind == "parkd_zip" else 32) * 1024 * 1024
            declared = request.headers.get("content-length")
            if declared is not None and (not declared.isascii() or not declared.isdecimal() or len(declared) > 20):
                raise ProjectError("sheet_import_source_limit", "원본 전송 크기를 확인해 주세요.", 413)
            if declared is not None and int(declared) > limit:
                raise ProjectError("sheet_import_source_limit", "원본 업로드 크기 한도를 넘었습니다.", 413)
            body = bytearray()
            try:
                async with asyncio.timeout(20):
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > limit:
                            raise ProjectError("sheet_import_source_limit", "원본 업로드 크기 한도를 넘었습니다.", 413)
                        body.extend(chunk)
            except TimeoutError as error:
                raise ProjectError("sheet_import_source_limit", "원본 업로드 시간 한도를 넘었습니다.", 413) from error
            if declared is not None and int(declared) != len(body):
                raise ProjectError("sheet_import_source_invalid", "원본 파일 전송이 완료되지 않았습니다.", 422)
            raw = bytes(body)
            view = reviews.source_store.save(raw, key=request.headers["idempotency-key"], request_id=request_id, kind=kind, authorize=check)
            value = source_preview(raw, view)
            finish(response)
            return value
        finally:
            check()

    def source_get(request: Request, project_id: str, source_id: str | None = None,
                   request_id: str | None = None) -> tuple[bytes, SheetImportSourceView, Callable[[], None]]:
        reviews, check = service(request, project_id)
        try:
            if request_id is not None:
                if not request_id.startswith("req_"):
                    raise ProjectError("sheet_import_request", "원래 업로드 요청 ID를 지정해 주세요.", 422)
                view = reviews.source_store.by_request(request_id, authorize=check)
                if view is None:
                    raise ProjectError("sheet_import_source_missing", "현재 프로젝트의 업로드 원본을 찾을 수 없습니다.", 404)
                source_id = view.id
            raw, view = reviews.source_store.read(source_id, authorize=check)
            return raw, view, check
        finally:
            check()

    @router.get(prefix + "/sources", response_model=SheetImportSourceView)
    def source_request(project_id: str, request: Request, response: Response, request_id: Id = Query(...)) -> SheetImportSourceView:
        query(request, {"request_id"})
        raw, view, check = source_get(request, project_id, request_id=request_id)
        try:
            value = source_preview(raw, view)
            finish(response)
            return value
        finally:
            check()

    @router.get(prefix + "/sources/{source_id}", response_model=SheetImportSourceView)
    def source_view(project_id: str, source_id: SheetImportSourceId, request: Request, response: Response) -> SheetImportSourceView:
        query(request, set())
        raw, view, check = source_get(request, project_id, source_id)
        try:
            value = source_preview(raw, view)
            finish(response)
            return value
        finally:
            check()

    @router.get(prefix + "/sources/{source_id}/content", response_class=Response)
    def source_content(project_id: str, source_id: SheetImportSourceId, request: Request) -> Response:
        query(request, set())
        raw, view, check = source_get(request, project_id, source_id)
        try:
            extension = "zip" if view.kind == "parkd_zip" else view.kind
            return Response(content=raw, media_type="application/octet-stream", headers={"Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff", "Content-Disposition": f'attachment; filename="parkd-sheet-import-source.{extension}"',
                "X-GDP-Project-ID": project_id, "X-GDP-Source-ID": view.id,
                "X-GDP-Source-SHA256": view.sha256})
        finally:
            check()

    @router.post(prefix, response_model=SheetImportView)
    def prepare(project_id: str, payload: SheetImportPrepareInput, request: Request, response: Response) -> SheetImportView:
        query(request, set())
        reviews, check = service(request, project_id, operation=True, write=True)
        value = reviews.prepare(payload, key=request.headers["idempotency-key"], authorize=check)
        finish(response)
        return value

    @router.get(prefix, response_model=SheetImportView)
    def by_request(project_id: str, request: Request, response: Response, request_id: Id = Query(...)) -> SheetImportView:
        query(request, {"request_id"})
        if not request_id.startswith("req_"):
            raise ProjectError("sheet_import_request", "원래 검토 요청 ID를 지정해 주세요.", 422)
        reviews, check = service(request, project_id)
        value = reviews.by_request(request_id, authorize=check)
        finish(response)
        return value

    @router.get(prefix + "/{job_id}", response_model=SheetImportView)
    def get(project_id: str, job_id: SheetImportId, request: Request, response: Response) -> SheetImportView:
        query(request, set())
        reviews, check = service(request, project_id)
        value = reviews.get(job_id, authorize=check)
        finish(response)
        return value

    @router.post(prefix + "/{job_id}/apply", response_model=SheetImportView)
    def apply(project_id: str, job_id: SheetImportId, payload: SheetImportDecisionInput, request: Request, response: Response) -> SheetImportView:
        query(request, set())
        reviews, check = service(request, project_id, operation=True, write=True)
        value = reviews.apply(job_id, payload, key=request.headers["idempotency-key"], authorize=check)
        finish(response)
        return value

    @router.post(prefix + "/{job_id}/discard", response_model=SheetImportView)
    def discard(project_id: str, job_id: SheetImportId, payload: SheetImportDecisionInput, request: Request, response: Response) -> SheetImportView:
        query(request, set())
        reviews, check = service(request, project_id, operation=True)
        value = reviews.discard(job_id, payload, key=request.headers["idempotency-key"], authorize=check)
        finish(response)
        return value
