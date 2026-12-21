"""Authenticated current-original search, cache diagnostics and logical links."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Request, Response

from gdp.contracts import json_digest
from gdp.mutation import MutationEngine
from gdp.reference_resolver import resolve_reference
from gdp.search_contracts import (
    ResolveInput, ResolveResult, SearchInput, SearchRebuildInput,
    SearchRebuildResult, SearchResult,
)
from gdp.search_query import query_search, rebuild_search, search_status


def search_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine]) -> None:
    prefix = "/projects/{project_id}"

    @router.post(prefix + "/search", response_model=SearchResult)
    def search(
        project_id: str, payload: SearchInput, request: Request, response: Response,
    ) -> SearchResult:
        result = query_search(engine_for(request, project_id), payload)
        response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
        return result

    @router.get(prefix + "/search/status", response_model=SearchRebuildResult)
    def status(
        project_id: str, request: Request, response: Response,
    ) -> SearchRebuildResult:
        result = search_status(engine_for(request, project_id))
        response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
        return result

    @router.post(prefix + "/search/rebuild", response_model=SearchRebuildResult)
    def rebuild(
        project_id: str, payload: SearchRebuildInput, request: Request, response: Response,
    ) -> SearchRebuildResult:
        result = rebuild_search(engine_for(request, project_id))
        response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
        return result

    @router.post(prefix + "/resolve", response_model=ResolveResult)
    def resolve(
        project_id: str, payload: ResolveInput, request: Request, response: Response,
    ) -> ResolveResult:
        result = resolve_reference(engine_for(request, project_id), project_id, payload.reference)
        response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
        return result
