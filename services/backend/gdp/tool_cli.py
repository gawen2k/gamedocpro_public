"""``gdp-tool``: call the GameDocPro planning tools directly, without MCP.

The local CLI assistant gives its CLI this one command. It sends each call to the running app's
direct tool endpoint, which runs the same :class:`gdp.planning_gateway.ToolGateway` as MCP, so the
tools, their checks and their results are the same on both paths.

``GDP_TOOL_URL`` is the endpoint (``http://127.0.0.1:8765/api/v1/planning/local/tools``) and
``GDP_TOOL_TOKEN`` a local connection token. Standard library only.

    gdp-tool list                       tools with their titles
    gdp-tool schema <tool>              description and input JSON schema
    gdp-tool call <tool> '<JSON>'       one call (``-`` reads the JSON from standard input)
    gdp-tool guide                      how to use the tools
    gdp-tool skills | skill <name>      product skills (task procedures)

Results are JSON on standard output. The exit status is 0 for a result, 1 for a tool error
and 2 for a usage or connection problem.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any

_LIMIT = 4 * 1024 * 1024
USAGE = __doc__.split("\n\n")[3] if __doc__ else ""


class ToolCliError(Exception):
    pass


def _request(path: str, body: dict[str, Any] | None = None) -> Any:
    url, token = os.environ.get("GDP_TOOL_URL", ""), os.environ.get("GDP_TOOL_TOKEN", "")
    if not url.startswith(("http://127.0.0.1:", "http://localhost:")) or not token:
        raise ToolCliError("GDP_TOOL_URL and GDP_TOOL_TOKEN must name the local GameDocPro app.")
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url.rstrip("/") + path, data=data, method="GET" if body is None else "POST",
                                     headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=600) as response:
            return json.loads(response.read(_LIMIT))
    except urllib.error.HTTPError as error:
        try:
            detail = json.loads(error.read(_LIMIT)).get("detail", {})
            message = detail.get("message") if isinstance(detail, dict) else str(detail)
        except (ValueError, AttributeError):
            message = None
        raise ToolCliError(f"HTTP {error.code}: {message or error.reason}") from None
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise ToolCliError(f"The GameDocPro app did not answer: {error}") from None


def _print(value: Any) -> None:
    sys.stdout.write(json.dumps(value, ensure_ascii=False, indent=1) + "\n")


def run(argv: list[str]) -> int:
    if not argv or argv[0] in {"-h", "--help", "help"}:
        sys.stdout.write(USAGE + "\n")
        return 0 if argv else 2
    command, rest = argv[0], argv[1:]
    if command == "call":
        if len(rest) not in {1, 2}:
            raise ToolCliError("Usage: gdp-tool call <tool> '<JSON>'")
        raw = sys.stdin.read() if len(rest) == 1 or rest[1] == "-" else rest[1]
        try:
            arguments = json.loads(raw) if raw.strip() else {}
        except ValueError as error:
            raise ToolCliError(f"The arguments are not valid JSON: {error}") from None
        answer = _request("/call", {"name": rest[0], "arguments": arguments})
        _print(answer)
        return 1 if answer.get("is_error") else 0
    catalog = _request("")
    if command == "list" and not rest:
        _print([{"name": tool["name"], "title": tool["title"],
                 "writes": not tool["annotations"].get("readOnlyHint", False)} for tool in catalog["tools"]])
    elif command == "schema" and len(rest) == 1:
        found = next((tool for tool in catalog["tools"] if tool["name"] == rest[0]), None)
        if found is None:
            raise ToolCliError(f"Unknown tool: {rest[0]}")
        _print({"name": found["name"], "description": found["description"], "inputSchema": found["inputSchema"]})
    elif command == "guide" and not rest:
        sys.stdout.write(catalog["instructions"] + f"\nproject_id: {catalog['project_id']}\n")
    elif command == "skills" and not rest:
        _print([{"name": skill["name"], "description": skill["description"]} for skill in catalog["skills"]])
    elif command == "skill" and len(rest) == 1:
        found = next((skill for skill in catalog["skills"] if skill["name"] == rest[0]), None)
        if found is None:
            raise ToolCliError(f"Unknown skill: {rest[0]}")
        for path, text in found["files"].items():
            sys.stdout.write(f"===== {path}\n{text}\n")
    else:
        raise ToolCliError(USAGE)
    return 0


def main() -> int:
    try:
        return run(sys.argv[1:])
    except ToolCliError as error:
        sys.stderr.write(f"gdp-tool: {error}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
