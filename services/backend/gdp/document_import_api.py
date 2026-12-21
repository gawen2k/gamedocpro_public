"""Closed binary source preservation and opaque deterministic import actions."""
from __future__ import annotations

import asyncio
from collections.abc import Callable

from fastapi import APIRouter, Query, Request, Response
from pydantic import TypeAdapter

from gdp.contracts import Id, require_prefix
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.document_import_codec import parse_source
from gdp.document_import_contracts import (DocumentImportDecisionInput, DocumentImportId, DocumentImportPrepareInput,
    DocumentImportSourceId, DocumentImportSourcePreview, DocumentImportSourceView, DocumentImportTargets, DocumentImportView)
from gdp.document_import_service import DocumentImportService
from gdp.document_import_targets import targets


def source_preview(raw: bytes, view: DocumentImportSourceView) -> DocumentImportSourceView:
    parsed = parse_source(raw)
    try:
        text = raw.decode("utf-8")
    except UnicodeError:
        text = ""
    document = parsed.document
    metadata = document.metadata if document is not None else {}
    document_id = metadata.get("id")
    title, module = metadata.get("title"), metadata.get("module")
    metadata_truncated = (isinstance(document_id,str) and len(document_id)>256
        or isinstance(title,str) and len(title)>512 or isinstance(module,str) and len(module)>64)
    crlf = raw.count(b"\r\n")
    lf = raw.count(b"\n") - crlf
    newline = "mixed" if crlf and lf else "crlf" if crlf else "lf" if lf else "none"
    preview = DocumentImportSourcePreview(excerpt=text[:4096],excerpt_truncated=len(text)>4096,
        document_id=document_id if isinstance(document_id,str) and len(document_id)<=256 else None,
        title=title[:512] if isinstance(title,str) else None,module=module[:64] if isinstance(module,str) else None,
        metadata_truncated=bool(metadata_truncated),status=metadata.get("status"),
        block_count=len(document.blocks) if document is not None else 0,
        unsupported_count=sum(block.kind=="unsupported/raw" for block in document.blocks) if document is not None else 0,
        bom=raw.startswith(b"\xef\xbb\xbf"),newline=newline,ends_with_newline=raw.endswith(b"\n"),
        errors=parsed.errors,error_count=parsed.error_count)
    return view.model_copy(update={"preview":preview})


