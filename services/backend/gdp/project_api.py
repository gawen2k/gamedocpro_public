"""Local-session boundaries and project onboarding."""

import hmac
import re
from typing import Annotated

from fastapi import APIRouter, Header, Query, Request, Response

from gdp.assets import MEDIA_COOKIE
from gdp.project_config import ProjectError, ProjectSettings
from gdp.project_contracts import (
    ConnectProject,
    CreateProject,
    DirectoryList,
    EmptyInput,
    ProjectConfig,
    ProjectList,
    ProjectView,
)
from gdp.projects import ProjectStore
from gdp.workspace_api import workspace_routes


def project_router(settings: ProjectSettings, local_token: str) -> APIRouter:
    store = ProjectStore(settings)
    router = APIRouter(prefix="/api/v1", tags=["projects"])
    local_origins = {
        f"http://{host}:{port}" for host in ("127.0.0.1", "localhost") for port in (5173, 8765)
    }

    def local(request: Request) -> None:
        if request.url.hostname not in {"127.0.0.1", "localhost"}:
            raise ProjectError("local_unavailable", "로컬 프로그램에서 폴더를 선택해 주세요.", 403)
        supplied = request.headers.get("x-gdp-session", "")
        if not hmac.compare_digest(supplied.encode(), local_token.encode()):
            raise ProjectError(
                "local_session_required", "로컬 연결이 만료됐습니다. 화면을 새로 열어 주세요.", 401
            )

    def media_local(request: Request) -> None:
        """Cookie authentication is limited to native media GET/HEAD responses."""
        if request.headers.get("x-gdp-session"):
            local(request)
            return
        if request.url.hostname not in {"127.0.0.1", "localhost"}:
            raise ProjectError("local_unavailable", "로컬 프로그램에서 미디어를 열어 주세요.", 403)
        if request.headers.get("sec-fetch-site") not in {None, "same-origin", "none"}:
            raise ProjectError("origin_required", "GameDocPro 화면에서 미디어를 열어 주세요.", 403)
        supplied = request.cookies.get(MEDIA_COOKIE, "")
        if not hmac.compare_digest(supplied.encode(), local_token.encode()):
            raise ProjectError("local_session_required", "로컬 연결이 만료됐습니다. 화면을 새로 열어 주세요.", 401)

    def screen_request(request: Request, media_type: str | None, code: str, message: str) -> None:
        if request.headers.get("origin") not in local_origins:
            raise ProjectError("origin_required", "GameDocPro 화면에서 다시 시도해 주세요.", 403)
        if media_type and request.headers.get("content-type", "").split(";", 1)[0].strip() != media_type:
            raise ProjectError(code, message, 415)
        key = request.headers.get("idempotency-key", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{16,100}", key):
            raise ProjectError("request_key_required", "유효한 요청 식별자가 필요합니다.")
        local(request)

    def write_guard(request: Request) -> None:
        screen_request(request, "application/json", "json_required", "JSON 요청이 필요합니다.")

    def upload_guard(request: Request) -> None:
        screen_request(request, "application/octet-stream" if request.method == "PUT" else None,
                       "binary_required", "미디어 파일 전송 형식을 확인해 주세요.")

    @router.get("/config")
    def config() -> ProjectConfig:
        return ProjectConfig(default_parent=str(settings.default_parent))

    @router.get("/local-session")
    def session(request: Request, response: Response) -> dict[str, str]:
        if request.url.hostname not in {"127.0.0.1", "localhost"}:
            raise ProjectError("local_unavailable", "로컬 프로그램에서 연결해 주세요.", 403)
        response.set_cookie(MEDIA_COOKIE, local_token, httponly=True, samesite="strict",
                            secure=request.url.scheme == "https", path="/api/v1/projects/")
        return {"token": local_token}

    @router.get("/local/directories")
    def directories(
        request: Request, path: Annotated[str | None, Query(max_length=4096)] = None
    ) -> DirectoryList:
        local(request)
        return store.directories(path)

    @router.get("/projects")
    def projects(request: Request) -> ProjectList:
        local(request)
        return ProjectList(items=store.list())

    @router.post("/projects", status_code=201)
    def create(
        payload: CreateProject, request: Request, idempotency_key: Annotated[str, Header()],
    ) -> ProjectView:
        write_guard(request)
        return store.create(payload, idempotency_key)

    @router.post("/projects/connect")
    def connect(payload: ConnectProject, request: Request) -> ProjectView:
        write_guard(request)
        return store.connect(payload.path)

    @router.get("/projects/{project_id}")
    def project(project_id: str, request: Request) -> ProjectView:
        local(request)
        return store.get(project_id)

    @router.post("/projects/{project_id}/open")
    def open_project(project_id: str, payload: EmptyInput, request: Request) -> ProjectView:
        write_guard(request)
        binding = store.verified_state_binding(project_id)
        if binding is not None and binding.stopped:
            raise ProjectError("restored_project_stopped", "복원 결과에서 작업 시작을 먼저 명시해 주세요.", 409)
        return store.get(project_id, opened=True)

    workspace_routes(router, store, local, write_guard,
                     content_local=media_local, upload_guard=upload_guard)
    return router
