"""Authenticated status snapshots and header-authenticated SSE with replay/reset."""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable

from fastapi import APIRouter, Request, Response
from starlette.responses import StreamingResponse

from gdp.contracts import json_digest
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.workspace_events import BROKER
from gdp.workspace_status_contracts import EventCursor, WorkspaceEvent, WorkspaceStatusSnapshot
from gdp.workspace_status_observation import WorkspaceStatusObserver

POLL_SECONDS = 2.0
HEARTBEAT_SECONDS = 10.0


class WorkspaceEventStreamResponse(StreamingResponse):
    media_type = "text/event-stream"


def workspace_status_routes(router: APIRouter, *, engine_for: Callable[..., MutationEngine],
                            read_authorizer: Callable[..., Callable[[], None]]) -> None:
    prefix = "/projects/{project_id}/workspace"

    def query(request: Request, *, stream: bool = False) -> None:
        names = [name for name, _ in request.query_params.multi_items()]
        allowed = {"cursor"} if stream else set()
        if len(names) != len(set(names)) or set(names) - allowed:
            raise ProjectError("workspace_status_query", "허용된 상태 조회 조건만 한 번 지정해 주세요.", 422)
        if stream and request.headers.get("last-event-id") and request.query_params.get("cursor"):
            if request.headers["last-event-id"] != request.query_params["cursor"]:
                raise ProjectError("workspace_status_cursor", "동일한 재접속 위치를 지정해 주세요.", 422)

    @router.get(prefix + "/status", response_model=WorkspaceStatusSnapshot)
    def status(project_id: str, request: Request, response: Response) -> WorkspaceStatusSnapshot:
        query(request)
        engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        check = read_authorizer(request, project_id, engine)
        try:
            result = WorkspaceStatusObserver(engine.storage, project_id).read(authorize=check)
            response.headers.update({"Cache-Control": "no-store", "Vary": "Origin, X-GDP-Session, Cookie",
                                     "ETag": '"' + json_digest(result.model_dump(mode="json")) + '"'})
            return result
        finally:
            check()

    @router.get(prefix + "/events", response_class=WorkspaceEventStreamResponse,
                responses={200: {"model": WorkspaceEvent,
                                 "description": "SSE frames; each data payload follows WorkspaceEvent (terminal errors carry only status)."}})
    async def events(project_id: str, request: Request,
                     cursor: EventCursor | None = None) -> StreamingResponse:
        query(request, stream=True)
        last = request.headers.get("last-event-id") or cursor
        if last is not None:
            from pydantic import TypeAdapter, ValidationError
            try:
                TypeAdapter(EventCursor).validate_python(last)
            except ValidationError as error:
                raise ProjectError("workspace_status_cursor", "재접속 위치 형식을 확인해 주세요.", 422) from error
        engine = await asyncio.to_thread(engine_for, request, project_id,
                                         schedule_pending=False, manage_local=False)
        check = read_authorizer(request, project_id, engine)
        observer = WorkspaceStatusObserver(engine.storage, project_id)
        initial = await asyncio.to_thread(observer.read, authorize=check)

        async def stream() -> AsyncIterator[bytes]:
            position, snapshot = last, initial
            observed = time.monotonic()
            heartbeat = observed
            try:
                while not await request.is_disconnected():
                    await asyncio.to_thread(check)
                    now = time.monotonic()
                    if now - observed >= POLL_SECONDS or BROKER.has_pending(engine.storage, project_id, position or snapshot.cursor):
                        snapshot = await asyncio.to_thread(observer.read, authorize=check)
                        observed = now
                    batch, position = BROKER.batch(engine.storage, project_id, position, snapshot)
                    for event in batch:
                        await asyncio.to_thread(check)
                        body = json.dumps(event.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
                        yield f"id: {event.cursor}\nevent: {event.type}\ndata: {body}\n\n".encode("utf-8")
                        heartbeat = time.monotonic()
                    if now - heartbeat >= HEARTBEAT_SECONDS:
                        await asyncio.to_thread(check)
                        yield b": keep-alive\n\n"
                        heartbeat = now
                    await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                # Headers may already have been sent. Publish a content-free
                # terminal control frame, never an exception or private state.
                code = getattr(error, "status", getattr(error, "status_code", 503))
                code = code if code in {401, 403, 404} else 503
                yield ("event: workspace.error\ndata: " + json.dumps({"status": code}) + "\n\n").encode()

        return WorkspaceEventStreamResponse(stream(), headers={
            "Cache-Control": "no-store", "Vary": "Origin, X-GDP-Session, Cookie",
            "X-Accel-Buffering": "no", "X-Content-Type-Options": "nosniff",
        })
