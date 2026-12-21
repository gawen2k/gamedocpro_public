"""Real local HTTP guards and cold read lifecycle for media reference undo."""
from __future__ import annotations

from unittest.mock import patch

import pytest
from git_commit_helpers import commit_pending

from asset_history_http_fixture import (
    media_history_http as media_history_http,
)
from asset_history_git_fixture import commit, git, head, write_asset, write_document
from gdp.codec import parse_document
from gdp.contracts import new_id
from gdp.media_history_revert_contracts import MediaHistoryRevertView
from gdp.mutation import MutationEngine
from gdp.projects import ProjectStore
from gdp.storage import WorkspaceStorage
from gdp.workspace_api import WorkspaceHub
from test_mutation import changes

pytestmark = pytest.mark.integration



def seed(api, original):
    storage = original.engine.storage
    git(storage.repo, 'config', 'user.name', 'Media HTTP Fixture')
    git(storage.repo, 'config', 'user.email', 'fixture@example.test')
    write_asset(storage.repo, 'asset_two', b'second file bytes')
    path = write_document(storage.repo, original.asset_id, document_id='doc_media', block_id='blk_media')
    commit(storage.repo, ['assets', 'docs'], 'document before selected replacement')
    engine = MutationEngine(WorkspaceStorage(storage.repo, storage.state))
    block = parse_document((storage.repo / path).read_bytes()).blocks[0]
    engine.apply(changes({'op': 'replace_media_reference', 'target': {'resource_id': 'doc_media', 'kind': 'block',
        'block_id': block.id, 'digest': block.digest}, 'asset_id': 'asset_two'}), idempotency_key='http-historical-media-replace')
    storage = engine.storage
    commit_pending(storage)
    source = (storage.repo / path).read_bytes()
    import hashlib
    return engine, {'request_id': new_id('req'), 'head_oid': head(storage), 'commit_oid': head(storage),
        'block_id': 'blk_media', 'asset_id': 'asset_two', 'expected_document_digest': hashlib.sha256(source).hexdigest()}


def prepare(api, payload, key='prepare-http-media-revert'):
    response = api.post('documents/doc_media/media-history-reverts', payload, key=key)
    assert response.status_code == 200, response.text
    return MediaHistoryRevertView.model_validate(response.json())


def decision(view):
    return {'request_id': new_id('req'), 'expected_preview_digest': view.preview_digest}


def test_http_prepare_get_by_request_discard_and_apply_roundtrip(media_history_http):
    api, case = media_history_http
    engine, payload = seed(api, case)
    view = prepare(api, payload)
    opened = api.client.get(api.path('media-history-reverts/' + view.id), headers=api.headers())
    assert opened.status_code == 200 and opened.headers['cache-control'] == 'no-store' and opened.headers['etag']
    lookup = api.get('documents/doc_media/media-history-reverts?request_id=' + payload['request_id'])
    assert lookup['id'] == view.id
    result = api.post('media-history-reverts/' + view.id + '/apply', decision(view), key='apply-http-media')
    assert result.status_code == 200, result.text
    applied = result.json()
    assert applied['status'] == 'applied' and applied['receipt']['saved'] and not applied['receipt']['committed']
    assert applied['receipt']['commit_oid'] is None and head(engine.storage) == payload['head_oid']
    assert case.asset_id in api.get('documents/doc_media')['source']
    pending = {item['path'] for item in api.get('git/changes')['files']}
    assert pending == {api.get('resources/doc_media')['path']}


@pytest.mark.parametrize('missing,status', [('Origin', 403), ('X-GDP-Session', 401), ('Idempotency-Key', 422)])
def test_prepare_requires_current_local_operation_guards(media_history_http, missing, status):
    api, case = media_history_http
    _, payload = seed(api, case)
    headers = api.headers()
    headers.pop(missing)
    response = api.client.post(api.path('documents/doc_media/media-history-reverts'), headers=headers, json=payload)
    assert response.status_code == status


@pytest.mark.parametrize('field', ['asset_id=asset_other', 'storage=local', 'request_id=req_other'])
def test_prepare_query_is_closed_and_duplicate_free(media_history_http, field):
    api, case = media_history_http
    _, payload = seed(api, case)
    response = api.post('documents/doc_media/media-history-reverts?' + field, payload)
    assert response.status_code == 422


