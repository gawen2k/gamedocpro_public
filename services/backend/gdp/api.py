"""Local M0 validation API: fixed examples and stateless codec calculations only."""

from __future__ import annotations

import asyncio
import dataclasses
import hmac
import os
import platform
import re
import secrets
import sqlite3
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import Response

from gdp.agent_guidance import AGENT_GUIDANCE_PATH, AgentGuidance, request_origin, web_guidance
from gdp.codec import RevisionConflict, parse_document, replace_block
from gdp.i18n import LanguageMiddleware
from gdp.planning_api import LOCAL_MCP_PATH
from gdp.project_api import project_router
from gdp.project_config import ProjectError, ProjectSettings
from gdp.static_cache import response_cache_control

ROOT = Path(__file__).resolve().parents[3]
ALLOWED_ORIGINS = {
    f"http://{host}:{port}" for host in ("127.0.0.1", "localhost") for port in (5173, 8765)
}


class ParseInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str = Field(max_length=512_000)


class ReplaceInput(ParseInput):
    block_id: str = Field(min_length=1, max_length=128)
    expected_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    body: str = Field(max_length=256_000)


def document_payload(source: bytes) -> dict[str, object]:
    parsed = parse_document(source)
    return {
        "source": source.decode("utf-8"),
        "digest": parsed.digest,
        "metadata": parsed.metadata,
        "diagnostics": list(parsed.diagnostics),
        "blocks": [dataclasses.asdict(block) for block in parsed.blocks],
    }


PAGE_PATHS = frozenset({"/", "/main", "/settings", "/mcp-guide", "/projects/new", "/lab"})
# Match the project pages handled by the web router. Old conversation links
# still land on the project (ADR 0111).
PROJECT_PAGE_PATH = re.compile(
    r"/p/proj_[a-f0-9]{32}"
    r"(?:"
    r"/docs(?:/doc_[A-Za-z0-9][A-Za-z0-9_-]*)?"
    r"|/sheets(?:/sheet_[A-Za-z0-9][A-Za-z0-9_-]*)?"
    r"|/assets(?:/asset_[A-Za-z0-9][A-Za-z0-9_-]*)?"
    r"|/views/view_[A-Za-z0-9][A-Za-z0-9_-]*"
    r"|/changes|/history"
    r"|/conversations/conv_[A-Za-z0-9][A-Za-z0-9_-]*"
    r")?/?"
)


def is_page_navigation(request: Request) -> bool:
    """Permit an external link to a screen, never an embedded/API request."""
    return (
        request.method in {"GET", "HEAD"}
        and (
            request.url.path in PAGE_PATHS
            or PROJECT_PAGE_PATH.fullmatch(request.url.path) is not None
        )
        and request.headers.get("sec-fetch-mode") == "navigate"
        and request.headers.get("sec-fetch-dest") == "document"
    )


