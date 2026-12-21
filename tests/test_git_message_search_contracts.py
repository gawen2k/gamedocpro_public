"""Closed Git message contracts keep history identity separate from resources."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from gdp.git_message_search_contracts import GitMessageSearchInput, GitMessageSearchReference, GitMessageSearchResult


def test_git_message_query_example_normalizes_without_changing_git_objects() -> None:
    sample = json.loads((Path(__file__).resolve().parents[1] / "examples/git-message-search/query.json").read_bytes())
    assert GitMessageSearchInput.model_validate(sample).query == "강화 예외"
    assert GitMessageSearchInput(query="  강화\tABC  ").query == "강화 abc"


@pytest.mark.parametrize("patch", [{"query": " "}, {"query": "x" * 257}, {"limit": True}, {"limit": 0}, {"limit": 101},
    {"cursor": ""}, {"cursor": "x" * 4097}, {"head_oid": "a" * 40}, {"project_id": "proj_other"}, {"paths": ["private"]}])
def test_query_rejects_unbounded_scope_or_caller_selected_git_options(patch: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        GitMessageSearchInput.model_validate({"query": "강화", **patch})


@pytest.mark.parametrize("oid", ["a" * 40, "a" * 64])
def test_full_sha_reference_has_no_document_guess_or_authority(oid: str) -> None:
    raw = {"commit_oid": oid, "head_oid": oid, "manifest_digest": "b" * 64}
    assert GitMessageSearchReference.model_validate(raw).commit_oid == oid
    for change in ({"commit_oid": "HEAD"}, {"commit_oid": "a" * 7}, {"document_id": "doc_guess"}, {"href": "/outside"}):
        with pytest.raises(ValidationError):
            GitMessageSearchReference.model_validate({**raw, **change})


@pytest.mark.parametrize("patch", [{"total_count": 1}, {"returned_count": 1}, {"scanned_commits": 1}, {"shallow": True},
                                    {"has_more": True}, {"next_cursor": "fake"}])
def test_unborn_empty_page_cannot_claim_another_history(patch: dict[str, object]) -> None:
    raw = {"project_id": "proj_example", "head_oid": None, "shallow": False,
           "scanned_commits": 0, "query": "강화", "limit": 20, "items": [], "total_count": 0,
           "returned_count": 0, "has_more": False, "next_cursor": None,
           "manifest_digest": "a" * 64, "query_digest": "b" * 64}
    assert GitMessageSearchResult.model_validate(raw).total_count == 0
    with pytest.raises(ValidationError):
        GitMessageSearchResult.model_validate({**raw, **patch})
