"""Streamable HTTP dispatch of the shared planning catalog.

Every ``tools/call`` goes through :class:`gdp.planning_gateway.ToolGateway`, the same call path the
direct tool endpoint uses; this module only speaks the MCP protocol around it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping

from starlette.responses import JSONResponse, Response

from gdp.agent_guidance import server_info
from gdp.planning import Json
from gdp.planning_gateway import (
    COMMIT_SCOPE as COMMIT_SCOPE,
)
from gdp.planning_gateway import (
    READ_SCOPE as READ_SCOPE,
)
from gdp.planning_gateway import (
    WRITE_SCOPE as WRITE_SCOPE,
)
from gdp.planning_gateway import (
    ScopeDeniedError,
    ToolOutcome,
    UnknownToolError,
    instructions,
    product_skills,
    tool_list,
)
from gdp.planning_mcp_modern import ModernServer, dispatch_modern, protocol_era, unsupported_version

LOCAL_MCP_PATH = "/api/v1/planning/local/mcp"
# Handshake (initialize) revisions; 2026-07-28 requests go to gdp.planning_mcp_modern.
PROTOCOLS = {"2025-03-26", "2025-06-18", "2025-11-25"}
LATEST_PROTOCOL = "2025-11-25"
SERVER_VERSION = "0.1.0"


def _rpc_result(identifier: object, result: object) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": identifier, "result": result})


def _rpc_error(identifier: object, code: int, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}},
        status_code=status,
    )


def _call_tool(
    identifier: object, params: Json, *, call: Callable[[object, object], ToolOutcome],
    insufficient_scope: Callable[[object], Response], valid: Callable[[], bool], challenge: Callable[[], Response],
) -> Response | Json:
    """One ``tools/call``: the result object, or the error/challenge response to send instead."""
    try:
        outcome = call(params.get("name"), params.get("arguments", {}))
    except UnknownToolError:
        return _rpc_error(identifier, -32602, "Unknown tool")
    except ScopeDeniedError:
        return insufficient_scope(identifier)
    if not valid():
        return challenge()
    return {
        "structuredContent": outcome.output, "isError": outcome.is_error,
        "content": [{"type": "text", "text": json.dumps(outcome.output, ensure_ascii=False, separators=(",", ":"))}],
    }


def dispatch_mcp(
    payload: Json, *, can_write: bool, call: Callable[[object, object], ToolOutcome],
    insufficient_scope: Callable[[object], Response], valid: Callable[[], bool],
    challenge: Callable[[], Response], origin: str,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """Answer one MCP request in the era it names (handshake revisions here, 2026-07-28 in the modern module)."""
    guidance = instructions(origin)
    header = None if headers is None else headers.get("mcp-protocol-version")
    era = protocol_era(payload, header, PROTOCOLS)
    if era == "unsupported":
        identifier = payload.get("id")
        return unsupported_version(identifier if type(identifier) in {str, int} else None, header, PROTOCOLS)

    def call_tool(identifier: object, params: Json) -> Response | Json:
        return _call_tool(identifier, params, call=call,
                          insufficient_scope=insufficient_scope, valid=valid, challenge=challenge)

    if era == "modern":
        # The server name and guidance steer the client to these tools (docs/dev/planning-mcp.md).
        return dispatch_modern(payload, headers or {}, ModernServer(
            tools=lambda: tool_list(can_write), call_tool=call_tool,
            instructions=guidance, server_info=server_info(SERVER_VERSION),
            skills=product_skills(), legacy_protocols=frozenset(PROTOCOLS)))

    method = payload.get("method")
    is_notification = "id" not in payload
    identifier = payload.get("id")
    if payload.get("jsonrpc") != "2.0" or not isinstance(method, str) or (
        not is_notification and type(identifier) not in {str, int}
    ):
        return _rpc_error(None, -32600, "Invalid request", 400)
    params = payload.get("params", {})
    if not isinstance(params, dict):
        return _rpc_error(identifier, -32602, "Invalid parameters", 400)
    if is_notification:
        return Response(status_code=202)
    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if isinstance(requested, str) and requested in PROTOCOLS else LATEST_PROTOCOL
        # The server name and guidance steer the client to these tools (docs/dev/planning-mcp.md).
        return _rpc_result(identifier, {"protocolVersion": version, "capabilities": {"tools": {}},
                                        "serverInfo": server_info(SERVER_VERSION),
                                        "instructions": guidance})
    if method == "ping":
        return _rpc_result(identifier, {})
    if method == "tools/list":
        return _rpc_result(identifier, {"tools": tool_list(can_write)})
    if method != "tools/call":
        return _rpc_error(identifier, -32601, "Method not found")
    outcome = call_tool(identifier, params)
    return outcome if isinstance(outcome, Response) else _rpc_result(identifier, outcome)
