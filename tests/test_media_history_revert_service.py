"""Actual Git inverse commits, preservation, stale guards and durable retries."""
from __future__ import annotations

import copy
from unittest.mock import patch

import pytest

from asset_history_git_fixture import git, head
from git_commit_helpers import commit_pending
from media_history_revert_fixture import snapshot
from media_history_revert_fixture import media_revert_case as media_revert_case
from gdp.block_history_revert_checkpoint import readonly_batch
from gdp.codec import parse_document
from gdp.contracts import new_id
from gdp.media_history_revert_contracts import MediaHistoryRevertDecisionInput, MediaHistoryRevertUnavailable
from gdp.media_history_revert_store import MediaHistoryRevertStore
from gdp.project_config import ProjectError
from gdp.sheet_codec import pretty_json
from test_mutation import changes

pytestmark = pytest.mark.integration


def decision(view):
    return MediaHistoryRevertDecisionInput(request_id=new_id('req'), expected_preview_digest=view.preview_digest)


def test_review_reopen_discard_never_commits_or_recovers_originals(media_revert_case):
    case = media_revert_case
    before = snapshot(case)
    with patch.object(case.engine.storage, 'commit_selected') as flush, patch.object(case.engine.storage, 'recover') as recover:
        payload = case.payload()
        view = case.service.prepare('doc_one', payload, key='review-read-only')
        assert view.available and view.status == 'ready'
        assert case.service.by_request('doc_one', payload.request_id).preview == view.preview
        assert case.service.get(view.id).preview == view.preview
        assert case.service.discard(view.id, decision(view), key='discard-review').status == 'discarded'
        assert flush.call_count == recover.call_count == 0
    assert snapshot(case) == before


def test_selected_reference_only_saved_uncommitted_and_exact_replay_preserve_other_usage_and_metadata(media_revert_case):
    case = media_revert_case
    view = case.prepare()
    metadata = {path: path.read_bytes() for path in (case.engine.storage.repo / 'assets/meta').glob('*.json')}
    payload = decision(view)
    with patch.object(case.engine.storage, 'commit_selected') as commit:
        result = case.service.apply(view.id, payload, key='apply-selected-media')
        assert commit.call_count == 0
    assert result.status == 'applied' and result.receipt.saved and not result.receipt.committed and not result.receipt.synced
    assert result.receipt.commit_oid is None and result.checkpoint is None and result.checkpoint_status == 'not_started'
    assert head(case.engine.storage) == case.head_oid and case.engine.storage.status()['pending_count'] == 1
    current = (case.engine.storage.repo / case.path).read_bytes()
    assert b'asset="asset_one"' in current and b'#blk_media_other asset=asset_one' in current
    assert '다른 최신 편집 777'.encode() in current
    assert {path: path.read_bytes() for path in metadata} == metadata
    before = snapshot(case)
    assert case.service.apply(view.id, payload, key='apply-selected-media').receipt == result.receipt
    assert snapshot(case) == before
    commit_oid = commit_pending(case.engine.storage, '미디어 취소 커밋')['operations'][0]['commit_oid']
    assert git(case.engine.storage.repo, 'rev-list', '--count', f'{case.head_oid}..HEAD').strip() == b'1'
    assert git(case.engine.storage.repo, 'show', f'{commit_oid}:{case.path}') == current
    replayed = case.service.apply(view.id, payload, key='apply-selected-media')
    assert replayed.status == 'applied' and replayed.receipt.committed and replayed.receipt.commit_oid == commit_oid
    assert replayed.receipt.operation_id == result.receipt.operation_id