def create_app(
    *,
    project_settings: ProjectSettings | None = None,
    allow_page_navigation: bool = False,
    include_api_docs: bool = True,
) -> FastAPI:
    project_settings = (
        project_settings if project_settings is not None else ProjectSettings.from_env()
    )
    project_settings.validate()
    app = FastAPI(
        title="GameDocPro workspace",
        version="0.1.0a0",
        docs_url="/docs" if include_api_docs else None,
        redoc_url="/redoc" if include_api_docs else None,
        openapi_url="/openapi.json" if include_api_docs else None,
    )
    hosts = ["localhost", "127.0.0.1"]
    session_token = secrets.token_urlsafe(32)

    @app.exception_handler(ProjectError)
    async def project_error(request: Request, error: ProjectError) -> JSONResponse:
        detail: dict[str, object] = {"code": error.code, "message": error.message}
        if error.details is not None:
            # Structured facts a screen can act on, e.g. linked_files_required paths.
            detail["details"] = error.details
        return JSONResponse(
            {"detail": detail},
            status_code=error.status,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: RequestValidationError) -> Response:
        if request.url.path.startswith("/api/v1"):
            return JSONResponse(
                {"detail": {"code": "invalid_request", "message": "입력값을 확인해 주세요."}},
                status_code=422,
            )
        return await request_validation_exception_handler(request, error)

    @app.exception_handler(sqlite3.Error)
    @app.exception_handler(OSError)
    async def database_error(request: Request, error: sqlite3.Error) -> JSONResponse:
        return JSONResponse(
            {"detail": {"code": "storage_unavailable", "message": "잠시 후 다시 시도해 주세요."}},
            status_code=503,
        )

    @app.middleware("http")
    async def origin_guard(request: Request, call_next: RequestResponseEndpoint) -> Response:
        origin = request.headers.get("origin")
        cross_site_blocked = request.headers.get("sec-fetch-site") == "cross-site" and not (
            allow_page_navigation and is_page_navigation(request)
        )
        is_project = request.url.path.startswith("/api/v1")
        if (
            request.url.hostname not in hosts
            or (origin is not None and origin not in ALLOWED_ORIGINS)
            or cross_site_blocked
        ):
            return JSONResponse({"detail": "Origin is not allowed"}, status_code=403)
        import_source = request.method == "POST" and re.fullmatch(
            r"/api/v1/projects/[^/]+/(?:sheet-imports|document-imports)/sources", request.url.path) is not None
        restore_chunk = request.method == "PUT" and re.fullmatch(
            r"/api/v1/project-restores/[^/]+/chunks", request.url.path) is not None
        asset_chunk = request.method == "PUT" and re.fullmatch(
            r"/api/v1/(?:projects/[^/]+/(?:assets/uploads/[^/]+/content|mcp-uploads/upload_[a-f0-9]{32}"
            r"|mcp-document-uploads/docup_[a-f0-9]{32}))",
            request.url.path,
        ) is not None
        import_prepare = request.method == "POST" and re.fullmatch(
            r"/api/v1/projects/[^/]+/(?:sheet-imports|document-imports)", request.url.path) is not None
        # The exact binary route rejects closed queries before
        # reading, then enforces its kind-specific byte/deadline/length bounds.
        # Buffering here would precede those checks and duplicate up to 64MiB.
        if (is_project and request.method in {"POST", "PATCH", "PUT"}
                and not import_source and not restore_chunk and not asset_chunk):
            workspace_write = (
                re.fullmatch(
                    r"/api/v1/projects/[^/]+/(?:ids|documents|sheets|views|changes|git|assets)(?:/.*)?",
                    request.url.path,
                )
                is not None
            )
            planning_rpc = request.url.path == LOCAL_MCP_PATH
            limit = (16 * 1024 * 1024 if import_prepare else 2 * 1024 * 1024 if workspace_write
                     else 256 * 1024 if planning_rpc else 16_384)
            declared = request.headers.get("content-length") if import_prepare else None
            if declared is not None and (not declared.isascii() or not declared.isdecimal() or len(declared) > 20 or int(declared) > limit):
                return JSONResponse({"detail": {"code": "request_too_large", "message": "요청 크기를 확인해 주세요."}}, status_code=413)
            size = 0
            chunks = []
            try:
                async with asyncio.timeout(20 if import_prepare or planning_rpc else None):
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > limit:
                            return JSONResponse(
                                {"detail": {"code": "request_too_large", "message": "요청이 너무 큽니다."}},
                                status_code=413,
                            )
                        chunks.append(chunk)
            except TimeoutError:
                return JSONResponse({"detail": {"code": "request_too_large", "message": "요청 시간 한도를 넘었습니다."}}, status_code=413)
            if declared is not None and int(declared) != size:
                return JSONResponse({"detail": {"code": "invalid_request", "message": "요청 전송이 완료되지 않았습니다."}}, status_code=422)
            # Starlette BaseHTTPMiddleware replays the cached body to the router.
            request._body = b"".join(chunks)
        response = await call_next(request)
        response.headers["Cache-Control"] = response_cache_control(request, response)
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def require_session(x_gdp_session: Annotated[str | None, Header()] = None) -> None:
        if x_gdp_session is None or not hmac.compare_digest(
            x_gdp_session.encode("utf-8"), session_token.encode("ascii")
        ):
            raise HTTPException(401, "Local session required")

    @app.get("/api/m0/session")
    def session() -> dict[str, str]:
        return {"token": session_token}

    @app.get("/api/m0/example", dependencies=[Depends(require_session)])
    def example() -> dict[str, object]:
        asset_root = Path(os.environ.get("GDP_ASSET_ROOT", str(ROOT)))
        return document_payload((asset_root / "examples/documents/reference.md").read_bytes())

    @app.post("/api/m0/parse", dependencies=[Depends(require_session)])
    def parse(payload: ParseInput) -> dict[str, object]:
        try:
            return document_payload(payload.source.encode("utf-8"))
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.post("/api/m0/replace", dependencies=[Depends(require_session)])
    def replace(payload: ReplaceInput) -> dict[str, object]:
        try:
            result = replace_block(
                payload.source.encode("utf-8"),
                payload.block_id,
                payload.expected_digest,
                payload.body,
            )
            return document_payload(result)
        except RevisionConflict as error:
            raise HTTPException(412, str(error)) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error

    @app.get("/api/m0/diagnostics", dependencies=[Depends(require_session)])
    def diagnostics() -> dict[str, object]:
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute("CREATE VIRTUAL TABLE probe USING fts5(text)")
            fts5 = True
        except sqlite3.OperationalError:
            fts5 = False
        finally:
            connection.close()
        return {
            "phase": "M0",
            "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version,
            "fts5": fts5,
            "cli": {
                "provider": "codex_exec",
                "installed": None,
                "version": None,
                "scope": "internal_execution_disabled",
                "safe_to_run": False,
                "execution_blocked": True,
                "model_invoked": False,
            },
            "persistent_storage": False,
        }

    # Host rejection precedes the route-specific origin guard, preserving the
    # existing local API's 400 response for untrusted Host headers.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    app.add_middleware(LanguageMiddleware)  # outermost: English answers for `Accept-Language: en`

    @app.get(AGENT_GUIDANCE_PATH)
    def agent_guidance(request: Request) -> AgentGuidance:
        """Only the origin, MCP address and guidance text (docs/dev/planning-mcp.md)."""
        origin = request_origin(request)
        return web_guidance(origin, origin + LOCAL_MCP_PATH)

    app.include_router(project_router(project_settings, session_token))
    return app
