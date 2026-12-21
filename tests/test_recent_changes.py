"""Recent change facts over real temporary Git projects (ADR 0109, R1~R6)."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from document_files import document_file
from gdp import recent_changes
from gdp.contracts import json_digest, new_id
from gdp.recent_changes import RecentChanges, RecentCoverage, RecentResource, bounded_recent
from gdp.resource_history import ResourceHistory
from test_asset_api import media_api as media_api
from test_asset_api import upload
from test_reference_api import create_doc, originals, text_block
from test_sheet_api import create_sheet
from test_workspace_api import WorkspaceAPI, git

pytestmark = pytest.mark.integration


def tick() -> None:
    """Commit times have one-second resolution; keep each step in its own second."""
    time.sleep(1.05)


def committed(api: WorkspaceAPI, *paths: str) -> str:
    epoch = git(api.repo, "log", "-1", "--format=%ct", "HEAD", "--", *paths)
    return datetime.fromtimestamp(int(epoch), UTC).isoformat().replace("+00:00", "Z")


@pytest.fixture
def clock() -> Iterator[None]:
    recent_changes._cache.clear()
    yield
    recent_changes._cache.clear()


def doc(document_id: str) -> str:
    """A Git path pattern for the document's readable file name (ADR 0126)."""
    return f"docs/combat/*--{document_id[4:12]}.md"


def recent(api: WorkspaceAPI, query: str = "") -> dict[str, Any]:
    response = api.client.get(api.path("resources/recent" + query), headers=api.headers())
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    assert response.headers["etag"] == '"' + json_digest(result) + '"'
    RecentChanges.model_validate(result)
    return result


def order(result: dict[str, Any]) -> list[tuple[str, str, str | None]]:
    return [(item["id"], item["modified_state"], item["modified_at"]) for item in result["items"]]


def edit_block(api: WorkspaceAPI, document_id: str, body: str) -> None:
    block = next(item for item in api.get(f"documents/{document_id}")["blocks"] if item["editable"])
    response = api.client.patch(api.path(f"documents/{document_id}/blocks/{block['id']}"), headers=api.headers(),
                                json={"request_id": new_id("req"), "expected_digest": block["digest"], "body": body})
    assert response.status_code == 200, response.text


def test_r1_documents_sheets_and_media_follow_the_last_commit_of_their_originals(
    media_api: WorkspaceAPI, clock: None,
) -> None:
    api = media_api
    first = create_doc(api, [text_block(api, "첫 문서\n")], title="전투")
    second = create_doc(api, [text_block(api, "둘째 문서\n")], title="보스")
    api.commit_all()
    t1 = committed(api, doc(second))
    tick()
    sheet_id, columns, rows = create_sheet(api)
    api.commit_all()
    t2 = committed(api, f"sheets/{sheet_id}")
    tick()
    edit_block(api, first, "고친 첫 문서\n")
    api.commit_all()
    t3 = committed(api, doc(first))
    tick()
    asset_id = upload(api)
    api.commit_all()
    t4 = committed(api, f"assets/meta/{asset_id}.json")
    assert t1 < t2 < t3 < t4
    before, head = originals(api), git(api.repo, "rev-parse", "HEAD")

    docs = recent(api, "?kind=doc")
    assert order(docs) == [(first, "committed", t3), (second, "committed", t1)]
    assert docs["items"][0]["commit_oid"] == git(api.repo, "log", "-1", "--format=%H", "--", doc(first))
    assert docs["kind"] == "doc" and docs["head"] == head
    assert docs["coverage"] == {"partial": False, "total": 2, "returned": 2, "omitted_reason": None,
                                "history_complete": True, "scanned_commits": docs["coverage"]["scanned_commits"],
                                "period_complete": None, "undated": 0}
    assert [item[0] for item in order(recent(api))] == [asset_id, first, sheet_id, second]
    assert order(recent(api, "?kind=asset"))[0] == (asset_id, "committed", t4)
    assert order(recent(api, "?kind=sheet")) == [(sheet_id, "committed", t2)]

    # A row shard change moves the whole sheet; the schema alone did not change.
    tick()
    response = api.client.patch(api.path(f"sheets/{sheet_id}/cells"), headers=api.headers(),
                                json=api.cell_payload(sheet_id, rows[0], columns["hp"], 75))
    assert response.status_code == 200, response.text
    api.commit_all()
    assert order(recent(api))[0] == (sheet_id, "committed", committed(api, f"sheets/{sheet_id}/rows"))
    assert committed(api, f"sheets/{sheet_id}/schema.json") == t2
    module = recent(api, "?module=combat")
    assert {item["module"] for item in module["items"]} == {"combat"} and module["module"] == "combat"

    # Reading never writes originals or Git.
    after_head = git(api.repo, "rev-parse", "HEAD")
    recent(api)
    assert git(api.repo, "rev-parse", "HEAD") == after_head
    assert {path for path in originals(api) if path.startswith("docs/")} == {
        path for path in before if path.startswith("docs/")}


