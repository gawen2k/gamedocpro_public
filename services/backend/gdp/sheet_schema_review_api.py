"""Explicit reviewed schema migrations over complete fixed original sheets."""
from __future__ import annotations

import threading
import weakref
from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from gdp.contracts import Id, json_digest
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_schema_review_contracts import (
    SheetSchemaReviewDecisionInput, SchemaReviewId, SheetSchemaReviewList,
    SheetSchemaReviewPrepareInput, SheetSchemaReviewView,
)
from gdp.sheet_schema_review_service import SheetSchemaReviewService


def sheet_schema_review_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine],
    operation_guard: Callable[[Request], None], read_authorizer: Callable[..., Callable[[], None]],
    write_authorizer: Callable[..., Callable[[], None]], schedule: Callable[[MutationEngine], None]) -> None:
    prefix = "/projects/{project_id}"
    scheduled: weakref.WeakKeyDictionary[MutationEngine, set[str]] = weakref.WeakKeyDictionary()
    schedule_lock = threading.RLock()

    def query(request: Request, response: Response, *, listing: bool = False) -> None:
        keys = [key for key, _ in request.query_params.multi_items()]
        if len(keys) != len(set(keys)) or set(keys) - ({"limit", "offset"} if listing else set()):
            raise ProjectError("sheet_schema_review_query", "열 정의 검토의 저장 위치와 조회 범위를 확인해 주세요.", 422)
        response.headers.update({"Cache-Control": "no-store", "Vary": "Cookie, Origin, X-GDP-Session",
            "X-Content-Type-Options": "nosniff"})

    def service(request: Request, project_id: str, *, operation: bool = False
                ) -> tuple[SheetSchemaReviewService, Callable[[], None], Callable[[], None]]:
        if operation:
            operation_guard(request)
        engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        bound = read_authorizer(request, project_id, engine)
        def write() -> None:
            bound()
            write_authorizer(request, project_id)()
            engine.storage.require_current_write()
        return SheetSchemaReviewService(engine, project_id), bound, write

    def finish(response: Response, value: SheetSchemaReviewView | SheetSchemaReviewList) -> None:
        response.headers["ETag"] = '"' + json_digest(value.model_dump(mode="json")) + '"'

    @router.post(prefix + "/sheets/{sheet_id}/schema-reviews", response_model=SheetSchemaReviewView)
    def prepare(project_id: str, sheet_id: Id, payload: SheetSchemaReviewPrepareInput, request: Request,
                response: Response) -> SheetSchemaReviewView:
        query(request, response)
        commands, check, write = service(request, project_id, operation=True)
        if payload.sheet_id != sheet_id:
            raise ProjectError("sheet_schema_review_target", "검토할 고정 시트 ID가 다릅니다.", 422)
        value = commands.prepare(payload, key=request.headers["idempotency-key"],
            authorize=check, write_authorize=write)
        check()
        finish(response, value)
        return value

    @router.get(prefix + "/sheets/{sheet_id}/schema-reviews", response_model=SheetSchemaReviewList)
    def listing(project_id: str, sheet_id: Id, request: Request, response: Response, limit: Annotated[int, Query(ge=1, le=50)] = 20,
                offset: Annotated[int, Query(ge=0, le=1000)] = 0) -> SheetSchemaReviewList:
        query(request, response, listing=True)
        commands, check, _ = service(request, project_id)
        value = commands.list(sheet_id, limit=limit, offset=offset, authorize=check)
        check()
        finish(response, value)
        return value

    @router.get(prefix + "/sheet-schema-reviews/{proposal_id}", response_model=SheetSchemaReviewView)
    def get(project_id: str, proposal_id: SchemaReviewId, request: Request, response: Response) -> SheetSchemaReviewView:
        query(request, response)
        commands, check, _ = service(request, project_id)
        value = commands.get(proposal_id, authorize=check)
        check()
        finish(response, value)
        return value

    @router.post(prefix + "/sheet-schema-reviews/{proposal_id}/apply", response_model=SheetSchemaReviewView)
    def apply(project_id: str, proposal_id: SchemaReviewId, payload: SheetSchemaReviewDecisionInput,
              request: Request, response: Response) -> SheetSchemaReviewView:
        query(request, response)
        commands, check, write = service(request, project_id, operation=True)
        value = commands.apply(proposal_id, payload, key=request.headers["idempotency-key"],
            authorize=check, write_authorize=write)
        if value.receipt is not None and not value.receipt.committed:
            # A completed ACK remains readable after a later stop/expiry.
            # Rescheduling requires a current write claim of its own.
            try:
                write()
            except ProjectError:
                pass
            else:
                with schedule_lock:
                    operations = scheduled.setdefault(commands.engine, set())
                    if value.receipt.operation_id not in operations:
                        schedule(commands.engine)
                        operations.add(value.receipt.operation_id)
        check()
        finish(response, value)
        return value

    @router.post(prefix + "/sheet-schema-reviews/{proposal_id}/discard", response_model=SheetSchemaReviewView)
    def discard(project_id: str, proposal_id: SchemaReviewId, payload: SheetSchemaReviewDecisionInput,
                request: Request, response: Response) -> SheetSchemaReviewView:
        query(request, response)
        commands, check, write = service(request, project_id, operation=True)
        value = commands.discard(proposal_id, payload, key=request.headers["idempotency-key"],
            authorize=check, write_authorize=write)
        check()
        finish(response, value)
        return value
