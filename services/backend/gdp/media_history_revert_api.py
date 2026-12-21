"""Explicit deterministic undo reviews; callers never submit mutation bodies."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Query, Request, Response

from gdp.media_history_revert_contracts import (
    MediaHistoryRevertDecisionInput, MediaHistoryRevertId, MediaHistoryRevertPrepareInput,
    MediaHistoryRevertObservation, MediaHistoryRevertPrepareResponse, MediaHistoryRevertView,
)
from gdp.media_history_revert_service import MediaHistoryRevertService
from gdp.contracts import Id, json_digest
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError


def media_history_revert_routes(
    router: APIRouter, *, engine_for: Callable[..., MutationEngine],
    operation_guard: Callable[[Request], None],
    read_authorizer: Callable[..., Callable[[], None]], write_authorizer: Callable[..., Callable[[], None]],
) -> None:
    prefix = "/projects/{project_id}"

    def service(request: Request, project_id: str, *, operation: bool = False,
                write: bool = False) -> tuple[MediaHistoryRevertService, Callable[[], None]]:
        if operation:
            operation_guard(request)
        # A review must neither schedule an existing pending queue nor enroll
        # a cold read-only engine in application-shutdown commit work.
        if write:
            engine = engine_for(request, project_id, write=True, schedule_pending=False, manage_local=False)
        else:
            engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        bound = read_authorizer(request, project_id, engine)
        if write:
            permitted = write_authorizer(request, project_id)

            def check() -> None:
                bound()
                permitted()
        else:
            check = bound
        return MediaHistoryRevertService(engine, project_id), check

    def query(request: Request, fields: set[str]) -> None:
        names = [name for name, _ in request.query_params.multi_items()]
        if len(set(names)) != len(names) or set(names) - fields:
            raise ProjectError("media_history_revert_query", "지원하는 취소 변경안 조회 항목만 지정해 주세요.", 422)

    def finish(response: Response, value: MediaHistoryRevertPrepareResponse | MediaHistoryRevertView | MediaHistoryRevertObservation, check: Callable[[], None]) -> None:
        try:
            response.headers["ETag"] = '"' + json_digest(value.model_dump(mode="json")) + '"'
            response.headers["Cache-Control"] = "no-store"
        finally:
            check()

    @router.get(prefix + "/documents/{document_id}/media-history-reverts/observation", response_model=MediaHistoryRevertObservation)
    def observation(
        project_id: str, document_id: Id, request: Request, response: Response,
    ) -> MediaHistoryRevertObservation:
        query(request, set())
        reviews, check = service(request, project_id)
        value = reviews.observe(document_id, authorize=check)
        finish(response, value, check)
        return value

    @router.post(prefix + "/documents/{document_id}/media-history-reverts", response_model=MediaHistoryRevertPrepareResponse)
    def prepare(
        project_id: str, document_id: Id, payload: MediaHistoryRevertPrepareInput, request: Request,
        response: Response,
    ) -> MediaHistoryRevertPrepareResponse:
        query(request, set())
        reviews, check = service(request, project_id, operation=True)
        value = MediaHistoryRevertPrepareResponse(reviews.prepare(document_id, payload,
            key=request.headers["idempotency-key"], authorize=check))
        finish(response, value, check)
        return value

    @router.get(prefix + "/documents/{document_id}/media-history-reverts", response_model=MediaHistoryRevertView)
    def by_request(
        project_id: str, document_id: Id, request: Request, response: Response,
        request_id: Id = Query(...),
    ) -> MediaHistoryRevertView:
        query(request, {"request_id"})
        reviews, check = service(request, project_id)
        value = reviews.by_request(document_id, request_id, authorize=check)
        finish(response, value, check)
        return value

    @router.get(prefix + "/media-history-reverts/{job_id}", response_model=MediaHistoryRevertView)
    def get(
        project_id: str, job_id: MediaHistoryRevertId, request: Request, response: Response,
    ) -> MediaHistoryRevertView:
        query(request, set())
        reviews, check = service(request, project_id)
        value = reviews.get(job_id, authorize=check)
        finish(response, value, check)
        return value

    @router.post(prefix + "/media-history-reverts/{job_id}/apply", response_model=MediaHistoryRevertView)
    def apply(
        project_id: str, job_id: MediaHistoryRevertId, payload: MediaHistoryRevertDecisionInput,
        request: Request, response: Response,
    ) -> MediaHistoryRevertView:
        query(request, set())
        reviews, check = service(request, project_id, operation=True, write=True)
        value = reviews.apply(job_id, payload, key=request.headers["idempotency-key"], authorize=check)
        finish(response, value, check)
        return value

    @router.post(prefix + "/media-history-reverts/{job_id}/discard", response_model=MediaHistoryRevertView)
    def discard(
        project_id: str, job_id: MediaHistoryRevertId, payload: MediaHistoryRevertDecisionInput,
        request: Request, response: Response,
    ) -> MediaHistoryRevertView:
        query(request, set())
        reviews, check = service(request, project_id, operation=True)
        value = reviews.discard(job_id, payload, key=request.headers["idempotency-key"], authorize=check)
        finish(response, value, check)
        return value
