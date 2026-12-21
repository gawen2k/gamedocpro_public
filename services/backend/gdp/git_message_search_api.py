"""Read-only project Git messages with current authority and immutable SHA pins."""
from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Request, Response

from gdp.contracts import Digest, json_digest
from gdp.git_message_search_contracts import GitMessageSearchInput, GitMessageSearchResult, GitMessageSourceView
from gdp.git_message_search_service import GitMessageSearchService
from gdp.history_contracts import GitOid
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError


def git_message_search_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine],
                              read_authorizer: Callable[..., Callable[[], None]]) -> None:
    prefix = "/projects/{project_id}/git/messages"

    def query(request: Request, source: bool = False) -> None:
        names = [name for name, _ in request.query_params.multi_items()]
        allowed = {"head_oid", "manifest_digest"} if source else set()
        if len(names) != len(set(names)) or set(names) - allowed:
            raise ProjectError("git_message_query", "지원하는 Git 검색 조건만 한 번씩 지정해 주세요.", 422)

    def finish(response: Response, result: GitMessageSearchResult | GitMessageSourceView) -> None:
        response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Vary"] = "Origin, X-GDP-Session, Cookie"

    @router.post(prefix + "/search", response_model=GitMessageSearchResult)
    def search(project_id: str, payload: GitMessageSearchInput, request: Request, response: Response) -> GitMessageSearchResult:
        query(request)
        engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        check = read_authorizer(request, project_id, engine)
        try:
            result = GitMessageSearchService(engine, project_id).search(payload, authorize=check)
            finish(response, result)
            return result
        finally:
            check()

    @router.get(prefix + "/{commit_oid}/source", response_model=GitMessageSourceView)
    def source(project_id: str, commit_oid: GitOid, head_oid: GitOid, manifest_digest: Digest,
               request: Request, response: Response) -> GitMessageSourceView:
        query(request, True)
        engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        check = read_authorizer(request, project_id, engine)
        try:
            result = GitMessageSearchService(engine, project_id).source(commit_oid, head_oid=head_oid,
                manifest_digest=manifest_digest, authorize=check)
            finish(response, result)
            return result
        finally:
            check()