def document_import_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine],
    operation_guard: Callable[[Request], None], read_authorizer: Callable[..., Callable[[], None]],
    write_authorizer: Callable[..., Callable[[], None]], upload_guard: Callable[[Request], None]) -> None:
    prefix = "/projects/{project_id}/document-imports"
    def query(request: Request, allowed: set[str]) -> None:
        names = [name for name, _ in request.query_params.multi_items()]
        if len(names) != len(set(names)) or set(names) - allowed:
            raise ProjectError("document_import_query", "지원하는 가져오기 조회 항목만 한 번 지정해 주세요.", 422)

    def service(request: Request, project_id: str, *, operation: bool = False,
                write: bool = False, binary: bool = False) -> tuple[DocumentImportService, Callable[[], None]]:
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
        return DocumentImportService(engine, project_id), check

    def finish(response: Response) -> None:
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"

    @router.get(prefix + "/targets", response_model=DocumentImportTargets)
    def target_list(project_id: str, request: Request, response: Response) -> DocumentImportTargets:
        query(request, set())
        reviews, check = service(request, project_id)
        try:
            value = targets(reviews.engine.storage, project_id)
            finish(response)
            return value
        finally:
            check()

    @router.post(prefix + "/sources", response_model=DocumentImportSourceView)
    async def upload(project_id: str, request: Request, response: Response) -> DocumentImportSourceView:
        query(request, set())
        reviews, check = service(request, project_id, binary=True)
        try:
            request_id = request.headers.get("x-gdp-request-id", "")
            try:
                TypeAdapter(Id).validate_python(request_id)
                require_prefix(request_id, "req")
            except ValueError as error:
                raise ProjectError("document_import_request", "원본 업로드 요청 ID를 지정해 주세요.", 422) from error
            if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/octet-stream":
                raise ProjectError("document_import_content_type", "원본 bytes로 업로드해 주세요.", 415)
            limit = 8 * 1024 * 1024
            declared = request.headers.get("content-length")
            if declared is not None and (not declared.isascii() or not declared.isdecimal() or len(declared) > 20):
                raise ProjectError("document_import_source_limit", "원본 전송 크기를 확인해 주세요.", 413)
            if declared is not None and int(declared) > limit:
                raise ProjectError("document_import_source_limit", "원본 업로드 크기 한도를 넘었습니다.", 413)
            body = bytearray()
            try:
                async with asyncio.timeout(20):
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > limit:
                            raise ProjectError("document_import_source_limit", "원본 업로드 크기 한도를 넘었습니다.", 413)
                        body.extend(chunk)
            except TimeoutError as error:
                raise ProjectError("document_import_source_limit", "원본 업로드 시간 한도를 넘었습니다.", 413) from error
            if declared is not None and int(declared) != len(body):
                raise ProjectError("document_import_source_invalid", "원본 파일 전송이 완료되지 않았습니다.", 422)
            raw = bytes(body)
            view = reviews.source_store.save(raw, key=request.headers["idempotency-key"], request_id=request_id, authorize=check)
            value = source_preview(raw, view)
            finish(response)
            return value
        finally:
            check()

    def source_get(request: Request, project_id: str, source_id: str | None = None,
                   request_id: str | None = None) -> tuple[bytes, DocumentImportSourceView, Callable[[], None]]:
        reviews, check = service(request, project_id)
        try:
            if request_id is not None:
                if not request_id.startswith("req_"):
                    raise ProjectError("document_import_request", "원래 업로드 요청 ID를 지정해 주세요.", 422)
                view = reviews.source_store.by_request(request_id, authorize=check)
                if view is None:
                    raise ProjectError("document_import_source_missing", "현재 프로젝트의 업로드 원본을 찾을 수 없습니다.", 404)
                source_id = view.id
            raw, view = reviews.source_store.read(source_id, authorize=check)
            return raw, view, check
        finally:
            check()

    @router.get(prefix + "/sources", response_model=DocumentImportSourceView)
    def source_request(project_id: str, request: Request, response: Response, request_id: Id = Query(...)) -> DocumentImportSourceView:
        query(request, {"request_id"})
        raw, view, check = source_get(request, project_id, request_id=request_id)
        try:
            value = source_preview(raw, view)
            finish(response)
            return value
        finally:
            check()

    @router.get(prefix + "/sources/{source_id}", response_model=DocumentImportSourceView)
    def source_view(project_id: str, source_id: DocumentImportSourceId, request: Request, response: Response) -> DocumentImportSourceView:
        query(request, set())
        raw, view, check = source_get(request, project_id, source_id)
        try:
            value = source_preview(raw, view)
            finish(response)
            return value
        finally:
            check()

    @router.get(prefix + "/sources/{source_id}/content", response_class=Response)
    def source_content(project_id: str, source_id: DocumentImportSourceId, request: Request) -> Response:
        query(request, set())
        raw, view, check = source_get(request, project_id, source_id)
        try:
            return Response(content=raw, media_type="application/octet-stream", headers={"Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff", "Content-Disposition": 'attachment; filename="parkd-document-import-source.md"',
                "X-GDP-Project-ID": project_id, "X-GDP-Source-ID": view.id,
                "X-GDP-Source-SHA256": view.sha256})
        finally:
            check()

    @router.post(prefix, response_model=DocumentImportView)
    def prepare(project_id: str, payload: DocumentImportPrepareInput, request: Request, response: Response) -> DocumentImportView:
        query(request, set())
        reviews, check = service(request, project_id, operation=True, write=True)
        value = reviews.prepare(payload, key=request.headers["idempotency-key"], authorize=check)
        finish(response)
        return value

    @router.get(prefix, response_model=DocumentImportView)
    def by_request(project_id: str, request: Request, response: Response, request_id: Id = Query(...)) -> DocumentImportView:
        query(request, {"request_id"})
        if not request_id.startswith("req_"):
            raise ProjectError("document_import_request", "원래 검토 요청 ID를 지정해 주세요.", 422)
        reviews, check = service(request, project_id)
        value = reviews.by_request(request_id, authorize=check)
        finish(response)
        return value

    @router.get(prefix + "/{job_id}", response_model=DocumentImportView)
    def get(project_id: str, job_id: DocumentImportId, request: Request, response: Response) -> DocumentImportView:
        query(request, set())
        reviews, check = service(request, project_id)
        value = reviews.get(job_id, authorize=check)
        finish(response)
        return value

    @router.post(prefix + "/{job_id}/apply", response_model=DocumentImportView)
    def apply(project_id: str, job_id: DocumentImportId, payload: DocumentImportDecisionInput, request: Request, response: Response) -> DocumentImportView:
        query(request, set())
        reviews, check = service(request, project_id, operation=True, write=True)
        value = reviews.apply(job_id, payload, key=request.headers["idempotency-key"], authorize=check)
        finish(response)
        return value

    @router.post(prefix + "/{job_id}/discard", response_model=DocumentImportView)
    def discard(project_id: str, job_id: DocumentImportId, payload: DocumentImportDecisionInput, request: Request, response: Response) -> DocumentImportView:
        query(request, set())
        reviews, check = service(request, project_id, operation=True)
        value = reviews.discard(job_id, payload, key=request.headers["idempotency-key"], authorize=check)
        finish(response)
        return value
