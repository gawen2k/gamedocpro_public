"""Closed GET-only media history; never schedule pending original mutations."""

from __future__ import annotations

from collections.abc import Callable
import re
from urllib.parse import quote

from fastapi import APIRouter, Query, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from gdp.contracts import Id, json_digest
from gdp.history_api import _closed_query
from gdp.history_contracts import GitOid
from gdp.mutation import MutationEngine
from gdp.asset_history_contracts import AssetHistoryDetail, AssetHistoryList
from gdp.asset_history_service import AssetHistoryService
from gdp.asset_history_content import VerifiedAssetContent
from gdp.project_config import ProjectError


class HistoricalContentResponse(StreamingResponse):
    def __init__(self, opened: VerifiedAssetContent, start: int, length: int, **kwargs: object) -> None:
        self.opened = opened
        super().__init__(opened.chunks(start, length), **kwargs)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            # This check runs before response.start, including when permission
            # changed after route/ETag computation but before streaming began.
            await run_in_threadpool(self.opened.check_publication)
            await super().__call__(scope, receive, send)
        finally:
            self.opened.close()


def content_response(opened: VerifiedAssetContent, request: Request, *, download: bool = False) -> Response:
    if len(opened.asset_id.encode()) > 4096:
        raise ProjectError("asset_history_budget", "미디어 응답 식별자 크기가 한도를 넘었습니다.", 413)
    size, sha = opened.size, opened.sha256
    etag = '"' + sha + '"'
    mime, inline = opened.media_type(download)
    filename = opened.asset.original_filename or ""
    if (not filename or len(filename.encode()) > 255 or filename in {".", ".."}
            or any(character in "/\\" or ord(character) < 32 or ord(character) == 127 for character in filename)):
        filename = sha[:16] + "." + opened.asset.blob.extension
    headers = {"ETag": etag, "Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, no-store", "Vary": "Origin, X-GDP-Session, Cookie",
        "Content-Security-Policy": "sandbox; default-src 'none'",
        "Content-Disposition": ("inline" if inline else "attachment") + "; filename*=UTF-8''" + quote(filename, safe=""),
        "X-GDP-History-Head": opened.head_oid, "X-GDP-History-Commit": opened.commit_oid,
        "X-GDP-History-Asset-Id": opened.asset_id, "X-GDP-Content-SHA256": sha,
        "X-GDP-Content-Size": str(size), "X-GDP-Content-Verified": "true", "X-GDP-Storage-Mode": opened.storage_mode}
    ranged = request.headers.get("range")
    if request.headers.get("if-range") not in {None, etag}: ranged = None
    start, end, partial = 0, size - 1, False
    if ranged is not None:
        matched = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", ranged)
        valid = matched is not None and any(matched.groups()) and size > 0
        if valid:
            left, right = matched.groups()
            if not left:
                count = int(right)
                valid = count > 0
                start = max(0, size - count)
            else:
                start = int(left)
                end = min(int(right), size - 1) if right else size - 1
                valid = start <= end and start < size
        if not valid:
            opened.close()
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{size}", "Content-Length": "0"})
        partial = True
    length = max(0, end - start + 1)
    headers["Content-Length"] = str(length)
    if partial: headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    if request.method == "HEAD":
        opened.close()
        return Response(status_code=206 if partial else 200, headers=headers, media_type=mime)
    return HistoricalContentResponse(opened, start, length, status_code=206 if partial else 200, headers=headers, media_type=mime)


def _response(response: Response, result: AssetHistoryList | AssetHistoryDetail) -> None:
    response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Vary"] = "Origin, X-GDP-Session, Cookie"


def asset_history_routes(
    router: APIRouter, *, engine_for: Callable[..., MutationEngine],
    read_authorizer: Callable[..., Callable[[], None]],
    content_authorizer: Callable[..., Callable[[], None]],
) -> None:
    prefix = "/projects/{project_id}/assets/{asset_id}/history"

    def bound(
        request: Request, project_id: str,
    ) -> tuple[AssetHistoryService, Callable[[], None]]:
        engine = engine_for(request, project_id, schedule_pending=False, manage_local=False)
        return AssetHistoryService(engine, project_id), read_authorizer(request, project_id, engine)

    @router.get(prefix, response_model=AssetHistoryList)
    def list_history(
        project_id: str, asset_id: Id, request: Request, response: Response, head_oid: GitOid | None = None,
        limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=1000000),
    ) -> AssetHistoryList:
        _closed_query(request, {"head_oid", "limit", "offset"})
        service, authorize = bound(request, project_id)
        result = service.list_asset(
            asset_id, head_oid=head_oid, limit=limit, offset=offset, authorize=authorize,
            prepare_response=lambda value: _response(response, value),
        )
        return result

    @router.get(prefix + "/{commit_oid}/content")
    @router.head(prefix + "/{commit_oid}/content")
    def content_history(
        project_id: str, asset_id: Id, commit_oid: GitOid, request: Request,
        head_oid: GitOid = Query(..., pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$"), download: bool = False,
    ) -> Response:
        _closed_query(request, {"head_oid", "download"})
        engine = engine_for(request, project_id, content=True, schedule_pending=False, manage_local=False)
        authorize = content_authorizer(request, project_id, engine)
        opened = AssetHistoryService(engine, project_id).content(asset_id, head_oid=head_oid, commit_oid=commit_oid, authorize=authorize)
        try:
            result = content_response(opened, request, download=download)
            opened.check_publication()
            return result
        except BaseException:
            opened.close()
            raise

    @router.get(prefix + "/{commit_oid}", response_model=AssetHistoryDetail)
    def detail_history(
        project_id: str, asset_id: Id, commit_oid: GitOid, request: Request, response: Response,
        head_oid: GitOid = Query(..., pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$"),
        parent_oid: GitOid | None = None,
    ) -> AssetHistoryDetail:
        _closed_query(request, {"head_oid", "parent_oid"})
        service, authorize = bound(request, project_id)
        result = service.detail_asset(
            asset_id, head_oid=head_oid, commit_oid=commit_oid, parent_oid=parent_oid, authorize=authorize,
            prepare_response=lambda value: _response(response, value),
        )
        return result
