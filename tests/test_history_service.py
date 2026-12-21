"""Publication checks are repeated after Git reading, including read failures."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from history_api_fixture import history_detail, history_list
from gdp.history_service import DocumentHistoryService
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError


class Reader:
    called = 0
    fail = False
    invalid = False
    publications = 0

    def __init__(self, storage: object) -> None:
        self.storage = storage

    def check_publication(self, head_oid: str | None) -> None:
        assert head_oid == "1" * 40
        Reader.publications += 1

    def list_document(self, document_id: str, head_oid: str | None, **kwargs: Any) -> dict[str, Any]:
        Reader.called += 1
        if Reader.fail:
            raise ProjectError("history_private_failure", "비공개 Git 존재 여부", 409)
        value = history_list()
        value.pop("project_id")
        if Reader.invalid:
            value["current_source"] = "PRIVATE"
        return value

    def detail_document(self, document_id: str, head_oid: str, commit_oid: str, **kwargs: Any) -> dict[str, Any]:
        Reader.called += 1
        if Reader.fail:
            raise ProjectError("history_private_failure", "비공개 Git 존재 여부", 409)
        value = history_detail()
        value.pop("project_id")
        if Reader.invalid:
            value["after"]["source"] = "PRIVATE"
        return value


@pytest.fixture
def history_service(monkeypatch: pytest.MonkeyPatch) -> DocumentHistoryService:
    Reader.called, Reader.fail, Reader.invalid, Reader.publications = 0, False, False, 0
    monkeypatch.setattr("gdp.history_service.HistoryGitReader", Reader)
    engine = cast(MutationEngine, SimpleNamespace(storage=object()))
    return DocumentHistoryService(engine, "proj_history")


@pytest.mark.parametrize("purpose", ["list", "detail"])
def test_history_authorizes_before_and_after_success(history_service: DocumentHistoryService, purpose: str) -> None:
    calls = []

    def authorize() -> None:
        calls.append(Reader.called)

    if purpose == "list":
        result = history_service.list_document("doc_history", authorize=authorize)
    else:
        result = history_service.detail_document("doc_history", head_oid="1" * 40, commit_oid="1" * 40, authorize=authorize)
    assert calls == [0, 1] and result.project_id == "proj_history" and Reader.publications == 1


@pytest.mark.parametrize("purpose", ["list", "detail"])
def test_history_denied_before_read_never_inspects_private_git(history_service: DocumentHistoryService, purpose: str) -> None:
    def denied() -> None:
        raise ProjectError("permission_revoked", "접근 철회", 403)

    with pytest.raises(ProjectError, match="접근 철회") as error:
        if purpose == "list":
            history_service.list_document("doc_history", authorize=denied)
        else:
            history_service.detail_document("doc_history", head_oid="1" * 40, commit_oid="1" * 40, authorize=denied)
    assert Reader.called == 0 and error.value.status == 403


@pytest.mark.parametrize("purpose", ["list", "detail"])
@pytest.mark.parametrize("failure", ["success", "git_error", "invalid_projection"])
def test_history_late_permission_denial_precedes_private_result_or_error(
    history_service: DocumentHistoryService, purpose: str, failure: str,
) -> None:
    Reader.fail = failure == "git_error"
    Reader.invalid = failure == "invalid_projection"

    def authorize() -> None:
        if Reader.called:
            raise ProjectError("permission_revoked", "접근 철회", 403)

    with pytest.raises(ProjectError) as error:
        if purpose == "list":
            history_service.list_document("doc_history", authorize=authorize)
        else:
            history_service.detail_document("doc_history", head_oid="1" * 40, commit_oid="1" * 40, authorize=authorize)
    assert error.value.code == "permission_revoked" and error.value.status == 403


@pytest.mark.parametrize("purpose", ["list", "detail"])
def test_history_invalid_projection_returns_generic_error_without_raw_content(history_service: DocumentHistoryService, purpose: str) -> None:
    Reader.invalid = True
    with pytest.raises(ProjectError) as error:
        if purpose == "list":
            history_service.list_document("doc_history")
        else:
            history_service.detail_document("doc_history", head_oid="1" * 40, commit_oid="1" * 40)
    assert error.value.code == "history_invalid_projection" and error.value.status == 503
    assert "PRIVATE" not in error.value.message


def test_history_continuation_requires_first_page_head_pin(history_service: DocumentHistoryService) -> None:
    with pytest.raises(ProjectError) as error:
        history_service.list_document("doc_history", offset=100)
    assert error.value.code == "history_pin_required" and Reader.called == 0
