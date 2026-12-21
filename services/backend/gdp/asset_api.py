"""Explicit uploads and descriptor-based, authenticated media responses."""

from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Callable, Iterator
from typing import Any, Literal
from urllib.parse import quote

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.responses import StreamingResponse

from gdp.asset_thumbnail_contracts import ThumbnailUnavailableResponse
from gdp.asset_thumbnails import ThumbnailPending, ThumbnailService, api_reason
from gdp.assets import (
    AssetView,
    CompleteAssetUpload,
    EditAssetDescription,
    MediaCapabilities,
    MediaMutationResult,
    MediaReference,
    MediaUpload,
    StartAssetUpload,
    UploadStore,
    blob_path,
    capabilities,
    detected_media,
    upload_publication,
)
from gdp.contracts import Asset
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError, safe_path
from gdp.static_cache import THUMBNAIL_CACHE_CONTROL, allow_private_thumbnail_cache
from gdp.thumbnail_native import WIDTHS, ThumbnailUnavailable

THUMBNAIL_MESSAGES = {
    "unsupported_type": "이 미디어 형식은 미리보기를 만들지 않습니다.",
    "too_large": "이미지가 너무 커서 미리보기를 만들 수 없습니다.",
    "decode_failed": "이미지를 읽을 수 없어 미리보기를 만들 수 없습니다.",
    "content_missing": "원본 미디어 파일이 없거나 손상되어 미리보기를 만들 수 없습니다.",
    "generator_unavailable": "이 서버에서는 미리보기를 만들 수 없습니다. 원본을 표시합니다.",
}


def media_result(result: dict[str, Any], asset_id: str) -> MediaMutationResult:
    return MediaMutationResult(
        asset_id=asset_id, saved=result["saved"], committed=result["committed"],
        synced=False, generation=result["generation"], operation_id=result["operation_id"],
        commit_oid=result.get("commit_oid"), resource_ids=result.get("resource_ids", [asset_id]),
    )


def byte_range(value: str | None, size: int) -> tuple[int, int, bool]:
    if value is None:
        return 0, max(0, size - 1), False
    match = re.fullmatch(r"bytes=(\d{0,20})-(\d{0,20})", value)
    if not match or not any(match.groups()) or size == 0:
        raise ProjectError("range_invalid", "요청한 파일 범위를 제공할 수 없습니다.", 416)
    left, right = match.groups()
    if not left:
        count = int(right)
        if count == 0:
            raise ProjectError("range_invalid", "요청한 파일 범위를 제공할 수 없습니다.", 416)
        return max(0, size - count), size - 1, True
    start = int(left)
    end = min(int(right), size - 1) if right else size - 1
    if start >= size or start > end:
        raise ProjectError("range_invalid", "요청한 파일 범위를 제공할 수 없습니다.", 416)
    return start, end, True


def open_blob(engine: MutationEngine, asset: Asset) -> tuple[int, bytes]:
    """Open without following links and verify the very descriptor we serve."""
    storage = engine.storage
    path = blob_path(asset)
    with storage._parent(path) as parent:
        descriptor = os.open((storage.repo / path).name if parent is not None else storage.repo / path,
                             os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
                             dir_fd=parent)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ProjectError("invalid_file", "일반 미디어 파일만 제공할 수 있습니다.", 409)
        checksum = hashlib.sha256()
        prefix = b""
        size = 0
        while chunk := os.read(descriptor, 1024 * 1024):
            if len(prefix) < 4096:
                prefix += chunk[:4096 - len(prefix)]
            checksum.update(chunk)
            size += len(chunk)
        if size != asset.blob.size_bytes or checksum.hexdigest() != asset.blob.sha256:
            raise ProjectError("attachment_incomplete", "미디어 파일이 누락되거나 손상됐습니다.", 409)
        os.lseek(descriptor, 0, os.SEEK_SET)
        return descriptor, prefix
    except BaseException:
        os.close(descriptor)
        raise


