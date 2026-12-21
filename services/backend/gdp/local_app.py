"""Run the local app and its built web screen together on one loopback port.

``python -m gdp.local_app --check`` reports missing prerequisites without starting anything.
The port is fixed because the API accepts browser requests only from its known local origins.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from gdp.api import PAGE_PATHS, PROJECT_PAGE_PATH, create_app
from gdp.project_config import ROOT, ProjectSettings
from gdp.static_cache import response_cache_control
from gdp.ui_version import SECURITY_HEADERS, ui_version

HOST, PORT = "127.0.0.1", 8765
DIST = ROOT / "apps" / "web" / "dist"


def problems(dist: Path = DIST) -> list[str]:
    """What still has to be installed or built before the app is usable."""
    found = []
    if sys.version_info[:2] != (3, 12):
        found.append(f"Python 3.12가 필요합니다 (현재 {sys.version.split()[0]}).")  # i18n-ignore: CLI console text, not an API response
    if shutil.which("git") is None:
        found.append("Git이 없습니다.")  # i18n-ignore: CLI console text, not an API response
    if shutil.which(os.environ.get("GDP_GIT_LFS_EXECUTABLE", "git-lfs")) is None:
        found.append("Git LFS(git-lfs)가 없습니다. 이미지·미디어 저장에 필요합니다.")  # i18n-ignore: CLI console text, not an API response
    if not (dist / "index.html").is_file():
        found.append("웹 화면이 빌드되지 않았습니다. npm --prefix apps/web run build 를 실행하세요.")  # i18n-ignore: CLI console text, not an API response
    return found


def create_local_app(dist: Path = DIST, settings: ProjectSettings | None = None) -> FastAPI:
    directory = dist.resolve(strict=True)
    app = create_app(project_settings=settings, include_api_docs=False, allow_page_navigation=True)

    @app.middleware("http")
    async def headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        response.headers["Cache-Control"] = response_cache_control(request, response)
        return response

    @app.get("/api/v1/ui-version")
    def current_ui_version() -> JSONResponse:
        try:
            return JSONResponse(ui_version(directory))
        except (AttributeError, OSError, ValueError):  # AttributeError: no O_NOFOLLOW on Windows
            raise HTTPException(503, "화면 버전을 확인할 수 없습니다.") from None

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    def web(path: str) -> Response:
        # Only known pages return the screen; an unknown API path stays a 404.
        if f"/{path}" in PAGE_PATHS or PROJECT_PAGE_PATH.fullmatch(f"/{path}"):
            return FileResponse(directory / "index.html")
        if not re.fullmatch(r"assets/[A-Za-z0-9_-][A-Za-z0-9_.-]*", path):
            raise HTTPException(404, "Not found")
        target = directory / path
        if target.is_symlink() or not target.is_file():
            raise HTTPException(404, "Not found")
        return FileResponse(target)

    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="GameDocPro를 이 컴퓨터에서 실행합니다.")  # i18n-ignore: CLI console text, not an API response
    parser.add_argument("--check", action="store_true", help="준비 상태만 확인하고 끝냅니다")  # i18n-ignore: CLI console text, not an API response
    arguments = parser.parse_args()
    found = problems()
    for item in found:
        print(f"- {item}", file=sys.stderr)
    if arguments.check:
        print("준비가 덜 됐습니다." if found else "실행할 준비가 됐습니다.")  # i18n-ignore: CLI console text, not an API response
        return 1 if found else 0
    if not (DIST / "index.html").is_file():
        return 1
    print(f"GameDocPro: http://{HOST}:{PORT}  (끝내기: Ctrl+C)", flush=True)  # i18n-ignore: CLI console text, not an API response
    uvicorn.run(create_local_app(), host=HOST, port=PORT, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
