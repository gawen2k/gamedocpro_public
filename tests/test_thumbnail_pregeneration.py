"""Thumbnail API and pre-generation with real projects and Git (ADR 0117 stage 5).

A recording fake generator replaces the worker processes so the flow runs on every platform;
one test uses the installed ``gdp-thumbnails`` extension where it exists.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import gdp.asset_thumbnails as asset_thumbnails
import pytest
from fastapi.testclient import TestClient
from gdp.api import create_app
from gdp.contracts import new_id
from gdp.project_config import ProjectSettings
from gdp.thumbnail_native import Thumbnail, ThumbnailUnavailable
from test_asset_api import PNG, upload
from test_workspace_api import WorkspaceAPI

pytestmark = pytest.mark.integration
ORIGIN = "http://127.0.0.1:5173"
INSTALLED = importlib.util.find_spec("gdp_thumbnails") is not None


class Recorder:
    """Stands in for the worker processes; records (blob prefix, width) per generation."""

    def __init__(self) -> None:
        self.calls: list[int] = []
        self.status_value = ("ready", "7.0.0")
        self.fail: str | None = None
        self.lock = threading.Lock()

    def status(self) -> tuple[str, str]:
        return self.status_value

    def generate(self, data: bytes, width: int, *, wait: float | None) -> Thumbnail:
        with self.lock:
            self.calls.append(width)
        if self.fail is not None:
            raise ThumbnailUnavailable(self.fail)
        assert data == PNG
        return Thumbnail("jpeg", b"\xff\xd8thumb" + str(width).encode(), min(width, 64), 32, 64, 32, False)

    def reap(self) -> None:
        pass

    def close(self) -> None:
        pass

    def wait_for(self, count: int, timeout: float = 10) -> None:
        deadline = time.monotonic() + timeout
        while len(self.calls) < count and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.1)  # writes after the last call
        assert len(self.calls) == count, self.calls


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> Recorder:
    fake = Recorder()
    monkeypatch.setattr(asset_thumbnails, "ProcessRunner", lambda *args, **kwargs: fake)
    monkeypatch.setenv("GDP_THUMBNAIL_PREGENERATE", "1")
    return fake


def open_client(settings: ProjectSettings) -> TestClient:
    return TestClient(create_app(project_settings=settings),
                      base_url="http://127.0.0.1:8765")


@pytest.fixture
def thumb_api(tmp_path: Path, recorder: Recorder) -> Iterator[WorkspaceAPI]:
    parent = tmp_path / "local"
    parent.mkdir()
    settings = ProjectSettings(state_dir=tmp_path / "registry", default_parent=parent)
    with open_client(settings) as client:
        token = str(client.get("/api/v1/local-session").json()["token"])
        created = client.post("/api/v1/projects", json={
            "name": "썸네일 시험", "parent_path": str(parent), "folder_name": "originals",
        }, headers={"Origin": ORIGIN, "X-GDP-Session": token, "Idempotency-Key": new_id("req")})
        assert created.status_code == 201, created.text
        yield WorkspaceAPI(client, settings, created.json()["id"], Path(created.json()["local_path"]), token)


def cache_files(api: WorkspaceAPI) -> list[Path]:
    root = api.settings.state_dir / "thumbnail-cache" / api.project_id
    return sorted(path for path in root.rglob("*") if path.is_file()) if root.exists() else []


def thumbnail(api: WorkspaceAPI, asset_id: str, width: int, client: TestClient | None = None,
              **headers: str) -> object:
    return (client or api.client).get(api.path(f"assets/{asset_id}/thumbnail?w={width}"), headers=headers)


def test_upload_pregenerates_three_widths_and_api_serves_the_cache(thumb_api: WorkspaceAPI,
                                                                   recorder: Recorder) -> None:
    api = thumb_api
    asset_id = upload(api)
    recorder.wait_for(3)
    assert sorted(recorder.calls) == [320, 640, 1280]
    assert len(cache_files(api)) == 6
    response = api.client.get(api.path(f"assets/{asset_id}/thumbnail?w=640"))  # cookie only
    assert response.status_code == 200 and response.content == b"\xff\xd8thumb640"
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["x-thumbnail-width"] == "64" and response.headers["x-thumbnail-height"] == "32"
    assert response.headers["x-thumbnail-animated"] == "0"
    assert response.headers["x-content-type-options"] == "nosniff"
    etag = response.headers["etag"]
    assert etag.startswith('"thumb-') and "-w640-g7.0.0-" in etag
    assert api.client.get(api.path(f"assets/{asset_id}/thumbnail?w=640"),
                          headers={"If-None-Match": etag}).status_code == 304
    head = api.client.head(api.path(f"assets/{asset_id}/thumbnail?w=640"))
    assert head.status_code == 200 and head.content == b"" and head.headers["content-length"] == str(len(b"\xff\xd8thumb640"))
    assert len(recorder.calls) == 3  # served from the cache
    # The cache is outside the project's originals and state.
    assert not any(api.repo in path.parents for path in cache_files(api))
    state = api.settings.state_dir / "workspaces" / api.project_id
    assert not any(path.suffix in {".jpg", ".webp"} for path in state.rglob("*"))
    status = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=api.repo,
                            capture_output=True, text=True, check=True).stdout
    assert "thumb" not in status


def test_failed_generation_does_not_fail_upload_and_is_reported(thumb_api: WorkspaceAPI,
                                                                recorder: Recorder) -> None:
    api = thumb_api
    recorder.fail = "decode_failed"
    asset_id = upload(api)
    recorder.wait_for(3)
    assert api.get(f"assets/{asset_id}")["file_status"] == "available"
    response = thumbnail(api, asset_id, 320)
    assert response.status_code == 404  # type: ignore[attr-defined]
    assert response.json()["detail"] == {  # type: ignore[attr-defined]
        "code": "thumbnail_unavailable", "message": "이미지를 읽을 수 없어 미리보기를 만들 수 없습니다.",
        "details": {"reason": "decode_failed"}}
    assert len(recorder.calls) == 3  # the failure is cached


def test_reopen_fills_missing_thumbnails_and_restart_resumes_only_missing(tmp_path: Path,
                                                                          recorder: Recorder,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    parent = tmp_path / "local"
    parent.mkdir()
    settings = ProjectSettings(state_dir=tmp_path / "registry", default_parent=parent)
    monkeypatch.setenv("GDP_THUMBNAIL_PREGENERATE", "0")
    with open_client(settings) as client:
        token = str(client.get("/api/v1/local-session").json()["token"])
        created = client.post("/api/v1/projects", json={
            "name": "이전 이미지", "parent_path": str(parent), "folder_name": "originals",
        }, headers={"Origin": ORIGIN, "X-GDP-Session": token, "Idempotency-Key": new_id("req")})
        api = WorkspaceAPI(client, settings, created.json()["id"], Path(created.json()["local_path"]), token)
        upload(api)  # uploaded before the feature (no pre-generation)
        time.sleep(0.2)
    assert recorder.calls == [] and cache_files(api) == []

    monkeypatch.setenv("GDP_THUMBNAIL_PREGENERATE", "1")
    with open_client(settings) as client:
        token = str(client.get("/api/v1/local-session").json()["token"])
        assert client.get(api.path("resources"), headers={"X-GDP-Session": token, "Origin": ORIGIN}).status_code == 200
        recorder.wait_for(3)
    files = cache_files(api)
    assert len(files) == 6
    # Delete one width (like a partly cleared cache); the next run makes only that one.
    for path in files:
        if "-w1280-" in path.name:
            path.unlink()
    with open_client(settings) as client:
        token = str(client.get("/api/v1/local-session").json()["token"])
        client.get(api.path("resources"), headers={"X-GDP-Session": token, "Origin": ORIGIN})
        recorder.wait_for(4)
    assert recorder.calls[-1] == 1280 and len(cache_files(api)) == 6


def test_read_only_observation_neither_prepares_storage_nor_fills_thumbnails(
    thumb_api: WorkspaceAPI, recorder: Recorder
) -> None:
    api = thumb_api
    upload(api)
    recorder.wait_for(3)
    for path in cache_files(api):
        path.unlink()
    journal = api.repo.parent / "state/workspace/storage.json"
    journal.unlink()  # a project whose journal was never prepared here
    with open_client(api.settings) as client:
        token = str(client.get("/api/v1/local-session").json()["token"])
        headers = {"X-GDP-Session": token, "Origin": ORIGIN}
        observed = client.get(api.path("diagnostics"), headers=headers)
        assert observed.status_code == 200 and observed.json()["storage"]["journal"] == "uninitialized"
        time.sleep(0.3)
        assert len(recorder.calls) == 3 and not journal.exists()
        # Opening the project afterwards still fills the missing thumbnails, once.
        assert client.get(api.path("resources"), headers=headers).status_code == 200
        recorder.wait_for(6)
        assert client.get(api.path("resources"), headers=headers).status_code == 200
        recorder.wait_for(6)


def test_request_makes_a_missing_thumbnail_and_reports_reasons(thumb_api: WorkspaceAPI,
                                                               recorder: Recorder) -> None:
    api = thumb_api
    asset_id = upload(api)
    recorder.wait_for(3)
    for path in cache_files(api):
        path.unlink()
    response = thumbnail(api, asset_id, 320)
    assert response.status_code == 200 and recorder.calls[-1] == 320  # type: ignore[attr-defined]
    assert thumbnail(api, asset_id, 300).status_code == 422  # type: ignore[attr-defined]
    # Not an image.
    other = upload(api, b"plain text, not media", original_filename="notes.txt", description="")
    response = thumbnail(api, other, 320)
    assert response.json()["detail"]["details"] == {"reason": "unsupported_type"}  # type: ignore[attr-defined]
    # The original file is missing (e.g. an LFS object that is not here): not cached.
    api.commit_all()  # a deleted pending file would instead stop reads for recovery
    blob = api.get(f"assets/{asset_id}")["asset"]["blob"]
    original = api.repo / f"assets/blobs/{blob['sha256'][:2]}/{blob['sha256']}.{blob['extension']}"
    saved = original.read_bytes()
    original.unlink()
    for path in cache_files(api):
        path.unlink()
    response = thumbnail(api, asset_id, 640)
    assert response.status_code == 404  # type: ignore[attr-defined]
    assert response.json()["detail"]["details"] == {"reason": "content_missing"}  # type: ignore[attr-defined]
    assert cache_files(api) == []
    original.write_bytes(saved)
    assert thumbnail(api, asset_id, 640).status_code == 200  # type: ignore[attr-defined]


def test_generator_unavailable_keeps_originals_and_queues_nothing(thumb_api: WorkspaceAPI,
                                                                  recorder: Recorder) -> None:
    api = thumb_api
    recorder.status_value = ("not_installed", "")
    asset_id = upload(api)
    time.sleep(0.2)
    assert recorder.calls == []
    response = thumbnail(api, asset_id, 320)
    assert response.status_code == 404  # type: ignore[attr-defined]
    assert response.json()["detail"]["details"] == {"reason": "generator_unavailable"}  # type: ignore[attr-defined]
    assert api.client.get(api.get(f"assets/{asset_id}")["content_url"]).content == PNG


def test_thumbnail_authorization_matches_content(thumb_api: WorkspaceAPI, recorder: Recorder) -> None:
    api = thumb_api
    asset_id = upload(api)
    recorder.wait_for(3)
    path = api.path(f"assets/{asset_id}/thumbnail?w=320")
    with open_client(api.settings) as stranger:  # no session cookie
        assert stranger.get(path).status_code == 401
    assert api.client.get(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert api.client.get(path, headers={"Origin": "https://evil.test"}).status_code == 403
    second = api.client.post("/api/v1/projects", headers=api.headers(), json={
        "name": "다른 프로젝트", "parent_path": str(api.settings.default_parent),
        "folder_name": "different-originals",
    })
    assert second.status_code == 201
    other = f"/api/v1/projects/{second.json()['id']}/assets/{asset_id}/thumbnail?w=320"
    assert api.client.get(other).status_code == 404
    assert api.client.head(other).status_code == 404


@pytest.mark.skipif(not INSTALLED, reason="gdp-thumbnails is installed only with the aarch64 locks")
def test_installed_generator_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GDP_THUMBNAIL_PREGENERATE", "1")
    parent = tmp_path / "local"
    parent.mkdir()
    settings = ProjectSettings(state_dir=tmp_path / "registry", default_parent=parent)
    with open_client(settings) as client:
        token = str(client.get("/api/v1/local-session").json()["token"])
        created = client.post("/api/v1/projects", json={
            "name": "실제 생성", "parent_path": str(parent), "folder_name": "originals",
        }, headers={"Origin": ORIGIN, "X-GDP-Session": token, "Idempotency-Key": new_id("req")})
        api = WorkspaceAPI(client, settings, created.json()["id"], Path(created.json()["local_path"]), token)
        asset_id = upload(api)
        response = thumbnail(api, asset_id, 320)
        assert response.status_code == 200, response.text  # type: ignore[attr-defined]
        assert response.headers["content-type"] in {"image/jpeg", "image/webp"}  # type: ignore[attr-defined]
        assert int(response.headers["x-thumbnail-width"]) <= 320  # type: ignore[attr-defined]
    assert os.path.isdir(settings.state_dir / "thumbnail-cache" / api.project_id)
