"""Closed GET-only sheet history; never schedule pending original mutations."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Query, Request, Response

from gdp.contracts import Id, json_digest
from gdp.history_api import _closed_query
from gdp.history_contracts import GitOid
from gdp.mutation import MutationEngine
from gdp.sheet_history_contracts import SheetHistoryDetail, SheetHistoryList
from gdp.sheet_history_service import SheetHistoryService


def _response(response: Response, result: SheetHistoryList | SheetHistoryDetail) -> None:
    response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Origin, X-GDP-Session, Cookie"


def sheet_history_routes(
    router: APIRouter, *, engine_for: Callable[..., MutationEngine],
    read_authorizer: Callable[..., Callable[[], None]],
) -> None:
    prefix = "/projects/{project_id}/sheets/{sheet_id}/history"

    def bound(
        request: Request, project_id: str,
    ) -> tuple[SheetHistoryService, Callable[[], None]]:
        engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        return SheetHistoryService(engine, project_id), read_authorizer(request, project_id, engine)

    @router.get(prefix, response_model=SheetHistoryList)
    def list_history(
        project_id: str, sheet_id: Id, request: Request, response: Response, head_oid: GitOid | None = None,
        limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=1000000),
    ) -> SheetHistoryList:
        _closed_query(request, {"head_oid", "limit", "offset"})
        service, authorize = bound(request, project_id)
        result = service.list_sheet(
            sheet_id, head_oid=head_oid, limit=limit, offset=offset, authorize=authorize,
            prepare_response=lambda value: _response(response, value),
        )
        return result

    @router.get(prefix + "/{commit_oid}", response_model=SheetHistoryDetail)
    def detail_history(
        project_id: str, sheet_id: Id, commit_oid: GitOid, request: Request, response: Response,
        head_oid: GitOid = Query(...),
        parent_oid: GitOid | None = None,
    ) -> SheetHistoryDetail:
        _closed_query(request, {"head_oid", "parent_oid"})
        service, authorize = bound(request, project_id)
        result = service.detail_sheet(
            sheet_id, head_oid=head_oid, commit_oid=commit_oid, parent_oid=parent_oid, authorize=authorize,
            prepare_response=lambda value: _response(response, value),
        )
        return result
