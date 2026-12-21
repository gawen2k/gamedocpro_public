"""GET-only, closed binary sheet export route with cold-read isolation."""
from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Request, Response

from gdp.contracts import Id
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_export_contracts import ExportFormat
from gdp.sheet_export_service import SheetExportService


def sheet_export_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine],
                        read_authorizer: Callable[..., Callable[[], None]]) -> None:
    @router.get("/projects/{project_id}/sheets/{sheet_id}/export", response_class=Response,
                responses={200: {"content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}})
    def export(project_id: str, sheet_id: Id, request: Request, format: ExportFormat = "csv") -> Response:
        names = [name for name, _ in request.query_params.multi_items()]
        if len(names) != len(set(names)) or set(names) - {"format"}:
            raise ProjectError("sheet_export_query", "저장 방식과 csv/tsv 형식만 한 번씩 지정해 주세요.", 422)
        if not sheet_id.startswith("sheet_"):
            raise ProjectError("sheet_export_query", "고정 시트 ID를 지정해 주세요.", 422)
        engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        check = read_authorizer(request, project_id, engine)
        try:
            bundle = SheetExportService(engine, project_id).export(sheet_id, format=format, authorize=check)
            response = Response(content=bundle.body, media_type="application/zip", headers={
                "Content-Disposition": 'attachment; filename="parkd-sheet-export.zip"',
                "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                "Vary": "Origin, X-GDP-Session, Cookie",
                "X-GDP-Project-ID": project_id, "X-GDP-Sheet-ID": sheet_id,
                "X-GDP-Export-Format": format, "X-GDP-Export-SHA256": bundle.sha256,
            })
            return response
        finally:
            check()
