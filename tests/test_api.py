"""Exercise the local API, codec and session boundary without provider calls."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from gdp import api
from gdp.codec import parse_document

pytestmark = pytest.mark.integration


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(api.create_app(), base_url="http://127.0.0.1:8765") as test_client:
        yield test_client


@pytest.fixture
def session_headers(client: TestClient) -> dict[str, str]:
    response = client.get("/api/m0/session")
    assert response.status_code == 200
    token = response.json()["token"]
    assert isinstance(token, str) and len(token) >= 32
    return {"X-GDP-Session": token}


@pytest.fixture
def example_bytes() -> bytes:
    return (api.ROOT / "examples/documents/reference.md").read_bytes()


def replacement_input(source: bytes, body: str) -> dict[str, str]:
    selected = next(block for block in parse_document(source).blocks if block.id == "blk_overview")
    return {
        "source": source.decode("utf-8"),
        "block_id": "blk_overview",
        "expected_digest": selected.digest,
        "body": body,
    }


@pytest.mark.parametrize("path", ["example", "diagnostics", "parse", "replace"])
def test_all_data_endpoints_require_session(
    client: TestClient, path: str, example_bytes: bytes
) -> None:
    if path in {"parse", "replace"}:
        response = client.post(f"/api/m0/{path}", json=replacement_input(example_bytes, "새 예제"))
    else:
        response = client.get(f"/api/m0/{path}")
    assert response.status_code == 401


def test_session_token_is_scoped_to_app_instance_and_never_accepted_in_query(
    client: TestClient, session_headers: dict[str, str]
) -> None:
    token = session_headers["X-GDP-Session"]
    assert client.get("/api/m0/example", params={"token": token}).status_code == 401
    assert client.get("/api/m0/example", headers={"X-GDP-Session": "wrong"}).status_code == 401
    with TestClient(api.create_app(), base_url="http://127.0.0.1:8765") as other:
        assert other.get("/api/m0/example", headers=session_headers).status_code == 401
        assert other.get("/api/m0/session").json()["token"] != token


def test_non_ascii_session_header_is_rejected_without_server_error(client: TestClient) -> None:
    response = client.get("/api/m0/example", headers=[(b"x-gdp-session", b"\xff")])
    assert response.status_code == 401


@pytest.mark.parametrize(
    "origin",
    [
        "https://attacker.example",
        "null",
        "http://127.0.0.1:9999",
        "http://localhost.attacker.example:5173",
    ],
)
def test_foreign_origins_cannot_acquire_session_or_use_codec(
    client: TestClient, session_headers: dict[str, str], origin: str
) -> None:
    assert client.get("/api/m0/session", headers={"Origin": origin}).status_code == 403
    response = client.post(
        "/api/m0/parse", headers={**session_headers, "Origin": origin}, json={"source": "example"}
    )
    assert response.status_code == 403


def test_browser_cross_site_signal_blocks_even_without_origin(client: TestClient) -> None:
    assert (
        client.get("/api/m0/session", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    )


@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1.evil.example", "testserver"])
def test_untrusted_host_cannot_acquire_session(client: TestClient, host: str) -> None:
    assert client.get("/api/m0/session", headers={"Host": host}).status_code == 400


@pytest.mark.parametrize("origin", sorted(api.ALLOWED_ORIGINS))
def test_allowed_local_origins_can_use_api(
    client: TestClient, session_headers: dict[str, str], origin: str
) -> None:
    response = client.get("/api/m0/example", headers={**session_headers, "Origin": origin})
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_session_response_is_not_cacheable(client: TestClient) -> None:
    response = client.get("/api/m0/session")
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_example_and_parse_preserve_original_utf8_bytes_and_directive_ids(
    client: TestClient, session_headers: dict[str, str], example_bytes: bytes
) -> None:
    response = client.get("/api/m0/example", headers=session_headers)
    assert response.status_code == 200
    example = response.json()
    assert example["source"].encode("utf-8") == example_bytes
    assert example["digest"] == hashlib.sha256(example_bytes).hexdigest()
    assert example["metadata"]["id"] == "doc_example"
    parsed = client.post(
        "/api/m0/parse", headers=session_headers, json={"source": example["source"]}
    )
    assert parsed.status_code == 200
    assert parsed.json() == example
    blocks = {block["id"]: block for block in example["blocks"] if block["id"] is not None}
    assert blocks["blk_reference"]["attrs"] == {"asset": "asset_reference"}
    assert blocks["blk_monsters"]["attrs"] == {"sheet": "sheet_monsters", "view": "view_monsters"}
    assert blocks["blk_unknown"]["editable"] is False


def test_parse_preserves_bom_crlf_and_missing_frontmatter_diagnostic(
    client: TestClient, session_headers: dict[str, str], example_bytes: bytes
) -> None:
    source = "\ufeff" + example_bytes.decode("utf-8").replace("\n", "\r\n")
    response = client.post("/api/m0/parse", headers=session_headers, json={"source": source})
    assert response.status_code == 200
    assert response.json()["source"] == source
    raw = "지원 밖 원문  \r\n:::future-directive\r\n원문\r\n:::\r\n"
    response = client.post("/api/m0/parse", headers=session_headers, json={"source": raw})
    assert response.status_code == 200
    result = response.json()
    assert result["source"] == raw
    assert result["diagnostics"]
    assert all(block["editable"] is False for block in result["blocks"])


def test_replace_changes_only_requested_block_and_does_not_persist(
    client: TestClient, session_headers: dict[str, str], example_bytes: bytes
) -> None:
    request = replacement_input(example_bytes, "## 바꾼 제목\n한글 조건: 체력 120, 보스 제외.\n")
    response = client.post("/api/m0/replace", headers=session_headers, json=request)
    assert response.status_code == 200
    updated = response.json()
    source = updated["source"].encode("utf-8")
    before = next(
        block for block in parse_document(example_bytes).blocks if block.id == "blk_overview"
    )
    assert (
        source
        == example_bytes[: before.body_start]
        + request["body"].encode("utf-8")
        + example_bytes[before.body_end :]
    )
    assert updated["digest"] != hashlib.sha256(example_bytes).hexdigest()
    assert (api.ROOT / "examples/documents/reference.md").read_bytes() == example_bytes
    assert (
        client.get("/api/m0/example", headers=session_headers).json()["source"].encode("utf-8")
        == example_bytes
    )


def test_replace_unchanged_body_returns_exact_source(
    client: TestClient, session_headers: dict[str, str], example_bytes: bytes
) -> None:
    before = next(
        block for block in parse_document(example_bytes).blocks if block.id == "blk_overview"
    )
    response = client.post(
        "/api/m0/replace",
        headers=session_headers,
        json=replacement_input(example_bytes, before.body),
    )
    assert response.status_code == 200
    assert response.json()["source"].encode("utf-8") == example_bytes
    assert response.json()["digest"] == hashlib.sha256(example_bytes).hexdigest()


def test_stale_digest_is_412_and_unknown_block_is_422(
    client: TestClient, session_headers: dict[str, str], example_bytes: bytes
) -> None:
    request = replacement_input(example_bytes, "대체")
    request["expected_digest"] = "0" * 64
    response = client.post("/api/m0/replace", headers=session_headers, json=request)
    assert response.status_code == 412
    assert "stale" in response.json()["detail"]
    request["block_id"] = "blk_missing"
    assert client.post("/api/m0/replace", headers=session_headers, json=request).status_code == 422


@pytest.mark.parametrize("block_id", ["blk_unknown", "blk_monsters"])
def test_read_only_blocks_cannot_be_replaced(
    client: TestClient, session_headers: dict[str, str], example_bytes: bytes, block_id: str
) -> None:
    block = next(block for block in parse_document(example_bytes).blocks if block.id == block_id)
    response = client.post(
        "/api/m0/replace",
        headers=session_headers,
        json={
            "source": example_bytes.decode("utf-8"),
            "block_id": block_id,
            "expected_digest": block.digest,
            "body": "무단 대체",
        },
    )
    assert response.status_code == 422
    assert "read-only" in response.json()["detail"]


@pytest.mark.parametrize(
    "body", ["<script>alert(1)</script>", ":::gd-block{#blk_injected}\n추가\n:::\n"]
)
def test_unsupported_html_or_nested_directives_are_rejected(
    client: TestClient, session_headers: dict[str, str], example_bytes: bytes, body: str
) -> None:
    response = client.post(
        "/api/m0/replace", headers=session_headers, json=replacement_input(example_bytes, body)
    )
    assert response.status_code == 422


def test_unknown_fields_file_paths_and_limits_are_rejected(
    client: TestClient, session_headers: dict[str, str], tmp_path: Path
) -> None:
    target = tmp_path / "must-not-exist.md"
    for payload in (
        {"source": "example", "path": str(target)},
        {"source": "example", "shell": "echo untrusted"},
        {"source": "x" * 512_001},
        {"source": 123},
    ):
        response = client.post("/api/m0/parse", headers=session_headers, json=payload)
        assert response.status_code == 422
    assert not target.exists()


def test_diagnostics_report_real_sqlite_and_stubbed_blocked_provider(
    client: TestClient, session_headers: dict[str, str]
) -> None:
    response = client.get("/api/m0/diagnostics", headers=session_headers)
    assert response.status_code == 200
    report = response.json()
    assert report["phase"] == "M0"
    assert report["persistent_storage"] is False
    assert report["fts5"] is True
    assert report["cli"]["safe_to_run"] is False
    assert report["cli"]["execution_blocked"] is True
    assert report["cli"]["model_invoked"] is False
    assert report["cli"]["scope"] == "internal_execution_disabled"
