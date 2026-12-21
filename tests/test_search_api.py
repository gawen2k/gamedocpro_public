"""Real current-project search, cache and link HTTP boundaries in temporary Git."""

from __future__ import annotations

import json
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any

import pytest
from gdp.contracts import json_digest, new_id

from test_project_api import project_api as project_api
from test_sheet_api import create_sheet
from test_view_api import create_view
from test_workspace_api import WorkspaceAPI, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration


def create_search_doc(api: WorkspaceAPI, *, archived: bool = False) -> tuple[str, str]:
    doc_id, block_id = api.ids("doc", "blk")
    created = api.post("documents", {"request_id": new_id("req"), "metadata": {
        "format_version": 1, "id": doc_id, "title": "강화·합성·숙소", "module": "combat",
        "status": "archived" if archived else "draft", "summary": "강화 수치와 조건", "tags": ["강화", "합성"],
        "aliases": ["ENCHANT", "인챈트"], "related_ids": [],
    }, "blocks": [{"id": block_id, "kind": "gd-block", "body": "강화 비용 001과 숙소 예외는 원문 그대로 유지한다.\n"}]})
    assert created.status_code == 200, created.text
    return doc_id, block_id


def originals(api: WorkspaceAPI) -> dict[str, bytes]:
    return {path.relative_to(api.repo).as_posix(): path.read_bytes()
            for directory in ("docs", "sheets", "assets", "views") if (api.repo / directory).exists()
            for path in (api.repo / directory).rglob("*") if path.is_file()}


def search(api: WorkspaceAPI, query: str, **options: Any) -> dict[str, Any]:
    response = api.post("search", {"query": query, **options})
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    assert response.headers["etag"] == '"' + json_digest(result) + '"'
    return result


