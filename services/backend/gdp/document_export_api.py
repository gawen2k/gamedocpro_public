"""Closed GET-only exact Markdown attachment, with no preflight or scheduling."""
from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Request, Response

from gdp.contracts import Id
from gdp.document_export_service import DocumentExportService
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError


def document_export_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine],
                           read_authorizer: Callable[..., Callable[[], None]]) -> None:
    @router.get("/projects/{project_id}/documents/{document_id}/export", response_class=Response,
                responses={200: {"content": {"text/markdown": {"schema": {"type": "string", "format": "binary"}}}}})
    def export(project_id: str, document_id: Id, request: Request) -> Response:
        names = [name for name, _ in request.query_params.multi_items()]
        if len(names) != len(set(names)) or set(names) - set():
            raise ProjectError("document_export_query", "저장 방식만 한 번 지정해 주세요.", 422)
        if not document_id.startswith("doc_"):
            raise ProjectError("document_export_query", "고정 문서 ID를 지정해 주세요.", 422)
        engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        check = read_authorizer(request, project_id, engine)
        try:
            download = DocumentExportService(engine, project_id).export(document_id, authorize=check)
            info = download.info
            return Response(content=download.body, media_type="text/markdown; charset=utf-8", headers={
                "Content-Disposition": 'attachment; filename="parkd-document.md"',
                "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                "Vary": "Origin, X-GDP-Session, Cookie",
                "X-GDP-Project-ID": info.project_id, "X-GDP-Document-ID": info.document_id,
                "X-GDP-Export-SHA256": info.sha256,
                "X-GDP-Export-Storage-State": info.storage_state, "X-GDP-Export-Version": "1",
            })
        finally:
            check()
