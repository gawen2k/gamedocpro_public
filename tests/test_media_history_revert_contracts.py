"""Exact closed decision/input and source-preserving review validation."""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from media_history_revert_fixture import media_revert_case as media_revert_case
from gdp.media_history_revert_contracts import MediaHistoryRevertDecisionInput, MediaHistoryRevertPrepareInput, MediaHistoryRevertPreview, MediaHistoryRevertView


@pytest.mark.parametrize('field', ['body', 'operations', 'change_set', 'parent_oid', 'raw_path', 'provider', 'current_source'])
def test_prepare_never_grants_client_mutation_or_evidence_authority(field):
    raw = {'request_id': 'req_prepare', 'head_oid': 'a' * 40, 'commit_oid': 'b' * 40,
           'block_id': 'blk_media', 'asset_id': 'asset_two', 'expected_document_digest': 'c' * 64}
    with pytest.raises(ValidationError):
        MediaHistoryRevertPrepareInput.model_validate({**raw, field: 'forged'})


@pytest.mark.parametrize('field', ['body', 'asset_id', 'change_set', 'receipt', 'permission'])
def test_decision_is_only_request_and_immutable_preview_digest(field):
    with pytest.raises(ValidationError):
        MediaHistoryRevertDecisionInput.model_validate({'request_id': 'req_decision', 'expected_preview_digest': 'a' * 64, field: 'forged'})


@pytest.mark.integration
@pytest.mark.parametrize('field', ['before', 'after', 'diff', 'source_asset_id', 'target_asset_id', 'projected_source'])
def test_review_rejects_forged_projection_or_nonreference_edit(media_revert_case, field):
    raw = media_revert_case.prepare().preview.model_dump(mode='json')
    raw[field] = 'asset_forged' if field.endswith('_id') else raw[field] + 'forged'
    with pytest.raises(ValidationError):
        MediaHistoryRevertPreview.model_validate(raw)


@pytest.mark.integration
def test_view_identity_requires_reviewed_asset_pair_and_actual_receipt(media_revert_case):
    raw = media_revert_case.prepare().model_dump(mode='json')
    with pytest.raises(ValidationError):
        MediaHistoryRevertView.model_validate({**raw, 'asset_id': 'asset_other'})
    with pytest.raises(ValidationError):
        MediaHistoryRevertView.model_validate({**raw, 'status': 'applied', 'finished_at': raw['created_at']})