def test_r2_uncommitted_saves_and_external_edits_come_first_and_the_limit_is_named(
    media_api: WorkspaceAPI, clock: None,
) -> None:
    api = media_api
    first = create_doc(api, [text_block(api, "첫 문서\n")], title="전투")
    second = create_doc(api, [text_block(api, "둘째 문서\n")], title="보스")
    api.commit_all()
    t1 = committed(api, doc(second))
    third = create_doc(api, [text_block(api, "기록 전 문서\n")], title="상점")
    pending = recent(api, "?kind=doc")
    assert order(pending)[0] == (third, "pending", None)
    assert {item[1] for item in order(pending)[1:]} == {"committed"}
    api.commit_all()

    path = document_file(api.repo, second)
    path.write_bytes(path.read_bytes().replace("둘째 문서".encode(), "밖에서 고친 문서".encode()))
    external = recent(api, "?kind=doc")
    assert order(external)[0] == (second, "external", t1)

    limited = recent(api, "?kind=doc&limit=1")
    assert [item["id"] for item in limited["items"]] == [second]
    assert limited["coverage"]["partial"] is True and limited["coverage"]["omitted_reason"] == "limit"
    assert limited["coverage"]["total"] == 3 and limited["coverage"]["returned"] == 1
    assert first in {item["id"] for item in external["items"]}


