"""Full-sheet current-original proofs without any Git checkpoint commit (ADR 0111)."""
from __future__ import annotations

import copy
import json
from unittest.mock import patch

import pytest

from cell_history_revert_fixture import COLUMN, NOTE, SCHEMA_PATH, SHEET, make_cell_case, schema_source, snapshot
from git_commit_helpers import commit_pending
from gdp.block_history_revert_checkpoint import _pending_entry
from gdp.contracts import row_shard
from gdp.project_config import ProjectError
from gdp.sheet_codec import pretty_json, serialize_rows
from gdp.sheet_import_checkpoint import require_current_sources, source_files, validate_checkpoint_plan
from gdp.storage import WorkspaceStorage, digest
from test_mutation import git

pytestmark = pytest.mark.integration


def originals(case):
    repo = case.engine.storage.repo
    return {path.relative_to(repo).as_posix(): path.read_bytes()
            for path in sorted((repo / 'sheets' / SHEET).rglob('*')) if path.is_file()}


def prove(case, sources, *, sheet_id=SHEET, pin=True):
    storage = case.engine.storage
    require_current_sources(storage, sheet_id=sheet_id, sources=sources,
                            expected_head_oid=git(storage.repo, 'rev-parse', 'HEAD') if pin else None)


def legacy_plan(case, sources):
    """The checkpoint plan that records written before ADR 0111 still carry."""
    storage = case.engine.storage
    state = storage._load()
    head = git(storage.repo, 'rev-parse', 'HEAD')
    return {"initial_head_oid": head, "sheet_id": SHEET, "files": source_files(SHEET, sources),
            "baseline": dict(state["baseline"]), "generation": state["generation"],
            "pending": [_pending_entry(storage, entry, len(head)) for entry in state["pending"]]}


def save(storage, files, *, key):
    return storage.save(files, {path: storage.file_digest(path) for path in files},
        operation_id='op_' + key, request_id='req_' + key, idempotency_key=key,
        fingerprint=digest(key.encode()), message='temporary import original proof ' + key)


def changed_shard(raw):
    rows = {row['row_id']: row for row in (json.loads(line) for line in raw.splitlines())}
    rows[next(iter(rows))]['values'][COLUMN] += 1
    return serialize_rows(rows)


def no_commit():
    return patch.object(WorkspaceStorage, 'commit_selected', side_effect=AssertionError('an import proof cannot commit'))


def test_current_original_proof_accepts_saved_pending_and_future_absence_without_committing(tmp_path):
    case = make_cell_case(tmp_path, staging=True)
    storage = case.engine.storage
    sources = originals(case)
    path = next(path for path in sources if path.endswith('.jsonl'))
    changed = changed_shard(sources[path])
    assert changed != sources[path]
    save(storage, {path: changed}, key='before_import')
    save(storage, {'settings/settings_unrelated.json': b'{"note":"unrelated pending user save"}\n'}, key='unrelated')
    sources = originals(case)
    missing = next(f'sheets/{SHEET}/rows/{number:02x}.jsonl' for number in range(256)
                   if f'sheets/{SHEET}/rows/{number:02x}.jsonl' not in sources)
    sources[missing] = None
    before = snapshot(case)
    with no_commit():
        prove(case, sources)
    # The uncommitted saved shard is the reviewed original; nothing is committed.
    assert snapshot(case) == before
    assert len(storage._load()["pending"]) == 2


def test_single_shard_subset_cannot_claim_a_full_sheet_original(tmp_path):
    case = make_cell_case(tmp_path)
    sources = originals(case)
    sources.pop(next(path for path in sources if path.endswith('.jsonl')))
    before = snapshot(case)
    with pytest.raises(ProjectError, match='검토 후'):
        prove(case, sources)
    assert snapshot(case) == before


