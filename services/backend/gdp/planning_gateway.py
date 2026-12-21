"""One call path for the planning tools, whether a call arrives over MCP or directly.

The local MCP endpoint, the direct tool endpoint (``gdp-tool``) and the local CLI assistant all
bind a connection grant here and call :meth:`ToolGateway.call`. The tool list, the scope check, the
error shape and the guidance are defined once, so a tool added, removed or changed in
``gdp.planning`` reaches both transports together.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass

from gdp.agent_guidance import mcp_instructions
from gdp.external_edit import external_edit_connection
from gdp.mutation import MutationEngine
from gdp.planning import (
    CATALOG,
    MCP_RESULT_CHARS,
    TOOL_INFO,
    WRITE_TOOLS,
    Json,
    is_write_call,
    run_planning,
    tool_annotations,
)
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.skills_catalog import SkillCatalog, SkillError, load_catalog

READ_SCOPE = "planning:read"
WRITE_SCOPE = "planning:write"
COMMIT_SCOPE = "planning:commit"
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolGrant:
    """What one connection may do: a local MCP token or one assistant run.

    ``kind`` names the connection family in idempotency keys and commit records
    (``local`` for tokens, ``assistant`` for runs)."""

    id: str
    project_id: str
    name: str
    can_write: bool
    digest: str
    secret: bytes
    can_commit: bool = False
    kind: str = "local"

    @property
    def scopes(self) -> list[str]:
        scopes = [READ_SCOPE]
        if self.can_write:
            scopes.append(WRITE_SCOPE)
            if self.can_commit:
                scopes.append(COMMIT_SCOPE)
        return scopes


@dataclass(frozen=True)
class ToolOutcome:
    output: Json
    is_error: bool


class UnknownToolError(LookupError):
    pass


class ScopeDeniedError(PermissionError):
    pass


def tool_list(can_write: bool) -> list[Json]:
    """The tools a connection sees, in the MCP ``tools/list`` shape both transports share."""
    return [{"name": name, "title": TOOL_INFO[name][0], "description": description,
             "inputSchema": model.model_json_schema(), "annotations": tool_annotations(name, can_write)}
            for name, (model, description) in CATALOG.items() if can_write or name not in WRITE_TOOLS]


def error_output(error: ProjectError) -> Json:
    return {"error": {"code": error.code, "message": error.message, "status": error.status,
                      **({"details": error.details} if error.details is not None else {}),
                      **({"retryable": True} if error.status == 429 else {})}}


def instructions(origin: str) -> str:
    return mcp_instructions(origin)


@functools.cache
def product_skills() -> SkillCatalog | None:
    """The validated product skills (docs/dev/agent-skills.md); an invalid source offers none."""
    try:
        return load_catalog()
    except SkillError as error:
        _LOG.error("Product skills are not offered: %s", error)
        return None


class ToolGateway:
    """Run one planning tool for a grant through the same engine, write check and save hook."""

    def __init__(self, projects: ProjectStore, engine_for: Callable[[str, bool], MutationEngine],
                 schedule: Callable[[MutationEngine], None]) -> None:
        self.projects = projects
        self.engine_for = engine_for
        self.schedule = schedule

    def call(self, grant: ToolGrant, name: object, arguments: object, *, origin: str,
             valid: Callable[[], bool]) -> ToolOutcome:
        """``valid`` reports whether the grant still exists (a revoked token or an ended run).

        Raises :class:`UnknownToolError` or :class:`ScopeDeniedError` before anything runs."""
        if not isinstance(name, str) or name not in CATALOG:
            raise UnknownToolError(name)
        writes = is_write_call(name, arguments)
        if writes and not grant.can_write:
            raise ScopeDeniedError(name)

        def engine(project_id: str, write: bool = False) -> MutationEngine:
            if project_id != grant.project_id:
                raise ProjectError("project_missing", "연결이 허용한 프로젝트를 선택해 주세요.", 404)
            return self.engine_for(project_id, write)

        def write_for(project_id: str) -> tuple[MutationEngine, Callable[[], None]]:
            chosen = engine(project_id, True)

            def authorize() -> None:
                if not valid():
                    raise ProjectError("authorization_changed", "연결 토큰이 철회되었습니다.", 403)
                self.projects.get(project_id)
                chosen.storage.require_current_write()

            authorize()
            return chosen, authorize

        def items() -> list[Json]:
            entry = self.projects.get(grant.project_id)
            return [{"project_id": entry.id, "name": entry.name}] if entry.availability == "available" else []

        def after_save(chosen: MutationEngine, pending: bool) -> None:
            if pending:
                self.schedule(chosen)

        try:
            with external_edit_connection():
                output = run_planning(
                    name, arguments, origin=origin, secret=grant.secret, binding=grant.digest, list_projects=items,
                    engine_for=engine, default_result_chars=MCP_RESULT_CHARS, write_for=write_for if writes else None,
                    after_save=after_save, key_scope=f"{grant.kind}:{grant.id}", client_id=grant.id,
                    client_name=grant.name, can_commit=grant.can_commit,
                    commit_requester=f"{grant.kind}:{grant.name}",
                    access_for=lambda _project: {"scopes": grant.scopes},
                )
        except ProjectError as error:
            return ToolOutcome(error_output(error), True)
        return ToolOutcome(output, False)
