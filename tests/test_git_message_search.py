"""Real bounded Git messages across merges, exact pages and immutable reads."""
from __future__ import annotations

import base64
from pathlib import Path
from unittest.mock import patch

import pytest

from gdp.contracts import canonical_json
from gdp.git_message_search_contracts import GitMessageSearchInput
from gdp.git_message_search_git import GitMessageReader
from gdp.git_message_search_service import GitMessageSearchService
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage

from test_history_git import git, history_workspace as history_workspace

pytestmark = pytest.mark.integration


def commit(storage: WorkspaceStorage, text: str) -> str:
    git(storage.repo, "commit", "--allow-empty", "--cleanup=verbatim", "-F", "-", data=text.encode())
    return git(storage.repo, "rev-parse", "HEAD").decode().strip()


def service(storage: WorkspaceStorage, project: str = "proj_fixture") -> GitMessageSearchService:
    return GitMessageSearchService(MutationEngine(storage), project)


def search(storage: WorkspaceStorage, text: str = "강화", **options: object):
    payload = GitMessageSearchInput.model_validate({"query": text, **options})
    return service(storage).search(payload, authorize=lambda: None)


def files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_complete_message_nfc_casefold_terms_and_literal_fixed_sha(history_workspace: WorkspaceStorage) -> None:
    text = "강화 기획\n\n  합성 Straße 001\r\n" + "긴 설명 " * 180 + "후반 예외 <script>literal()</script>\n\nResource-IDs: doc_guess\n"
    oid = commit(history_workspace, text)
    with patch.object(GitMessageReader, "_snapshot", side_effect=AssertionError("no document lookup")):
        page = search(history_workspace, "강화 STRASSE 후반 예외")
        assert page.total_count == page.returned_count == 1 and not page.has_more
        assert page.scanned_commits == 2 and page.items[0].commit_oid == oid
        ref = page.items[0].reference
        value = service(history_workspace).source(oid, head_oid=ref.head_oid, manifest_digest=ref.manifest_digest, authorize=lambda: None)
    assert value.commit.message == text and value.commit.commit_oid == oid
    assert value.commit.subject == "강화 기획" and value.head_oid == oid
    assert search(history_workspace, "강화 없는단어").total_count == 0
    for word in ("강화", "합성"):
        assert search(history_workspace, word).total_count == 1


