"""GET-only document history; no AI, mutation, Git flush or commit scheduling."""

from __future__ import annotations

import re
from collections.abc import Callable

from fastapi import APIRouter, Query, Request, Response

from gdp.contracts import Id, json_digest
from gdp.history_contracts import DocumentHistoryDetail, DocumentHistoryList, GitOid
from gdp.history_service import DocumentHistoryService
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError


def _closed_query(request: Request, fields: set[str]) -> None:
    seen: set[str] = set()
    for name, value in request.query_params.multi_items():
        if name not in fields or name in seen:
            raise ProjectError("history_query", "지원하는 이력 조회 항목을 한 번씩 지정해 주세요.", 422)
        seen.add(name)
        if name in {"offset", "limit"} and re.fullmatch(r"[0-9]{1,7}", value) is None:
            raise ProjectError("history_query", "이력 페이지 번호와 한도에는 정수가 필요합니다.", 422)


def _response(response: Response, result: DocumentHistoryList | DocumentHistoryDetail) -> None:
    response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Origin, X-GDP-Session, Cookie"


def history_routes(
    router: APIRouter, *, engine_for: Callable[..., MutationEngine],
    read_authorizer: Callable[..., Callable[[], None]],
) -> None:
    prefix = "/projects/{project_id}/documents/{document_id}/history"

    def bound(
        request: Request, project_id: str,
    ) -> tuple[DocumentHistoryService, Callable[[], None]]:
        engine = engine_for(request, project_id, schedule_pending=False)
        return DocumentHistoryService(engine, project_id), read_authorizer(request, project_id, engine)

    @router.get(prefix, response_model=DocumentHistoryList)
    def list_history(
        project_id: str, document_id: Id, request: Request, response: Response,
        head_oid: GitOid | None = None, limit: int = Query(20, ge=1, le=100),
        offset: int = Query(0, ge=0, le=1000000),
    ) -> DocumentHistoryList:
        _closed_query(request, {"head_oid", "limit", "offset"})
        service, authorize = bound(request, project_id)
        result = service.list_document(
            document_id, head_oid=head_oid, limit=limit, offset=offset, authorize=authorize,
        )
        _response(response, result)
        return result

    @router.get(prefix + "/{commit_oid}", response_model=DocumentHistoryDetail)
    def detail_history(
        project_id: str, document_id: Id, commit_oid: GitOid, request: Request, response: Response,
        head_oid: GitOid = Query(...),
        parent_oid: GitOid | None = None,
    ) -> DocumentHistoryDetail:
        _closed_query(request, {"head_oid", "parent_oid"})
        service, authorize = bound(request, project_id)
        result = service.detail_document(
            document_id, head_oid=head_oid, commit_oid=commit_oid, parent_oid=parent_oid, authorize=authorize,
        )
        _response(response, result)
        return result