def test_current_unrelated_saved_edits_and_asset_descriptions_stay_uncommitted_and_preserved(media_revert_case):
    case = media_revert_case
    block = next(value for value in parse_document(case.after).blocks if value.id == 'blk_text')
    case.engine.apply(changes({'op': 'replace_block', 'resource_id': 'doc_one', 'block_id': block.id,
        'expected_digest': block.digest, 'body': '현재 별도 블록 999 보존\n'}), idempotency_key='latest-other-block')
    with readonly_batch(case.engine.storage):
        asset = case.engine._index().get('asset_one', 'asset')
    case.engine.apply(changes({'op': 'update_asset_description', 'asset_id': 'asset_one', 'expected_digest': asset.digest,
        'description': '현재 사용자의 설명 123 보존', 'tags': ['현재태그'], 'source_capture_id': None}), idempotency_key='latest-asset-description')
    view = case.prepare()
    assert view.preview.target_asset.description == '현재 사용자의 설명 123 보존'
    result = case.service.apply(view.id, decision(view), key='undo-with-current-saved-edits')
    assert result.receipt.saved and not result.receipt.committed and result.checkpoint is None
    assert '현재 별도 블록 999 보존' in (case.engine.storage.repo / case.path).read_text()
    assert '현재 사용자의 설명 123 보존' in (case.engine.storage.repo / 'assets/meta/asset_one.json').read_text()
    # The unrelated user saves are not committed on the user's behalf.
    assert head(case.engine.storage) == case.head_oid
    pending = {item['path'] for item in case.engine.storage.working_changes()['files']}
    assert pending == {case.path, 'assets/meta/asset_one.json'}
    assert '현재 사용자의 설명 123 보존'.encode() not in git(case.engine.storage.repo, 'show', 'HEAD:assets/meta/asset_one.json')


@pytest.mark.parametrize('target', ['doc', 'asset_one', 'asset_two'])
def test_any_reviewed_current_source_change_rejects_apply(media_revert_case, target):
    case = media_revert_case
    view = case.prepare()
    if target == 'doc':
        path = case.engine.storage.repo / case.path
        path.write_bytes(path.read_bytes().replace('777'.encode(), b'888'))
    else:
        path = case.engine.storage.repo / f'assets/meta/{target}.json'
        path.write_bytes(path.read_bytes().replace('사용자 설명'.encode(), '새 설명'.encode()))
    before = snapshot(case)
    with pytest.raises(ProjectError) as error:
        case.service.apply(view.id, decision(view), key='reject-stale-review')
    assert error.value.status in {409, 412}
    assert snapshot(case) == before


@pytest.mark.parametrize('condition,reason', [('missing_asset', 'asset_missing'), ('missing_blob', 'asset_missing'),
    ('changed_blob', 'asset_changed'), ('changed_block', 'changed_block')])
def test_missing_or_changed_target_is_unavailable_and_never_recreated(media_revert_case, condition, reason):
    case = media_revert_case
    if condition == 'changed_block':
        path = case.engine.storage.repo / case.path
        path.write_bytes(path.read_bytes().replace('미디어 사용 맥락 001'.encode(), '새 맥락'.encode()))
    else:
        with readonly_batch(case.engine.storage):
            asset = case.engine._index().get('asset_one', 'asset')
        if condition == 'missing_asset':
            (case.engine.storage.repo / asset.path).unlink()
        elif condition == 'missing_blob':
            blob = asset.raw['blob']
            (case.engine.storage.repo / f"assets/blobs/{blob['sha256'][:2]}/{blob['sha256']}.{blob['extension']}").unlink()
        else:
            other = case.engine._index().get('asset_two', 'asset').raw['blob']
            raw = {**asset.raw, 'blob': other}
            (case.engine.storage.repo / asset.path).write_bytes(pretty_json(raw))
    before = snapshot(case)
    result = case.service.prepare('doc_one', case.payload(), key='unsupported-current-target')
    assert isinstance(result, MediaHistoryRevertUnavailable) and result.reason == reason
    assert snapshot(case) == before


def test_review_uses_only_one_server_owned_common_media_mutation(media_revert_case):
    case = media_revert_case
    view = case.prepare()
    raw = MediaHistoryRevertStore(case.engine.storage, 'proj_media_revert').read(view.id)
    assert [entry['op'] for entry in raw['change_set']['operations']] == ['replace_media_reference']
    assert len(raw['change_set']['read_set']) == 4
    assert raw['prepared_document'] == view.preview.projected_source
    assert set(raw['engine_preview']['changed_paths']) == {case.path}
    assert view.preview.historical_before_asset.asset.id == view.preview.target_asset.id == 'asset_one'


def test_actual_history_is_reverified_even_for_terminal_reads(media_revert_case):
    case = media_revert_case
    view = case.prepare()
    case.service.discard(view.id, decision(view), key='discard-before-history-check')
    with patch('gdp.media_history_revert_service.verified_content', side_effect=ProjectError('asset_history_content_missing', 'missing', 409)):
        with pytest.raises(ProjectError, match='missing'):
            case.service.get(view.id)