def test_merge_parent_messages_are_included_once_and_unreachable_branch_is_excluded(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    git(storage.repo, "checkout", "-b", "side")
    side = commit(storage, "숙소 side message\n")
    git(storage.repo, "checkout", "work/history")
    main = commit(storage, "숙소 main message\n")
    git(storage.repo, "merge", "--no-ff", "side", "-m", "숙소 merge message")
    merge = git(storage.repo, "rev-parse", "HEAD").decode().strip()
    page = search(storage, "숙소")
    assert {hit.commit_oid for hit in page.items} == {side, main, merge}
    assert page.total_count == 3 and page.scanned_commits == 4
    git(storage.repo, "checkout", "-b", "unreachable")
    hidden = commit(storage, "숙소 hidden private branch\n")
    git(storage.repo, "checkout", "work/history")
    assert search(storage, "hidden").total_count == 0
    with pytest.raises(ProjectError) as error:
        service(storage).source(hidden, head_oid=page.head_oid, manifest_digest=page.manifest_digest, authorize=lambda: None)
    assert error.value.status == 404


def test_exact_count_pages_bind_query_limit_project_storage_and_actual_inventory(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    expected = [commit(storage, "강화 " + str(index) + "\n") for index in range(3)]
    first = search(storage, limit=1)
    second = search(storage, limit=1, cursor=first.next_cursor)
    third = search(storage, limit=1, cursor=second.next_cursor)
    assert [page.items[0].commit_oid for page in (first, second, third)] == expected[::-1]
    assert first.total_count == second.total_count == third.total_count == 3
    assert not third.has_more and third.next_cursor is None
    for text, options in (("숙소", {"limit": 1}), ("강화", {"limit": 2})):
        with pytest.raises(ProjectError) as error:
            search(storage, text, cursor=first.next_cursor, **options)
        assert error.value.status == 422
    with pytest.raises(ProjectError) as error:
        service(storage, "proj_other").search(GitMessageSearchInput(query="강화", limit=1, cursor=first.next_cursor),
                                              authorize=lambda: None)
    assert error.value.status == 422
    commit(storage, "일치하지 않는 새 커밋\n")
    with pytest.raises(ProjectError) as error:
        search(storage, limit=1, cursor=first.next_cursor)
    assert error.value.status == 412
    with pytest.raises(ProjectError) as error:
        service(storage).source(expected[0], head_oid=first.head_oid, manifest_digest=first.manifest_digest, authorize=lambda: None)
    assert error.value.status == 409


def test_current_authority_wins_over_success_or_private_error_and_final_head_is_checked(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    commit(storage, "강화\n")
    count = 0

    def authorize() -> None:
        nonlocal count
        count += 1
        if count == 2:
            raise ProjectError("denied", "현재 읽기 권한 없음", 403)

    with pytest.raises(ProjectError) as error:
        service(storage).search(GitMessageSearchInput(query="강화"), authorize=authorize)
    assert error.value.status == 403 and count == 2
    with patch.object(GitMessageReader, "commit_message", side_effect=ProjectError("broken", "private", 503)):
        count = 0
        with pytest.raises(ProjectError) as error:
            service(storage).search(GitMessageSearchInput(query="강화"), authorize=authorize)
    assert error.value.status == 403
    original = GitMessageReader.commit_message
    changed = False

    def advance(reader: GitMessageReader, oid: str):
        nonlocal changed
        value = original(reader, oid)
        if not changed:
            changed = True
            commit(storage, "검색 중 외부 커밋\n")
        return value

    with patch.object(GitMessageReader, "commit_message", advance), pytest.raises(ProjectError) as error:
        search(storage)
    assert error.value.status == 409


def test_reads_preserve_originals_staging_refs_journal_queue_and_cache(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    commit(storage, "강화\n")
    (storage.repo / "user-stage.txt").write_bytes(b"staged\n")
    git(storage.repo, "add", "--", "user-stage.txt")
    storage.state.mkdir(parents=True, exist_ok=True)
    (storage.state / "unrelated-cache").write_bytes(b"keep\n")
    before, private = files(storage.repo), files(storage.state)
    with patch.object(storage, "commit_selected", side_effect=AssertionError("no flush")), \
         patch.object(storage, "_recover", side_effect=AssertionError("no recovery")), \
         patch.object(storage, "status", side_effect=AssertionError("no status")):
        page = search(storage)
        ref = page.items[0].reference
        service(storage).source(ref.commit_oid, head_oid=ref.head_oid, manifest_digest=ref.manifest_digest, authorize=lambda: None)
    assert files(storage.repo) == before and files(storage.state) == private


@pytest.mark.parametrize("fault", ["commits", "message", "normalization", "work", "response", "time"])
def test_budgets_fail_instead_of_returning_incomplete_counts(history_workspace: WorkspaceStorage, fault: str) -> None:
    storage = history_workspace
    commit(storage, "강화\n" + ("x" * 66000 if fault == "message" else "본문"))
    target = {"commits": "gdp.git_message_search_git.MAX_COMMITS", "normalization": "gdp.git_message_search_service.MAX_NORMALIZED_BYTES",
              "work": "gdp.git_message_search_service.MAX_WORK_UNITS", "response": "gdp.git_message_search_service.MAX_RESPONSE_BYTES"}
    if fault in target:
        with patch(target[fault], 1), pytest.raises(ProjectError) as error:
            search(storage)
    elif fault == "time":
        with patch("gdp.history_git.time.monotonic", side_effect=[0, 21]), pytest.raises(ProjectError) as error:
            search(storage)
    else:
        with pytest.raises(ProjectError) as error:
            search(storage)
    assert error.value.status == 413


def test_unborn_and_shallow_scope_are_honest_and_never_fetch(tmp_path: Path, history_workspace: WorkspaceStorage) -> None:
    repo = tmp_path / "unborn"
    repo.mkdir()
    git(repo, "init", "--initial-branch=empty", "--template=")
    page = search(WorkspaceStorage(repo, tmp_path / "unborn-state"))
    assert page.head_oid is None and page.scanned_commits == page.total_count == 0 and not page.shallow
    storage = history_workspace
    head = commit(storage, "강화 shallow\n")
    (storage.repo / ".git/shallow").write_text(head + "\n")
    page = search(storage)
    assert page.shallow and page.scanned_commits == page.total_count == 1
    (storage.repo / ".git/shallow").unlink()
    with pytest.raises(ProjectError) as error:
        service(storage).source(head, head_oid=head, manifest_digest=page.manifest_digest, authorize=lambda: None)
    assert error.value.status == 412


@pytest.mark.parametrize("raw", ["not-base64", base64.urlsafe_b64encode(canonical_json({"v": True})).decode()])
def test_bad_cursor_cannot_select_git_options_or_refs(history_workspace: WorkspaceStorage, raw: str) -> None:
    with pytest.raises(ProjectError) as error:
        search(history_workspace, cursor=raw)
    assert error.value.status == 422
