"""Read-only observation of the stored project and module summaries.

Summary generation and reviewed summary jobs were removed with the planning capture
system (ADR 0111); the stored ``summaries/`` originals stay readable."""
from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from fastapi import APIRouter, Request, Response

from gdp.contracts import json_digest
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.summary_contracts import Module, SummaryScope, SummaryView
from gdp.summary_snapshot import SummarySnapshot


def summary_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine],
                   read_authorizer: Callable[..., Callable[[], None]]) -> None:
    prefix = "/projects/{project_id}"

    @router.get(prefix + "/summaries", response_model=SummaryView)
    def observe(project_id: str, request: Request, response: Response, scope: Literal["project", "module"] = "project",
                module: Module | None = None) -> SummaryView:
        names = [name for name, _ in request.query_params.multi_items()]
        if len(names) != len(set(names)) or set(names) - {"scope", "module"}:
            raise ProjectError("summary_query", "허용된 요약 조건만 한 번 지정해 주세요.", 422)
        try:
            selected = SummaryScope(scope=scope, module=module)
        except ValueError as error:
            raise ProjectError("summary_scope", "프로젝트 또는 모듈 범위를 선택해 주세요.", 422) from error
        engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        check = read_authorizer(request, project_id, engine)
        check()
        value = SummarySnapshot(engine.storage, project_id, selected).read()
        check()
        body = value.model_dump(mode="json")
        response.headers.update({"ETag": '"' + json_digest(body) + '"', "Cache-Control": "no-store",
                                 "Vary": "Origin, X-GDP-Session, Cookie"})
        return value
