"""Image uploads through MCP with one-time upload tickets (ADR 0118 stage 2).

An MCP write connection cannot carry image bytes in tool arguments (MCP requests are limited
to 256 KiB and chat models cannot produce bytes). Instead:

1. ``start_media_upload`` declares the file (name, size, SHA-256, title…) and returns a one-time
   ticket: a ``PUT`` address and a bearer ``upload_token`` that expires in 15 minutes.
2. The agent sends the bytes with HTTP ``PUT`` to this loopback app.
3. ``complete_media_upload`` saves the image as a new asset and, optionally, inserts it into a
   document in the same save.

The upload records, byte checks and the final save are the web upload's (``UploadStore`` and
``asset_api.finish_upload``). Only the four image formats are accepted, with lower size limits
than the web.
Saving is not committing: the user commits in the changes screen (ADR 0111).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, Self

from fastapi import Request
from pydantic import Field, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from gdp.assets import (
    LFS_MAX_BYTES,
    PLAIN_GIT_MAX_BYTES,
    StartAssetUpload,
    UploadStore,
    detected_media,
    upload_publication,
)
from gdp.contracts import Digest, Id, MediaAlign, MediaWidth, StrictModel, require_prefix
from gdp.mutation import MutationEngine
from gdp.planning_documents import (
    MAX_MEDIA_CONTEXT,
    ExpectedServer,
    Module,
    RequestKey,
    Tags,
    Title,
    _scoped,
)
from gdp.project_config import ProjectError, safe_path

Json = dict[str, Any]
IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})
# MCP limits (ADR 0118 Q4); the web keeps its own 8 MiB / 128 MiB.
MCP_PLAIN_GIT_MAX_BYTES = PLAIN_GIT_MAX_BYTES
MCP_LFS_MAX_BYTES = 32 * 1024 * 1024
TICKET_SECONDS = 15 * 60
# Abuse limits per connection (first values, ADR 0118): open tickets, starts per hour, bytes per day.
MAX_OPEN_TICKETS = 3
MAX_STARTS_PER_HOUR = 30
MAX_BYTES_PER_DAY = 512 * 1024 * 1024
UPLOAD_PATH = "/api/v1/projects/{project_id}/mcp-uploads/{upload_id}"
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", description="파일 bytes의 SHA-256(소문자 16진수 64자)입니다.")]
Filename = Annotated[str, Field(min_length=1, max_length=255, pattern=r"^[^/\\\x00\r\n]+$")]

assert MCP_LFS_MAX_BYTES <= LFS_MAX_BYTES


def max_bytes(storage_mode: str) -> int:
    return MCP_PLAIN_GIT_MAX_BYTES if storage_mode == "plain_git" else MCP_LFS_MAX_BYTES


class StartMediaUploadTool(StrictModel):
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    filename: Filename = Field(description="원래 파일 이름입니다(경로 없이). 형식은 이름이 아니라 내용으로 판정합니다.")
    size_bytes: Annotated[int, Field(ge=1, le=MCP_LFS_MAX_BYTES)] = Field(
        description="파일 크기(바이트)입니다. Git LFS는 32 MiB, 일반 Git은 8 MiB까지입니다.")
    sha256: Sha256
    title: Title = Field(description="미디어 제목입니다. 나중에 검색됩니다.")
    description: Annotated[str, Field(max_length=10_000)] = Field(
        default="", description="선택. 미디어 설명입니다. 이미지 내용을 모르는 AI가 나중에 찾을 근거가 됩니다.")
    tags: Tags = Field(default_factory=list)
    module: Module = "unclassified"
    storage_mode: Literal["lfs", "plain_git"] = Field(
        default="lfs", description="lfs(기본, Git LFS가 있어야 함) 또는 plain_git(8 MiB 이하). Git LFS가 없으면 "
        "lfs_required(409)이며, 그때는 사용자에게 묻고 plain_git을 명시합니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.size_bytes > max_bytes(self.storage_mode):
            raise ValueError("file too large for the storage mode")
        if self.filename in {".", ".."}:
            raise ValueError("invalid filename")
        return self


class MediaInsert(StrictModel):
    document_id: Id
    expected_digest: Digest = Field(description="read_source(문서 전체)나 get_document_outline으로 읽은 문서 digest입니다.")
    after_block_id: Id | None = Field(description="이 블록 바로 뒤에 넣습니다. null이면 문서 맨 앞입니다.")
    context: Annotated[str, Field(max_length=MAX_MEDIA_CONTEXT)] = Field(
        default="", description="선택. 이 문서에서 이 미디어를 쓰는 이유입니다. ':::'로 시작하는 줄은 쓸 수 없습니다.")
    align: MediaAlign | None = Field(default=None, description="선택. 사용자가 요청했을 때만 정합니다.")
    width: MediaWidth | None = Field(default=None, description="선택. 사용자가 요청했을 때만 정합니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        require_prefix(self.document_id, "doc")
        return self


class CompleteMediaUploadTool(StrictModel):
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    upload_id: Annotated[str, Field(pattern=r"^upload_[a-f0-9]{32}$")] = Field(
        description="start_media_upload가 준 upload_id입니다.")
    insert: MediaInsert | None = Field(
        default=None, description="선택. 저장과 같은 저장으로 이 문서에 미디어 블록을 넣습니다.")


class UploadLimiter:
    """Per-connection open tickets, starts per hour and bytes per day (this process)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open: dict[str, dict[str, float]] = {}
        self._starts: dict[str, list[tuple[float, int]]] = {}

    def admit(self, connection: str, upload_id: str, size: int, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            tickets = {key: until for key, until in self._open.get(connection, {}).items() if until > now}
            starts = [item for item in self._starts.get(connection, []) if now - item[0] < 86_400]
            self._open[connection], self._starts[connection] = tickets, starts
            if upload_id in tickets:
                return
            if len(tickets) >= MAX_OPEN_TICKETS:
                raise ProjectError("upload_rate_limited", f"한 연결에서 동시에 열 수 있는 업로드는 {MAX_OPEN_TICKETS}개입니다. "
                                   "열린 업로드를 끝내거나 만료(15분)를 기다려 주세요.", 429)
            if sum(1 for at, _ in starts if now - at < 3600) >= MAX_STARTS_PER_HOUR:
                raise ProjectError("upload_rate_limited", f"한 연결의 업로드는 1시간에 {MAX_STARTS_PER_HOUR}개까지입니다.", 429)
            if sum(size for _, size in starts) + size > MAX_BYTES_PER_DAY:
                raise ProjectError("upload_rate_limited", "한 연결의 하루 업로드 용량(512 MiB)을 넘습니다.", 429)
            tickets[upload_id] = now + TICKET_SECONDS
            starts.append((now, size))

    def close(self, connection: str, upload_id: str) -> None:
        with self._lock:
            self._open.get(connection, {}).pop(upload_id, None)


LIMITER = UploadLimiter()


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _ticket(origin: str, project_id: str, upload_id: str, token: str, expires_at: str) -> Json:
    return {"method": "PUT", "url": origin + UPLOAD_PATH.format(project_id=project_id, upload_id=upload_id),
            "upload_token": token, "expires_at": expires_at,
            "headers": {"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"}}


def _expire(uploads: UploadStore, connection: str, permission: Callable[[], None]) -> None:
    """Cancel this connection's unsent uploads whose ticket expired."""
    if not uploads.root.exists():
        return
    for path in sorted(uploads.root.glob("upload_*/upload.json")):
        try:
            record = uploads.read(path.parent.name)
        except ProjectError:
            continue
        mcp = record.get("mcp")
        if (not isinstance(mcp, dict) or mcp.get("connection") != connection or record.get("cancelled")
                or record["state"] != "started" or datetime.fromisoformat(str(mcp["expires_at"])) > _now()):
            continue
        try:
            uploads.cancel(record["upload_id"], permission=permission)
        except ProjectError as error:
            if error.code not in {"upload_busy", "upload_complete"}:
                raise
        LIMITER.close(connection, record["upload_id"])


def start(engine: MutationEngine, payload: StartMediaUploadTool, authorize: Callable[[], None], *,
          origin: str, key_scope: str, connection: str) -> Json:
    """Declare an image and return its one-time upload ticket. A retry rotates the ticket."""
    scoped, request_id = _scoped(key_scope, payload.project_id, "start_media_upload", payload.request_key)
    authorize()
    [asset_id] = engine.issue_ids(["asset"], idempotency_key=scoped + ":ids")
    declaration = StartAssetUpload(
        request_id=request_id, asset_id=asset_id, original_filename=payload.filename, size_bytes=payload.size_bytes,
        title=payload.title, module=payload.module, description=payload.description, tags=list(payload.tags),
        storage_mode=payload.storage_mode)
    uploads = UploadStore(engine.storage)
    _expire(uploads, connection, authorize)
    view = uploads.start(declaration, scoped, permission=authorize)
    with uploads.lease(view.upload_id, permission=authorize):
        record = uploads.read(view.upload_id)
        mcp = record.get("mcp")
        if mcp is not None and (mcp.get("connection") != connection or mcp.get("sha256") != payload.sha256):
            raise ProjectError("idempotency_conflict", "같은 request_key에 다른 업로드입니다.", 409)
        token: str | None = None
        expires_at: str | None = None
        if record["state"] == "started" and not record.get("cancelled"):
            LIMITER.admit(connection, view.upload_id, payload.size_bytes)
            token = secrets.token_urlsafe(32)
            expires_at = (_now() + timedelta(seconds=TICKET_SECONDS)).isoformat()
            record["mcp"] = {**(mcp or {}), "connection": connection, "sha256": payload.sha256,
                             "token_sha256": _token_digest(token), "expires_at": expires_at}
            uploads.write(record, permission=authorize)
    result: Json = {"project_id": payload.project_id, "upload_id": view.upload_id, "asset_id": asset_id,
                    "state": record["state"], "size_bytes": payload.size_bytes, "sha256": payload.sha256,
                    "max_bytes": max_bytes(payload.storage_mode), "storage_mode": payload.storage_mode,
                    "upload": None}
    if token is not None and expires_at is not None:
        result["upload"] = _ticket(origin, payload.project_id, view.upload_id, token, expires_at)
    return result


def check_ticket(record: dict[str, Any], token: str, *, connection_alive: Callable[[str], bool]) -> dict[str, Any]:
    """The MCP part of an upload record for a valid, unexpired, unused ticket of a live connection."""
    mcp = record.get("mcp")
    digest = _token_digest(token)
    if not isinstance(mcp, dict) or not any(
            stored and hmac.compare_digest(str(stored), digest)
            for stored in (mcp.get("token_sha256"), mcp.get("used_token_sha256"))):
        raise ProjectError("upload_ticket_invalid", "업로드 티켓을 확인해 주세요.", 401)
    if record.get("cancelled") or record["state"] != "started" or not mcp.get("token_sha256"):
        raise ProjectError("upload_ticket_used", "이미 쓰였거나 취소된 업로드 티켓입니다.", 409)
    if datetime.fromisoformat(str(mcp["expires_at"])) <= _now():
        raise ProjectError("upload_expired", "업로드 티켓이 만료됐습니다. start_media_upload로 새로 시작해 주세요.", 410)
    if not connection_alive(str(mcp["connection"])):
        raise ProjectError("authorization_changed", "업로드를 시작한 연결이 철회되었습니다.", 403)
    return mcp


async def receive(request: Request, engine: MutationEngine, upload_id: str, token: str, *,
                  connection_alive: Callable[[str], bool]) -> JSONResponse:
    """Stream the bytes of one ticketed upload into the shared upload store.

    Every step runs inside the upload publication scope, as the web upload does."""
    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/octet-stream":
        raise ProjectError("invalid_request", "Content-Type은 application/octet-stream이어야 합니다.", 415)
    uploads = UploadStore(engine.storage)
    expired: dict[str, Any] | None = None
    with uploads.lease(upload_id):
        record = await run_in_threadpool(uploads.read, upload_id)
        try:
            mcp = check_ticket(record, token, connection_alive=connection_alive)
        except ProjectError as error:
            if error.code != "upload_expired":
                raise
            expired = record
        if expired is None:
            declared = int(record["input"]["size_bytes"])
            length = request.headers.get("content-length")
            if length is not None and (not length.isdigit() or len(length) > 20 or int(length) != declared):
                raise ProjectError("upload_size", "보내는 크기가 선언한 크기와 다릅니다.", 413)
            part = safe_path(uploads.folder(upload_id) / "content.part")

            def open_part() -> int:
                with upload_publication(engine.storage):
                    part.unlink(missing_ok=True)
                    return os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)

            descriptor = await run_in_threadpool(open_part)
            checksum = hashlib.sha256()
            size = 0
            prefix = b""
            try:
                with os.fdopen(descriptor, "wb", buffering=0) as handle:
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > declared:
                            raise ProjectError("upload_size", "보내는 크기가 선언한 크기보다 큽니다.", 413)
                        if len(prefix) < 4096:
                            prefix += chunk[:4096 - len(prefix)]
                            if (len(prefix) >= 16 or size == declared) and image_prefix_issue(prefix):
                                raise ProjectError("unsupported_media_type", "PNG·JPEG·GIF·WebP 이미지만 올릴 수 있습니다.", 422)
                        checksum.update(chunk)

                        def write_chunk(data: bytes = chunk) -> None:
                            with upload_publication(engine.storage):
                                remaining = memoryview(data)
                                while remaining:
                                    written = handle.write(remaining)
                                    if not written:
                                        raise ProjectError("upload_write_failed", "파일을 쓰지 못했습니다.", 503)
                                    remaining = remaining[written:]

                        await run_in_threadpool(write_chunk)
                    if size != declared:
                        raise ProjectError("upload_size", "파일 전송이 끝나지 않았습니다. 같은 티켓으로 다시 보내 주세요.", 409)
                    if checksum.hexdigest() != mcp["sha256"]:
                        raise ProjectError("upload_hash", "보낸 파일의 SHA-256이 선언과 다릅니다.", 409)

                    def flush() -> None:
                        with upload_publication(engine.storage):
                            os.fsync(handle.fileno())

                    await run_in_threadpool(flush)

                def publish() -> None:
                    with upload_publication(engine.storage):
                        os.replace(part, uploads.content(upload_id))
                        current = uploads.read(upload_id)
                        current["sha256"] = checksum.hexdigest()
                        current["state"] = "uploaded"
                        # One use only: a second PUT with the same ticket is told it was used.
                        current["mcp"] = {**current["mcp"], "token_sha256": None,
                                          "used_token_sha256": current["mcp"].get("token_sha256")}
                        uploads.write(current)

                await run_in_threadpool(publish)
            finally:
                part.unlink(missing_ok=True)
    if expired is not None:
        # Release the upload outside the lease, then report the expiry.
        connection = str(expired.get("mcp", {}).get("connection"))
        LIMITER.close(connection, upload_id)
        try:
            await run_in_threadpool(uploads.cancel, upload_id)
        except ProjectError as error:
            if error.code not in {"upload_busy", "upload_complete"}:
                raise
        raise ProjectError("upload_expired", "업로드 티켓이 만료됐습니다. start_media_upload로 새로 시작해 주세요.", 410)
    LIMITER.close(str(mcp["connection"]), upload_id)
    return JSONResponse({"upload_id": upload_id, "state": "uploaded", "size_bytes": size, "sha256": mcp["sha256"]},
                        headers={"Cache-Control": "no-store"})


