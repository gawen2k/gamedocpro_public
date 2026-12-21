"""Loopback planning tools (MCP and direct calls) and project-scoped local bearer tokens.

Both endpoints authenticate the same grants (persistent tokens, or the short-lived grant of one
local CLI assistant run) and call the tools through :class:`gdp.planning_gateway.ToolGateway`.
"""

from __future__ import annotations

import hmac
import ipaddress
import os
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Mapping
from contextlib import closing, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from gdp import planning_document_upload, planning_media
from gdp.contracts import StrictModel
from gdp.mutation import MutationEngine
from gdp.planning import Json
from gdp.planning_api import LOCAL_MCP_PATH, _rpc_error, dispatch_mcp
from gdp.planning_document_upload import UPLOAD_PATH as DOC_UPLOAD_PATH
from gdp.planning_gateway import (
    ScopeDeniedError,
    ToolGateway,
    ToolGrant,
    UnknownToolError,
    instructions,
    product_skills,
    tool_list,
)
from gdp.planning_media import UPLOAD_PATH
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.projects import ProjectStore

_BEARER = re.compile(r"(?i:Bearer) ([A-Za-z0-9_-]{43})")
_HOST = re.compile(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", re.IGNORECASE)
_MANAGEMENT = "/projects/{project_id}/planning/local/tokens"


class TokenInput(StrictModel):
    name: str = Field(min_length=1, max_length=128, pattern=r"\S")
    scope: Literal["read", "write"]
    allow_commit: bool = False


class TokenCommitUpdate(StrictModel):
    allow_commit: bool


LocalGrant = ToolGrant
DIRECT_PATH = "/api/v1/planning/local/tools"


def _now() -> str:
    return datetime.now(UTC).isoformat()


class LocalTokens:
    def __init__(self, state: Path) -> None:
        self.path = state / "planning-local" / "tokens.sqlite3"

    def _connect(self, *, create: bool = False) -> sqlite3.Connection:
        path = safe_path(self.path)
        if create:
            private_directory(path.parent)
            with suppress(FileExistsError):
                os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        if os.name != "nt" and path.stat().st_mode & 0o077:
            raise ProjectError("directory_permissions", "연결 토큰 상태의 접근 권한을 확인해 주세요.", 503)
        db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
        db.row_factory = sqlite3.Row
        if create:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS secret (id INTEGER PRIMARY KEY, key BLOB NOT NULL)")
                db.execute("INSERT OR IGNORE INTO secret VALUES (1, ?)", (secrets.token_bytes(32),))
                db.execute("CREATE TABLE IF NOT EXISTS tokens (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, "
                           "name TEXT NOT NULL, scope TEXT NOT NULL, digest TEXT UNIQUE NOT NULL, "
                           "created_at TEXT NOT NULL, last_used_at TEXT)")
                db.execute("CREATE TABLE IF NOT EXISTS token_commit (id TEXT PRIMARY KEY, "
                           "allow_commit INTEGER NOT NULL CHECK (allow_commit IN (0, 1)))")
        return db

    @staticmethod
    def _has_commit_table(db: sqlite3.Connection) -> bool:
        return db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'token_commit'"
        ).fetchone() is not None

    @staticmethod
    def _ensure_commit_table(db: sqlite3.Connection) -> None:
        db.execute("CREATE TABLE IF NOT EXISTS token_commit (id TEXT PRIMARY KEY, "
                   "allow_commit INTEGER NOT NULL CHECK (allow_commit IN (0, 1)))")

    @staticmethod
    def _secret(db: sqlite3.Connection) -> bytes:
        return bytes(db.execute("SELECT key FROM secret WHERE id = 1").fetchone()[0])

    @staticmethod
    def _digest(secret: bytes, token: str) -> str:
        return hmac.digest(secret, b"parkd-local-mcp:" + token.encode("ascii"), "sha256").hex()

    def create(self, project_id: str, payload: TokenInput) -> Json:
        if payload.allow_commit and payload.scope != "write":
            raise ProjectError("invalid_request", "Git 커밋 허용은 쓰기 범위 토큰에서만 설정할 수 있습니다.", 422)
        token = secrets.token_urlsafe(32)
        identifier = secrets.token_hex(16)
        stamp = _now()
        with closing(self._connect(create=True)) as db, db:
            self._ensure_commit_table(db)
            db.execute("INSERT INTO tokens VALUES (?, ?, ?, ?, ?, ?, NULL)",
                       (identifier, project_id, payload.name, payload.scope, self._digest(self._secret(db), token), stamp))
            if payload.allow_commit:
                db.execute("INSERT INTO token_commit VALUES (?, 1)", (identifier,))
        return {"id": identifier, "name": payload.name, "scope": payload.scope, "allow_commit": payload.allow_commit,
                "created_at": stamp, "last_used_at": None, "token": token}

    def list(self, project_id: str) -> list[Json]:
        if not safe_path(self.path).is_file():
            return []
        with closing(self._connect()) as db:
            if self._has_commit_table(db):
                rows = db.execute(
                    "SELECT t.id, t.name, t.scope, t.created_at, t.last_used_at, "
                    "COALESCE(c.allow_commit, 0) AS allow_commit "
                    "FROM tokens AS t LEFT JOIN token_commit AS c ON c.id = t.id "
                    "WHERE t.project_id = ? ORDER BY t.created_at",
                    (project_id,),
                )
                return [{
                    "id": row["id"], "name": row["name"], "scope": row["scope"],
                    "allow_commit": row["scope"] == "write" and bool(row["allow_commit"]),
                    "created_at": row["created_at"], "last_used_at": row["last_used_at"],
                } for row in rows]
            return [{**dict(row), "allow_commit": False} for row in db.execute(
                "SELECT id, name, scope, created_at, last_used_at FROM tokens WHERE project_id = ? ORDER BY created_at",
                (project_id,))]

    def set_commit(self, project_id: str, identifier: str, allow_commit: bool) -> Json:
        if not safe_path(self.path).is_file():
            raise ProjectError("token_missing", "연결 토큰을 찾을 수 없습니다.", 404)
        with closing(self._connect()) as db, db:
            self._ensure_commit_table(db)
            row = db.execute(
                "SELECT id, name, scope, created_at, last_used_at FROM tokens WHERE project_id = ? AND id = ?",
                (project_id, identifier),
            ).fetchone()
            if row is None:
                raise ProjectError("token_missing", "연결 토큰을 찾을 수 없습니다.", 404)
            if allow_commit and row["scope"] != "write":
                raise ProjectError("write_scope_required", "쓰기 범위 토큰에서만 Git 커밋을 허용할 수 있습니다.", 409)
            db.execute(
                "INSERT INTO token_commit VALUES (?, ?) "
                "ON CONFLICT(id) DO UPDATE SET allow_commit = excluded.allow_commit",
                (identifier, 1 if allow_commit else 0),
            )
            return {
                "id": row["id"], "name": row["name"], "scope": row["scope"], "allow_commit": allow_commit,
                "created_at": row["created_at"], "last_used_at": row["last_used_at"],
            }

    def remove(self, project_id: str, identifier: str) -> None:
        if safe_path(self.path).is_file():
            with closing(self._connect()) as db, db:
                db.execute("DELETE FROM tokens WHERE project_id = ? AND id = ?", (project_id, identifier))
                if self._has_commit_table(db):
                    db.execute("DELETE FROM token_commit WHERE id = ?", (identifier,))

    def lookup(self, token: str) -> LocalGrant | None:
        if not safe_path(self.path).is_file():
            return None
        with closing(self._connect()) as db:
            secret = self._secret(db)
            digest = self._digest(secret, token)
            if self._has_commit_table(db):
                row = db.execute(
                    "SELECT t.id, t.project_id, t.name, t.scope, COALESCE(c.allow_commit, 0) AS allow_commit "
                    "FROM tokens AS t LEFT JOIN token_commit AS c ON c.id = t.id WHERE t.digest = ?",
                    (digest,),
                ).fetchone()
                if row is None:
                    return None
                can_write = row["scope"] == "write"
                return LocalGrant(row["id"], row["project_id"], row["name"], can_write, digest, secret,
                                  can_commit=can_write and bool(row["allow_commit"]))
            row = db.execute("SELECT id, project_id, name, scope FROM tokens WHERE digest = ?", (digest,)).fetchone()
            return LocalGrant(row["id"], row["project_id"], row["name"], row["scope"] == "write",
                              digest, secret, can_commit=False) if row is not None else None

    def writable(self, project_id: str, identifier: str) -> bool:
        """Whether a write connection still exists (an upload ticket ends with its connection)."""
        if not safe_path(self.path).is_file():
            return False
        with closing(self._connect()) as db:
            row = db.execute("SELECT scope FROM tokens WHERE project_id = ? AND id = ?", (project_id, identifier)).fetchone()
            return row is not None and row["scope"] == "write"

    def touch(self, grant: LocalGrant) -> None:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE tokens SET last_used_at = ? WHERE id = ?", (_now(), grant.id))


