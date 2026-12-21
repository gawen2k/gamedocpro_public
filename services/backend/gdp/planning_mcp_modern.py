"""MCP 2026-07-28 request/response era and the Skills over MCP extension for the planning MCP.

The planning MCP endpoints serve both eras on one path. A request that names the 2026-07-28
revision (``MCP-Protocol-Version`` header or ``params._meta``) is handled here; ``initialize``
and the earlier revisions keep the existing handshake in ``planning_api.dispatch_mcp``.

Only the protocol shape differs between the eras: tool listing, tool calls, authorization,
scopes and every server-side check are the same callables. The product skills
(``gdp/agent_skills``, docs/dev/agent-skills.md) are offered only in this era through the
``io.modelcontextprotocol/skills`` extension (``skills/list``, ``skills/get``, ``resources/read``).
Skills are guidance with no project data, so read-only connections receive them too.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from starlette.responses import JSONResponse, Response

from gdp.skills_catalog import SKILL_FILE, Skill, SkillCatalog

Json = dict[str, object]

MODERN_PROTOCOLS = ("2026-07-28",)
META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"
SKILLS_EXTENSION = "io.modelcontextprotocol/skills"
SKILL_SCHEME = "skill://"
SKILL_MIME = "text/markdown"

# Freshness hints (spec "Caching"). Discovery, skills and skill files only change with a deployment
# and are the same for every caller of this server; the tool list depends on the connection's scope.
DISCOVER_TTL_MS = 300_000
TOOLS_TTL_MS = 60_000
SKILLS_TTL_MS = 300_000

# JSON-RPC codes added by 2026-07-28.
HEADER_MISMATCH = -32020
UNSUPPORTED_VERSION = -32022

Era = Literal["modern", "legacy", "unsupported"]


def _meta(payload: Mapping[str, object]) -> Mapping[str, object] | None:
    params = payload.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return meta if isinstance(meta, dict) else None


def protocol_era(payload: Mapping[str, object], header: str | None, legacy: frozenset[str] | set[str]) -> Era:
    """Which era answers this request; ``initialize`` always selects the legacy handshake."""
    if payload.get("method") == "initialize":
        return "legacy" if header is None or header in legacy or header in MODERN_PROTOCOLS else "unsupported"
    meta = _meta(payload)
    # A body that names its revision is a 2026-07-28 request; a disagreeing header is a mismatch there.
    if header in MODERN_PROTOCOLS or (meta is not None and META_VERSION in meta):
        return "modern"
    if header is not None:
        return "legacy" if header in legacy else "unsupported"
    return "legacy"


def _error(identifier: object, code: int, message: str, status: int, data: object = None) -> JSONResponse:
    error: Json = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return JSONResponse({"jsonrpc": "2.0", "id": identifier, "error": error}, status_code=status)


def unsupported_version(identifier: object, requested: str | None, legacy: frozenset[str] | set[str]) -> JSONResponse:
    supported = [*MODERN_PROTOCOLS, *sorted(legacy, reverse=True)]
    return _error(identifier, UNSUPPORTED_VERSION, "Unsupported protocol version", 400,
                  {"supported": supported, "requested": requested})


def _complete(identifier: object, result: Json, *, ttl_ms: int | None = None,
              scope: Literal["public", "private"] | None = None) -> JSONResponse:
    body: Json = {"resultType": "complete", **result}
    if ttl_ms is not None and scope is not None:
        body.update(ttlMs=ttl_ms, cacheScope=scope)
    return JSONResponse({"jsonrpc": "2.0", "id": identifier, "result": body})


def skill_uri(skill: Skill, path: str = SKILL_FILE) -> str:
    return f"{SKILL_SCHEME}{skill.name}/{path}"


def skill_entry(skill: Skill) -> Json:
    """Skill entry of ``skills/list`` and ``skills/get``: the full frontmatter and every file's digest."""
    return {
        "uri": skill_uri(skill), "frontmatter": dict(skill.frontmatter),
        "resources": [{"uri": skill_uri(skill, item.path), "digest": item.digest, "size": item.size}
                      for item in skill.files],
    }