def asset_view(engine: MutationEngine, project_id: str, asset_id: str) -> AssetView:
    with engine.storage.read_batch():
        index = engine._index()
        resource = index.get(asset_id, "asset")
        asset = Asset.model_validate(resource.raw)
        references = []
        for block_id, (document_id, block) in index.blocks.items():
            if block.kind == "gd-media" and block.attrs.get("asset") == asset_id:
                references.append(MediaReference(resource_id=document_id, kind="block",
                                               block_id=block_id, digest=block.digest))
        for sheet_id, rows in index.rows.items():
            schema = index.schemas[sheet_id].schema
            columns = {column.id for column in schema.columns if column.kind == "asset_ref"}
            for row_id, row in rows.items():
                for column_id in columns:
                    if row.raw["values"].get(column_id) == asset_id:
                        references.append(MediaReference(resource_id=sheet_id, kind="row",
                                                       row_id=row_id, column_id=column_id, digest=row.digest))
        status: Literal["available", "missing", "corrupt"] = "available"
        display: Literal["image", "audio", "video", "download"] = "download"
        try:
            descriptor, prefix = open_blob(engine, asset)
            os.close(descriptor)
            kind, mime, _ = detected_media(prefix)
            if kind in {"image", "audio", "video"} and kind == asset.kind and mime == asset.blob.mime_type:
                display = kind
        except FileNotFoundError:
            status = "missing"
        except ProjectError as error:
            if error.code not in {"attachment_incomplete", "invalid_file"}:
                raise
            status = "corrupt"
        return AssetView(asset=asset, digest=resource.digest, generation=engine._generation(),
                         references=references, file_status=status, display=display,
                         content_url=f"/api/v1/projects/{project_id}/assets/{asset_id}/content")


def finish_upload(
    engine: MutationEngine, uploads: UploadStore, upload_id: str, *, request_id: str, key: str,
    expected_sha256: str | None, permission: Callable[[], None] | None,
    insert_target: dict[str, Any] | None = None,
) -> MediaMutationResult:
    """Publish an uploaded file as an asset (web and MCP uploads, ADR 0118).

    ``insert_target`` replaces the start record's insertion when the caller chooses the
    document position at completion (MCP ``complete_media_upload``).
    """
    with uploads.lease(upload_id, permission=permission), engine.storage.locked():
        record = uploads.read(upload_id)
        start = StartAssetUpload.model_validate(record["input"])
        if request_id != start.request_id or key != record["key"]:
            raise ProjectError("idempotency_conflict", "업로드 요청 식별자가 다릅니다.", 409)
        if expected_sha256 is not None and expected_sha256 != record["sha256"]:
            raise ProjectError("upload_hash", "업로드 내용 해시가 다릅니다.", 409)
        if record.get("cancelled"):
            raise ProjectError("upload_cancelled", "취소한 업로드입니다.", 409)
        if record["result"] is not None:
            return MediaMutationResult.model_validate(record["result"])
        if record["state"] != "uploaded":
            raise ProjectError("attachment_incomplete", "파일 업로드를 먼저 완료해 주세요.", 409)
        source = uploads.content(upload_id)
        if record.get("prepared_asset") is not None:
            asset = Asset.model_validate(record["prepared_asset"])
        else:
            descriptor = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ProjectError("upload_invalid", "업로드 파일을 확인해 주세요.", 409)
                kind, mime, extension = detected_media(os.read(descriptor, 4096))
            finally:
                os.close(descriptor)
            description, tags, capture_id, status = start.description, start.tags, None, "draft"
            description_status = "provided" if description else "missing"
            if start.inherit_asset_id:
                original = engine._index().get(start.inherit_asset_id, "asset")
                if original.digest != start.inherit_asset_digest:
                    raise ProjectError("revision_conflict", "기존 미디어 설명이 변경됐습니다.", 412)
                old = Asset.model_validate(original.raw)
                if not description:
                    description = old.description
                    description_status = "needs_review" if description else "missing"
                if not tags:
                    tags = old.tags
                capture_id = old.source_capture_id
                status = old.status if old.status != "archived" else "draft"
            asset = Asset.model_validate({
                "format_version": 1, "id": start.asset_id, "kind": kind,
                "module": start.module, "status": status, "title": start.title,
                "description": description, "description_status": description_status,
                "tags": tags, "source_capture_id": capture_id,
                "original_filename": start.original_filename,
                "blob": {"sha256": record["sha256"], "extension": extension,
                         "mime_type": mime, "size_bytes": start.size_bytes},
            })
            # Freeze final metadata before publication. A crash after save
            # can replay the same fingerprint even if the old asset's
            # description has since changed in another tab.
            record["prepared_asset"] = asset.model_dump(mode="json")
            uploads.write(record, permission=permission)
        result = engine.register_upload(
            asset, source, storage_mode=start.storage_mode, request_id=start.request_id,
            idempotency_key=record["key"], replace_target=start.replace_target,
            insert_target=insert_target if insert_target is not None
                else start.insert_target.model_dump(mode="json") if start.insert_target else None,
            inherit_asset_id=start.inherit_asset_id, inherit_asset_digest=start.inherit_asset_digest,
            authorize=permission,
            capture_scope=lambda: upload_publication(engine.storage, permission),
        )
        response = media_result(result, asset.id)
        with upload_publication(engine.storage, permission):
            record["state"] = "complete"
            record["result"] = response.model_dump(mode="json")
            uploads.write(record, permission=permission)
            source.unlink(missing_ok=True)
        return response


