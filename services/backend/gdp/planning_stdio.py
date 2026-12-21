"""Forward newline-delimited MCP requests to the running loopback API."""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
from urllib.parse import urlsplit

from gdp.planning_api import LOCAL_MCP_PATH
from gdp.planning_mcp_modern import META_VERSION

_LIMIT = 256 * 1024
_HEADER_VALUE = re.compile(r"[\x21-\x7e](?:[\x20-\x7e]{0,4094}[\x21-\x7e])?")


def _error(identifier: object, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32000, "message": message}}


def _modern_headers(payload: dict[str, object]) -> dict[str, str]:
    """2026-07-28 requests name their revision, method and target in headers too (docs/dev/planning-mcp.md)."""
    params = payload.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    version = meta.get(META_VERSION) if isinstance(meta, dict) else None
    method = payload.get("method")
    if not isinstance(params, dict) or not isinstance(version, str) or not isinstance(method, str):
        return {}
    headers = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    named = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}.get(method)
    if named is not None and isinstance(params.get(named), str):
        headers["Mcp-Name"] = str(params[named])
    # Values that cannot travel as a header are left out; the server then reports the mismatch.
    return {key: value for key, value in headers.items() if _HEADER_VALUE.fullmatch(value)}


def _emit(value: dict[str, object]) -> None:
    sys.stdout.buffer.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode() + b"\n")
    sys.stdout.buffer.flush()


def main() -> int:
    try:
        endpoint = urlsplit(os.environ.get("GDP_PLANNING_LOCAL_URL", ""))
        token = os.environ.get("GDP_PLANNING_LOCAL_TOKEN", "")
        host, port = endpoint.hostname, endpoint.port
        if (endpoint.scheme != "http" or host not in {"localhost", "127.0.0.1"}
                or endpoint.username is not None or endpoint.path != LOCAL_MCP_PATH
                or endpoint.query or endpoint.fragment or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)):
            raise ValueError
    except ValueError:
        print("Configure the local GameDoc MCP URL and connection token.", file=sys.stderr)
        return 2

    while raw := sys.stdin.buffer.readline(_LIMIT + 2):
        if len(raw.rstrip(b"\r\n")) > _LIMIT:
            while raw and not raw.endswith(b"\n"):
                raw = sys.stdin.buffer.readline(_LIMIT + 2)
            _emit(_error(None, "MCP request is too large."))
            continue
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError
        except (ValueError, RecursionError):
            _emit(_error(None, "Invalid MCP JSON request."))
            continue
        identifier = payload.get("id")
        connection = http.client.HTTPConnection(host, port, timeout=60)
        try:
            connection.request("POST", endpoint.path, raw.rstrip(b"\r\n"), {
                "Authorization": "Bearer " + token, "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream", **_modern_headers(payload),
            })
            response = connection.getresponse()
            if response.status == 202:
                continue
            data = response.read(2 * 1024 * 1024 + 1)
            if len(data) > 2 * 1024 * 1024:
                raise ValueError
            output = json.loads(data)
            if not isinstance(output, dict) or output.get("jsonrpc") != "2.0":
                output = _error(identifier, f"GameDoc returned HTTP {response.status}.")
            if "id" in payload:
                _emit(output)
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            if "id" in payload:
                _emit(_error(identifier, "The local GameDoc MCP endpoint is unavailable."))
        finally:
            connection.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