class RunGrants:
    """Short-lived grants of local CLI assistant runs, kept only in this process.

    A run gets one when it starts and loses it when it ends, so a token left in a CLI's
    process list or session file stops working with the run."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._grants: dict[str, ToolGrant] = {}

    def issue(self, project_id: str, name: str, *, can_write: bool) -> tuple[str, ToolGrant]:
        token = secrets.token_urlsafe(32)
        grant = ToolGrant(id=secrets.token_hex(16), project_id=project_id, name=name, can_write=can_write,
                          digest=secrets.token_hex(32), secret=secrets.token_bytes(32), kind="assistant")
        with self._lock:
            self._grants[token] = grant
        return token, grant

    def revoke(self, token: str) -> None:
        with self._lock:
            self._grants.pop(token, None)

    def lookup(self, token: str) -> ToolGrant | None:
        with self._lock:
            return self._grants.get(token)

    def writable(self, project_id: str, identifier: str) -> bool:
        with self._lock:
            return any(grant.id == identifier and grant.project_id == project_id and grant.can_write
                       for grant in self._grants.values())


def _loopback(request: Request) -> bool:
    hosts = request.headers.getlist("host")
    if len(hosts) != 1 or _HOST.fullmatch(hosts[0]) is None or request.client is None:
        return False
    try:
        return ipaddress.ip_address(request.client.host).is_loopback
    except ValueError:
        return False


def planning_local_routes(
    router: APIRouter, *, projects: ProjectStore, local: Callable[[Request], None],
    write_guard: Callable[[Request], None],
    engine_for: Callable[[str, bool], MutationEngine], schedule: Callable[[MutationEngine], None],
) -> tuple[ToolGateway, RunGrants]:
    """Register the routes; return the shared tool gateway and the run grant registry for the assistant."""
    tokens = LocalTokens(projects.settings.state_dir)
    runs = RunGrants()
    gateway = ToolGateway(projects, engine_for, schedule)

    def lookup(token: str) -> ToolGrant | None:
        return runs.lookup(token) or tokens.lookup(token)

    def writable(project_id: str, identifier: str) -> bool:
        return runs.writable(project_id, identifier) or tokens.writable(project_id, identifier)

    def touch(grant: ToolGrant) -> None:
        if grant.kind == "local":
            tokens.touch(grant)

    def challenge() -> JSONResponse:
        return JSONResponse({"error": "invalid_token"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})

    def insufficient(identifier: object) -> Response:
        return _rpc_error(identifier, -32001, "The local connection has read scope only.", 403)

    @router.get(_MANAGEMENT, include_in_schema=False)
    def list_tokens(project_id: str, request: Request) -> JSONResponse:
        local(request)
        projects.get(project_id)
        return JSONResponse({"items": tokens.list(project_id)}, headers={"Cache-Control": "no-store"})

    @router.post(_MANAGEMENT, include_in_schema=False)
    def create_token(project_id: str, payload: TokenInput, request: Request) -> JSONResponse:
        write_guard(request)
        projects.get(project_id)
        return JSONResponse(tokens.create(project_id, payload), status_code=201, headers={"Cache-Control": "no-store"})

    @router.post(_MANAGEMENT + "/{identifier}/revoke", include_in_schema=False)
    def revoke_token(project_id: str, identifier: str, request: Request) -> Response:
        write_guard(request)
        projects.get(project_id)
        if re.fullmatch(r"[a-f0-9]{32}", identifier) is None:
            raise ProjectError("invalid_request", "연결 식별자를 확인해 주세요.", 422)
        tokens.remove(project_id, identifier)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @router.patch(_MANAGEMENT + "/{identifier}", include_in_schema=False)
    def update_token_commit(project_id: str, identifier: str, payload: TokenCommitUpdate, request: Request) -> JSONResponse:
        write_guard(request)
        projects.get(project_id)
        if re.fullmatch(r"[a-f0-9]{32}", identifier) is None:
            raise ProjectError("invalid_request", "연결 식별자를 확인해 주세요.", 422)
        return JSONResponse(tokens.set_commit(project_id, identifier, payload.allow_commit),
                            headers={"Cache-Control": "no-store"})

    def run(token: str, grant: ToolGrant, payload: Json, origin: str, headers: Mapping[str, str]) -> Response:
        def valid() -> bool:
            return lookup(token) == grant

        def call(name: object, arguments: object) -> Any:
            return gateway.call(grant, name, arguments, origin=origin, valid=valid)

        touch(grant)
        return dispatch_mcp(payload, can_write=grant.can_write, call=call, insufficient_scope=insufficient,
                            valid=valid, challenge=challenge, origin=origin, headers=headers)

    async def authenticated(request: Request) -> tuple[str, ToolGrant] | Response:
        """The bearer token and grant of a loopback, non-browser request, or the refusal to send."""
        if "origin" in request.headers or not _loopback(request):
            return JSONResponse({"detail": {"code": "forbidden", "message": "Loopback clients only."}}, status_code=403)
        values = request.headers.getlist("authorization")
        supplied = _BEARER.fullmatch(values[0]) if len(values) == 1 else None
        grant = None if supplied is None else await run_in_threadpool(lookup, supplied[1])
        if supplied is None or grant is None:
            return challenge()
        return supplied[1], grant

    @router.get(DIRECT_PATH.removeprefix("/api/v1"), include_in_schema=False)
    async def direct_tools(request: Request) -> Response:
        """The tool list, guidance and product skills of a direct (non-MCP) connection."""
        found = await authenticated(request)
        if isinstance(found, Response):
            return found
        _, grant = found
        skills = product_skills()
        return JSONResponse({
            "project_id": grant.project_id, "instructions": instructions(str(request.base_url).rstrip("/")),
            "tools": tool_list(grant.can_write),
            "skills": [] if skills is None else [
                {"name": skill.name, "description": skill.description,
                 "files": {item.path: item.data.decode("utf-8") for item in skill.files}} for skill in skills.skills],
        }, headers={"Cache-Control": "no-store"})

    @router.post(DIRECT_PATH.removeprefix("/api/v1") + "/call", include_in_schema=False)
    async def direct_call(request: Request) -> Response:
        """One tool call without MCP: ``{"name", "arguments"}`` in, the gateway's outcome out."""
        found = await authenticated(request)
        if isinstance(found, Response):
            return found
        token, grant = found
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
            return JSONResponse({"detail": {"code": "json_required", "message": "JSON required"}}, status_code=415)
        try:
            payload = await request.json()
        except (ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict) or set(payload) - {"name", "arguments"}:
            return JSONResponse({"detail": {"code": "invalid_request", "message": "Send name and arguments."}},
                                status_code=400)
        origin = str(request.base_url).rstrip("/")

        def call() -> Any:
            touch(grant)
            return gateway.call(grant, payload.get("name"), payload.get("arguments", {}), origin=origin,
                                valid=lambda: lookup(token) == grant)

        try:
            outcome = await run_in_threadpool(call)
        except UnknownToolError:
            return JSONResponse({"detail": {"code": "unknown_tool", "message": "Unknown tool"}}, status_code=404)
        except ScopeDeniedError:
            return JSONResponse({"detail": {"code": "insufficient_scope",
                                            "message": "The local connection has read scope only."}}, status_code=403)
        if lookup(token) != grant:
            return challenge()
        return JSONResponse({"result": outcome.output, "is_error": outcome.is_error},
                            headers={"Cache-Control": "no-store"})

    @router.put(UPLOAD_PATH.removeprefix("/api/v1"), include_in_schema=False)
    async def mcp_upload(project_id: str, upload_id: str, request: Request) -> Response:
        """Receive the bytes of an MCP image upload with its one-time ticket (ADR 0118 stage 2).

        Loopback, non-browser clients only (no Origin, like the local MCP endpoint). The ticket,
        not a browser session, authorizes; it must belong to a still-existing write connection."""
        if "origin" in request.headers or not _loopback(request):
            return JSONResponse({"detail": {"code": "forbidden", "message": "Loopback clients only."}}, status_code=403)
        values = request.headers.getlist("authorization")
        supplied = _BEARER.fullmatch(values[0]) if len(values) == 1 else None
        if supplied is None:
            return JSONResponse({"detail": {"code": "upload_ticket_invalid", "message": "업로드 티켓이 필요합니다."}},
                                status_code=401, headers={"WWW-Authenticate": "Bearer"})
        engine = await run_in_threadpool(engine_for, project_id, True)
        return await planning_media.receive(
            request, engine, upload_id, supplied[1],
            connection_alive=lambda connection: writable(project_id, connection))

    @router.put(DOC_UPLOAD_PATH.removeprefix("/api/v1"), include_in_schema=False)
    async def mcp_document_upload(project_id: str, upload_id: str, request: Request) -> Response:
        """Receive the UTF-8 Markdown bytes of an MCP document upload with its one-time ticket (ADR 0125)."""
        if "origin" in request.headers or not _loopback(request):
            return JSONResponse({"detail": {"code": "forbidden", "message": "Loopback clients only."}}, status_code=403)
        values = request.headers.getlist("authorization")
        supplied = _BEARER.fullmatch(values[0]) if len(values) == 1 else None
        if supplied is None:
            return JSONResponse({"detail": {"code": "upload_ticket_invalid", "message": "업로드 티켓이 필요합니다."}},
                                status_code=401, headers={"WWW-Authenticate": "Bearer"})
        engine = await run_in_threadpool(engine_for, project_id, True)
        return await planning_document_upload.receive(
            request, engine, upload_id, supplied[1],
            connection_alive=lambda connection: writable(project_id, connection))

    @router.post(LOCAL_MCP_PATH.removeprefix("/api/v1"), include_in_schema=False)
    async def mcp(request: Request) -> Response:
        if "origin" in request.headers or not _loopback(request):
            return _rpc_error(None, -32600, "Loopback clients only.", 403)
        values = request.headers.getlist("authorization")
        supplied = _BEARER.fullmatch(values[0]) if len(values) == 1 else None
        if supplied is None:
            return challenge()
        token = supplied[1]
        grant = await run_in_threadpool(lookup, token)
        if grant is None:
            return challenge()
        if request.headers.get("content-type", "").split(";", 1)[0] != "application/json":
            return _rpc_error(None, -32600, "JSON required", 415)
        try:
            payload = await request.json()
        except (ValueError, RecursionError):
            return _rpc_error(None, -32700, "Parse error", 400)
        if not isinstance(payload, dict):
            return _rpc_error(None, -32600, "Invalid request", 400)
        return await run_in_threadpool(run, token, grant, payload, str(request.base_url).rstrip("/"),
                                       request.headers)

    return gateway, runs