def test_current_and_late_authority_override_view_or_private_error(media_revert_case):
    case = media_revert_case
    view = case.prepare()
    count = 0
    def authorize():
        nonlocal count
        count += 1
        if count > 1:
            raise ProjectError('permission_denied', 'current authority revoked', 403)
    with pytest.raises(ProjectError) as error:
        case.service.get(view.id, authorize=authorize)
    assert error.value.status == 403
    with pytest.raises(ProjectError) as error:
        case.service.get('mrevert_' + 'f' * 32, authorize=lambda: (_ for _ in ()).throw(ProjectError('permission_denied', 'denied', 403)))
    assert error.value.status == 403


def test_intent_only_failure_and_same_decision_resume_without_any_commit(media_revert_case):
    case = media_revert_case
    block = next(value for value in parse_document(case.after).blocks if value.id == 'blk_text')
    case.engine.apply(changes({'op': 'replace_block', 'resource_id': 'doc_one', 'block_id': block.id,
        'expected_digest': block.digest, 'body': '저장 대기 보존 778\n'}), idempotency_key='intent-current-original')
    view = case.prepare()
    payload, key = decision(view), 'intent-lost-before-save'
    with patch.object(case.engine, 'apply', side_effect=OSError('fixture lost before the undo save')):
        with pytest.raises(OSError):
            case.service.apply(view.id, payload, key=key)
    assert head(case.engine.storage) == case.head_oid
    before = snapshot(case)
    with patch.object(case.engine.storage, 'commit_selected') as flush, patch.object(case.engine.storage, 'recover') as recover:
        observed = case.service.get(view.id)
        assert observed.status == 'ready' and observed.freshness == 'historical' and observed.receipt is None
        assert flush.call_count == recover.call_count == 0
    assert snapshot(case) == before
    with pytest.raises(ProjectError) as error:
        case.service.apply(view.id, decision(view), key='other-apply-during-unknown-ack')
    assert error.value.code == 'media_history_revert_decision_pending'
    result = case.service.apply(view.id, payload, key=key)
    assert result.receipt.saved and not result.receipt.committed
    assert head(case.engine.storage) == case.head_oid and '저장 대기 보존 778' in (case.engine.storage.repo / case.path).read_text()


def test_saved_mutation_ack_loss_reads_actual_receipt_and_retry_does_not_repeat_mutation(media_revert_case):
    case = media_revert_case
    view = case.prepare()
    payload, key = decision(view), 'mutation-lost-ack'
    apply = case.engine.apply
    def lost_ack(*args, **kwargs):
        apply(*args, **kwargs)
        raise OSError('fixture original publication complete, ACK lost')
    with patch.object(case.engine, 'apply', side_effect=lost_ack):
        with pytest.raises(OSError):
            case.service.apply(view.id, payload, key=key)
    before = snapshot(case)
    with patch.object(case.engine.storage, 'commit_selected') as flush:
        observed = case.service.get(view.id)
        assert observed.status == 'applied' and observed.receipt.saved and not observed.receipt.committed
        assert flush.call_count == 0
    assert snapshot(case) == before
    with patch.object(case.engine, 'apply') as repeated:
        result = case.service.apply(view.id, payload, key=key)
        assert repeated.call_count == 0 and result.receipt.saved and not result.receipt.committed


def test_exact_signed_store_rejects_forged_review_even_with_valid_signature(media_revert_case):
    case = media_revert_case
    view = case.prepare()
    store = MediaHistoryRevertStore(case.engine.storage, 'proj_media_revert')
    raw = store.read(view.id)
    forged = copy.deepcopy(raw)
    forged['change_set']['operations'][0]['asset_id'] = 'asset_two'
    store.write(forged)
    with pytest.raises(ProjectError) as error:
        store.read(view.id)
    assert error.value.code == 'media_history_revert_invalid'