@dataclass(frozen=True)
class ModernServer:
    """What the endpoint provides; the callables are the ones the legacy era already uses."""
    tools: Callable[[], list[Json]]
    call_tool: Callable[[object, Json], Response | Json]
    instructions: str
    server_info: Mapping[str, object]
    skills: SkillCatalog | None
    legacy_protocols: frozenset[str] = frozenset()  # handshake revisions also served on this endpoint


def dispatch_modern(payload: Json, headers: Mapping[str, str], server: ModernServer) -> Response:
    method = payload.get("method")
    is_notification = "id" not in payload
    identifier = payload.get("id")
    if payload.get("jsonrpc") != "2.0" or not isinstance(method, str) or (
        not is_notification and type(identifier) not in {str, int}
    ):
        return _error(None, -32600, "Invalid request", 400)
    if is_notification:
        return Response(status_code=202)
    params = payload.get("params", {})
    if not isinstance(params, dict):
        return _error(identifier, -32602, "Invalid parameters", 400)
    meta = params.get("_meta")
    version = meta.get(META_VERSION) if isinstance(meta, dict) else None
    if not isinstance(meta, dict) or not isinstance(version, str) or not isinstance(meta.get(META_CAPABILITIES), dict):
        return _error(identifier, -32602, "Required request metadata is missing", 400)
    if version not in MODERN_PROTOCOLS:
        return unsupported_version(identifier, version, server.legacy_protocols)
    if headers.get("mcp-protocol-version") != version or headers.get("mcp-method") != method:
        return _error(identifier, HEADER_MISMATCH, "Header does not match the request body", 400)
    named = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}.get(method)
    if named is not None and (not isinstance(params.get(named), str) or headers.get("mcp-name") != params[named]):
        return _error(identifier, HEADER_MISMATCH, "Header does not match the request body", 400)

    skills = server.skills
    if method == "server/discover":
        capabilities: Json = {"tools": {}}
        if skills is not None:
            capabilities.update(resources={}, extensions={SKILLS_EXTENSION: {}})
        return _complete(identifier, {
            "supportedVersions": list(MODERN_PROTOCOLS), "capabilities": capabilities,
            "_meta": {META_SERVER_INFO: dict(server.server_info)}, "instructions": server.instructions,
        }, ttl_ms=DISCOVER_TTL_MS, scope="public")
    if method == "ping":
        return _complete(identifier, {})
    if method == "tools/list":
        if "cursor" in params:
            return _error(identifier, -32602, "Invalid cursor", 200)
        return _complete(identifier, {"tools": server.tools()}, ttl_ms=TOOLS_TTL_MS, scope="private")
    if method == "tools/call":
        outcome = server.call_tool(identifier, params)
        return outcome if isinstance(outcome, Response) else _complete(identifier, outcome)
    if skills is not None:
        if method in {"skills/list", "resources/list"}:
            if "cursor" in params:
                return _error(identifier, -32602, "Invalid cursor", 200)
            # Skill files are reached through skills/list; they are not general resources.
            result: Json = ({"skills": [skill_entry(skill) for skill in skills.skills]} if method == "skills/list"
                            else {"resources": []})
            return _complete(identifier, result, ttl_ms=SKILLS_TTL_MS, scope="public")
        if method == "skills/get":
            uri = params.get("uri")
            found = next((skill for skill in skills.skills if skill_uri(skill) == uri), None)
            if found is None:
                return _error(identifier, -32602, "Unknown skill", 200)
            return _complete(identifier, {"skill": skill_entry(found)}, ttl_ms=SKILLS_TTL_MS, scope="public")
        if method == "resources/read":
            uri = params["uri"]
            for skill in skills.skills:
                for item in skill.files:
                    if skill_uri(skill, item.path) == uri:
                        return _complete(identifier, {"contents": [
                            {"uri": uri, "mimeType": SKILL_MIME, "text": item.data.decode("utf-8")},
                        ]}, ttl_ms=SKILLS_TTL_MS, scope="public")
            return _error(identifier, -32602, "Resource not found", 200)
    return _error(identifier, -32601, "Method not found", 404)
