"""Separate binary verification budgets retain exact document checkpoint guards."""
from __future__ import annotations

from pathlib import Path
import pytest

from asset_history_http_fixture import make_case
from gdp.asset_history_content import verified_content
from gdp.asset_history_git import AssetHistoryGitReader
from gdp.media_history_revert_checkpoint import _MediaReadBudget, media_bytes, readonly_batch
from gdp.media_history_revert_logic import _asset
from gdp.project_config import ProjectError


def test_media_budget_never_spends_or_expands_generic_original_allowance():
    calls = []
    budget = _MediaReadBudget(calls.append)
    budget(128 * 1024 * 1024)
    budget(128 * 1024 * 1024)
    assert calls == [0, 0]
    with pytest.raises(ProjectError) as error:
        budget(1)
    assert error.value.status == 413


def test_media_budget_keeps_original_shared_deadline():
    def deadline(size):
        raise ProjectError('history_revert_read_budget', 'deadline expired', 413)
    with pytest.raises(ProjectError, match='deadline expired'):
        _MediaReadBudget(deadline)(1)


@pytest.mark.integration
def test_actual_large_local_lfs_and_current_blob_over_32mib_are_verifiable_without_relaxing_original_budget(tmp_path: Path):
    source = b'large-media\0' * (33 * 1024 * 1024 // 12 + 1)
    assert len(source) > 32 * 1024 * 1024
    case = make_case(tmp_path, source=source, mode='lfs', extension='bin', mime='application/octet-stream', kind='file')
    (case.engine.storage.repo / case.blob_path).write_bytes(source)  # locally present smudged working bytes
    before_head = case.head_oid
    case.engine.storage.status()
    with readonly_batch(case.engine.storage):
        generic = case.engine.storage._read_context.read_budget
        index = case.engine._index()
        current, _, _ = _asset(index, case.asset_id)
        assert current.blob.size_bytes == len(source)
        assert generic.bytes < 32 * 1024 * 1024
        assert case.engine.storage._read_context.read_budget is generic
        content = verified_content(AssetHistoryGitReader(case.engine.storage), case.asset_id, case.head_oid, case.head_oid)
        try:
            assert content.stream.read() == source
        finally:
            content.close()
    assert (case.engine.storage.repo / case.blob_path).read_bytes() == source
    assert AssetHistoryGitReader(case.engine.storage).pin_head() == before_head


@pytest.mark.integration
def test_budget_context_is_restored_after_verification_error(tmp_path: Path):
    case = make_case(tmp_path, source=b'actual media bytes', extension='bin', mime='application/octet-stream', kind='file')
    case.engine.storage.status()
    with readonly_batch(case.engine.storage):
        generic = case.engine.storage._read_context.read_budget
        with pytest.raises(ProjectError):
            with media_bytes(case.engine.storage):
                case.engine.storage._read_context.read_budget(129 * 1024 * 1024)
        assert case.engine.storage._read_context.read_budget is generic
    assert not hasattr(case.engine.storage._read_context, 'media_read_budget')