def test_current_local_auth_precedes_private_record_existence(media_history_http):
    api, case = media_history_http
    response = api.client.get(api.path('media-history-reverts/mrevert_' + 'f' * 32))
    assert response.status_code == 401


def test_cold_prepare_get_and_discard_do_not_commit_on_shutdown(media_history_http):
    api, case = media_history_http
    _, payload = seed(api, case)
    # Read/review routes must not add this otherwise cold engine to the local
    # autosave set, even when a saved queue already exists.
    with patch('gdp.workspace_api.WorkspaceHub.schedule') as schedule, patch.object(WorkspaceStorage, 'commit_selected') as flush:
        view = prepare(api, payload)
        assert api.get('media-history-reverts/' + view.id)['status'] == 'ready'
        discarded = api.post('media-history-reverts/' + view.id + '/discard', decision(view), key='discard-cold-media')
        assert discarded.status_code == 200 and discarded.json()['status'] == 'discarded'
        assert schedule.call_count == flush.call_count == 0
    # Ownership, rather than a no-op commit mock, controls shutdown behavior.
    hub = next(handler.__self__ for handler in api.client.app.router.on_shutdown
               if isinstance(getattr(handler, "__self__", None), WorkspaceHub))
    assert hub.unopened == set(hub.engines.values())


@pytest.mark.parametrize('private_error', [False, True])
def test_http_late_local_denial_hides_already_read_review_and_private_errors(media_history_http, monkeypatch, private_error):
    from gdp.media_history_revert_store import MediaHistoryRevertStore
    from gdp.project_config import ProjectError
    api, case = media_history_http
    _, payload = seed(api, case)
    view = prepare(api, payload)
    original_read, original_paths, revoked = MediaHistoryRevertStore.read, ProjectStore.workspace_paths, False
    def paths(store, *args, **kwargs):
        if revoked:
            raise ProjectError('permission_revoked', 'current authority unavailable', 403)
        return original_paths(store, *args, **kwargs)
    def read(store, job_id):
        nonlocal revoked
        value = original_read(store, job_id)
        revoked = True
        if private_error:
            raise ProjectError('private_fixture_error', 'private source error', 404)
        return value
    with monkeypatch.context() as scoped:
        scoped.setattr(ProjectStore, 'workspace_paths', paths)
        scoped.setattr(MediaHistoryRevertStore, 'read', read)
        response = api.client.get(api.path('media-history-reverts/' + view.id), headers=api.headers())
    assert revoked and response.status_code == 403
    assert response.json()['detail']['code'] == 'permission_revoked'
    assert 'private_fixture' not in response.text and '미디어 사용 맥락' not in response.text


def test_cold_observation_preserves_head_staging_pending_and_journal_without_schedule_recovery(media_history_http):
    api, case = media_history_http
    engine, payload = seed(api, case)
    # A pending description is deliberately not part of any history observation.
    with engine.storage.read_batch():
        asset = engine._index().get('asset_two', 'asset')
    engine.apply(changes({'op': 'update_asset_description', 'asset_id': 'asset_two', 'expected_digest': asset.digest,
        'description': '아직커밋하지않은설명', 'tags': [], 'source_capture_id': None}), idempotency_key='pending-description-before-observation')
    before = {'head': head(engine.storage), 'index': (api.repo / '.git/index').read_bytes(),
              'journal': (engine.storage.state / 'storage.json').read_bytes(),
              'source': engine.storage.read_file('docs/sample/a.md')}
    with patch('gdp.workspace_api.WorkspaceHub.schedule') as schedule, patch.object(WorkspaceStorage, 'commit_selected') as flush, patch.object(WorkspaceStorage, 'recover') as recover:
        response = api.client.get(api.path('documents/doc_media/media-history-reverts/observation'), headers=api.headers())
        assert response.status_code == 200, response.text
        assert response.json() == {'project_id': api.project_id, 'document_id': 'doc_media', 'digest': payload['expected_document_digest']}
        assert response.headers['cache-control'] == 'no-store'
        assert schedule.call_count == flush.call_count == recover.call_count == 0
    after = {'head': head(engine.storage), 'index': (api.repo / '.git/index').read_bytes(),
             'journal': (engine.storage.state / 'storage.json').read_bytes(),
             'source': engine.storage.read_file('docs/sample/a.md')}
    assert after == before
