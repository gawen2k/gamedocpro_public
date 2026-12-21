"""The local CLI assistant: the user's own Claude Code or Codex CLI, run by the app for one project.

The app never calls an AI model itself. It starts the CLI the user installed and signed in to,
with the planning tools as its only way into the project. ``transport`` picks how the CLI reaches
them: ``direct`` gives it one shell command (``gdp-tool``, :mod:`gdp.tool_cli`) and ``mcp`` the
local MCP endpoint. Both land in :class:`gdp.planning_gateway.ToolGateway`, so the tools and their
checks are identical; each run has its own short-lived grant, revoked when the run ends.

Saves are uncommitted changes like any MCP edit; the commit tool is never granted.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Request
from pydantic import Field
from starlette.responses import JSONResponse

from gdp.agent_guidance import SERVER_NAME, request_origin
from gdp.contracts import StrictModel
from gdp.planning_api import LOCAL_MCP_PATH
from gdp.planning_gateway import instructions
from gdp.planning_local import DIRECT_PATH, RunGrants
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.projects import ProjectStore

Provider = Literal["claude", "codex"]
Transport = Literal["direct", "mcp"]
PROVIDERS: tuple[Provider, ...] = ("claude", "codex")
_LOG = logging.getLogger(__name__)
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,79}")
_RUN = re.compile(r"arun_[a-f0-9]{32}")
_TOOL_COMMAND = re.compile(r"gdp-tool\s+(?:call\s+)?([a-z][a-z_]*)")
MAX_EVENTS = 2000
MAX_TEXT = 20_000
MAX_PREVIEW = 600
RUN_SECONDS = 30 * 60
KEEP_RUNS = 20
_STATUS_CACHE_SECONDS = 60.0


class RunInput(StrictModel):
    provider: Provider
    transport: Transport = "direct"
    scope: Literal["read", "write"] = "read"
    message: str = Field(min_length=1, max_length=20_000)
    session: str | None = Field(default=None, pattern=_SESSION.pattern)
    request_id: str | None = Field(default=None, min_length=16, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")


def _now() -> str:
    return datetime.now(UTC).isoformat()


# ----------------------------------------------------------------------------- CLI detection


def executable(provider: Provider) -> str | None:
    return shutil.which(provider)


_status_lock = threading.Lock()
_status_cache: tuple[float, list[dict[str, Any]]] | None = None


def providers() -> list[dict[str, Any]]:
    """Each supported CLI: whether it is on PATH and its version (cached briefly)."""
    global _status_cache
    with _status_lock:
        if _status_cache is not None and time.monotonic() - _status_cache[0] < _STATUS_CACHE_SECONDS:
            return _status_cache[1]
        result = []
        for provider in PROVIDERS:
            path = executable(provider)
            version = None
            if path is not None:
                try:
                    done = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10,
                                          stdin=subprocess.DEVNULL)
                    version = (done.stdout.strip().splitlines() or [""])[0][:80] or None
                except (OSError, subprocess.SubprocessError):
                    version = None
            result.append({"id": provider, "available": path is not None, "version": version})
        _status_cache = (time.monotonic(), result)
        return result


# ----------------------------------------------------------------------------- commands


def guide(origin: str, project_id: str, project_name: str, transport: Transport, can_write: bool) -> str:
    """What the CLI is told about its role and its tools (AI-facing text stays Korean)."""
    if transport == "direct":
        tools = ("게임닥 도구는 셸 명령 `gdp-tool`로만 부릅니다. 다른 셸 명령이나 파일 직접 읽기·쓰기는 쓰지 않습니다.\n"  # i18n-ignore: instructions sent to the CLI
                 "- `gdp-tool list`: 도구 목록\n"
                 "- `gdp-tool schema <도구>`: 도구 설명과 입력 형식\n"
                 "- `gdp-tool call <도구> '<JSON 인자>'`: 호출. 인자가 길거나 작은따옴표가 들어 있으면 "
                 "`gdp-tool call <도구> - <<'GDP_JSON'` 다음 줄부터 JSON을 쓰고 마지막 줄에 `GDP_JSON`을 씁니다.\n"
                 "- `gdp-tool skills`, `gdp-tool skill <이름>`: 작업 절차 안내\n"
                 "결과 JSON의 is_error가 true면 result.error.message를 읽고 인자를 고쳐 다시 부릅니다.")
    else:
        tools = ("게임닥 도구는 연결된 MCP 서버 gamedocpro의 도구로만 부릅니다. "  # i18n-ignore: instructions sent to the CLI
                 "셸 명령이나 파일 직접 읽기·쓰기는 쓰지 않습니다.")
    scope = ("이번 대화는 읽기 전용입니다. 쓰기 도구는 부르지 말고, 고칠 내용은 답변으로 제안합니다."  # i18n-ignore: instructions sent to the CLI
             if not can_write else
             "고친 내용은 커밋 전 변경으로 저장되고, 커밋은 사용자가 변경 사항 화면에서 합니다. "  # i18n-ignore: instructions sent to the CLI
             "이 도우미에는 커밋 권한이 없습니다.")
    return "\n\n".join([
        "당신은 GameDocPro(게임닥) 웹 화면 안의 AI 기획 도우미입니다. 사용자의 게임 기획 프로젝트를 읽고, "  # i18n-ignore: instructions sent to the CLI
        "요청하면 문서와 시트를 정리하거나 고칩니다. 화면에서 사용자가 해야 하는 조작만 짧게 안내합니다.",
        f"작업 프로젝트: {project_name} (project_id {project_id}). 다른 프로젝트는 다루지 않습니다. "  # i18n-ignore: instructions sent to the CLI
        f"쓰기 도구의 expected_server에는 {SERVER_NAME}을 넣습니다.",
        tools, scope,
        "답변은 사용자가 쓴 언어로 짧고 분명하게 씁니다.",  # i18n-ignore: instructions sent to the CLI
        instructions(origin),
    ])


@dataclass(frozen=True)
class Command:
    argv: list[str]
    stdin: str
    env: dict[str, str]


def build_command(provider: Provider, cli: str, *, transport: Transport, can_write: bool, message: str,
                  session: str | None, new_session: str, guide_text: str, tool_url: str, mcp_url: str,
                  bin_dir: Path) -> Command:
    """The non-interactive CLI invocation of one turn. The token travels only in the environment."""
    env = {"GDP_TOOL_URL": tool_url, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    if provider == "claude":
        argv = [cli, "-p", "--output-format", "stream-json", "--verbose", "--setting-sources", "",
                "--strict-mcp-config", "--disable-slash-commands", "--permission-mode", "dontAsk",
                "--append-system-prompt", guide_text]
        if transport == "direct":
            argv += ["--tools", "Bash", "--allowedTools", "Bash(gdp-tool *)"]
        else:
            config = {"mcpServers": {"gamedocpro": {"type": "http", "url": mcp_url,
                                                    "headers": {"Authorization": "Bearer ${GDP_TOOL_TOKEN}"}}}}
            argv += ["--tools", "", "--mcp-config", json.dumps(config), "--allowedTools", "mcp__gamedocpro"]
        argv += ["--resume", session] if session else ["--session-id", new_session]
        return Command(argv, message, env)
    # Codex has no tool allowlist; its sandbox keeps writes inside the empty work folder. The direct
    # transport needs loopback network for gdp-tool; MCP calls leave the sandbox read-only.
    options = ["--json", "--skip-git-repo-check", "--ignore-user-config"]
    if transport == "direct":
        options += ["-c", 'sandbox_mode="workspace-write"', "-c", "sandbox_workspace_write.network_access=true"]
    else:
        options += ["-c", 'sandbox_mode="read-only"', "-c", f"mcp_servers.gamedocpro.url={json.dumps(mcp_url)}",
                    "-c", 'mcp_servers.gamedocpro.bearer_token_env_var="GDP_TOOL_TOKEN"']
    if session:
        return Command([cli, "exec", "resume", *options, session, "-"], message, env)
    return Command([cli, "exec", *options, "-"], f"{guide_text}\n\n---\n사용자 요청:\n{message}", env)  # i18n-ignore: CLI prompt


# ----------------------------------------------------------------------------- output events


def _preview(value: object) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= MAX_PREVIEW else text[:MAX_PREVIEW] + "…"


def _tool_name(name: str, data: object) -> str:
    """The planning tool behind a CLI tool call, or the raw CLI tool name."""
    if name.startswith("mcp__gamedocpro__"):
        return name.removeprefix("mcp__gamedocpro__")
    command = data.get("command") if isinstance(data, dict) else data if isinstance(data, str) else None
    if isinstance(command, str):
        found = _TOOL_COMMAND.search(command)
        if found:
            return found[1]
    return name


def _result_text(content: object) -> str:
    if isinstance(content, list):
        return "\n".join(str(item.get("text", "")) for item in content if isinstance(item, dict))
    return str(content)


def parse_line(provider: Provider, line: str) -> Iterator[dict[str, Any]]:
    """Events of one JSON output line: ``session``, ``text``, ``tool``, ``tool_result``, ``error``, ``done``."""
    try:
        data = json.loads(line)
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    kind = data.get("type")
    if provider == "claude":
        if kind == "system" and data.get("subtype") == "init" and isinstance(data.get("session_id"), str):
            yield {"kind": "session", "session": data["session_id"]}
        elif kind in {"assistant", "user"}:
            for item in (data.get("message") or {}).get("content") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text" and kind == "assistant" and str(item.get("text", "")).strip():
                    yield {"kind": "text", "text": str(item["text"])[:MAX_TEXT]}
                elif item.get("type") == "tool_use":
                    yield {"kind": "tool", "id": str(item.get("id", "")),
                           "name": _tool_name(str(item.get("name", "")), item.get("input")),
                           "input": _preview(item.get("input"))}
                elif item.get("type") == "tool_result":
                    yield {"kind": "tool_result", "id": str(item.get("tool_use_id", "")),
                           "ok": not item.get("is_error"), "preview": _preview(_result_text(item.get("content")))}
        elif kind == "result":
            if data.get("is_error"):
                yield {"kind": "error", "message": _preview(data.get("result") or data.get("subtype") or "error")}
            yield {"kind": "done"}
        return
    if kind == "thread.started" and isinstance(data.get("thread_id"), str):
        yield {"kind": "session", "session": data["thread_id"]}
    elif kind in {"item.started", "item.completed"} and isinstance(data.get("item"), dict):
        item = data["item"]
        item_type = item.get("type")
        if item_type == "agent_message" and kind == "item.completed" and str(item.get("text", "")).strip():
            yield {"kind": "text", "text": str(item["text"])[:MAX_TEXT]}
        elif item_type == "command_execution":
            identifier = str(item.get("id", ""))
            if kind == "item.started":
                yield {"kind": "tool", "id": identifier, "name": _tool_name("shell", item.get("command")),
                       "input": _preview(item.get("command", ""))}
            else:
                yield {"kind": "tool_result", "id": identifier, "ok": item.get("exit_code") == 0,
                       "preview": _preview(item.get("aggregated_output", ""))}
        elif item_type == "mcp_tool_call":
            identifier = str(item.get("id", ""))
            if kind == "item.started":
                yield {"kind": "tool", "id": identifier, "name": str(item.get("tool", "")),
                       "input": _preview(item.get("arguments", ""))}
            else:
                yield {"kind": "tool_result", "id": identifier, "ok": item.get("status") != "failed" and not item.get("error"),
                       "preview": _preview(item.get("result") or item.get("error") or "")}
        elif item_type == "error":
            yield {"kind": "error", "message": _preview(item.get("message", ""))}
    elif kind in {"turn.failed", "error"}:
        error = data.get("error")
        message = error.get("message") if isinstance(error, dict) else data.get("message")
        yield {"kind": "error", "message": _preview(message or kind)}
    elif kind == "turn.completed":
        yield {"kind": "done"}


# ----------------------------------------------------------------------------- runs


@dataclass
class Run:
    id: str
    project_id: str
    conversation_id: str
    provider: Provider
    transport: Transport
    scope: str
    message: str
    created_at: str
    request: RunInput
    status: str = "running"  # running → done | failed | cancelled
    session: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    ended_at: str | None = None
    process: subprocess.Popen[str] | None = None
    cancelled: bool = False

    def view(self, after: int = 0, *, include_events: bool = True) -> dict[str, Any]:
        return {"id": self.id, "project_id": self.project_id, "provider": self.provider, "transport": self.transport,
                "conversation_id": self.conversation_id,
                "scope": self.scope, "message": self.message, "status": self.status, "session": self.session,
                "created_at": self.created_at, "ended_at": self.ended_at, "next": len(self.events),
                "events": self.events[after:] if include_events else []}


class AssistantRuns:
    """Start, observe and stop CLI runs; at most one running per project."""

    def __init__(self, projects: ProjectStore, grants: RunGrants, *,
                 executable_for: Callable[[Provider], str | None] = executable) -> None:
        self.projects = projects
        self.grants = grants
        self.executable_for = executable_for
        self.lock = threading.Lock()
        self.runs: dict[str, Run] = {}
        self.closed = False

    def _folder(self, project_id: str) -> tuple[Path, Path]:
        root = safe_path(self.projects.settings.state_dir / "assistant" / project_id)
        work, bin_dir = root / "work", root / "bin"
        for folder in (root.parent, root, work, bin_dir):
            private_directory(folder)
        shim = bin_dir / "gdp-tool"
        body = f'#!/bin/sh\nexec "{sys.executable}" -I -m gdp.tool_cli "$@"\n'
        if not shim.is_file() or shim.read_text(encoding="utf-8") != body:
            shim.write_text(body, encoding="utf-8")
            shim.chmod(0o700)
        return work, bin_dir

    def start(self, project_id: str, payload: RunInput, origin: str) -> dict[str, Any]:
        entry = self.projects.get(project_id)
        if entry.availability != "available":
            raise ProjectError("project_unavailable", "프로젝트 폴더를 열 수 없습니다.", 409)
        cli = self.executable_for(payload.provider)
        if cli is None:
            raise ProjectError("assistant_cli_missing", "이 컴퓨터에서 선택한 AI CLI를 찾을 수 없습니다.", 409)
        with self.lock:
            if self.closed:
                raise ProjectError("assistant_closed", "앱이 종료되는 중입니다.", 503)
            project_runs = [run for run in self.runs.values() if run.project_id == project_id]
            if payload.request_id:
                prior = next((run for run in project_runs if run.request.request_id == payload.request_id), None)
                if prior:
                    if prior.request != payload:
                        raise ProjectError("assistant_request_conflict", "요청 설정이 바뀌었습니다. 다시 보내 주세요.", 409)
                    return prior.view()
            if any(run.status == "running" for run in project_runs):
                raise ProjectError("assistant_busy", "이 프로젝트에서 AI 도우미가 이미 작업 중입니다.", 409)
            conversation = None
            if payload.session:
                previous = next((run for run in reversed(project_runs) if run.session == payload.session
                                 and run.provider == payload.provider and run.transport == payload.transport
                                 and run.scope == payload.scope and run.status == "done"), None)
                if previous is None:
                    raise ProjectError("assistant_session_unknown",
                                       "이어 갈 대화를 찾을 수 없습니다. 새 대화로 다시 보내 주세요.", 409)
                conversation = previous.conversation_id
            run_id = "arun_" + uuid.uuid4().hex
            run = Run(id=run_id, project_id=project_id, conversation_id=conversation or run_id,
                      provider=payload.provider, transport=payload.transport, scope=payload.scope,
                      message=payload.message, created_at=_now(), request=payload)
            self.runs[run.id] = run
            for old in [item for item in project_runs if item.status != "running"][:-KEEP_RUNS]:
                self.runs.pop(old.id, None)
        try:
            work, bin_dir = self._folder(project_id)
            can_write = payload.scope == "write"
            token, _grant = self.grants.issue(project_id, f"AI 도우미 ({payload.provider})", can_write=can_write)  # i18n-ignore: grant label
            new_session = str(uuid.uuid4())
            command = build_command(
                payload.provider, cli, transport=payload.transport, can_write=can_write, message=payload.message,
                session=payload.session, new_session=new_session,
                guide_text=guide(origin, project_id, entry.name, payload.transport, can_write),
                tool_url=origin + DIRECT_PATH, mcp_url=origin + LOCAL_MCP_PATH, bin_dir=bin_dir)
            env = {**os.environ, **command.env, "GDP_TOOL_TOKEN": token}
            process = subprocess.Popen(command.argv, cwd=work, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                       start_new_session=True)
        except (OSError, ProjectError) as error:
            with self.lock:
                run.status, run.ended_at = "failed", _now()
                run.events.append({"kind": "error", "code": "assistant_cli_start", "message": "AI CLI를 시작하지 못했습니다."})
            if "token" in locals():
                self.grants.revoke(token)
            if isinstance(error, ProjectError):
                raise
            _LOG.warning("The assistant CLI did not start: %s", error)
            return run.view()
        with self.lock:
            run.process = process
            cancelled = self.closed or run.cancelled
            run.cancelled = cancelled
        if payload.session or payload.provider == "claude":
            self._event(run, {"kind": "session", "session": payload.session or new_session})
        if cancelled:
            self._stop(process)
        threading.Thread(target=self._watch, args=(run, process, command.stdin, token), daemon=True,
                         name=f"assistant-{run.id}").start()
        return self.get(project_id, run.id)

    def _event(self, run: Run, event: dict[str, Any]) -> None:
        with self.lock:
            if event["kind"] == "session":
                if run.session is None:
                    run.session = event["session"]
                return
            if len(run.events) < MAX_EVENTS:
                run.events.append(event)

    def _watch(self, run: Run, process: subprocess.Popen[str], stdin: str, token: str) -> None:
        def drain() -> None:
            assert process.stderr is not None
            for _ in process.stderr:
                pass

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        timer = threading.Timer(RUN_SECONDS, self._stop, args=(process,))
        timer.start()
        finished = False
        try:
            assert process.stdin is not None and process.stdout is not None
            try:
                process.stdin.write(stdin)
                process.stdin.close()
            except OSError:
                pass
            for line in process.stdout:
                for event in parse_line(run.provider, line):
                    if event["kind"] == "done":
                        finished = True
                    else:
                        self._event(run, event)
            code = process.wait()
            reader.join(timeout=5)
        finally:
            timer.cancel()
            self.grants.revoke(token)
        with self.lock:
            if run.cancelled:
                run.status = "cancelled"
            elif code == 0 and finished and not any(event["kind"] == "error" for event in run.events):
                run.status = "done"
            else:
                run.status = "failed"
                if not any(event["kind"] == "error" for event in run.events):
                    run.events.append({"kind": "error", "code": "assistant_cli_exit",
                                       "message": f"AI CLI가 끝났습니다 (종료 코드 {code})."})
            run.ended_at = _now()
            run.process = None

    @staticmethod
    def _stop(process: subprocess.Popen[str]) -> None:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)

    def list(self, project_id: str) -> list[dict[str, Any]]:
        self.projects.get(project_id)
        with self.lock:
            return [run.view(include_events=False) for run in self.runs.values() if run.project_id == project_id]

    def forget(self, project_id: str, conversation_id: str) -> None:
        with self.lock:
            runs = [run for run in self.runs.values()
                    if run.project_id == project_id and run.conversation_id == conversation_id]
            if any(run.status == "running" for run in runs):
                raise ProjectError("assistant_busy", "이 프로젝트에서 AI 도우미가 이미 작업 중입니다.", 409)
            for run in runs:
                del self.runs[run.id]

    def get(self, project_id: str, run_id: str, after: int = 0) -> dict[str, Any]:
        with self.lock:
            run = self.runs.get(run_id)
            if run is None or run.project_id != project_id:
                raise ProjectError("assistant_run_missing", "AI 도우미 작업을 찾을 수 없습니다.", 404)
            return run.view(max(0, min(after, len(run.events))))

    def cancel(self, project_id: str, run_id: str) -> dict[str, Any]:
        with self.lock:
            run = self.runs.get(run_id)
            if run is None or run.project_id != project_id:
                raise ProjectError("assistant_run_missing", "AI 도우미 작업을 찾을 수 없습니다.", 404)
            process = run.process if run.status == "running" else None
            if run.status == "running":
                run.cancelled = True
        if process is not None:
            self._stop(process)
        return self.get(project_id, run_id)

    def close(self) -> None:
        with self.lock:
            self.closed = True
            running = [run for run in self.runs.values() if run.process is not None]
            for run in running:
                run.cancelled = True
        for run in running:
            if run.process is not None:
                self._stop(run.process)


def assistant_routes(router: APIRouter, *, projects: ProjectStore, grants: RunGrants,
                     local: Callable[[Request], None], write_guard: Callable[[Request], None],
                     executable_for: Callable[[Provider], str | None] = executable) -> AssistantRuns:
    runs = AssistantRuns(projects, grants, executable_for=executable_for)
    router.add_event_handler("shutdown", runs.close)
    no_store = {"Cache-Control": "no-store"}

    def checked(run_id: str) -> str:
        if _RUN.fullmatch(run_id) is None:
            raise ProjectError("assistant_run_missing", "AI 도우미 작업을 찾을 수 없습니다.", 404)
        return run_id

    @router.get("/assistant/providers", include_in_schema=False)
    def list_providers(request: Request) -> JSONResponse:
        local(request)
        return JSONResponse({"items": providers()}, headers=no_store)

    @router.get("/projects/{project_id}/assistant/runs", include_in_schema=False)
    def list_runs(project_id: str, request: Request) -> JSONResponse:
        local(request)
        return JSONResponse({"items": runs.list(project_id)}, headers=no_store)

    @router.delete("/projects/{project_id}/assistant/conversations/{conversation_id}", include_in_schema=False)
    def forget_conversation(project_id: str, conversation_id: str, request: Request) -> JSONResponse:
        write_guard(request)
        runs.forget(project_id, checked(conversation_id))
        return JSONResponse({"removed": True}, headers=no_store)

    @router.post("/projects/{project_id}/assistant/runs", include_in_schema=False)
    def start_run(project_id: str, payload: RunInput, request: Request) -> JSONResponse:
        write_guard(request)
        return JSONResponse(runs.start(project_id, payload, request_origin(request)), status_code=201, headers=no_store)

    @router.get("/projects/{project_id}/assistant/runs/{run_id}", include_in_schema=False)
    def read_run(project_id: str, run_id: str, request: Request, after: int = 0) -> JSONResponse:
        local(request)
        return JSONResponse(runs.get(project_id, checked(run_id), after), headers=no_store)

    @router.post("/projects/{project_id}/assistant/runs/{run_id}/cancel", include_in_schema=False)
    def cancel_run(project_id: str, run_id: str, request: Request) -> JSONResponse:
        write_guard(request)
        return JSONResponse(runs.cancel(project_id, checked(run_id)), headers=no_store)

    return runs
