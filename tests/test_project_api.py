"""Project HTTP authentication boundaries and real initialization round trips."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from gdp.api import create_app
from gdp.project_config import ProjectSettings

pytestmark = pytest.mark.integration
ORIGIN = "http://127.0.0.1:5173"


@dataclass
class ProjectAPI:
    client: TestClient
    settings: ProjectSettings
    token: str

    def local_headers(self) -> dict[str, str]:
        return {
            "Origin": ORIGIN,
            "X-GDP-Session": self.token,
            "Idempotency-Key": "local-create-request",
        }

    def local_payload(self) -> dict[str, str]:
        return {
            "name": "로컬 기획",
            "parent_path": str(self.settings.default_parent),
            "folder_name": "new-project",
        }


@pytest.fixture
def project_api(tmp_path: Path) -> Iterator[ProjectAPI]:
    parent = tmp_path / "local"
    parent.mkdir()
    settings = ProjectSettings(state_dir=tmp_path / "state", default_parent=parent)
    with TestClient(create_app(project_settings=settings), base_url="http://127.0.0.1:8765") as client:
        yield ProjectAPI(client, settings, str(client.get("/api/v1/local-session").json()["token"]))


def test_local_creation_listing_and_open(project_api: ProjectAPI) -> None:
    api = project_api
    response = api.client.post(
        "/api/v1/projects", headers=api.local_headers(), json=api.local_payload()
    )
    assert response.status_code == 201, response.text
    created = response.json()
    assert Path(created["local_path"]).is_dir()
    headers = api.local_headers()
    assert (
        api.client.get("/api/v1/projects", headers=headers).json()["items"][0]["id"]
        == created["id"]
    )
    assert api.client.get(f"/api/v1/projects/{created['id']}", headers=headers).status_code == 200
    assert (
        api.client.post(
            f"/api/v1/projects/{created['id']}/open", headers=headers, json={}
        ).status_code
        == 200
    )


@pytest.mark.parametrize("name", ["   ", "줄\n바꿈", "이름\x00"])
def test_invalid_project_names_are_422_and_do_not_initialize(
    project_api: ProjectAPI, name: str
) -> None:
    response = project_api.client.post(
        "/api/v1/projects",
        headers=project_api.local_headers(),
        json={**project_api.local_payload(), "name": name},
    )
    assert response.status_code == 422
    assert list(project_api.settings.default_parent.iterdir()) == []


@pytest.mark.parametrize("route", ["/projects", "/local/directories", "/projects/proj_unknown"])
def test_local_routes_require_the_local_token(
    project_api: ProjectAPI, route: str
) -> None:
    assert project_api.client.get(f"/api/v1{route}").status_code == 401


@pytest.mark.parametrize(
    "missing,status", [("Origin", 403), ("X-GDP-Session", 401), ("Idempotency-Key", 422)]
)
def test_local_create_requires_origin_session_and_idempotency(
    project_api: ProjectAPI, missing: str, status: int
) -> None:
    headers = project_api.local_headers()
    del headers[missing]
    response = project_api.client.post(
        "/api/v1/projects", headers=headers, json=project_api.local_payload()
    )
    assert response.status_code == status
    assert list(project_api.settings.default_parent.iterdir()) == []


def test_cross_site_read_and_oversized_create_do_not_expose_or_write_files(
    project_api: ProjectAPI,
) -> None:
    api = project_api
    assert (
        api.client.get("/api/v1/config", headers={"Origin": "https://evil.example"}).status_code
        == 403
    )
    assert (
        api.client.get(
            "/api/v1/local-session", headers={"Sec-Fetch-Site": "cross-site"}
        ).status_code
        == 403
    )
    response = api.client.post(
        "/api/v1/projects",
        headers=api.local_headers(),
        json={**api.local_payload(), "description": "private-marker" * 2000},
    )
    assert response.status_code == 413
    assert "private-marker" not in response.text
    assert list(api.settings.default_parent.iterdir()) == []
