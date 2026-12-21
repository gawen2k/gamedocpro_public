"""Image uploads through MCP with one-time tickets (ADR 0118 stage 2).

``start_media_upload`` returns a ticket, the client PUTs the bytes to the loopback backend with
that ticket, and ``complete_media_upload`` saves the asset (optionally inserting it into a
document in the same save). Real local app, Git originals.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import gdp.planning_media as planning_media
import pytest
from test_asset_api import PNG
from test_planning_documents import document_path, error, key, ok, read_document
from test_planning_local import issue, local_api  # noqa: F401 - local_api is a fixture
from test_planning_media_insert import text_document
from test_workspace_api import WorkspaceAPI, git

pytestmark = pytest.mark.integration
SHA = hashlib.sha256(PNG).hexdigest()


@pytest.fixture(autouse=True)
def fresh_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(planning_media, "LIMITER", planning_media.UploadLimiter())


def declare(api: WorkspaceAPI, token: str, label: str, content: bytes = PNG, **extra: Any) -> dict[str, Any]:
    return ok(api, token, "start_media_upload", request_key=key(label), filename="map.png",
              size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest(), title="북쪽 숲 지도",
              description="북쪽 숲 입구의 지형도", storage_mode="plain_git", **extra)


def put(api: WorkspaceAPI, ticket: dict[str, Any], content: bytes = PNG, **headers: str) -> Any:
    target = urlsplit(ticket["url"])
    return api.client.put(target.path + "?" + target.query, content=content, headers={**ticket["headers"], **headers})


def test_upload_then_complete_with_insert_saves_one_uncommitted_change(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    document_id, first, _ = text_document(api)
    head = git(api.repo, "rev-parse", "HEAD")
    started = declare(api, token, "upload-happy")
    ticket = started["upload"]
    assert started["state"] == "started" and started["max_bytes"] == 8 * 1024 * 1024
    assert ticket["method"] == "PUT" and ticket["headers"]["Authorization"] == "Bearer " + ticket["upload_token"]
    assert urlsplit(ticket["url"]).path == f"/api/v1/projects/{api.project_id}/mcp-uploads/{started['upload_id']}"
    sent = put(api, ticket)
    assert sent.status_code == 200, sent.text
    assert sent.json() == {"upload_id": started["upload_id"], "state": "uploaded", "size_bytes": len(PNG), "sha256": SHA}
    # The plain ticket is never stored, only its hash, and it is cleared after use.
    [record] = list(api.repo.parent.rglob(f"uploads/{started['upload_id']}/upload.json"))
    assert ticket["upload_token"] not in record.read_text()
    _, digest = read_document(api, token, document_id)
    done = ok(api, token, "complete_media_upload", request_key=key("upload-happy-done"), upload_id=started["upload_id"],
              insert={"document_id": document_id, "expected_digest": digest, "after_block_id": first,
                      "context": "지역 지도", "align": "right"})
    assert (done["saved"], done["committed"], done["replayed"]) == (True, False, False)
    assert done["asset_id"] == started["asset_id"]
    [block] = done["media_block_ids"]
    assert done["document"]["document_id"] == document_id and done["document"]["digest"]
    asset = api.get(f"assets/{done['asset_id']}")
    assert asset["asset"]["title"] == "북쪽 숲 지도" and asset["asset"]["description"] == "북쪽 숲 입구의 지형도"
    assert asset["asset"]["blob"]["sha256"] == SHA and asset["display"] == "image"
    assert [item["block_id"] for item in asset["references"]] == [block]
    source = document_path(api, document_id).read_text()
    assert f':::gd-media{{#{block} align="right" asset="{done["asset_id"]}"}}\n지역 지도\n:::' in source
    assert git(api.repo, "rev-parse", "HEAD") == head  # saving is not committing
    # The same request replays; another request cannot complete it again.
    again = ok(api, token, "complete_media_upload", request_key=key("upload-happy-done"), upload_id=started["upload_id"],
               insert={"document_id": document_id, "expected_digest": digest, "after_block_id": first})
    assert again["replayed"] is True and again["asset_id"] == done["asset_id"] and again["media_block_ids"] == [block]
    other = error(api, token, "complete_media_upload", request_key=key("upload-happy-other"), upload_id=started["upload_id"])
    assert (other["code"], other["status"]) == ("upload_complete", 409)


def test_ticket_is_single_use_bound_to_its_connection_and_expires(local_api: WorkspaceAPI,  # noqa: F811
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    api = local_api
    grant = issue(api, "write")
    token = grant["token"]
    ticket = declare(api, token, "upload-ticket")["upload"]
    assert put(api, ticket, Origin="http://127.0.0.1:5173").status_code == 403  # browsers cannot use it
    wrong = dict(ticket, headers={**ticket["headers"], "Authorization": "Bearer " + "A" * 43})
    assert put(api, wrong).status_code == 401
    assert put(api, ticket, **{"Content-Type": "image/png"}).status_code == 415
    assert put(api, ticket).status_code == 200
    used = put(api, ticket)
    assert (used.status_code, used.json()["detail"]["code"]) == (409, "upload_ticket_used")
    # A retry of the start rotates the ticket of an unsent upload; the old one stops working.
    first = declare(api, token, "upload-rotate")
    second = declare(api, token, "upload-rotate")
    assert (second["upload_id"], second["asset_id"]) == (first["upload_id"], first["asset_id"])
    assert put(api, first["upload"]).status_code == 401
    # Expired tickets and tickets of a revoked connection are refused.
    later = datetime.now(UTC) + timedelta(minutes=16)
    monkeypatch.setattr(planning_media, "_now", lambda: later)
    expired = put(api, second["upload"])
    assert (expired.status_code, expired.json()["detail"]["code"]) == (410, "upload_expired")
    monkeypatch.undo()
    monkeypatch.setattr(planning_media, "LIMITER", planning_media.UploadLimiter())
    third = declare(api, token, "upload-revoked")["upload"]
    assert api.post(f"planning/local/tokens/{grant['id']}/revoke", {}).status_code == 204
    gone = put(api, third)
    assert (gone.status_code, gone.json()["detail"]["code"]) == (403, "authorization_changed")


def test_bytes_size_hash_and_image_type_are_checked(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    started = declare(api, token, "upload-size")
    short = put(api, started["upload"], content=PNG[:-1])
    assert short.status_code == 413  # Content-Length differs from the declaration
    changed = PNG[:-1] + bytes([PNG[-1] ^ 1])
    mismatch = put(api, started["upload"], content=changed)
    assert (mismatch.status_code, mismatch.json()["detail"]["code"]) == (409, "upload_hash")
    assert put(api, started["upload"]).status_code == 200  # the ticket survives a failed transfer
    text = b"plain text, not an image at all"
    declared = declare(api, token, "upload-text", content=text)
    refused = put(api, declared["upload"], content=text)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (422, "unsupported_media_type")
    early = error(api, token, "complete_media_upload", request_key=key("upload-text-done"), upload_id=declared["upload_id"])
    assert (early["code"], early["status"]) == ("attachment_incomplete", 409)
    too_big = error(api, token, "start_media_upload", request_key=key("upload-big"), filename="huge.png",
                    size_bytes=8 * 1024 * 1024 + 1, sha256=SHA, title="큰 그림", storage_mode="plain_git")
    assert too_big["status"] == 422


def test_complete_without_insert_and_retry_after_a_stale_document(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    document_id, first, _ = text_document(api)
    started = declare(api, token, "upload-stale")
    assert put(api, started["upload"]).status_code == 200
    stale = error(api, token, "complete_media_upload", request_key=key("upload-stale-1"), upload_id=started["upload_id"],
                  insert={"document_id": document_id, "expected_digest": "0" * 64, "after_block_id": first})
    assert stale["status"] == 412
    original = document_path(api, document_id).read_bytes()
    assert api.client.get(api.path(f"assets/{started['asset_id']}"), headers=api.headers()).status_code == 404
    _, digest = read_document(api, token, document_id)
    done = ok(api, token, "complete_media_upload", request_key=key("upload-stale-2"), upload_id=started["upload_id"],
              insert={"document_id": document_id, "expected_digest": digest, "after_block_id": first})
    assert done["saved"] and len(done["media_block_ids"]) == 1
    assert document_path(api, document_id).read_bytes() != original
    # Without insert the image is saved as a media asset only.
    plain = declare(api, token, "upload-plain")
    assert put(api, plain["upload"]).status_code == 200
    saved = ok(api, token, "complete_media_upload", request_key=key("upload-plain-done"), upload_id=plain["upload_id"])
    assert saved["media_block_ids"] == [] and saved["document"] is None
    assert api.get(f"assets/{saved['asset_id']}")["references"] == []


def test_open_ticket_limit_and_read_scope(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    for number in range(planning_media.MAX_OPEN_TICKETS):
        declare(api, token, f"upload-open-{number}")
    limited = error(api, token, "start_media_upload", request_key=key("upload-open-x"), filename="map.png",
                    size_bytes=len(PNG), sha256=SHA, title="지도", storage_mode="plain_git")
    assert (limited["code"], limited["status"]) == ("upload_rate_limited", 429)
    reader = issue(api, "read")["token"]
    from test_planning_local import rpc
    denied = rpc(api, reader, "tools/call", name="start_media_upload", arguments={
        "project_id": api.project_id, "request_key": key("upload-read"), "filename": "map.png",
        "size_bytes": len(PNG), "sha256": SHA, "title": "지도"})
    assert denied.status_code == 403