def test_r3_resources_outside_the_scanned_window_are_unknown_and_coverage_says_so(
    media_api: WorkspaceAPI, clock: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = media_api
    older = create_doc(api, [text_block(api, "오래된 문서\n")], title="가")
    api.commit_all()
    newer = create_doc(api, [text_block(api, "새 문서\n")], title="나")
    api.commit_all()
    t2 = committed(api, doc(newer))
    monkeypatch.setattr(recent_changes, "MAX_SCAN_COMMITS", 1)
    result = recent(api, "?kind=doc")
    assert order(result) == [(newer, "committed", t2), (older, "unknown", None)]
    assert result["coverage"]["history_complete"] is False and result["coverage"]["scanned_commits"] == 1


def test_r4_a_new_head_extends_the_cached_scan_without_rescanning(
    media_api: WorkspaceAPI, clock: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = media_api
    first = create_doc(api, [text_block(api, "첫 문서\n")], title="전투")
    api.commit_all()
    initial = recent(api, "?kind=doc")
    scanned = initial["coverage"]["scanned_commits"]
    fresh: list[str] = []
    original = recent_changes._fresh
    monkeypatch.setattr(recent_changes, "_fresh", lambda reader, head: fresh.append(head) or original(reader, head))
    tick()
    second = create_doc(api, [text_block(api, "둘째 문서\n")], title="보스")
    api.commit_all()
    t2 = committed(api, doc(second))
    result = recent(api, "?kind=doc")
    assert fresh == []
    assert order(result)[0] == (second, "committed", t2) and order(result)[1][0] == first
    assert result["coverage"]["scanned_commits"] == scanned + 1 and result["coverage"]["history_complete"] is True


def test_r5_route_is_not_taken_as_a_resource_id_and_rejects_invalid_ranges(media_api: WorkspaceAPI, clock: None) -> None:
    api = media_api
    assert recent(api)["items"] == []
    for query in ("?limit=0", "?limit=101", "?kind=view", "?module="):
        response = api.client.get(api.path("resources/recent" + query), headers=api.headers())
        assert response.status_code == 422, (query, response.text)
    unauthorized = api.client.get(api.path("resources/recent"), headers={"Origin": "http://127.0.0.1:8765"})
    assert unauthorized.status_code in {401, 403}


def test_r6_contract_counts_and_budget_shrink_keep_the_newest_entries() -> None:
    items = [RecentResource(id=f"doc_{index}", kind="doc", title=str(index), module="m", status="draft", tags=[],
                            digest="0" * 64, modified_at="2030-01-01T00:00:00Z", commit_oid="a" * 40,
                            modified_state="committed") for index in range(5)]
    full = RecentChanges(generation=1, head="a" * 40, kind=None, module=None, items=items,
                         coverage=RecentCoverage(partial=False, total=5, returned=5, history_complete=True,
                                                 scanned_commits=1))
    shrunk = bounded_recent(full, lambda value: True if len(value.items) <= 2 else "char_budget")
    assert [item.id for item in shrunk.items] == ["doc_0", "doc_1"]
    assert shrunk.coverage.partial is True and shrunk.coverage.omitted_reason == "char_budget"
    RecentChanges.model_validate(shrunk.model_dump())
    with pytest.raises(ValueError):
        RecentChanges(generation=1, head=None, kind=None, module=None, items=items,
                      coverage=RecentCoverage(partial=False, total=6, returned=5, history_complete=True,
                                              scanned_commits=0))
    with pytest.raises(ValueError):
        RecentResource(id="doc_x", kind="doc", title="", module="m", status="draft", tags=[], digest="0" * 64,
                       modified_at=None, commit_oid=None, modified_state="committed")


# -- ADR 0130: save times, periods, creation and one resource's history ------------------------

def now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def history(api: WorkspaceAPI, resource_id: str, query: str = "") -> dict[str, Any]:
    result = api.get(f"resources/{resource_id}/change-history{query}")
    ResourceHistory.model_validate(result)
    return result


def name_editor(api: WorkspaceAPI, name: str) -> None:
    response = api.client.put(api.path("local-contributor"), headers=api.headers(), json={"name": name})
    assert response.status_code == 200, response.text


def test_r7_queued_saves_carry_their_save_time_and_editor(media_api: WorkspaceAPI, clock: None) -> None:
    api = media_api
    name_editor(api, "기획자")
    before = now()
    document_id = create_doc(api, [text_block(api, "첫 줄\n")], title="애니메이션 정책")
    tick()
    edit_block(api, document_id, "고친 줄\n")
    edit_block(api, document_id, "다시 고친 줄\n")
    after = now()
    changes = api.get("git/changes")
    status = changes["status"]
    files = [item for item in changes["files"] if item["resource"] and item["resource"]["id"] == document_id]
    assert len(files) == 1
    file = files[0]
    assert before <= file["first_saved_at"] < file["last_saved_at"] <= after
    assert file["saved_at_unknown"] is False and file["contributors"] == ["기획자"] and not file["contributors_unknown"]
    # Three saves of one file: the operation count and the file count differ.
    assert status["pending_count"] == 3 and status["pending_file_count"] == 1
    item = next(entry for entry in recent(api, "?kind=doc")["items"] if entry["id"] == document_id)
    assert item["modified_state"] == "pending" and item["modified_at"] is None
    assert (item["first_saved_at"], item["last_saved_at"]) == (file["first_saved_at"], file["last_saved_at"])
    assert item["created_state"] == "pending" and item["created_at"] == file["first_saved_at"]
    assert item["created_commit_oid"] is None


def test_r8_a_period_keeps_changes_inside_it_and_names_the_changed_blocks(media_api: WorkspaceAPI, clock: None) -> None:
    api = media_api
    first = create_doc(api, [text_block(api, "가\n"), text_block(api, "나\n")], title="전투")
    second = create_doc(api, [text_block(api, "다\n")], title="보스")
    api.commit_all()
    created = committed(api, doc(first))
    checkpoint = api.get("git/changes")["generation"]
    tick()
    start = now()
    tick()
    blocks = [block for block in api.get(f"documents/{first}")["blocks"] if block["editable"]]
    edit_block(api, first, "가 고침\n")
    since = recent(api, f"?since={start}")
    assert [item["id"] for item in since["items"]] == [first]
    assert since["since"] == start and since["coverage"]["period_complete"] is True
    changes = since["items"][0]["period_changes"]
    assert changes["state"] == "compared" and changes["base"] == "commit"
    assert changes["changed_block_ids"] == [blocks[0]["id"]] and changes["removed_block_ids"] == []
    assert changes["metadata_changed"] is False
    assert since["items"][0]["created_at"] == created and since["items"][0]["created_state"] == "committed"
    by_generation = recent(api, f"?since_generation={checkpoint}")
    assert [item["id"] for item in by_generation["items"]] == [first]
    assert by_generation["items"][0]["period_changes"]["changed_block_ids"] == [blocks[0]["id"]]
    # After a commit the change keeps its place by the commit's receipt generation and time.
    api.commit_all()
    assert [item["id"] for item in recent(api, f"?since_generation={checkpoint}")["items"]] == [first]
    assert [item["id"] for item in recent(api, f"?since={start}")["items"]] == [first]
    # Before the period start both documents changed (were created); the end is the last version before it.
    until = recent(api, f"?until={start}&kind=doc")
    assert {item["id"] for item in until["items"]} == {first, second}
    ended = next(item for item in until["items"] if item["id"] == first)["period_changes"]
    assert ended["base"] == "empty" and set(ended["changed_block_ids"]) == {block["id"] for block in blocks}
    # Filters leave out tagged or module resources.
    assert recent(api, f"?since={start}&exclude_modules=combat")["items"] == []
    assert recent(api, "?kind=doc&exclude_modules=combat&exclude_modules=other")["exclude_modules"] == ["combat", "other"]
    for query in ("?since=2026-12-17T00:00:00", "?since=yesterday", f"?since={start}&until={start}",
                  "?since_generation=-1"):
        response = api.client.get(api.path("resources/recent" + query), headers=api.headers())
        assert response.status_code == 422, (query, response.text)


def test_r9_tags_exclude_resources_and_external_changes_are_undated(media_api: WorkspaceAPI, clock: None) -> None:
    api = media_api
    document_id = create_doc(api, [text_block(api, "일지\n")], title="개발 일지")
    current = api.get(f"documents/{document_id}")
    response = api.client.patch(api.path(f"documents/{document_id}/metadata"), headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": current["digest"], "patch": {"tags": ["자동일지"]}})
    assert response.status_code == 200, response.text
    other = create_doc(api, [text_block(api, "기획\n")], title="전투")
    api.commit_all()
    assert [item["id"] for item in recent(api, "?kind=doc&exclude_tags=자동일지")["items"]] == [other]
    start = now()
    tick()
    path = next(api.repo.glob(f"docs/combat/*--{other[4:12]}.md"))
    path.write_bytes(path.read_bytes().replace("기획\n".encode(), "앱 밖 수정\n".encode()))
    result = recent(api, f"?since={start}")
    assert result["items"] == [] and result["coverage"]["undated"] == 1


def test_r10_a_module_move_with_edits_keeps_the_document_history_and_creation(
    media_api: WorkspaceAPI, clock: None,
) -> None:
    api = media_api
    name_editor(api, "기획자")
    document_id = create_doc(api, [text_block(api, "첫 줄\n")], title="이동 문서")
    api.commit_all("만들기")
    created = committed(api, doc(document_id))
    tick()
    edit_block(api, document_id, "고친 줄\n")
    saved = api.get("git/changes")["files"][0]["last_saved_at"]
    api.commit_all("고치기")
    edited = committed(api, doc(document_id))
    tick()
    current = api.get(f"documents/{document_id}")
    moved = api.client.patch(api.path(f"documents/{document_id}/module"), headers=api.headers(),
                             json={"request_id": new_id("req"), "expected_digest": current["digest"], "module": "growth"})
    assert moved.status_code == 200, moved.text
    pending = history(api, document_id)
    assert [save["saved_at"] is not None for save in pending["pending"]] == [True]
    assert pending["pending"][0]["contributor"] == "기획자" and pending["pending"][0]["file_count"] == 2
    api.commit_all("옮기기")
    result = history(api, document_id)
    assert [commit["change"] for commit in result["commits"]] == ["moved", "modified", "added"]
    assert [commit["subject"] for commit in result["commits"]] == ["옮기기", "고치기", "만들기"]
    assert result["commits"][1]["committed_at"] == edited
    # The commit keeps the save time the queue showed before it.
    assert [save["saved_at"] for save in result["commits"][1]["saves"]] == [saved]
    assert result["commits"][1]["saves"][0]["contributor"] == "기획자"
    assert result["created_at"] == created and result["created_state"] == "committed"
    assert result["pending"] == [] and result["coverage"]["total_commits"] == 3
    item = next(entry for entry in recent(api, "?kind=doc")["items"] if entry["id"] == document_id)
    assert item["created_at"] == created and item["module"] == "growth"
    page = history(api, document_id, "?limit=1&offset=1")
    assert [commit["subject"] for commit in page["commits"]] == ["고치기"] and page["coverage"]["next_offset"] == 2
    missing = api.client.get(api.path("resources/doc_missing/change-history"), headers=api.headers())
    assert missing.status_code == 404


def test_r11_a_new_project_lists_no_initial_changes_and_an_old_journal_is_rechecked(
    media_api: WorkspaceAPI, clock: None,
) -> None:
    api = media_api
    status = api.get("git/status")
    # The created .gitignore and folder .gitkeep files are committed and unchanged (ADR 0130).
    assert status["initial_dirty_paths"] == [] and status["pending_file_count"] == 0
    journal_path = next(path for path in (api.repo.parent / "state" / "workspace" / "storage.json",
                                          api.settings.state_dir / "workspaces" / api.project_id / "storage.json")
                        if path.exists())
    journal = json.loads(journal_path.read_bytes())
    assert journal["initial_dirty_rule"] == 2
    # A journal made by the first rule listed every unmanaged file; only real differences stay.
    (api.repo / "notes.txt").write_text("사용자 메모\n", encoding="utf-8")
    (api.repo / ".gitattributes").write_bytes((api.repo / ".gitattributes").read_bytes() + b"*.psd binary\n")
    journal["initial_dirty"] = sorted([".gitattributes", ".gitignore", "docs/.gitkeep", "notes.txt", "sheets/.gitkeep"])
    del journal["initial_dirty_rule"]
    journal_path.write_text(json.dumps(journal), encoding="utf-8")
    assert api.get("git/status")["initial_dirty_paths"] == [".gitattributes", "notes.txt"]
    rewritten = json.loads(journal_path.read_bytes())
    assert rewritten["initial_dirty_rule"] == 2 and rewritten["initial_dirty"] == [".gitattributes", "notes.txt"]
