"""Read-only reference queries and structure facts over current project originals."""

from __future__ import annotations

from collections.abc import Callable

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from gdp.contracts import json_digest
from gdp.mutation import MutationEngine
from gdp.project_structure import ProjectStructure, build_project_structure
from gdp.reference_contracts import ReferenceKind, ReferenceQueryInput, ReferenceQueryResult
from gdp.reference_query import query_references


def reference_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine]) -> None:
    prefix = "/projects/{project_id}"

    @router.post(prefix + "/references/query", response_model=ReferenceQueryResult)
    def references(
        project_id: str, payload: ReferenceQueryInput, request: Request, response: Response,
    ) -> ReferenceQueryResult:
        result = query_references(engine_for(request, project_id), project_id, payload)
        response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
        return result

    @router.get(prefix + "/structure", response_model=ProjectStructure)
    def structure(
        project_id: str, request: Request, response: Response,
        module: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
        kind: Annotated[list[ReferenceKind] | None, Query(max_length=7)] = None,
    ) -> ProjectStructure:
        # Facts only (resources + folded relations); the client applies its own tree rules.
        result = build_project_structure(engine_for(request, project_id), project_id,
                                         module=module, relation_kinds=kind)
        response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
        return result
