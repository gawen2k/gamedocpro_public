"""The running screen's build fingerprint and the response headers of the local app."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from gdp.local_app import create_local_app
from gdp.project_config import ProjectSettings
from jsonschema import Draft202012Validator

pytestmark = pytest.mark.integration
ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
def dist(tmp_path: Path) -> Path:
    directory = tmp_path / "dist"
    (directory / "assets").mkdir(parents=True)
    (directory / "index.html").write_text(
        '<!doctype html><title>GameDocPro</title>'
        '<script type="module" src="/assets/main.js"></script>'
        '<link rel="stylesheet" href="/assets/main.css">',
        encoding="utf-8",
    )
    (directory / "assets/main.js").write_text("window.loaded = true;", encoding="utf-8")
    (directory / "assets/main.css").write_text("body { margin: 0; }", encoding="ascii")
    return directory


@pytest.fixture
def client(dist: Path, tmp_path: Path) -> Iterator[TestClient]:
    settings = ProjectSettings(state_dir=tmp_path / "state", default_parent=tmp_path)
    with TestClient(create_local_app(dist, settings), base_url=ORIGIN) as test_client:
        yield test_client


def test_ui_version_matches_its_closed_schema_example_and_current_asset_files(
    client: TestClient, dist: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    schema = json.loads((root / "schemas/ui-version.schema.json").read_text(encoding="utf-8"))
    example = json.loads((root / "examples/ui-version/current.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    response = client.get("/api/v1/ui-version")
    assert response.status_code == 200
    value = response.json()
    Draft202012Validator(schema).validate(value)
    assert value == example
    assert value["assets"] == ["/assets/main.css", "/assets/main.js"]
    for asset in value["assets"]:
        assert (dist / asset.removeprefix("/")).is_file()
        assert client.get(asset).status_code == 200
    assert value["fingerprint"] == hashlib.sha256(
        b'["/assets/main.css","/assets/main.js"]'
    ).hexdigest()
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "set-cookie" not in response.headers
    assert str(dist) not in response.text


def test_ui_version_ignores_external_preloaded_and_lazy_assets_and_normalizes_duplicates(
    client: TestClient, dist: Path,
) -> None:
    before = client.get("/api/v1/ui-version").json()
    (dist / "assets/lazy.css").write_text("body { color: blue; }", encoding="ascii")
    (dist / "index.html").write_text(
        '<title>Unrelated HTML does not change UI identity</title>'
        '<link rel="StyleSheet" href=" /assets/main.css ">'
        '<script type="module" src="/assets/main.js"></script>'
        '<script TYPE=" MODULE " src=" /assets/main.js "></script>'
        '<link rel="stylesheet" href="/assets/main.css">'
        '<script type="module" src="https://external.example/assets/external.js"></script>'
        f'<script type="module" src="{ORIGIN}/assets/absolute.js"></script>'
        '<script type="module" src="assets/relative.js"></script>'
        '<script src="/assets/legacy.js"></script>'
        '<script src="https://static.example.com/beacon.min.js"></script>'
        '<link rel="stylesheet" href="https://external.example/assets/external.css">'
        '<link rel="modulepreload" href="/assets/preloaded.js">'
        '<link rel="preload" as="style" href="/assets/lazy.css">',
        encoding="ascii",
    )
    response = client.get("/api/v1/ui-version")
    assert response.status_code == 200
    assert response.json() == before


def test_ui_version_reads_changed_current_entry_references_without_caching_a_startup_snapshot(
    client: TestClient, dist: Path,
) -> None:
    before = client.get("/api/v1/ui-version").json()
    index = dist / "index.html"
    (dist / "assets/next.css").write_text("body { margin: 1px; }", encoding="ascii")
    index.write_text(index.read_text(encoding="utf-8").replace("main.css", "next.css"), encoding="utf-8")
    response = client.get("/api/v1/ui-version", headers={"If-None-Match": '"old"'})
    assert response.status_code == 200
    assert response.json()["assets"] == ["/assets/main.js", "/assets/next.css"]
    assert response.json()["fingerprint"] != before["fingerprint"]
    assert response.headers["Cache-Control"] == "no-store"


def test_ui_version_allows_a_regular_nested_module_without_a_stylesheet(
    client: TestClient, dist: Path,
) -> None:
    nested = dist / "assets/nested"
    nested.mkdir()
    (nested / "entry-v2.js").write_text("export {};", encoding="ascii")
    (dist / "index.html").write_text(
        '<script type="module" src="/assets/nested/entry-v2.js"></script>', encoding="ascii",
    )
    response = client.get("/api/v1/ui-version")
    assert response.status_code == 200
    assert response.json()["assets"] == ["/assets/nested/entry-v2.js"]


@pytest.mark.parametrize(
    "problem",
    [
        "missing-index", "empty-index", "invalid-utf8", "no-module", "oversized-index",
        "missing-asset", "asset-directory", "asset-symlink", "parent-symlink", "index-symlink",
    ],
)
def test_ui_version_reports_unavailable_builds_without_revealing_paths(
    client: TestClient, dist: Path, tmp_path: Path, problem: str,
) -> None:
    index = dist / "index.html"
    asset = dist / "assets/main.js"
    if problem == "missing-index":
        index.unlink()
    elif problem == "empty-index":
        index.write_bytes(b"")
    elif problem == "invalid-utf8":
        index.write_bytes(b"\xff")
    elif problem == "no-module":
        index.write_text('<link rel="stylesheet" href="/assets/main.css">', encoding="ascii")
    elif problem == "oversized-index":
        index.write_bytes(b" " * (1024 * 1024 + 1))
    elif problem == "missing-asset":
        asset.unlink()
    elif problem == "asset-directory":
        asset.unlink()
        asset.mkdir()
    elif problem == "asset-symlink":
        asset.unlink()
        asset.symlink_to(dist / "assets/main.css")
    elif problem == "parent-symlink":
        other = tmp_path / "other-assets"
        other.mkdir()
        (other / "main.js").write_text("hidden bytes", encoding="ascii")
        asset.unlink()
        (dist / "assets/main.css").unlink()
        (dist / "assets").rmdir()
        (dist / "assets").symlink_to(other, target_is_directory=True)
    elif problem == "index-symlink":
        other = tmp_path / "other.html"
        other.write_text('<script type="module" src="/assets/main.js"></script>', encoding="ascii")
        index.unlink()
        index.symlink_to(other)
    response = client.get("/api/v1/ui-version")
    assert response.status_code == 503
    assert response.headers["Cache-Control"] == "no-store"
    assert "fingerprint" not in response.json()
    assert str(tmp_path) not in response.text


@pytest.mark.parametrize(
    ("tag", "path"),
    [
        ("script", "/assets/../main.js"),
        ("script", "/assets/.hidden/main.js"),
        ("script", "/assets/nested//main.js"),
        ("script", "/assets/%6dain.js"),
        ("script", "/assets/한글.js"),
        ("script", "/assets/main.js?version=1"),
        ("script", "/assets/main.js#fragment"),
        ("script", "/assets/main.css"),
        ("link", "/assets/main.js"),
        ("script", "/assets/" + "x" * 502 + ".js"),
    ],
)
def test_ui_version_rejects_noncanonical_initial_asset_paths(
    client: TestClient, dist: Path, tag: str, path: str,
) -> None:
    index = dist / "index.html"
    extra = (
        f'<script type="module" src="{path}"></script>'
        if tag == "script" else f'<link rel="stylesheet" href="{path}">'
    )
    index.write_text(index.read_text(encoding="utf-8") + extra, encoding="utf-8")
    assert client.get("/api/v1/ui-version").status_code == 503


def test_ui_version_bounds_the_number_of_initial_assets(
    client: TestClient, dist: Path,
) -> None:
    (dist / "index.html").write_text(
        "".join(
            f'<script type="module" src="/assets/entry-{index}.js"></script>'
            for index in range(129)
        ),
        encoding="ascii",
    )
    assert client.get("/api/v1/ui-version").status_code == 503


@pytest.mark.parametrize(
    ("headers", "url", "status"),
    [
        ({"Host": "attacker.example"}, "/api/v1/ui-version", 400),
        ({"Origin": "https://attacker.example"}, "/api/v1/ui-version", 403),
        ({"Sec-Fetch-Site": "cross-site"}, "/api/v1/ui-version", 403),
    ],
)
def test_ui_version_keeps_the_host_and_origin_checks(
    client: TestClient, headers: dict[str, str], url: str, status: int,
) -> None:
    assert client.get(url, headers=headers).status_code == status


@pytest.mark.parametrize(
    ("path", "mode", "destination"),
    [
        ("/api/v1/local-session", "navigate", "document"),
        ("/api/v1/config", "navigate", "document"),
        ("/assets/main.js", "navigate", "document"),
        ("/", "navigate", "iframe"),
        ("/", "cors", "empty"),
    ],
)
def test_cross_site_navigation_exception_does_not_allow_api_iframe_or_fetch(
    client: TestClient, path: str, mode: str, destination: str
) -> None:
    response = client.get(
        path,
        headers={
            "Sec-Fetch-Site": "cross-site",
            "Sec-Fetch-Mode": mode,
            "Sec-Fetch-Dest": destination,
        },
    )
    assert response.status_code == 403


def test_an_external_link_may_open_a_page(client: TestClient) -> None:
    headers = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
    for path in ("/", "/main", "/settings", "/mcp-guide", "/projects/new"):
        opened = client.get(path, headers=headers)
        assert opened.status_code == 200 and "/assets/main.js" in opened.text
        assert client.get(path, headers={**headers, "Origin": "https://attacker.example"}).status_code == 403