def image_prefix_issue(prefix: bytes) -> bool:
    """Whether the first bytes are not one of the four image formats."""
    kind, mime, _ = detected_media(prefix)
    return kind != "image" or mime not in IMAGE_TYPES


def _context_issue(context: str) -> int | None:
    for number, line in enumerate(context.splitlines(), start=1):
        if line.lstrip().startswith(":::"):
            return number
    return None


def complete(engine: MutationEngine, payload: CompleteMediaUploadTool, authorize: Callable[[], None], *,
             origin: str, key_scope: str, connection: str,
             after_save: Callable[[MutationEngine, bool], None] | None = None) -> Json:
    """Save the uploaded image as an asset and optionally insert it into a document (one save)."""
    from gdp.asset_api import finish_upload
    from gdp.document_edit_mutation import block_listing

    scoped, _ = _scoped(key_scope, payload.project_id, "complete_media_upload", payload.request_key)
    authorize()
    uploads = UploadStore(engine.storage)
    record = uploads.read(payload.upload_id)
    mcp = record.get("mcp")
    if not isinstance(mcp, dict) or mcp.get("connection") != connection:
        raise ProjectError("upload_missing", "이 연결이 시작한 업로드를 찾을 수 없습니다.", 404)
    if record["result"] is not None and mcp.get("complete_key") != scoped:
        raise ProjectError("upload_complete", "이미 다른 요청으로 완료한 업로드입니다.", 409)
    if record.get("cancelled"):
        raise ProjectError("upload_cancelled", "취소한 업로드입니다.", 409)
    if record["result"] is None:
        if record["state"] != "uploaded":
            raise ProjectError("attachment_incomplete", "파일을 업로드 주소로 먼저 보내 주세요.", 409)
        if payload.insert is not None and (line := _context_issue(payload.insert.context)) is not None:
            raise ProjectError("invalid_media_context", "미디어 사용 맥락에는 ':::'로 시작하는 줄을 쓸 수 없습니다.", 422,
                               details={"line": line})
        with open(uploads.content(payload.upload_id), "rb") as handle:
            if image_prefix_issue(handle.read(4096)):
                uploads.cancel(payload.upload_id, permission=authorize)
                raise ProjectError("unsupported_media_type", "PNG·JPEG·GIF·WebP 이미지만 올릴 수 있습니다.", 422)
    insert_target: Json | None = None
    if payload.insert is not None:
        [block_id] = engine.issue_ids(["blk"], idempotency_key=scoped + ":ids")
        insert_target = {"document_id": payload.insert.document_id, "expected_digest": payload.insert.expected_digest,
                         "after_block_id": payload.insert.after_block_id, "block_id": block_id,
                         "body": payload.insert.context, "align": payload.insert.align, "width": payload.insert.width}
    replayed = record["result"] is not None
    if not replayed:
        with uploads.lease(payload.upload_id, permission=authorize):
            current = uploads.read(payload.upload_id)
            # A failed attempt (e.g. a stale document digest) may be retried with a new key.
            current["mcp"] = {**current["mcp"], "complete_key": scoped,
                              "block_id": insert_target["block_id"] if insert_target else None,
                              "document_id": insert_target["document_id"] if insert_target else None}
            uploads.write(current, permission=authorize)
    else:
        insert_target = None
    start_input = StartAssetUpload.model_validate(record["input"])
    response = finish_upload(engine, uploads, payload.upload_id, request_id=start_input.request_id, key=record["key"],
                             expected_sha256=str(mcp["sha256"]), permission=authorize, insert_target=insert_target)
    LIMITER.close(connection, payload.upload_id)
    final = uploads.read(payload.upload_id)["mcp"]
    block = final.get("block_id")
    output: Json = {
        "project_id": payload.project_id, "upload_id": payload.upload_id, "asset_id": response.asset_id,
        "saved": response.saved, "committed": response.committed, "synced": False,
        "operation_id": response.operation_id, "generation": response.generation, "replayed": replayed,
        "media_block_ids": [block] if block else [], "document": None,
        "asset_link": f"{origin}/p/{payload.project_id}/assets/{response.asset_id}",
    }
    if block:
        document_id = str(final["document_id"])
        try:
            source = str(engine.document(document_id)["source"]).encode("utf-8")
            digest, _ = block_listing(source)
        except ProjectError:
            digest = None
        output["document"] = {"document_id": document_id, "digest": digest,
                              "link": f"{origin}/p/{payload.project_id}/docs/{document_id}"}
    if after_save is not None and not replayed:
        after_save(engine, response.saved and not response.committed)
    return output