def asset_routes(
    router: APIRouter, *, engine_for: Callable[..., MutationEngine],
    authorizer: Callable[[Request, str], Callable[[], None]],
    upload_guard: Callable[[Request], None], content_guard: Callable[[Request], None],
    apply: Callable[..., dict[str, Any]], schedule: Callable[[MutationEngine], None],
    upload_authorizer: Callable[[Request, str], Callable[[], None]] | None = None,
    thumbnails: ThumbnailService | None = None,
) -> None:
    prefix = "/projects/{project_id}/assets"

    @router.get(prefix + "/capabilities")
    def media_capabilities(project_id: str, request: Request) -> MediaCapabilities:
        engine = engine_for(request, project_id)
        UploadStore(engine.storage)
        return capabilities()

    @router.post(prefix + "/uploads")
    def start(project_id: str, payload: StartAssetUpload, request: Request) -> MediaUpload:
        engine = engine_for(request, project_id, write=True)
        permission = authorizer(request, project_id)
        with engine.storage.locked():
            if payload.asset_id not in engine._registry()["issued"]:
                raise ProjectError("unissued_id", "앱이 발급한 미디어 ID를 사용해 주세요.", 422)
            return UploadStore(engine.storage).start(
                payload, request.headers["idempotency-key"], permission=permission)

    @router.put(prefix + "/uploads/{upload_id}/content")
    async def upload_content(project_id: str, upload_id: str, request: Request) -> MediaUpload:
        upload_guard(request)
        permission = upload_authorizer(request, project_id) if upload_authorizer is not None else None
        engine = await run_in_threadpool(engine_for, request, project_id)
        uploads = UploadStore(engine.storage)
        with uploads.lease(upload_id, permission=permission):
            record = uploads.read(upload_id)
            if record.get("cancelled"):
                raise ProjectError("upload_cancelled", "취소한 업로드입니다.", 409)
            if record["state"] == "complete":
                raise ProjectError("upload_complete", "완료된 업로드입니다.", 409)
            if request.headers["idempotency-key"] != record["key"]:
                raise ProjectError("idempotency_conflict", "업로드 요청 식별자가 다릅니다.", 409)
            declared_size = record["input"]["size_bytes"]
            content_length = request.headers.get("content-length")
            if content_length and (len(content_length) > 20 or not content_length.isdigit()
                                   or int(content_length) != declared_size):
                raise ProjectError("upload_size", "선택한 파일의 크기가 달라졌습니다.", 413)
            part = safe_path(uploads.folder(upload_id) / "content.part")
            def open_part() -> int:
                with upload_publication(engine.storage, permission):
                    part.unlink(missing_ok=True)
                    return os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
            descriptor = await run_in_threadpool(open_part)
            checksum = hashlib.sha256()
            size = 0
            try:
                # Unbuffered writes prevent close/error cleanup from publishing
                # bytes outside the per-chunk current-write scope.
                with os.fdopen(descriptor, "wb", buffering=0) as handle:
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > declared_size or size > uploads.view(record).max_bytes:
                            raise ProjectError("upload_too_large", "선택한 미디어 용량을 초과했습니다.", 413)
                        def write_chunk() -> None:
                            with upload_publication(engine.storage, permission):
                                remaining = memoryview(chunk)
                                while remaining:
                                    written = handle.write(remaining)
                                    if not written:
                                        raise ProjectError("upload_write_failed", "파일 전송을 완료하지 못했습니다. 원문과 입력은 유지됩니다.", 503)
                                    remaining = remaining[written:]
                                checksum.update(chunk)
                        await run_in_threadpool(write_chunk)
                    if size != declared_size:
                        raise ProjectError("upload_size", "파일 전송이 완료되지 않았습니다.", 409)
                    def flush_part() -> None:
                        with upload_publication(engine.storage, permission):
                            handle.flush()
                            os.fsync(handle.fileno())
                    await run_in_threadpool(flush_part)
                upload_guard(request)
                new_digest = checksum.hexdigest()
                if record["sha256"] is not None and record["sha256"] != new_digest:
                    raise ProjectError("idempotency_conflict", "같은 업로드에 다른 파일을 보낼 수 없습니다.", 409)
                def publish_content() -> None:
                    with upload_publication(engine.storage, permission):
                        os.replace(part, uploads.content(upload_id))
                        record["sha256"] = new_digest
                        record["state"] = "uploaded"
                        uploads.write(record, permission=permission)
                await run_in_threadpool(publish_content)
                return uploads.view(record)
            finally:
                part.unlink(missing_ok=True)

    @router.post(prefix + "/uploads/{upload_id}/complete")
    def complete(project_id: str, upload_id: str, payload: CompleteAssetUpload, request: Request) -> MediaMutationResult:
        engine = engine_for(request, project_id, write=True)
        permission = authorizer(request, project_id)
        uploads = UploadStore(engine.storage)
        original = uploads.read(upload_id)
        if original["result"] is not None:
            start = StartAssetUpload.model_validate(original["input"])
            if payload.request_id != start.request_id or request.headers["idempotency-key"] != original["key"]:
                raise ProjectError("idempotency_conflict", "업로드 요청 식별자가 다릅니다.", 409)
            if payload.expected_sha256 is not None and payload.expected_sha256 != original["sha256"]:
                raise ProjectError("upload_hash", "업로드 내용 해시가 다릅니다.", 409)
            return MediaMutationResult.model_validate(original["result"])
        response = finish_upload(engine, uploads, upload_id, request_id=payload.request_id,
                                 key=request.headers["idempotency-key"], expected_sha256=payload.expected_sha256,
                                 permission=permission)
        if response.saved and not response.committed:
            schedule(engine)
        if thumbnails is not None:
            # Uploads and replacements queue their thumbnails; the response does not wait. The
            # service skips media that is not one of the four image formats.
            thumbnails.enqueue(engine, project_id, response.asset_id)
        return response

    @router.delete(prefix + "/uploads/{upload_id}", status_code=204)
    def cancel(project_id: str, upload_id: str, request: Request) -> Response:
        upload_guard(request)
        permission = upload_authorizer(request, project_id) if upload_authorizer is not None else None
        engine = engine_for(request, project_id)
        uploads = UploadStore(engine.storage)
        record = uploads.read(upload_id)
        if request.headers["idempotency-key"] != record["key"]:
            raise ProjectError("idempotency_conflict", "업로드 요청 식별자가 다릅니다.", 409)
        if record["input"]["asset_id"] in engine._index().resources:
            raise ProjectError("upload_complete", "이미 저장된 미디어는 업로드 취소로 삭제할 수 없습니다.", 409)
        uploads.cancel(upload_id, permission=permission)
        return Response(status_code=204)

    @router.get(prefix + "/{asset_id}")
    def read_asset(project_id: str, asset_id: str, request: Request) -> AssetView:
        engine = engine_for(request, project_id)
        return asset_view(engine, project_id, asset_id)

    @router.patch(prefix + "/{asset_id}/description")
    def edit_description(project_id: str, asset_id: str, payload: EditAssetDescription, request: Request) -> MediaMutationResult:
        from gdp.workspace_api import ApplyChangesInput, changes
        result = apply(request, project_id, ApplyChangesInput(change_set=changes(
            payload.request_id, "미디어 사용자 설명 수정", [{
                "op": "update_asset_description", "asset_id": asset_id,
                "expected_digest": payload.expected_digest, "description": payload.description,
                "tags": payload.tags, "source_capture_id": payload.source_capture_id,
            }],
        )))
        return media_result(result, asset_id)

    @router.get(prefix + "/{asset_id}/thumbnail",
                responses={404: {"model": ThumbnailUnavailableResponse}})
    @router.head(prefix + "/{asset_id}/thumbnail")
    def thumbnail(project_id: str, asset_id: str, request: Request, w: int) -> Response:
        """A server-made image thumbnail (ADR 0117 section 4); authorized like ``content``."""
        content_guard(request)
        engine = engine_for(request, project_id, content=True)
        if w not in WIDTHS:
            raise ProjectError("invalid_width", "미리보기 폭은 320·640·1280 중 하나여야 합니다.", 422)
        try:
            if thumbnails is None:
                raise ThumbnailUnavailable("generator_unavailable")
            made = thumbnails.get(engine, project_id, asset_id, w)
        except ThumbnailUnavailable as error:
            reason = api_reason(error.reason)
            raise ProjectError("thumbnail_unavailable", THUMBNAIL_MESSAGES[reason], 404,
                               details={"reason": reason}) from error
        except ThumbnailPending:
            return JSONResponse({"detail": {"code": "thumbnail_pending",
                                            "message": "미리보기를 만드는 중입니다. 잠시 뒤 다시 시도해 주세요."}},
                                status_code=503, headers={"Retry-After": "2", "Cache-Control": "no-store"})
        allow_private_thumbnail_cache(request)
        headers = {
            "ETag": made.etag, "Cache-Control": THUMBNAIL_CACHE_CONTROL,
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'",
            "X-Thumbnail-Width": str(made.width), "X-Thumbnail-Height": str(made.height),
            "X-Thumbnail-Animated": "1" if made.animated else "0",
        }
        matches = {tag.strip() for tag in request.headers.get("if-none-match", "").split(",")}
        if made.etag in matches or "*" in matches:
            return Response(status_code=304, headers=headers)
        headers["Content-Length"] = str(len(made.data))
        if request.method == "HEAD":
            return Response(status_code=200, headers=headers, media_type=made.media_type)
        return Response(made.data, headers=headers, media_type=made.media_type)

    @router.get(prefix + "/{asset_id}/content")
    @router.head(prefix + "/{asset_id}/content")
    def content(project_id: str, asset_id: str, request: Request, download: bool = False) -> Response:
        content_guard(request)
        engine = engine_for(request, project_id, content=True)
        with engine.storage.read_batch():
            asset = Asset.model_validate(engine._index().get(asset_id, "asset").raw)
            try:
                descriptor, prefix_bytes = open_blob(engine, asset)
            except FileNotFoundError as error:
                raise ProjectError("attachment_missing", "미디어 파일이 없습니다.", 404) from error
        size = asset.blob.size_bytes
        etag = '"' + asset.blob.sha256 + '"'
        range_header = request.headers.get("range")
        if request.headers.get("if-range") not in {None, etag}:
            range_header = None
        try:
            start, end, partial = byte_range(range_header, size)
        except ProjectError:
            os.close(descriptor)
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"})
        kind, mime, _ = detected_media(prefix_bytes)
        inline = not download and kind != "file" and asset.kind == kind and asset.blob.mime_type == mime
        if not inline:
            mime = "application/octet-stream"
        headers = {
            "Accept-Ranges": "bytes", "Content-Length": str(end - start + 1 if size else 0),
            "ETag": etag, "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Content-Disposition": ("inline" if inline else "attachment") + "; filename*=UTF-8''" + quote(asset.original_filename or asset.title, safe=""),
        }
        if partial:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        if request.method == "HEAD":
            os.close(descriptor)
            return Response(status_code=206 if partial else 200, headers=headers, media_type=mime)

        closed = False

        def close() -> None:
            nonlocal closed
            if not closed:
                closed = True
                os.close(descriptor)

        def chunks() -> Iterator[bytes]:
            try:
                os.lseek(descriptor, start, os.SEEK_SET)
                remaining = end - start + 1 if size else 0
                while remaining:
                    chunk = os.read(descriptor, min(256 * 1024, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk
            finally:
                close()

        return StreamingResponse(chunks(), status_code=206 if partial else 200,
                                 headers=headers, media_type=mime,
                                 background=BackgroundTask(close))