def test_korean_short_queries_aliases_and_current_archived_groups_are_explicit(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    current, _ = create_search_doc(api)
    archived, _ = create_search_doc(api, archived=True)
    api.commit_all()
    before = originals(api)
    for query in ("강화", "합성", "숙소", "  enchant  ", "강화"):
        result = search(api, query, kinds=["doc"])
        assert result["total_count"] == result["returned_count"] == 2
        assert result["current_count"] == result["archived_count"] == 1
        assert [hit["resource_id"] for hit in result["items"]] == [current, archived]
        assert [hit["group"] for hit in result["items"]] == ["current", "archived"]
        assert not result["has_more"] and result["next_cursor"] is None
        for hit in result["items"]:
            assert hit["matched_field"] and hit["snippet"] and hit["digest_scope"] == "resource"
            assert hit["reference"]["observed_digest"] == hit["observed_digest"]
            assert all(hit[field] is None for field in ("sheet_id", "block_id", "row_id", "column_id"))
    assert search(api, "강화", kinds=["doc"], archive="current_only")["total_count"] == 1
    assert search(api, "강화", kinds=["doc"], archive="archived_only")["items"][0]["resource_id"] == archived
    assert search(api, "강화", kinds=["doc"], module="other")["total_count"] == 0
    assert search(api, "강화", kinds=["doc"], status="draft")["items"][0]["resource_id"] == current
    assert originals(api) == before


def test_search_pages_bind_query_and_raw_original_manifest_without_duplicate_locations(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    doc_id, _ = create_search_doc(api)
    create_search_doc(api)
    api.commit_all()
    first = search(api, "강화", kinds=["doc"], limit=1)
    assert first["total_count"] == 2 and first["returned_count"] == 1 and first["has_more"]
    second = search(api, "강화", kinds=["doc"], limit=1, cursor=first["next_cursor"])
    assert second["manifest_digest"] == first["manifest_digest"] and second["query_digest"] == first["query_digest"]
    assert second["generation"] == first["generation"]
    assert second["items"][0]["resource_id"] != first["items"][0]["resource_id"]
    assert not second["has_more"]
    wrong_query = api.post("search", {"query": "숙소", "kinds": ["doc"], "limit": 1, "cursor": first["next_cursor"]})
    assert wrong_query.status_code == 422, wrong_query.text
    path = api.repo / api.get(f"resources/{doc_id}")["path"]
    path.write_bytes(path.read_bytes() + b"\n")
    stale = api.post("search", {"query": "강화", "kinds": ["doc"], "limit": 1, "cursor": first["next_cursor"]})
    assert stale.status_code == 412, stale.text
    assert api.get("git/status")["generation"] == first["generation"]


def test_search_and_explicit_rebuild_preserve_originals_head_user_index_and_generation(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    (api.repo / "user-note.txt").write_text("사용자 staging\n", encoding="utf-8")
    git(api.repo, "add", "--", "user-note.txt")
    index = (api.repo / ".git/index").read_bytes()
    create_search_doc(api)
    api.commit_all()
    before = originals(api)
    head = git(api.repo, "rev-parse", "HEAD")
    generation = api.get("git/status")["generation"]
    status = api.get("search/status")
    assert status["cache"]["state"] == "limited" and status["cache"]["reason"]
    rebuilt = api.post("search/rebuild", {})
    assert rebuilt.status_code == 200, rebuilt.text
    assert rebuilt.json()["cache"]["state"] == "rebuilt" and rebuilt.json()["cache"]["fts5"]
    assert rebuilt.headers["etag"] == '"' + json_digest(rebuilt.json()) + '"'
    first = search(api, "강화", kinds=["doc"])
    second = search(api, "강화", kinds=["doc"])
    assert first["manifest_digest"] == second["manifest_digest"]
    assert api.get("search/status")["cache"]["state"] == "ready"
    assert originals(api) == before and git(api.repo, "rev-parse", "HEAD") == head
    assert (api.repo / ".git/index").read_bytes() == index
    assert api.get("git/status")["generation"] == generation
    assert "user-note.txt" not in git(api.repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()


@pytest.mark.parametrize("warm_cache", [False, True], ids=["initial-cache", "warm-cache"])
@pytest.mark.parametrize("damage", ["frontmatter", "utf8"])
def test_invalid_document_sources_are_explicit_http_errors_and_preserve_originals(
    workspace_api: WorkspaceAPI, warm_cache: bool, damage: str,
) -> None:
    api = workspace_api
    (api.repo / "user-note.txt").write_text("사용자 staging은 그대로 둔다.\n", encoding="utf-8")
    git(api.repo, "add", "--", "user-note.txt")
    doc_id, _ = create_search_doc(api)
    api.commit_all()
    relative_path = api.get(f"resources/{doc_id}")["path"]
    path = api.repo / relative_path
    if warm_cache:
        assert search(api, "강화", kinds=["doc"])["total_count"] == 1
        assert api.get("search/status")["cache"]["state"] == "ready"
    else:
        assert api.get("search/status")["cache"]["reason"] == "index_missing"
    source = path.read_bytes()
    if damage == "frontmatter":
        path.write_bytes(source.replace(b"\nformat_version: 1\n", b"\nformat_version: [\n", 1))
    else:
        path.write_bytes(source + b"\xff")
    assert path.read_bytes() != source
    assert api.get("resources")["diagnostics"] == [{"path": relative_path, "code": "invalid_document"}]
    before = originals(api)
    head = git(api.repo, "rev-parse", "HEAD")
    index = (api.repo / ".git/index").read_bytes()
    generation = api.get("git/status")["generation"]

    for suffix, payload in [("search", {"query": "강화", "kinds": ["doc"]}), ("search/rebuild", {})]:
        rejected = api.post(suffix, payload)
        assert rejected.status_code == 409, rejected.text
        assert rejected.json()["detail"]["code"] == "search_source_invalid"
        assert "total_count" not in rejected.json() and "items" not in rejected.json()
        cache = api.get("search/status")["cache"]
        assert cache["state"] == "limited" and cache["reason"] == "search_source_invalid"
        assert originals(api) == before
        assert git(api.repo, "rev-parse", "HEAD") == head
        assert (api.repo / ".git/index").read_bytes() == index
        assert api.get("git/status")["generation"] == generation


def test_block_row_cell_sheet_and_view_hits_have_explicit_fixed_reference_scopes(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    doc_id, block_id = create_search_doc(api)
    sheet_id, columns, row_ids = create_sheet(api)
    saved = create_view(api, sheet_id, columns)
    blocks = search(api, "001", kinds=["block"])
    assert any(hit["resource_id"] == doc_id and hit["block_id"] == block_id and hit["digest_scope"] == "block" for hit in blocks["items"])
    rows = search(api, "슬라임", kinds=["row"])
    assert any(hit["sheet_id"] == sheet_id and hit["row_id"] == row_ids[0] and hit["column_id"] is None for hit in rows["items"])
    cells = search(api, "001", kinds=["cell"])
    selected = next(hit for hit in cells["items"] if hit["row_id"] == row_ids[0] and hit["column_id"] == columns["code"])
    assert selected["resource_id"] == selected["sheet_id"] == sheet_id and selected["digest_scope"] == "row"
    assert search(api, "hp", kinds=["sheet"])["items"][0]["digest_scope"] == "schema"
    assert any(hit["resource_id"] == saved["view"]["id"] for hit in search(api, "몬스터", kinds=["view"])["items"])
    resolved = api.post("resolve", {"reference": selected["reference"]})
    assert resolved.status_code == 200, resolved.text
    result = resolved.json()
    assert result["href"] == f"/p/{api.project_id}/sheets/{sheet_id}?row={row_ids[0]}&col={columns['code']}"
    assert result["current_digest"] == selected["observed_digest"] and result["status"] == "current"
    assert resolved.headers["etag"] == '"' + json_digest(result) + '"'


def test_resolve_response_reports_stale_observation_and_preserves_original_version(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    doc_id, _ = create_search_doc(api)
    hit = search(api, "강화", kinds=["doc"])["items"][0]
    changed = api.client.patch(api.path(f"documents/{doc_id}/metadata"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": hit["observed_digest"], "patch": {"title": "변경된 기획"},
    })
    assert changed.status_code == 200, changed.text
    resolved = api.post("resolve", {"reference": hit["reference"]})
    assert resolved.status_code == 200, resolved.text
    result = resolved.json()
    assert result["status"] == "stale" and result["stale"] and not result["moved"]
    assert result["observed_digest"] == hit["observed_digest"] and result["current_digest"] != hit["observed_digest"]
    assert result["target"]["observed_digest"] == result["current_digest"] and result["label"] == "변경된 기획"


@pytest.mark.parametrize("payload", [{"query": "강화", "sql": "DROP TABLE docs"}, {"query": " "},
                                      {"query": "x" * 257}, {"query": "강화", "limit": 101},
                                      {"query": "강화", "kinds": ["capture"]}, {"query": "강화", "cursor": "x" * 4097}])
def test_search_invalid_queries_are_422_and_never_change_originals(workspace_api: WorkspaceAPI, payload: dict[str, Any]) -> None:
    api = workspace_api
    create_search_doc(api)
    before = originals(api)
    rejected = api.post("search", payload)
    assert rejected.status_code == 422, rejected.text
    assert originals(api) == before


@pytest.mark.parametrize("payload", [{"reference": {"target_kind": "doc", "resource_id": "doc_unknown", "digest_scope": "resource", "url": "https://attacker.test"}},
                                      {"reference": {"target_kind": "cell", "resource_id": "sheet_unknown", "column_id": "col_unknown", "digest_scope": "row"}},
                                      {"reference": {"target_kind": "block", "resource_id": "doc_unknown", "block_id": "blk_unknown", "digest_scope": "resource"}},
                                      {"reference": {"target_kind": "doc", "resource_id": "doc_../outside", "digest_scope": "resource"}},
                                      {"reference": {"target_kind": "doc", "resource_id": "doc_unknown", "digest_scope": "resource"}, "project_id": "proj_other"}])
def test_resolve_rejects_caller_urls_wrong_scopes_and_foreign_context(workspace_api: WorkspaceAPI, payload: dict[str, Any]) -> None:
    response = workspace_api.post("resolve", payload)
    assert response.status_code == 422, response.text


def test_search_routes_require_session_origin_and_project_scope(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    doc_id, _ = create_search_doc(api)
    reference = {"target_kind": "doc", "resource_id": doc_id, "digest_scope": "resource"}
    for suffix, body in [("search", {"query": "강화"}), ("search/rebuild", {}), ("resolve", {"reference": reference})]:
        assert api.client.post(api.path(suffix), json=body).status_code == 401
        response = api.client.post(api.path(suffix), headers={**api.headers(), "Origin": "https://attacker.test"}, json=body)
        assert response.status_code == 403, response.text
    assert api.client.get(api.path("search/status")).status_code == 401
    created = api.client.post("/api/v1/projects", headers=api.headers(), json={
        "name": "다른 검색 공간", "parent_path": str(api.settings.default_parent), "folder_name": "other-search",
    })
    assert created.status_code == 201, created.text
    other = replace(api, project_id=created.json()["id"])
    assert search(other, "강화")["total_count"] == 0
    assert other.post("resolve", {"reference": reference}).status_code == 404
    # Read-only search does not require a mutation ticket.
    no_key = {key: value for key, value in api.headers().items() if key != "Idempotency-Key"}
    assert api.client.post(api.path("search"), headers=no_key, json={"query": "강화"}).status_code == 200


def test_search_read_body_limit_is_enforced_before_projection(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    before = originals(api)
    body = json.dumps({"query": "x" * 16384}).encode("utf-8")
    rejected = api.client.post(api.path("search"), headers={**api.headers(), "Content-Type": "application/json"}, content=body)
    assert rejected.status_code == 413 and rejected.json()["detail"]["code"] == "request_too_large"
    assert originals(api) == before


def test_rebuild_worker_does_not_block_http_loop_or_same_workspace_reads(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gdp.search_index import SearchIndex

    api = workspace_api
    document_id, _ = create_search_doc(api)
    api.commit_all()
    entered, release = Event(), Event()
    prepare = SearchIndex.prepare

    def slow_prepare(cache: SearchIndex, *args: Any, **kwargs: Any) -> bool:
        entered.set()
        assert release.wait(30), "owned slow rebuild was not released"
        return prepare(cache, *args, **kwargs)

    monkeypatch.setattr(SearchIndex, "prepare", slow_prepare)
    with ThreadPoolExecutor(max_workers=3) as pool:
        build = pool.submit(api.post, "search/rebuild", {})
        try:
            assert entered.wait(5)
            config = pool.submit(api.client.get, "/api/v1/config")
            assert config.result(timeout=5).status_code == 200
            read = pool.submit(api.get, f"documents/{document_id}")
            assert read.result(timeout=5)["metadata"]["id"] == document_id
            assert not build.done()
        finally:
            release.set()
        response = build.result(timeout=10)
    assert response.status_code == 200, response.text
    assert response.json()["cache"]["state"] == "rebuilt"