def test_undo_save_and_user_commit_preserve_preexisting_user_staging(media_revert_case):
    case = media_revert_case
    repo = case.engine.storage.repo
    # Establish a normal external Git committer's index for this fresh
    # fixture coordinator before introducing the user's independent staging.
    git(repo, 'add', '--', case.path)
    path = repo / 'user-staged.txt'
    path.write_text('user staging is independent\n')
    git(repo, 'add', '--', 'user-staged.txt')
    staged = (repo / '.git/index').read_bytes()
    # The storage baseline includes user staging when the review begins.
    from gdp.mutation import MutationEngine
    from gdp.storage import WorkspaceStorage
    case.engine = MutationEngine(WorkspaceStorage(repo, case.engine.storage.state.parent / 'fresh-staging-state'))
    case.engine.storage.status()
    view = case.prepare()
    result = case.service.apply(view.id, decision(view), key='undo-preserves-user-index')
    assert result.receipt.saved and not result.receipt.committed and (repo / '.git/index').read_bytes() == staged
    commit_pending(case.engine.storage)
    assert (repo / '.git/index').read_bytes() == staged
    assert b'user-staged.txt' in git(repo, 'diff', '--cached', '--name-only').splitlines()


def test_unsaved_mutation_get_never_recovers_but_original_apply_resumes_exact_snapshot(media_revert_case):
    case = media_revert_case
    view = case.prepare()
    payload, key = decision(view), 'unsaved-media-original-key'
    with patch.object(case.engine.storage, '_replace_file', side_effect=OSError('fixture interrupted original publication')):
        with pytest.raises(OSError):
            case.service.apply(view.id, payload, key=key)
    before = snapshot(case)
    with patch.object(case.engine.storage, 'recover') as recover, patch.object(case.engine.storage, 'commit_selected') as flush:
        opened = case.service.get(view.id)
        assert opened.status == 'ready' and opened.receipt is None and opened.checkpoint_status == 'not_started'
        assert opened.error.code == 'media_history_revert_recovery_required'
        assert recover.call_count == flush.call_count == 0
    assert snapshot(case) == before
    finished = case.service.apply(view.id, payload, key=key)
    assert finished.receipt.saved and not finished.receipt.committed
    assert (case.engine.storage.repo / case.path).read_text() == view.preview.projected_source


def test_unsaved_recovery_refuses_unreviewed_third_party_bytes(media_revert_case):
    case = media_revert_case
    view = case.prepare()
    payload, key = decision(view), 'unsaved-third-party-media'
    with patch.object(case.engine.storage, '_replace_file', side_effect=OSError('interrupted save')):
        with pytest.raises(OSError):
            case.service.apply(view.id, payload, key=key)
    path = case.engine.storage.repo / case.path
    path.write_bytes(path.read_bytes().replace(b'777', b'888'))
    before = snapshot(case)
    with pytest.raises(ProjectError) as error:
        case.service.apply(view.id, payload, key=key)
    assert error.value.code == 'media_history_revert_recovery_guard'
    assert snapshot(case) == before


def test_unsaved_retry_rejects_changed_current_asset_metadata_before_publication(media_revert_case):
    case = media_revert_case
    view = case.prepare()
    payload, key = decision(view), 'unsaved-current-asset-guard'
    with patch.object(case.engine.storage, '_replace_file', side_effect=OSError('interrupted save')):
        with pytest.raises(OSError):
            case.service.apply(view.id, payload, key=key)
    path = case.engine.storage.repo / 'assets/meta/asset_one.json'
    path.write_bytes(path.read_bytes().replace('사용자 설명'.encode(), '검토이후설명변경'.encode()))
    before = snapshot(case)
    with pytest.raises(ProjectError) as error:
        case.service.apply(view.id, payload, key=key)
    assert error.value.code == 'media_history_revert_stale_asset'
    assert snapshot(case) == before


def test_late_asset_change_after_pending_intent_cannot_publish_reference(media_revert_case):
    case = media_revert_case
    view = case.prepare()
    original = case.engine.storage._write_state
    changed = False
    before = snapshot(case)
    def write(state):
        nonlocal changed
        original(state)
        if not changed and any(not value['saved'] for value in state['pending']):
            path = case.engine.storage.repo / 'assets/meta/asset_one.json'
            path.write_bytes(path.read_bytes().replace('사용자 설명'.encode(), 'late-current-asset-change'.encode()))
            changed = True
    with patch.object(case.engine.storage, '_write_state', side_effect=write):
        with pytest.raises(ProjectError) as error:
            case.service.apply(view.id, decision(view), key='late-asset-publication-guard')
    assert changed and error.value.code == 'media_history_revert_stale_asset'
    after = snapshot(case)
    assert after['head'] == before['head'] and after['index'] == before['index']
    assert after['originals'][case.path] == before['originals'][case.path]