@pytest.mark.parametrize('change', ['source', 'extra_shard', 'index', 'branch', 'head'])
def test_external_source_catalog_or_git_change_refuses_the_original_proof(tmp_path, change):
    case = make_cell_case(tmp_path)
    storage, sources = case.engine.storage, originals(case)
    prove(case, sources)
    head = git(storage.repo, 'rev-parse', 'HEAD')
    if change == 'source':
        path = next(path for path in sources if path.endswith('.jsonl'))
        (storage.repo / path).write_bytes(sources[path] + b'\n')
    elif change == 'extra_shard':
        missing = next(f'{number:02x}' for number in range(256)
                       if f'sheets/{SHEET}/rows/{number:02x}.jsonl' not in sources)
        (storage.repo / f'sheets/{SHEET}/rows/{missing}.jsonl').write_bytes(b'')
    elif change == 'index':
        (storage.repo / 'staged-later.txt').write_text('preserve this user input')
        git(storage.repo, 'add', '--', 'staged-later.txt')
    elif change == 'branch':
        git(storage.repo, 'switch', '-qc', 'work/import-other')
    else:
        save(storage, {'settings/settings_import_later.json': b'{"note":"later"}\n'}, key='later_commit')
        commit_pending(storage)
    before = snapshot(case)
    with no_commit(), pytest.raises(ProjectError):
        require_current_sources(storage, sheet_id=SHEET, sources=sources, expected_head_oid=head)
    assert snapshot(case) == before


def test_an_unpinned_proof_survives_a_user_commit_of_other_saves(tmp_path):
    case = make_cell_case(tmp_path)
    storage, sources = case.engine.storage, originals(case)
    save(storage, {'settings/settings_import_later.json': b'{"note":"later"}\n'}, key='later_commit')
    commit_pending(storage)
    with no_commit():
        prove(case, sources, pin=False)


def test_new_sheet_multishard_absence_is_proven_and_the_later_save_stays_pending(tmp_path):
    case = make_cell_case(tmp_path)
    storage = case.engine.storage
    sheet_id = 'sheet_importcreated'
    schema_path = f'sheets/{sheet_id}/schema.json'
    schema = json.loads(schema_source()); schema['id'] = sheet_id
    ids = ['row_importfirst']
    ids.append(next(f'row_importother{n}' for n in range(256) if row_shard(f'row_importother{n}') != row_shard(ids[0])))
    projected = {schema_path: pretty_json(schema)}
    for row in ids:
        projected[f'sheets/{sheet_id}/rows/{row_shard(row)}.jsonl'] = serialize_rows({row: {
            'row_id': row, 'status': 'draft', 'values': {COLUMN: 100, NOTE: '새 행 원문 001'}}})
    absent = dict.fromkeys(projected)
    assert all(entry['digest'] is None for entry in source_files(sheet_id, absent))
    with no_commit():
        prove(case, absent, sheet_id=sheet_id)
    result = save(storage, projected, key='new_sheet_import')
    assert result['saved'] and not result['committed']
    with pytest.raises(ProjectError):
        prove(case, absent, sheet_id=sheet_id)
    commit = commit_pending(storage)['operations'][-1]['commit_oid']
    assert all(storage.read_at_commit(commit, path) == raw for path, raw in projected.items())


@pytest.mark.parametrize('fault', ['omit_file', 'other_sheet', 'generation', 'queue', 'schema_delete', 'unsafe_path'])
def test_authenticated_but_inconsistent_checkpoint_proofs_are_rejected(tmp_path, fault):
    case = make_cell_case(tmp_path)
    sources = originals(case)
    plan = legacy_plan(case, sources)
    bad = copy.deepcopy(plan)
    if fault == 'omit_file': bad['files'].pop()
    elif fault == 'other_sheet': bad['sheet_id'] = 'sheet_other'
    elif fault == 'generation': bad['generation'] = True
    elif fault == 'queue': bad['pending'] = [{'files': {}}]
    elif fault == 'schema_delete': sources[SCHEMA_PATH] = None
    else: sources['../outside'] = b'never read'
    with pytest.raises(ProjectError):
        validate_checkpoint_plan(bad, expected_head_oid=plan['initial_head_oid'], sheet_id=SHEET, sources=sources)


def test_checkpoint_source_budget_does_not_read_or_accept_oversized_shard():
    with pytest.raises(ProjectError) as error:
        source_files(SHEET, {SCHEMA_PATH: schema_source(), f'sheets/{SHEET}/rows/00.jsonl': b'x' * (8 * 1024 * 1024 + 1)})
    assert error.value.status == 413
