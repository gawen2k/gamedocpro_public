"""Markdown file uploads through MCP with one-time upload tickets (ADR 0125).

MCP JSON-RPC requests are capped at 256 KiB and having an AI re-emit a 100 KB Markdown file
inside tool arguments is slow and risks transcription errors. Instead, mirroring ADR 0118:

1. ``start_document_upload`` declares the file (filename, size_bytes, sha256) and returns a
   one-time ``PUT`` ticket expiring in 15 minutes.
2. The client streams the raw UTF-8 Markdown bytes via HTTP ``PUT`` directly from disk.
3. ``complete_document_upload`` splits the uploaded Markdown by heading level (optional),
   validates it (or runs ``dry_run`` without saving) and creates a new document or replaces
   an existing document through the common Mutation Engine (saved, not committed).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from fastapi import Request
from pydantic import Field, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from gdp import document_edit_mutation
from gdp.contracts import Digest, Id, StrictModel, canonical_json, json_digest, require_prefix
from gdp.document_aliases import MAX_ALIASES, resolve_document_target
from gdp.document_import_source import MAX_DOCUMENT_BYTES
from gdp.markdown_outline import markdown_headings
from gdp.markdown_split import split_markdown_by_heading
from gdp.mutation import MutationEngine
from gdp.planning_documents import (
    MAX_NEW_BLOCKS,
    ExpectedServer,
    Module,
    RequestKey,
    Summary,
    Tags,
    Title,
    _link,
    _output,
    _scoped,
)
from gdp.planning_media import LIMITER, TICKET_SECONDS, Filename, Sha256
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.storage import WorkspaceStorage

Json = dict[str, Any]
UPLOAD_PATH = "/api/v1/projects/{project_id}/mcp-document-uploads/{upload_id}"
_DOC_UPLOAD_ID = re.compile(r"^docup_[a-f0-9]{32}$")
Alias = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^\S(?:[^\r\n]*\S)?$")]
Aliases = Annotated[list[Alias], Field(max_length=MAX_ALIASES)]
SplitLevel = Annotated[int, Field(ge=1, le=6)]


def _unique_aliases(aliases: list[str] | None) -> None:
    if aliases is not None and len(set(aliases)) != len(aliases):
        raise ValueError("duplicate alias")


class StartDocumentUploadTool(StrictModel):
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    filename: Filename = Field(description="원래 Markdown 파일 이름입니다(경로 없이). 예: skill-guide.md")
    size_bytes: Annotated[int, Field(ge=1, le=MAX_DOCUMENT_BYTES)] = Field(
        description="파일 크기(바이트)입니다. UTF-8 텍스트 최대 8 MiB까지입니다.")
    sha256: Sha256

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.filename in {".", ".."}:
            raise ValueError("invalid filename")
        return self


class CompleteDocumentUploadTool(StrictModel):
    project_id: Id
    request_key: RequestKey
    expected_server: ExpectedServer | None = None
    upload_id: Annotated[str, Field(pattern=r"^docup_[a-f0-9]{32}$")] = Field(
        description="start_document_upload가 준 upload_id입니다.")
    mode: Literal["create", "replace"] = Field(
        default="create",
        description="create(기본): 새 문서를 만듭니다. replace: 기존 문서(document_id 또는 document_alias)의 본문을 교체합니다.")
    dry_run: bool = Field(
        default=False,
        description="true면 저장하지 않고 블록 자동 분할 결과와 Markdown 검증 오류 전체를 돌려줍니다. 업로드 티켓을 소비하지 않습니다.")
    split_heading_level: SplitLevel | None = Field(
        default=2,
        description="이 단계 이하 최상위 제목(기본 2 = H1·H2)마다 블록을 자동으로 나눕니다. null이면 문서 전체를 블록 하나로 둡니다.")
    strict: bool = Field(
        default=True,
        description="true(기본): 표준 편집기 Markdown만 허용합니다. false: 지시문(:::·{{gd-)과 닫히지 않은 코드 펜스만 막고 "
                    "<ID>·[x, z]·체크 목록·각주 등 일반 Markdown을 원문 글자 그대로 저장합니다.")
    # Create fields (and optional metadata updates in replace mode)
    title: Title | None = Field(default=None, description="문서 제목입니다. mode가 create일 때 필수입니다.")
    module: Module | None = Field(default=None, description="문서 모듈입니다. create 기본값은 general입니다.")
    status: Literal["idea", "draft", "review", "approved", "archived"] | None = Field(
        default=None, description="문서 상태입니다. create는 idea·draft·review만 허용하며 기본값은 draft입니다.")
    summary: Summary | None = None
    tags: Tags | None = None
    aliases: Aliases | None = Field(
        default=None, description="문서를 짧은 고정 이름으로 찾을 별칭 목록입니다(최대 20개, 중복 없음).")
    # Replace target fields
    document_id: Id | None = Field(default=None, description="mode가 replace일 때 교체할 기존 문서의 고정 ID입니다.")
    document_alias: Alias | None = Field(default=None, description="mode가 replace일 때 교체할 기존 문서의 별칭입니다.")
    expected_digest: Digest | None = Field(
        default=None, description="mode가 replace일 때 필수. read_source·get_document_outline·read_section의 문서 digest입니다.")

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.tags is not None and len(set(self.tags)) != len(self.tags):
            raise ValueError("duplicate tag")
        _unique_aliases(self.aliases)
        if self.document_id is not None:
            require_prefix(self.document_id, "doc")
        if self.mode == "create":
            if self.title is None:
                raise ValueError("title is required when mode is create")
            if self.status is not None and self.status not in {"idea", "draft", "review"}:
                raise ValueError("create status must be idea, draft or review")
            if self.document_id is not None or self.document_alias is not None or self.expected_digest is not None:
                raise ValueError("document_id, document_alias and expected_digest are only for replace mode")
        else:
            if (self.document_id is None) == (self.document_alias is None):
                raise ValueError("replace mode requires exactly one of document_id or document_alias")
            if self.expected_digest is None and not self.dry_run:
                raise ValueError("expected_digest is required when mode is replace")
        return self


def _token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _ticket(origin: str, project_id: str, upload_id: str, token: str, expires_at: str) -> Json:
    return {
        "method": "PUT",
        "url": origin + UPLOAD_PATH.format(project_id=project_id, upload_id=upload_id),
        "upload_token": token,
        "expires_at": expires_at,
        "headers": {"Authorization": f"Bearer {token}", "Content-Type": "application/octet-stream"},
    }


class DocumentUploadStore:
    """File-backed state store for MCP Markdown document uploads under ``storage.state/document-uploads``."""

    def __init__(self, storage: WorkspaceStorage) -> None:
        self.storage = storage
        self.root = storage.state / "document-uploads"

    def folder(self, upload_id: str) -> Path:
        if not _DOC_UPLOAD_ID.fullmatch(upload_id):
            raise ProjectError("upload_missing", "문서 업로드를 찾을 수 없습니다.", 404)
        return safe_path(self.root / upload_id)

    def content(self, upload_id: str) -> Path:
        return safe_path(self.folder(upload_id) / "content.md")

    def read(self, upload_id: str) -> dict[str, Any]:
        path = safe_path(self.folder(upload_id) / "upload.json")
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "rb") as handle:
                record: dict[str, Any] = json.load(handle)
            if record.get("upload_id") != upload_id:
                raise ValueError("invalid upload identity")
            return record
        except FileNotFoundError as error:
            raise ProjectError("upload_missing", "문서 업로드를 찾을 수 없습니다.", 404) from error
        except (ValueError, TypeError, KeyError) as error:
            raise ProjectError("upload_invalid", "문서 업로드 상태를 확인해 주세요.", 409) from error

    def write(self, record: dict[str, Any]) -> None:
        folder = self.folder(str(record["upload_id"]))
        private_directory(folder)
        descriptor, name = tempfile.mkstemp(prefix="docup-", dir=folder)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(canonical_json(record))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, folder / "upload.json")
        finally:
            temporary.unlink(missing_ok=True)


def _upload_id_for_key(scoped: str) -> str:
    return "docup_" + json_digest({"docup": scoped})[:32]


def start(
    engine: MutationEngine,
    payload: StartDocumentUploadTool,
    authorize: Callable[[], None],
    *,
    origin: str,
    key_scope: str,
    connection: str,
) -> Json:
    """Declare a Markdown file upload and return a one-time PUT ticket."""
    scoped, request_id = _scoped(key_scope, payload.project_id, "start_document_upload", payload.request_key)
    authorize()
    upload_id = _upload_id_for_key(scoped)
    store = DocumentUploadStore(engine.storage)
    token: str | None = None
    expires_at: str | None = None
    with engine.storage.locked():
        authorize()
        try:
            record = store.read(upload_id)
        except ProjectError as error:
            if error.code != "upload_missing":
                raise
            record = {
                "upload_id": upload_id,
                "request_id": request_id,
                "key": scoped,
                "state": "started",
                "cancelled": False,
                "input": {
                    "filename": payload.filename,
                    "size_bytes": payload.size_bytes,
                    "sha256": payload.sha256,
                },
                "mcp": {
                    "connection": connection,
                    "sha256": payload.sha256,
                    "token_sha256": None,
                    "used_token_sha256": None,
                    "expires_at": None,
                    "complete_key": None,
                    "complete_fingerprint": None,
                    "result": None,
                },
            }
        else:
            existing_input = record.get("input", {})
            mcp = record.get("mcp", {})
            if (
                mcp.get("connection") != connection
                or existing_input.get("filename") != payload.filename
                or existing_input.get("size_bytes") != payload.size_bytes
                or existing_input.get("sha256") != payload.sha256
            ):
                raise ProjectError("idempotency_conflict", "같은 request_key에 다른 문서 업로드입니다.", 409)
        if record["state"] == "started" and not record.get("cancelled"):
            LIMITER.admit(connection, upload_id, payload.size_bytes)
            token = secrets.token_urlsafe(32)
            expires_at = (_now() + timedelta(seconds=TICKET_SECONDS)).isoformat()
            record["mcp"] = {
                **record["mcp"],
                "token_sha256": _token_digest(token),
                "expires_at": expires_at,
            }
            store.write(record)

    result: Json = {
        "project_id": payload.project_id,
        "upload_id": upload_id,
        "state": record["state"],
        "filename": payload.filename,
        "size_bytes": payload.size_bytes,
        "sha256": payload.sha256,
        "max_bytes": MAX_DOCUMENT_BYTES,
        "upload": None,
    }
    if token is not None and expires_at is not None:
        result["upload"] = _ticket(
            origin,
            payload.project_id,
            upload_id,
            token,
            expires_at,
        )
    return result


def check_ticket(record: dict[str, Any], token: str, *, connection_alive: Callable[[str], bool]) -> dict[str, Any]:
    mcp = record.get("mcp")
    digest = _token_digest(token)
    if not isinstance(mcp, dict) or not any(
        stored and hmac.compare_digest(str(stored), digest)
        for stored in (mcp.get("token_sha256"), mcp.get("used_token_sha256"))
    ):
        raise ProjectError("upload_ticket_invalid", "업로드 티켓을 확인해 주세요.", 401)
    if record.get("cancelled") or record["state"] != "started" or not mcp.get("token_sha256"):
        raise ProjectError("upload_ticket_used", "이미 쓰였거나 취소된 업로드 티켓입니다.", 409)
    if datetime.fromisoformat(str(mcp["expires_at"])) <= _now():
        raise ProjectError("upload_expired", "업로드 티켓이 만료됐습니다. start_document_upload로 새로 시작해 주세요.", 410)
    if not connection_alive(str(mcp["connection"])):
        raise ProjectError("authorization_changed", "업로드를 시작한 연결이 철회되었습니다.", 403)
    return mcp


async def receive(
    request: Request,
    engine: MutationEngine,
    upload_id: str,
    token: str,
    *,
    connection_alive: Callable[[str], bool],
) -> JSONResponse:
    """Stream the UTF-8 Markdown bytes of one ticketed document upload."""
    if request.headers.get("content-type", "").split(";", 1)[0].strip() != "application/octet-stream":
        raise ProjectError("invalid_request", "Content-Type은 application/octet-stream이어야 합니다.", 415)
    store = DocumentUploadStore(engine.storage)

    def load_and_check() -> tuple[dict[str, Any], dict[str, Any]]:
        record = store.read(upload_id)
        mcp = check_ticket(record, token, connection_alive=connection_alive)
        return record, mcp

    record, mcp = await run_in_threadpool(load_and_check)
    declared = int(record["input"]["size_bytes"])
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or len(length) > 20 or int(length) != declared):
        raise ProjectError("upload_size", "보내는 크기가 선언한 크기와 다릅니다.", 413)

    part = safe_path(store.folder(upload_id) / "content.part")

    def open_part() -> int:
        private_directory(store.folder(upload_id))
        part.unlink(missing_ok=True)
        return os.open(part, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)

    descriptor = await run_in_threadpool(open_part)
    checksum = hashlib.sha256()
    size = 0
    collected = bytearray()
    try:
        with os.fdopen(descriptor, "wb", buffering=0) as handle:
            async for chunk in request.stream():
                size += len(chunk)
                if size > declared:
                    raise ProjectError("upload_size", "보내는 크기가 선언한 크기보다 큽니다.", 413)
                if b"\x00" in chunk:
                    raise ProjectError("invalid_utf8", "문서 파일에 NUL 바이트가 포함되어 있습니다. UTF-8 Markdown만 올릴 수 있습니다.", 422)
                checksum.update(chunk)
                collected.extend(chunk)

                def write_chunk(data: bytes = chunk) -> None:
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
            try:
                bytes(collected).decode("utf-8")
            except UnicodeError as error:
                raise ProjectError("invalid_utf8", "UTF-8로 인코딩된 Markdown 파일만 올릴 수 있습니다.", 422) from error

            def flush() -> None:
                os.fsync(handle.fileno())

            await run_in_threadpool(flush)

        def publish() -> None:
            with engine.storage.locked():
                current = store.read(upload_id)
                check_ticket(current, token, connection_alive=connection_alive)
                os.replace(part, store.content(upload_id))
                current["state"] = "uploaded"
                current["sha256"] = checksum.hexdigest()
                current["mcp"] = {
                    **current["mcp"],
                    "token_sha256": None,
                    "used_token_sha256": current["mcp"].get("token_sha256"),
                }
                store.write(current)

        await run_in_threadpool(publish)
    finally:
        part.unlink(missing_ok=True)

    LIMITER.close(str(mcp["connection"]), upload_id)
    return JSONResponse(
        {"upload_id": upload_id, "state": "uploaded", "size_bytes": size, "sha256": mcp["sha256"]},
        headers={"Cache-Control": "no-store"},
    )


def _dry_run_report(
    payload: CompleteDocumentUploadTool,
    chunks: list[str],
    *,
    document_id: str | None = None,
) -> Json:
    issues: list[Json] = []
    headings: list[Json] = []
    blocks_preview: list[Json] = []
    for block_index, chunk in enumerate(chunks):
        found = document_edit_mutation.body_issues_list(chunk, strict=payload.strict, limit=50 - len(issues))
        for item in found:
            issues.append({"block_index": block_index, **item})
        for h in markdown_headings(chunk.encode("utf-8")):
            headings.append({"block_index": block_index, "level": h.level, "text": h.text, "line": h.line})
        blocks_preview.append({"block_index": block_index, "chars": len(chunk), "issue_count": len(found)})
        if len(issues) >= 50:
            break
    return {
        "project_id": payload.project_id,
        "upload_id": payload.upload_id,
        "mode": payload.mode,
        "document_id": document_id,
        "dry_run": True,
        "saved": False,
        "committed": False,
        "synced": False,
        "valid": not issues,
        "strict": payload.strict,
        "split_heading_level": payload.split_heading_level,
        "block_count": len(chunks),
        "headings": headings[:100],
        "blocks_preview": blocks_preview,
        "issues": issues,
        "replayed": False,
    }


def complete(
    engine: MutationEngine,
    payload: CompleteDocumentUploadTool,
    authorize: Callable[[], None],
    *,
    origin: str,
    key_scope: str,
    connection: str,
    after_save: Callable[[MutationEngine, bool], None] | None = None,
) -> Json:
    """Create or replace a document from an uploaded Markdown file, or validate it with ``dry_run``."""
    scoped, request_id = _scoped(key_scope, payload.project_id, "complete_document_upload", payload.request_key)
    authorize()
    store = DocumentUploadStore(engine.storage)
    record = store.read(payload.upload_id)
    mcp = record.get("mcp")
    if not isinstance(mcp, dict) or mcp.get("connection") != connection:
        raise ProjectError("upload_missing", "이 연결이 시작한 문서 업로드를 찾을 수 없습니다.", 404)
    if record.get("cancelled"):
        raise ProjectError("upload_cancelled", "취소한 문서 업로드입니다.", 409)

    complete_fingerprint = json_digest(payload.model_dump(mode="json", exclude={"expected_server"}))
    if not payload.dry_run and mcp.get("result") is not None:
        if mcp.get("complete_key") != scoped:
            raise ProjectError("upload_complete", "이미 다른 요청으로 완료한 문서 업로드입니다.", 409)
        if mcp.get("complete_fingerprint") != complete_fingerprint:
            raise ProjectError("idempotency_conflict", "같은 request_key에 다른 완료 요청입니다.", 409)
        previous = dict(mcp["result"])
        previous["replayed"] = True
        return previous

    if record["state"] not in {"uploaded", "complete"}:
        raise ProjectError("attachment_incomplete", "파일을 업로드 주소로 먼저 PUT 전송해 주세요.", 409)

    content_path = store.content(payload.upload_id)
    try:
        raw_bytes = content_path.read_bytes()
    except FileNotFoundError as error:
        raise ProjectError("attachment_incomplete", "업로드된 파일 내용을 찾을 수 없습니다.", 409) from error
    if hashlib.sha256(raw_bytes).hexdigest() != mcp["sha256"]:
        raise ProjectError("upload_hash", "저장된 업로드 파일의 SHA-256이 선언과 다릅니다.", 409)
    try:
        markdown_text = raw_bytes.decode("utf-8")
    except UnicodeError as error:
        raise ProjectError("invalid_utf8", "UTF-8로 인코딩된 Markdown 파일만 처리할 수 있습니다.", 422) from error

    chunks = split_markdown_by_heading(
        markdown_text, max_level=payload.split_heading_level, max_blocks=MAX_NEW_BLOCKS
    )

    resolved_doc_id: str | None = None
    if payload.mode == "replace":
        with engine.storage.read_batch():
            index = engine._index()
            resolved_doc_id = resolve_document_target(
                index, document_id=payload.document_id, document_alias=payload.document_alias
            )
            if payload.expected_digest is not None:
                current_doc = index.documents[resolved_doc_id]
                if current_doc.digest != payload.expected_digest:
                    raise ProjectError(
                        "stale_digest", "읽은 원본이 변경되었습니다. 최신 내용을 읽고 다시 시도해 주세요.", 412
                    )

    if payload.dry_run:
        return _dry_run_report(payload, chunks, document_id=resolved_doc_id)

    if payload.mode == "create":
        assert payload.title is not None
        kinds = ["doc"] + ["blk"] * len(chunks)
        ids = engine.issue_ids(kinds, idempotency_key=scoped + ":ids:" + str(len(kinds)))
        document_id = ids[0]
        receipt, source = document_edit_mutation.create_document(
            engine,
            {
                "request_id": request_id,
                "summary": "파일 업로드 문서 생성",
                "strict": payload.strict,
                "metadata": {
                    "format_version": 1,
                    "id": document_id,
                    "title": payload.title,
                    "module": payload.module or "general",
                    "status": payload.status or "draft",
                    "summary": payload.summary or "",
                    "tags": list(payload.tags or []),
                    "aliases": list(payload.aliases or []),
                    "related_ids": [],
                },
                "blocks": [
                    {"id": block_id, "kind": "gd-block", "body": body, "attrs": {}}
                    for block_id, body in zip(ids[1:], chunks, strict=True)
                ],
            },
            idempotency_key=scoped,
            authorize=authorize,
        )
        output = _output(engine, payload.project_id, document_id, receipt, source, origin=origin)
        output.update(upload_id=payload.upload_id, mode="create", block_count=len(chunks))
    else:
        assert resolved_doc_id is not None and payload.expected_digest is not None
        with engine.storage.read_batch():
            index = engine._index()
            existing = index.documents[resolved_doc_id]
            if existing.digest != payload.expected_digest:
                raise ProjectError(
                    "stale_digest", "읽은 원본이 변경되었습니다. 최신 내용을 읽고 다시 시도해 주세요.", 412
                )
            identified = [block for block in existing.blocks if block.id is not None]
            for block in identified:
                if block.kind in {"gd-media", "gd-sheet"}:
                    raise ProjectError(
                        "non_text_block",
                        "기존 문서에 미디어·시트 삽입 블록이 있어 파일 전체 교체를 할 수 없습니다.",
                        409,
                        details={"block_id": block.id},
                    )
                if block.kind != "gd-block" or not block.editable:
                    raise ProjectError(
                        "readonly_block",
                        "기존 문서에 읽기 전용 블록이 있어 파일 전체 교체를 할 수 없습니다.",
                        409,
                        details={"block_id": block.id},
                    )

        operations: list[dict[str, object]] = []
        metadata_patch: dict[str, object] = {}
        for field in ("title", "summary", "tags", "aliases", "status", "module"):
            value = getattr(payload, field)
            if value is not None:
                metadata_patch[field] = list(value) if isinstance(value, list) else value
        if metadata_patch:
            operations.append({"op": "update_metadata", "patch": metadata_patch})

        if identified:
            first_id = identified[0].id
            assert first_id is not None
            operations.append({
                "op": "replace_block",
                "block_id": first_id,
                "body": chunks[0],
                "strict": payload.strict,
            })
            extra_count = len(chunks) - 1
            extra_ids = (
                engine.issue_ids(["blk"] * extra_count, idempotency_key=scoped + ":ids:" + str(extra_count))
                if extra_count
                else []
            )
            if extra_ids:
                operations.append({
                    "op": "insert_blocks",
                    "after_block_id": first_id,
                    "strict": payload.strict,
                    "blocks": [
                        {"id": block_id, "body": body}
                        for block_id, body in zip(extra_ids, chunks[1:], strict=True)
                    ],
                })
            for old_block in identified[1:]:
                assert old_block.id is not None
                operations.append({"op": "delete_block", "block_id": old_block.id})
        else:
            new_ids = engine.issue_ids(["blk"] * len(chunks), idempotency_key=scoped + ":ids:" + str(len(chunks)))
            operations.append({
                "op": "insert_blocks",
                "after_block_id": None,
                "strict": payload.strict,
                "blocks": [
                    {"id": block_id, "body": body}
                    for block_id, body in zip(new_ids, chunks, strict=True)
                ],
            })

        receipt, source = document_edit_mutation.edit_document(
            engine,
            payload.project_id,
            {
                "request_id": request_id,
                "summary": "파일 업로드 문서 교체",
                "document_id": resolved_doc_id,
                "expected_digest": payload.expected_digest,
                "operations": operations,
            },
            idempotency_key=scoped,
            authorize=authorize,
        )
        output = _output(engine, payload.project_id, resolved_doc_id, receipt, source, origin=origin)
        output.update(
            upload_id=payload.upload_id,
            mode="replace",
            previous_digest=payload.expected_digest,
            block_count=len(chunks),
            link=_link(origin, payload.project_id, resolved_doc_id),
        )

    with engine.storage.locked():
        current = store.read(payload.upload_id)
        current["state"] = "complete"
        current["mcp"] = {
            **current["mcp"],
            "complete_key": scoped,
            "complete_fingerprint": complete_fingerprint,
            "result": output,
        }
        store.write(current)

    LIMITER.close(connection, payload.upload_id)
    if after_save is not None and not output.get("replayed"):
        after_save(engine, bool(output["saved"]) and not output["committed"])
    return output
