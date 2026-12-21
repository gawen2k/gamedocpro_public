"""The local runner serves the built screen and the API together, on loopback only."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from gdp.local_app import create_local_app
from gdp.project_config import ProjectSettings


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text('<script type="module" src="/assets/app.js"></script>')
    (dist / "assets/app.js").write_text("export {};")
    (dist / "secret.txt").write_text("secret")
    (dist / "assets/linked.js").symlink_to(dist / "secret.txt")
    settings = ProjectSettings(state_dir=tmp_path / "state", default_parent=tmp_path)
    return TestClient(create_local_app(dist, settings), base_url="http://127.0.0.1:8765")


def test_screen_assets_and_api_share_one_origin(client: TestClient) -> None:
    for page in ("/", "/projects/new", "/p/proj_" + "a" * 32 + "/changes"):
        response = client.get(page)
        assert response.status_code == 200 and "/assets/app.js" in response.text
        assert response.headers["x-frame-options"] == "DENY"
    assert client.get("/assets/app.js").status_code == 200
    assert client.get("/api/v1/config").json().keys() == {"default_parent"}
    assert client.get("/api/v1/ui-version").json()["assets"] == ["/assets/app.js"]


@pytest.mark.parametrize("path", ["/secret.txt", "/assets/linked.js", "/assets/..%2Fsecret.txt", "/assets/none.js",
                                  "/api/v1/unknown", "/docs", "/openapi.json"])
def test_other_files_and_unknown_paths_are_not_served(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404


def test_other_hosts_and_origins_are_refused(client: TestClient) -> None:
    assert client.get("/", headers={"host": "example.com"}).status_code == 400
    assert client.get("/api/v1/config", headers={"origin": "http://example.com"}).status_code == 403
