"""Closed GET-only diagnostic routes, with no scheduling or cold shutdown writes."""
from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Request, Response

from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.project_diagnostics_contracts import ProjectDiagnosticsExport, ProjectDiagnosticsView
from gdp.project_diagnostics_service import ProjectDiagnosticsService


def project_diagnostics_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine],
                               read_authorizer: Callable[..., Callable[[], None]]) -> None:
    prefix = "/projects/{project_id}/diagnostics"

    def observe(request: Request, response: Response, project_id: str, *, export: bool = False) -> ProjectDiagnosticsView | ProjectDiagnosticsExport:
        names = [name for name, _ in request.query_params.multi_items()]
        if set(names) - set() or len(names) != len(set(names)):
            raise ProjectError("diagnostics_query", "저장 방식만 한 번 지정해 주세요.", 422)
        engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        check = read_authorizer(request, project_id, engine)
        service = ProjectDiagnosticsService(engine, project_id)
        try:
            value = service.observe(authorize=check)
            result = service.export(value) if export else value
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["Vary"] = "Origin, X-GDP-Session, Cookie"
            if export:
                response.headers["Content-Disposition"] = 'attachment; filename="parkd-diagnostics.json"'
            return result
        finally:
            check()

    @router.get(prefix, response_model=ProjectDiagnosticsView)
    def get(project_id: str, request: Request, response: Response) -> ProjectDiagnosticsView:
        result = observe(request, response, project_id)
        assert isinstance(result, ProjectDiagnosticsView)
        return result

    @router.get(prefix + "/export", response_model=ProjectDiagnosticsExport)
    def export(project_id: str, request: Request, response: Response) -> ProjectDiagnosticsExport:
        result = observe(request, response, project_id, export=True)
        assert isinstance(result, ProjectDiagnosticsExport)
        return result
