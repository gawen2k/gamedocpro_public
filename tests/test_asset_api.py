"""Real isolated project/Git tests for uploads, atomic media edits and content."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from gdp.api import create_app
from gdp.contracts import new_id
from gdp.project_config import ProjectSettings
from gdp.assets import UploadStore, capabilities

from test_workspace_api import WorkspaceAPI, change_set, document_input, git
from test_project_api import project_api as project_api

pytestmark = pytest.mark.integration
ORIGIN = "http://127.0.0.1:5173"
PNG = (Path(__file__).resolve().parents[1] / "examples/assets/blobs/00/00dac1bbe2d4f31bd6c031d70a098deba4b628975b4bcf6563e98911d1575e69.png").read_bytes()


@pytest.fixture
def media_api(tmp_path: Path) -> Iterator[WorkspaceAPI]:
    parent = tmp_path / "local"
    parent.mkdir()
    settings = ProjectSettings(state_dir=tmp_path / "registry", default_parent=parent)
    with TestClient(create_app(project_settings=settings),
                    base_url="http://127.0.0.1:8765") as client:
        token = str(client.get("/api/v1/local-session").json()["token"])
        created = client.post("/api/v1/projects", json={
            "name": "미디어 시험", "parent_path": str(parent), "folder_name": "originals",
        }, headers={"Origin": ORIGIN, "X-GDP-Session": token, "Idempotency-Key": new_id("req")})
        assert created.status_code == 201, created.text
        yield WorkspaceAPI(client, settings, created.json()["id"], Path(created.json()["local_path"]), token)


def upload_start(api: WorkspaceAPI, content: bytes = PNG, **extra: Any) -> tuple[dict[str, Any], str, dict[str, Any]]:
    asset_id = api.ids("asset")[0]
    key = new_id("req")
    payload = {"request_id": new_id("req"), "asset_id": asset_id, "original_filename": "숲.png",
               "size_bytes": len(content), "title": "숲 입구", "module": "exploration",
               "description": "사용자가 쓴 숲 입구 설명", "tags": ["숲"], "storage_mode": "plain_git", **extra}
    response = api.post("assets/uploads", payload, key=key)
    assert response.status_code == 200, response.text
    return response.json(), key, payload


def send_content(api: WorkspaceAPI, started: dict[str, Any], key: str, content: bytes = PNG) -> None:
    response = api.client.put(api.path(f"assets/uploads/{started['upload_id']}/content"), content=content,
                              headers={**api.headers(key), "Content-Type": "application/octet-stream"})
    assert response.status_code == 200, response.text
    assert response.json()["sha256"] == hashlib.sha256(content).hexdigest()


def finish(api: WorkspaceAPI, started: dict[str, Any], key: str, payload: dict[str, Any]) -> dict[str, Any]:
    response = api.post(f"assets/uploads/{started['upload_id']}/complete", {
        "request_id": payload["request_id"], "expected_sha256": None,
    }, key=key)
    assert response.status_code == 200, response.text
    return response.json()


def upload(api: WorkspaceAPI, content: bytes = PNG, **extra: Any) -> str:
    started, key, payload = upload_start(api, content, **extra)
    send_content(api, started, key, content)
    result = finish(api, started, key, payload)
    assert result["saved"] and not result["synced"]
    return result["asset_id"]


def test_upload_reopen_exact_git_history_metadata_and_native_range_auth(media_api: WorkspaceAPI) -> None:
    api = media_api
    asset_id = upload(api)
    view = api.get(f"assets/{asset_id}")
    assert view["file_status"] == "available"
    assert view["display"] == "image"
    assert view["asset"]["description"] == "사용자가 쓴 숲 입구 설명"
    path = view["content_url"]
    native = api.client.get(path)  # cookie, no custom session header
    assert native.status_code == 200 and native.content == PNG
    assert native.headers["x-content-type-options"] == "nosniff"
    ranged = api.client.get(path, headers={"Range": "bytes=1-8"})
    assert ranged.status_code == 206 and ranged.content == PNG[1:9]
    assert ranged.headers["content-range"] == f"bytes 1-8/{len(PNG)}"
    assert api.client.head(path).headers["content-length"] == str(len(PNG))
    invalid = api.client.get(path, headers={"Range": "bytes=99999-"})
    assert invalid.status_code == 416 and invalid.headers["content-range"] == f"bytes */{len(PNG)}"
    # The cookie does not authenticate metadata or ordinary JSON APIs.
    assert api.client.get(api.path(f"assets/{asset_id}")).status_code == 401
    api.commit_all()
    raw = api.repo / f"assets/meta/{asset_id}.json"
    assert json.loads(raw.read_text())["id"] == asset_id
    blob = view["asset"]["blob"]
    blob_relative = f"assets/blobs/{blob['sha256'][:2]}/{blob['sha256']}.{blob['extension']}"
    captured = subprocess.run(["git", "show", f"HEAD:{blob_relative}"], cwd=api.repo,
                              capture_output=True, check=True).stdout
    assert captured == PNG
    with TestClient(create_app(project_settings=api.settings),
                    base_url="http://127.0.0.1:8765") as reopened:
        token = reopened.get("/api/v1/local-session").json()["token"]
        saved = reopened.get(api.path(f"assets/{asset_id}"), headers={"X-GDP-Session": token})
        assert saved.status_code == 200 and saved.json()["asset"]["blob"] == blob
        assert reopened.get(path).content == PNG


def test_unsupported_html_svg_and_spoofed_extension_are_preserved_as_downloads(media_api: WorkspaceAPI) -> None:
    content = b"<svg><script>window.bad=true</script></svg>"
    asset_id = upload(media_api, content, original_filename="malicious.png", description="")
    view = media_api.get(f"assets/{asset_id}")
    assert view["asset"]["kind"] == "file" and view["asset"]["description_status"] == "missing"
    assert view["display"] == "download"
    response = media_api.client.get(view["content_url"])
    assert response.content == content
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"].startswith("attachment;")
    assert "sandbox" in response.headers["content-security-policy"]


def test_upload_completion_replay_and_duplicate_content_do_not_create_another_asset(media_api: WorkspaceAPI) -> None:
    api = media_api
    started, key, payload = upload_start(api)
    replay = api.post("assets/uploads", payload, key=key)
    assert replay.json()["upload_id"] == started["upload_id"]
    send_content(api, started, key)
    send_content(api, started, key)
    first = finish(api, started, key, payload)
    api.commit_all()
    head = git(api.repo, "rev-parse", "HEAD")
    replay = finish(api, started, key, payload)
    assert replay["generation"] == first["generation"]
    assert git(api.repo, "rev-parse", "HEAD") == head
    assert len(list((api.repo / "assets/meta").glob("*.json"))) == 1
    changed = api.post("assets/uploads", {**payload, "description": "changed"}, key=key)
    assert changed.status_code == 409


def test_media_insert_and_selected_replacement_preserve_other_reference_and_description(media_api: WorkspaceAPI) -> None:
    api = media_api
    first = upload(api)
    created_payload = document_input(api)
    first_block, second_block = api.ids("blk", "blk")
    created_payload["blocks"] = [
        {"id": first_block, "kind": "gd-media", "attrs": {"asset": first}, "body": "첫 사용 맥락\n"},
        {"id": second_block, "kind": "gd-media", "attrs": {"asset": first}, "body": "둘째 사용 맥락\n"},
    ]
    document_id = created_payload["metadata"]["id"]
    response = api.post("documents", created_payload)
    assert response.status_code == 200, response.text
    document = api.get(f"documents/{document_id}")
    target_block = next(block for block in document["blocks"] if block["id"] == first_block)
    original_asset = api.get(f"assets/{first}")
    replacement = upload(api, PNG + b"new", description="", tags=[], inherit_asset_id=first,
                         inherit_asset_digest=original_asset["digest"], replace_target={
                             "kind": "block", "resource_id": document_id, "block_id": first_block,
                             "digest": target_block["digest"],
                         })
    updated = api.get(f"documents/{document_id}")
    by_id = {block["id"]: block for block in updated["blocks"]}
    assert by_id[first_block]["attrs"]["asset"] == replacement
    assert by_id[second_block]["attrs"]["asset"] == first
    assert "첫 사용 맥락" in updated["source"] and "둘째 사용 맥락" in updated["source"]
    replaced = api.get(f"assets/{replacement}")["asset"]
    assert replaced["description"] == original_asset["asset"]["description"]
    assert replaced["description_status"] == "needs_review" and replaced["tags"] == ["숲"]
    new_block = api.ids("blk")[0]
    inserted = upload(api, PNG + b"third", insert_target={
        "document_id": document_id, "expected_digest": updated["digest"], "block_id": new_block,
        "after_block_id": second_block, "body": "새 사용 맥락",
    })
    doc = api.get(f"documents/{document_id}")
    inserted_block = next(block for block in doc["blocks"] if block["id"] == new_block)
    assert inserted_block["attrs"]["asset"] == inserted


def test_stale_upload_target_refuses_new_asset_and_preserves_existing_bytes(media_api: WorkspaceAPI) -> None:
    api = media_api
    body = document_input(api)
    assert api.post("documents", body).status_code == 200
    document_id = body["metadata"]["id"]
    block_id = api.ids("blk")[0]
    started, key, payload = upload_start(api, insert_target={
        "document_id": document_id, "expected_digest": "0" * 64,
        "block_id": block_id, "after_block_id": None, "body": "",
    })
    document_path = api.repo / api.get(f"resources/{document_id}")["path"]
    before = document_path.read_bytes()
    send_content(api, started, key)
    response = api.post(f"assets/uploads/{started['upload_id']}/complete", {
        "request_id": payload["request_id"],
    }, key=key)
    assert response.status_code == 412, response.text
    assert not (api.repo / f"assets/meta/{payload['asset_id']}.json").exists()
    assert document_path.read_bytes() == before


def test_description_stale_preserves_input_and_uploaded_content(media_api: WorkspaceAPI) -> None:
    api = media_api
    asset_id = upload(api)
    view = api.get(f"assets/{asset_id}")
    payload = {"request_id": new_id("req"), "expected_digest": view["digest"],
               "description": "수정한 사용자 설명", "tags": ["강화"], "source_capture_id": None}
    response = api.client.patch(api.path(f"assets/{asset_id}/description"), json=payload, headers=api.headers())
    assert response.status_code == 200, response.text
    stale = api.client.patch(api.path(f"assets/{asset_id}/description"),
                             json={**payload, "request_id": new_id("req"), "description": "stale"}, headers=api.headers())
    assert stale.status_code == 412
    current = api.get(f"assets/{asset_id}")
    assert current["asset"]["description"] == "수정한 사용자 설명"
    assert api.client.get(current["content_url"]).content == PNG


def test_upload_auth_limits_hash_validation_cancel_and_unknown_ids(media_api: WorkspaceAPI) -> None:
    api = media_api
    started, key, payload = upload_start(api)
    path = api.path(f"assets/uploads/{started['upload_id']}/content")
    no_header = api.client.put(path, content=PNG, headers={"Origin": ORIGIN, "Idempotency-Key": key,
                                                        "Content-Type": "application/octet-stream"})
    assert no_header.status_code == 401
    cross = api.client.put(path, content=PNG, headers={**api.headers(key), "Origin": "https://evil.test",
                                                     "Content-Type": "application/octet-stream"})
    assert cross.status_code == 403
    too_large = api.client.put(path, content=PNG + b"extra", headers={**api.headers(key), "Content-Type": "application/octet-stream"})
    assert too_large.status_code == 413
    send_content(api, started, key)
    bad_hash = api.post(f"assets/uploads/{started['upload_id']}/complete", {
        "request_id": payload["request_id"], "expected_sha256": "0" * 64,
    }, key=key)
    assert bad_hash.status_code == 409
    cancel = api.client.delete(api.path(f"assets/uploads/{started['upload_id']}"), headers=api.headers(key))
    assert cancel.status_code == 204
    cancelled = api.post(f"assets/uploads/{started['upload_id']}/complete", {"request_id": payload["request_id"]}, key=key)
    assert cancelled.status_code == 409
    assert not (api.repo / f"assets/meta/{payload['asset_id']}.json").exists()
    assert api.client.get(api.path("assets/asset_missing"), headers=api.headers()).status_code == 404
    huge = api.post("assets/uploads", {**payload, "request_id": new_id("req"), "size_bytes": 8 * 1024 * 1024 + 1})
    assert huge.status_code == 413


def test_chunked_upload_enforces_declared_size_without_content_length_and_releases_temporary_files(media_api: WorkspaceAPI) -> None:
    api = media_api
    started, key, payload = upload_start(api)
    headers = {**api.headers(key), "Content-Type": "application/octet-stream"}
    path = api.path(f"assets/uploads/{started['upload_id']}/content")
    exceeded = api.client.put(path, content=iter([PNG[:20], PNG[20:], b"extra"]), headers=headers)
    assert "content-length" not in exceeded.request.headers
    assert exceeded.status_code == 413, exceeded.text
    short = api.client.put(path, content=iter([PNG[:-1]]), headers=headers)
    assert "content-length" not in short.request.headers
    assert short.status_code == 409, short.text
    assert not (api.repo / f"assets/meta/{payload['asset_id']}.json").exists()
    for root in (api.repo.parent / "state", api.settings.state_dir):
        assert not list(root.rglob("content.part"))
    send_content(api, started, key)
    assert finish(api, started, key, payload)["saved"]


def test_blob_dedup_uses_distinct_assets_and_keeps_staged_user_file(media_api: WorkspaceAPI) -> None:
    api = media_api
    (api.repo / "user.txt").write_text("user staged bytes")
    git(api.repo, "add", "user.txt")
    # Existing staging is captured as a baseline and never changed by upload.
    before = (api.repo / ".git/index").read_bytes()
    first = upload(api)
    second = upload(api, title="같은 파일의 다른 용도", description="다른 사용자 설명")
    assert first != second
    assert len(list((api.repo / "assets/blobs").glob("*/*.png"))) == 1
    api.commit_all()
    assert (api.repo / ".git/index").read_bytes() == before
    assert "user.txt" not in git(api.repo, "ls-tree", "--name-only", "HEAD").splitlines()


def test_missing_lfs_requires_an_explicit_limited_plain_git_choice(
    media_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("gdp.assets.lfs_executable", lambda: None)
    api = media_api
    assert api.get("assets/capabilities")["lfs_available"] is False
    asset_id = api.ids("asset")[0]
    payload = {"request_id": new_id("req"), "asset_id": asset_id,
               "original_filename": "a.png", "size_bytes": len(PNG), "title": "이미지"}
    blocked = api.post("assets/uploads", payload)
    assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "lfs_required"
    assert not (api.repo / f"assets/meta/{asset_id}.json").exists()
    explicit = api.post("assets/uploads", {**payload, "storage_mode": "plain_git"})
    assert explicit.status_code == 200


def test_abandoned_stream_files_are_reclaimed_and_empty_files_are_preserved(media_api: WorkspaceAPI) -> None:
    api = media_api
    started, key, payload = upload_start(api, b"", description="", original_filename="empty.bin")
    state_root = api.settings.state_dir
    metadata = next(state_root.rglob(started["upload_id"] + "/upload.json"), None)
    if metadata is None:
        # New local projects own state beside repo, rather than in registry.
        metadata = next(api.repo.parent.rglob(started["upload_id"] + "/upload.json"))
    part = metadata.parent / "content.part"
    part.write_bytes(b"abandoned partial file")
    part.chmod(0o600)
    assert api.get("assets/capabilities")["plain_git_max_bytes"] == 8 * 1024 * 1024
    assert not part.exists()
    send_content(api, started, key, b"")
    asset_id = finish(api, started, key, payload)["asset_id"]
    response = api.client.get(api.get(f"assets/{asset_id}")["content_url"])
    assert response.status_code == 200 and response.content == b""
    assert response.headers["content-length"] == "0"


def test_saved_upload_replays_after_receipt_write_failure(
    media_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = media_api
    started, key, payload = upload_start(api)
    send_content(api, started, key)
    original = UploadStore.write
    failed = False

    def fail_receipt(self: UploadStore, record: dict[str, Any], *,
                     permission: Callable[[], None] | None = None) -> None:
        nonlocal failed
        if record["state"] == "complete" and not failed:
            failed = True
            raise OSError("simulated receipt disk failure")
        original(self, record, permission=permission)

    monkeypatch.setattr(UploadStore, "write", fail_receipt)
    response = api.post(f"assets/uploads/{started['upload_id']}/complete", {"request_id": payload["request_id"]}, key=key)
    assert response.status_code == 503
    assert (api.repo / f"assets/meta/{payload['asset_id']}.json").exists()
    generation = api.get("git/status")["generation"]
    replay = finish(api, started, key, payload)
    assert replay["generation"] == generation
    api.commit_all()
    assert len(list((api.repo / "assets/meta").glob("*.json"))) == 1


def test_native_media_cookie_rejects_cross_site_and_same_site_other_origin(media_api: WorkspaceAPI) -> None:
    asset_id = upload(media_api)
    path = media_api.get(f"assets/{asset_id}")["content_url"]
    assert media_api.client.get(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert media_api.client.get(path, headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
    assert media_api.client.get(path, headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert media_api.client.get(path, headers={"Origin": "https://evil.test"}).status_code == 403
    cookie = media_api.client.cookies.get("gdp_local_media")
    media_api.client.cookies.clear()
    assert media_api.client.get(path).status_code == 401
    assert cookie is not None


def test_literal_html_media_context_is_preserved_and_container_injection_is_rejected(media_api: WorkspaceAPI) -> None:
    api = media_api
    document_payload = document_input(api)
    assert api.post("documents", document_payload).status_code == 200
    document_id = document_payload["metadata"]["id"]
    document = api.get(f"documents/{document_id}")
    block_id = api.ids("blk")[0]
    context = '수치 120과  2칸 조건. <script>window.unsafeMedia = true</script>'
    upload(api, insert_target={"document_id": document_id, "expected_digest": document["digest"],
                              "block_id": block_id, "after_block_id": None, "body": context})
    saved = api.get(f"documents/{document_id}")
    block = next(item for item in saved["blocks"] if item["id"] == block_id)
    assert block["kind"] == "gd-media" and block["body"] == context + "\n"
    assert context in saved["source"]
    started, key, payload = upload_start(api, insert_target={
        "document_id": document_id, "expected_digest": saved["digest"],
        "block_id": api.ids("blk")[0], "body": "evil\n:::\n# injected heading",
    })
    send_content(api, started, key)
    rejected = api.post(f"assets/uploads/{started['upload_id']}/complete", {"request_id": payload["request_id"]}, key=key)
    assert rejected.status_code == 422
    assert api.get(f"documents/{document_id}")["source"] == saved["source"]
    assert not (api.repo / f"assets/meta/{payload['asset_id']}.json").exists()


def test_cookie_alone_never_authorizes_description_id_or_upload_writes(media_api: WorkspaceAPI) -> None:
    api = media_api
    asset_id = upload(api)
    view = api.get(f"assets/{asset_id}")
    headers = {"Origin": ORIGIN, "Idempotency-Key": new_id("req")}
    assert api.client.post(api.path("ids"), headers=headers, json={"kinds": ["asset"]}).status_code == 401
    assert api.client.patch(api.path(f"assets/{asset_id}/description"), headers=headers, json={
        "request_id": new_id("req"), "expected_digest": view["digest"],
        "description": "unauthorized", "tags": [], "source_capture_id": None,
    }).status_code == 401
    assert api.client.post(api.path("assets/uploads"), headers=headers, json={
        "request_id": new_id("req"), "asset_id": api.ids("asset")[0],
        "original_filename": "a.png", "size_bytes": len(PNG), "title": "a", "storage_mode": "plain_git",
    }).status_code == 401
    assert api.get(f"assets/{asset_id}")["asset"]["description"] == view["asset"]["description"]


def test_other_project_cannot_read_a_local_asset_or_its_content(media_api: WorkspaceAPI) -> None:
    api = media_api
    asset_id = upload(api)
    second = api.client.post("/api/v1/projects", headers=api.headers(), json={
        "name": "다른 프로젝트", "parent_path": str(api.settings.default_parent),
        "folder_name": "different-originals",
    })
    assert second.status_code == 201
    other = f"/api/v1/projects/{second.json()['id']}/assets/{asset_id}"
    assert api.client.get(other, headers=api.headers()).status_code == 404
    assert api.client.get(other + "/content").status_code == 404
    assert api.client.head(other + "/content").status_code == 404


def test_selected_asset_cell_replacement_uses_row_and_column_ids(media_api: WorkspaceAPI) -> None:
    api = media_api
    original = upload(api)
    sheet_id, col_id, first_row, second_row = api.ids("sheet", "col", "row", "row")
    api.apply(change_set({"op": "create_sheet", "schema": {
        "format_version": 1, "id": sheet_id, "title": "아이콘", "module": "items", "status": "draft",
        "description": "원본 아이콘 참조", "tags": [], "aliases": [], "related_ids": [],
        "columns": [{"id": col_id, "label": "아이콘", "kind": "asset_ref", "description": "",
                     "nullable": False, "editable": True}],
    }}))
    schema = api.get(f"sheets/{sheet_id}/schema")
    api.apply(change_set({"op": "insert_rows", "sheet_id": sheet_id, "expected_schema_digest": schema["digest"],
                          "rows": [{"row_id": row, "status": "draft", "values": {col_id: original}}
                                   for row in (first_row, second_row)]}))
    selected = next(item for item in api.get(f"sheets/{sheet_id}/rows")["rows"] if item["row"]["row_id"] == second_row)
    replacement = upload(api, PNG + b"cell", replace_target={
        "kind": "row", "resource_id": sheet_id, "row_id": second_row,
        "column_id": col_id, "digest": selected["digest"],
    })
    rows = {item["row"]["row_id"]: item["row"]["values"][col_id] for item in api.get(f"sheets/{sheet_id}/rows")["rows"]}
    assert rows == {first_row: original, second_row: replacement}


def test_real_lfs_upload_over_mutation_byte_limit_and_past_git_blob_recovery(media_api: WorkspaceAPI) -> None:
    if not capabilities().lfs_available:
        pytest.skip("The project-owned Git LFS executable was not selected for this run")
    api = media_api
    content = b"ID3" + b"\0" * (17 * 1024 * 1024)
    asset_id = upload(api, content, storage_mode="lfs", original_filename="large.mp3")
    view = api.get(f"assets/{asset_id}")
    assert view["display"] == "audio"
    ranged = api.client.get(view["content_url"], headers={"Range": "bytes=0-15"})
    assert ranged.status_code == 206 and ranged.content == content[:16]
    api.commit_all()
    blob = view["asset"]["blob"]
    path = f"assets/blobs/{blob['sha256'][:2]}/{blob['sha256']}.{blob['extension']}"
    pointer = subprocess.run(["git", "show", f"HEAD:{path}"], cwd=api.repo,
                             capture_output=True, check=True).stdout
    assert pointer.startswith(b"version https://git-lfs.github.com/spec/v1\n")
    assert f"oid sha256:{hashlib.sha256(content).hexdigest()}".encode() in pointer
    oid = git(api.repo, "rev-parse", "HEAD")
    # Read historical content through the storage service, resolving the local
    # LFS object without fetch or relying on current working bytes.
    from gdp.storage import WorkspaceStorage
    from gdp.git_snapshot import GitAuthor
    storage = WorkspaceStorage(api.repo, api.repo.parent / "state/workspace",
                               author=GitAuthor("Test", "test@example.invalid"))
    historical = storage.read_at_commit(oid, path)
    assert historical == content
