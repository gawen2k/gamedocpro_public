"""Read-only document/absence source proofs for imports (ADR 0111: no checkpoint commit)."""
from __future__ import annotations

import copy
from unittest.mock import patch

import pytest

from block_history_revert_fixture import revert_case, revert_source, snapshot
from gdp.document_import_checkpoint import (
    _same_source, readonly_batch, require_current_source, validate_checkpoint_plan,
)
from gdp.project_config import ProjectError
from gdp.mutation import MutationEngine
from gdp.storage import WorkspaceStorage, digest
from test_mutation import git

pytestmark = pytest.mark.integration
DOC = 'doc_history'
PATH = 'docs/combat/doc_history.md'


def proof(case, *, document_id=DOC, path=PATH, source=None):
    if source is None and document_id == DOC:
        source = case.engine.storage.read_file(path)
    return require_current_source(case.engine.storage, document_id=document_id, path=path, source=source)


def save(storage, path, raw, *, key):
    return storage.save({path: raw}, {path: storage.file_digest(path)}, operation_id='op_' + key,
        request_id='req_' + key, idempotency_key=key, fingerprint=digest(key.encode()), message='import fixture ' + key)


def legacy_plan(storage, source):
    state = storage._load()
    head = git(storage.repo, 'rev-parse', 'HEAD')
    return {'initial_head_oid': head, 'document_id': DOC, 'path': PATH, 'digest': digest(source),
            'baseline': dict(state['baseline']), 'generation': state['generation'], 'pending': []}


def test_saved_pending_original_is_proven_without_commit_and_keeps_staging_and_raw_bom_crlf(revert_case):
    case, storage = revert_case, revert_case.engine.storage
    source = b'\xef\xbb\xbf' + revert_source('선행0 001, 예외=1+1\n').replace(b'\n', b'\r\n').rstrip(b'\r\n')
    git(storage.repo, 'add', '--', PATH)
    user = storage.repo / 'user.txt'
    user.write_text('keep user staging')
    git(storage.repo, 'add', '--', 'user.txt')
    # A fresh normal coordinator with unrelated staging already present.
    case.engine = MutationEngine(WorkspaceStorage(storage.repo, storage.state.parent / 'staging-state'))
    storage = case.engine.storage
    save(storage, PATH, source, key='before_md_import')
    before = snapshot(case)
    with patch.object(storage, 'commit_selected', side_effect=AssertionError('proof cannot commit')):
        assert proof(case, source=source) == before['head']
    assert snapshot(case) == before
    assert [item['path'] for item in storage.working_changes()['files']] == [PATH]


def test_new_path_absence_is_proven_with_unrelated_pending_saves(revert_case):
    case, storage = revert_case, revert_case.engine.storage
    save(storage, 'settings/settings_after_import.json', b'{"preserve":true}\n', key='md_later_queue')
    before = snapshot(case)
    proof(case, document_id='doc_md_created', path='docs/notes/doc_md_created.md')
    assert snapshot(case) == before


@pytest.mark.parametrize('change', ['source', 'duplicate_owner', 'index', 'branch'])
def test_source_owner_catalog_or_git_race_rejects(revert_case, change):
    case, storage = revert_case, revert_case.engine.storage
    source = storage.read_file(PATH)
    proof(case, source=source)
    if change == 'source':
        (storage.repo / PATH).write_bytes(source + b'\n')
    elif change == 'duplicate_owner':
        (storage.repo / 'docs/combat/duplicate.md').write_bytes(source)
    elif change == 'index':
        (storage.repo / 'later.txt').write_text('preserve later staging')
        git(storage.repo, 'add', '--', 'later.txt')
    else:
        git(storage.repo, 'switch', '-qc', 'work/md_other')
    before = snapshot(case)
    with pytest.raises(ProjectError):
        proof(case, source=source)
    assert snapshot(case) == before


def test_new_absence_proof_rejects_owner_on_another_path(revert_case):
    storage = revert_case.engine.storage
    new_id, new_path = 'doc_new_fixed', 'docs/notes/doc_new_fixed.md'
    (storage.repo / 'docs/combat/other-path.md').write_bytes(revert_source(document_id=new_id, block_id='blk_md_new'))
    before = snapshot(revert_case)
    with pytest.raises(ProjectError):
        proof(revert_case, document_id=new_id, path=new_path)
    assert snapshot(revert_case) == before


def test_stale_reviewed_original_rejects_after_later_saved_change(revert_case):
    case, storage = revert_case, revert_case.engine.storage
    source = storage.read_file(PATH)
    save(storage, PATH, revert_source('검토 뒤 저장\n'), key='md_later_save')
    with pytest.raises(ProjectError):
        proof(case, source=source)


@pytest.mark.parametrize('fault', ['owner', 'digest', 'path', 'head', 'generation', 'queue', 'extra'])
def test_legacy_checkpoint_plan_still_validates_strictly(revert_case, fault):
    storage = revert_case.engine.storage
    source = storage.read_file(PATH)
    plan = legacy_plan(storage, source)
    validate_checkpoint_plan(plan, expected_head_oid=plan['initial_head_oid'], document_id=DOC, path=PATH, source=source)
    bad = copy.deepcopy(plan)
    if fault == 'owner': bad['document_id'] = 'doc_other'
    elif fault == 'digest': bad['digest'] = '0' * 64
    elif fault == 'path': bad['path'] = 'docs/combat/other.md'
    elif fault == 'head': bad['initial_head_oid'] = '1' * 40
    elif fault == 'generation': bad['generation'] = True
    elif fault == 'queue': bad['pending'] = [{'files': {}}]
    else: bad['caller_command'] = 'never'
    with pytest.raises(ProjectError):
        validate_checkpoint_plan(bad, expected_head_oid=plan['initial_head_oid'], document_id=DOC, path=PATH, source=source)


def test_exact_eight_mib_source_is_proven_and_larger_is_refused(revert_case):
    storage = revert_case.engine.storage
    prefix = revert_source('')
    source = prefix + b'x' * (8 * 1024 * 1024 - len(prefix))
    assert len(source) == 8 * 1024 * 1024
    save(storage, PATH, source, key='md_exact_limit')
    proof(revert_case, source=source)
    with pytest.raises(ProjectError) as error:
        proof(revert_case, source=source + b'x')
    assert error.value.status == 413


def test_raw_owner_observation_detects_late_catalog_or_journal_change(revert_case):
    storage = revert_case.engine.storage
    source = storage.read_file(PATH)
    from gdp.document_export_snapshot import DocumentExportSnapshot
    actual = DocumentExportSnapshot.final_check
    def race(observation):
        (storage.repo / 'docs/combat/duplicate-late.md').write_bytes(source)
        actual(observation)
    with readonly_batch(storage), patch.object(DocumentExportSnapshot, 'final_check', race):
        with pytest.raises(ProjectError):
            _same_source(storage, DOC, PATH, source)
