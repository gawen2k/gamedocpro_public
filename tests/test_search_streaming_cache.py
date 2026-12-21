"""Real private SQLite/Git fixtures for bounded cache construction and publication."""
from __future__ import annotations

import dataclasses
import errno
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from gdp.contracts import row_shard
from gdp.project_backup_job_lease import JobLease
from gdp.project_config import ProjectError
from gdp.search_cache_support import BuildBudget, BuildLimits, ENTRY_SELECT, decode_entry
from gdp.search_cache_writer import batches
from gdp.search_index import INDEX_VERSION, SearchEntry, SearchIndex, projection, select_entries, source_manifest
from gdp.sheet_codec import pretty_json
from test_mutation import engine, git  # noqa: F401
from test_search_index import add_document, ask

pytestmark = pytest.mark.integration


def captured(engine: Any) -> tuple[Any, int]:
    with engine.storage.read_batch():
        return engine._index(), engine._generation()


def limits(**values: Any) -> BuildLimits:
    return dataclasses.replace(BuildLimits(4_000_000, 2 * 1024**3, 256_000_000), **values)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def data(cache: SearchIndex) -> dict[str, tuple[Any, ...]]:
    with cache._open(create=False) as db:
        return {row['key']: tuple(row) for row in db.execute('SELECT key,entry_id,context_id,fields,fingerprint,norm FROM entries')}


def test_projection_is_streamed_and_compact_database_decodes_all_exact_entries(engine: Any) -> None:
    index, generation = captured(engine)
    stream = projection(index)
    assert iter(stream) is stream
    expected = list(stream)
    cache = SearchIndex(engine.storage, limits=limits(batch=2048))
    assert cache.prepare(index, generation)
    with cache.snapshot(index, generation, prepared=True) as snapshot:
        actual = list(select_entries(snapshot.connection, [entry.key for entry in expected]))
        assert sorted(actual, key=lambda entry: entry.key) == sorted(expected, key=lambda entry: entry.key)
        assert {entry.kind for entry in actual} == {'doc', 'block', 'sheet', 'row', 'cell', 'asset', 'view'}
        assert snapshot.connection.execute('PRAGMA application_id').fetchone()[0] == 0x50445332
        assert snapshot.connection.execute('PRAGMA user_version').fetchone()[0] == 2
    assert cache.last_build_stats and cache.last_build_stats['entries'] == len(expected)


def test_cells_share_row_context_without_losing_fixed_locations_or_original_values(engine: Any) -> None:
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    cache.prepare(index, generation)
    with cache._open(create=False) as db:
        for row_id in index.row_sheets:
            records = db.execute("SELECT e.kind,e.column_id,c.row_id,e.context_id FROM entries e JOIN contexts c ON c.context_id=e.context_id WHERE c.row_id=?", (row_id,)).fetchall()
            assert len({row['context_id'] for row in records}) == 1
            assert sum(row['kind'] == 'row' for row in records) == 1
            assert all(row['column_id'] for row in records if row['kind'] == 'cell')
        assert 'payload' not in {row[1] for row in db.execute('PRAGMA table_info(entries)')}
        assert any(entry.kind == 'cell' and entry.fields == {'value': '0.10'} for entry in select_entries(db, list(data(cache))))


def test_byte_batches_do_not_depend_on_total_entries_and_allow_one_normal_large_entry(tmp_path: Path) -> None:
    budget = BuildBudget(tmp_path, tmp_path / 'db', limits(batch=4096))
    entries = (SearchEntry(f'doc:doc_{number}', 'doc', f'doc_{number}', 'title', 'general', 'draft', 'a' * 64, 'resource', {'body': 'value' * 10}) for number in range(1000))
    groups = list(batches(entries, budget))
    assert sum(map(len, groups)) == 1000 and max(map(len, groups)) < 10
    assert budget.peak_batch_bytes <= 4096
    large = SearchEntry('doc:doc_large', 'doc', 'doc_large', '', 'general', 'draft', 'a' * 64, 'resource', {'body': 'x' * (8 * 1024**2)})
    large_budget = BuildBudget(tmp_path, tmp_path / 'db', limits())
    prepared = next(batches(iter([large]), large_budget))
    assert len(prepared) == 1 and 4 * 1024**2 < large_budget.peak_batch_bytes <= large_budget.limits.single


def test_changed_shard_projects_only_its_owner_and_writes_only_changed_row_family(engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.search_cache_writer as writer
    ask(engine, '몬스터')
    cache = SearchIndex(engine.storage)
    before = data(cache)
    index, _ = captured(engine)
    sheet_id = 'sheet_monsters'
    row_id, row = next(iter(index.rows[sheet_id].items()))
    path = index.resources[row_id].path
    originals = engine.storage.repo / path
    lines = [json.loads(line) for line in originals.read_text().splitlines()]
    for value in lines:
        if value['row_id'] == row_id:
            value['values']['col_hp'] += 1
    originals.write_bytes(b''.join(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode() + b'\n' for value in lines))
    visited = []
    original = writer.owner_entries
    def observe(index: Any, owner: Any) -> Any:
        visited.append(owner.path)
        return original(index, owner)
    monkeypatch.setattr(writer, 'owner_entries', observe)
    current, generation = captured(engine)
    assert cache.prepare(current, generation)
    after = data(cache)
    assert visited == [path]
    changed = {key for key in before if before[key] != after[key]}
    assert changed == {key for key in before if key == f'row:{row_id}' or key.startswith(f'cell:{row_id}:')}
    assert all(before[key][1] == after[key][1] for key in before)


def test_raw_only_shard_change_updates_owner_manifest_without_rewriting_entries(engine: Any) -> None:
    ask(engine, '몬스터')
    cache = SearchIndex(engine.storage)
    index, _ = captured(engine)
    path = engine.storage.repo / next(iter(index.shards))
    before = data(cache)
    old_manifest = source_manifest(index)
    path.write_bytes(b' ' + path.read_bytes())
    current, generation = captured(engine)
    assert source_manifest(current) != old_manifest
    assert cache.prepare(current, generation)
    assert data(cache) == before
    assert cache.last_build_stats and cache.last_build_stats['owners_changed'] == 1


@pytest.mark.parametrize('field,value', [('title', '새 시트 제목'), ('status', 'archived'), ('module', 'newmodule')])
def test_schema_dependency_updates_row_cell_and_view_contexts(engine: Any, field: str, value: str) -> None:
    ask(engine, '몬스터')
    path = engine.storage.repo / 'sheets/sheet_monsters/schema.json'
    raw = json.loads(path.read_bytes())
    raw[field] = value
    path.write_bytes(pretty_json(raw))
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    cache.prepare(index, generation)
    with cache._open(create=False) as db:
        actual = {entry.key: entry for entry in select_entries(db, [entry.key for entry in projection(index)])}
        assert actual == {entry.key: entry for entry in projection(index)}
        rows = [entry for entry in actual.values() if entry.kind in {'row', 'cell'}]
        assert rows
        if field == 'title':
            assert all(entry.title.startswith(value) for entry in rows)
        elif field == 'status':
            assert all(entry.status == value for entry in rows)
            assert actual['view:view_monsters'].status == value
        else:
            assert all(entry.module == value for entry in rows)
            assert actual['view:view_monsters'].module == value


def test_deleted_owner_and_moved_document_remove_old_paths_without_duplicate_entries(engine: Any) -> None:
    path = add_document(engine, 'doc_disposable', '고유 제목', '고유 본문')
    ask(engine, '고유')
    destination = path.parent.parent / 'moved' / path.name
    destination.parent.mkdir()
    destination.write_bytes(path.read_bytes().replace(b'module: general', b'module: moved'))
    path.unlink()
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    cache.prepare(index, generation)
    with cache._open(create=False) as db:
        assert db.execute("SELECT count(*) FROM entries WHERE key='doc:doc_disposable'").fetchone()[0] == 1
        assert not db.execute('SELECT 1 FROM owners WHERE path=?', (path.relative_to(engine.storage.repo).as_posix(),)).fetchone()
    destination.unlink()
    current, generation = captured(engine)
    cache.prepare(current, generation)
    with cache._open(create=False) as db:
        assert not db.execute("SELECT 1 FROM entries WHERE key IN ('doc:doc_disposable','block:blk_disposable')").fetchall()
        assert not db.execute("SELECT 1 FROM contexts WHERE resource_id='doc_disposable'").fetchall()


def test_new_database_is_invisible_until_final_publication_and_source_race_preserves_it(engine: Any) -> None:
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    path = engine.storage.repo / 'docs/exploration/doc_secondary.md'
    changed = path.read_bytes().replace(b'Secondary', b'Different')
    def finalize(publish: Any) -> None:
        assert not cache.path.exists()
        assert len(list(cache.root.glob('building-*.sqlite3'))) == 1
        path.write_bytes(changed)
        cache._finalize(index, generation, source_manifest(index), publish)
    with pytest.raises(ProjectError) as error:
        cache.prepare(index, generation, finalize=finalize)
    assert error.value.code == 'stale_digest' and error.value.status == 412
    assert not cache.path.exists() and not list(cache.root.glob('building-*'))
    assert path.read_bytes() == changed


def test_failed_healthy_update_rolls_back_sql_bytes_and_preserves_source(engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.search_index as module
    path = add_document(engine, 'doc_failure', '실패 제목', '초기 본문')
    ask(engine, '실패')
    cache = SearchIndex(engine.storage)
    before = cache.path.read_bytes()
    path.write_bytes(path.read_bytes().replace('초기'.encode(), '변경'.encode()))
    source = path.read_bytes()
    index, generation = captured(engine)
    original = module.write_projection
    def interrupted(*args: Any, **kwargs: Any) -> Any:
        original(*args, **kwargs)
        raise OSError(errno.ENOSPC, 'owned fixture disk full')
    monkeypatch.setattr(module, 'write_projection', interrupted)
    with pytest.raises(ProjectError) as error:
        cache.prepare(index, generation)
    assert error.value.code == 'search_cache_space'
    assert cache.path.read_bytes() == before and path.read_bytes() == source
    assert not list(cache.root.glob('quarantine-*'))


@pytest.mark.parametrize('reason', ['cancel', 'deadline'])
def test_mid_build_cancellation_or_deadline_preserves_healthy_cache(engine: Any, monkeypatch: pytest.MonkeyPatch, reason: str) -> None:
    import gdp.search_cache_writer as writer
    ask(engine, '몬스터')
    cache = SearchIndex(engine.storage, limits=limits(batch=2048))
    before = cache.path.read_bytes()
    path = add_document(engine, 'doc_interrupt', '중단 제목', '중단 본문' * 100)
    index, generation = captured(engine)
    original = writer.batches
    cancelled = False
    def interrupt(entries: Any, budget: Any) -> Any:
        nonlocal cancelled
        for batch in original(entries, budget):
            yield batch
            if reason == 'deadline':
                budget.deadline = 0.0
            else:
                cancelled = True
    monkeypatch.setattr(writer, 'batches', interrupt)
    with pytest.raises(ProjectError) as error:
        cache.prepare(index, generation, cancel=lambda: cancelled)
    assert error.value.code == ('search_build_cancelled' if reason == 'cancel' else 'search_build_timeout')
    assert cache.path.read_bytes() == before and path.exists()


@pytest.mark.parametrize('bound', ['database', 'aggregate', 'headroom'])
def test_disk_bounds_are_explicit_and_do_not_publish_partial_cache(engine: Any, monkeypatch: pytest.MonkeyPatch, bound: str) -> None:
    import gdp.search_cache_support as support
    chosen = limits(**{bound: 1}) if bound != 'headroom' else limits()
    if bound == 'headroom':
        monkeypatch.setattr(support.shutil, 'disk_usage', lambda path: type('Usage', (), {'free': 0})())
    cache = SearchIndex(engine.storage, limits=chosen)
    index, generation = captured(engine)
    with pytest.raises(ProjectError) as error:
        cache.prepare(index, generation)
    assert error.value.code == 'search_cache_space'
    assert not cache.path.exists() and not list(cache.root.glob('building-*'))


def test_sqlite_full_rolls_back_existing_cache_including_rollback_journal(engine: Any) -> None:
    ask(engine, '몬스터')
    cache = SearchIndex(engine.storage)
    before = cache.path.read_bytes()
    cache.limits = limits(database=len(before))
    add_document(engine, 'doc_full', '큰 자료', 'distinctword ' * 30000)
    index, generation = captured(engine)
    with pytest.raises(ProjectError) as error:
        cache.prepare(index, generation)
    assert error.value.code == 'search_cache_space'
    assert cache.path.read_bytes() == before
    assert not Path(str(cache.path) + '-journal').exists()


def test_builder_kernel_lease_is_nonblocking_across_processes(engine: Any) -> None:
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    script = "from pathlib import Path; import sys; from gdp.project_backup_job_lease import JobLease; lease=JobLease(Path(sys.argv[1])); assert lease.acquire(); print('ready',flush=True); sys.stdin.readline(); lease.release()"
    process = subprocess.Popen([sys.executable, '-c', script, str(cache.root / 'worker.lock')], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout is not None and process.stdout.readline().strip() == 'ready'
        with pytest.raises(ProjectError) as error:
            cache.prepare(index, generation)
        assert error.value.code == 'search_cache_busy' and error.value.status == 409
        assert not cache.path.exists()
    finally:
        process.communicate('\n', timeout=10)
    assert process.returncode == 0 and cache.prepare(index, generation)


def test_same_generation_readers_work_during_explicit_rebuild_and_finish_before_commit(engine: Any) -> None:
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    cache.prepare(index, generation)
    ready, release = threading.Event(), threading.Event()
    errors = []
    def finalize(publish: Any) -> None:
        ready.set()
        assert release.wait(10)
        publish()
    def build() -> None:
        try:
            SearchIndex(engine.storage).prepare(index, generation, rebuild=True, finalize=finalize)
        except BaseException as error:
            errors.append(error)
    with cache.snapshot(index, generation, prepared=True) as reader:
        thread = threading.Thread(target=build)
        thread.start()
        try:
            assert ready.wait(10)
            assert not SearchIndex(engine.storage).prepare(index, generation)
            assert reader.connection.execute('SELECT count(*) FROM entries').fetchone()[0] == reader.cache.indexed_count
        finally:
            release.set()
    thread.join(10)
    assert not thread.is_alive() and not errors


def test_v1_requires_explicit_rebuild_and_failed_replacement_preserves_old_bytes(engine: Any) -> None:
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    cache.prepare(index, generation)
    with sqlite3.connect(cache.path) as db:
        db.execute("UPDATE metadata SET value='parkd-search-v1' WHERE key='version'")
    before = cache.path.read_bytes()
    with pytest.raises(ProjectError) as error:
        cache.prepare(index, generation)
    assert error.value.code == 'search_cache_schema'
    with pytest.raises(ProjectError):
        cache.prepare(index, generation, rebuild=True, finalize=lambda publish: None)
    assert cache.path.read_bytes() == before and not list(cache.root.glob('quarantine-*'))
    assert cache.prepare(index, generation, rebuild=True)
    archived = list(cache.root.glob('quarantine-*-index.sqlite3'))
    assert len(archived) == 1 and archived[0].read_bytes() == before
    assert cache.status(index, generation).index_version == INDEX_VERSION


def test_prepared_snapshot_never_builds_or_creates_missing_cache(engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    monkeypatch.setattr(cache, 'prepare', lambda *args, **kwargs: pytest.fail('readonly prepared snapshot must never build'))
    with pytest.raises(ProjectError) as error:
        with cache.snapshot(index, generation, prepared=True):
            pytest.fail('missing cache')
    assert error.value.code == 'stale_digest' and not cache.root.exists()


def test_relational_context_tampering_cannot_pass_original_entry_fingerprint(engine: Any) -> None:
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    cache.prepare(index, generation)
    with sqlite3.connect(cache.path) as db:
        db.execute("UPDATE contexts SET title='forged-title' WHERE key='doc:doc_example'")
    with cache._open(create=False) as db:
        with pytest.raises(ProjectError) as error:
            list(select_entries(db, ['doc:doc_example']))
    assert error.value.code == 'search_cache_corrupt'


def test_real_fts_missing_docsize_is_explicit_even_with_external_content_counts(engine: Any) -> None:
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    cache.prepare(index, generation)
    with sqlite3.connect(cache.path) as db:
        db.execute('DELETE FROM entries_fts_docsize WHERE id=(SELECT min(id) FROM entries_fts_docsize)')
        assert db.execute('SELECT count(*) FROM entries_fts').fetchone()[0] == db.execute('SELECT count(*) FROM entries').fetchone()[0]
    assert cache.status(index, generation).reason == 'search_cache_corrupt'


def test_postings_limit_is_checked_per_bounded_insert_chunk_before_owner_completion(engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.search_cache_writer as writer
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage, limits=limits(postings=1))
    observed = []
    original = writer._postings
    def observe(connection: Any, entry_id: int, values: Any, budget: Any, charge: Any) -> Any:
        try:
            return original(connection, entry_id, values, budget, charge)
        finally:
            observed.append(connection.execute('SELECT count(*) FROM postings').fetchone()[0])
    monkeypatch.setattr(writer, '_postings', observe)
    with pytest.raises(ProjectError) as error:
        cache.prepare(index, generation)
    assert error.value.code == 'search_project_size'
    assert len(observed) == 1 and 1 < observed[0] <= 1 + 4096
    assert not cache.path.exists()


def test_deleted_row_removes_its_cell_postings_and_shared_context(engine: Any) -> None:
    index, _ = captured(engine)
    base = next(iter(index.rows['sheet_monsters'].values())).raw
    row = json.loads(json.dumps(base))
    row['row_id'] = 'row_disposable_search'
    path = engine.storage.repo / f"sheets/sheet_monsters/rows/{row_shard(row['row_id'])}.jsonl"
    before = path.read_bytes() if path.exists() else None
    records = [json.loads(line) for line in (before or b'').splitlines()]
    records.append(row)
    path.write_bytes(b''.join(json.dumps(record, ensure_ascii=False).encode() + b'\n' for record in sorted(records, key=lambda record: record['row_id'])))
    current, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    cache.prepare(current, generation)
    with cache._open(create=False) as db:
        ids = [row[0] for row in db.execute("SELECT e.entry_id FROM entries e JOIN contexts c ON c.context_id=e.context_id WHERE c.row_id='row_disposable_search'")]
    assert ids
    if before is None:
        path.unlink()
    else:
        path.write_bytes(before)
    current, generation = captured(engine)
    cache.prepare(current, generation)
    with cache._open(create=False) as db:
        assert not db.execute("SELECT 1 FROM contexts WHERE row_id='row_disposable_search'").fetchone()
        assert not db.execute('SELECT 1 FROM postings WHERE entry_id IN (' + ','.join('?' for _ in ids) + ')', ids).fetchone()


def test_block_move_between_existing_owners_keeps_one_current_context(engine: Any) -> None:
    from gdp.codec import parse_document
    first = add_document(engine, 'doc_zsource', '출발 제목', '이동 고유내용')
    second = add_document(engine, 'doc_atarget', '도착 제목', '도착 원문')
    ask(engine, '이동')
    source = parse_document(first.read_bytes())
    block = next(block for block in source.blocks if block.id == 'blk_zsource')
    raw = first.read_bytes()
    marker = b':::gd-block{#blk_zsource}'
    offset = raw.index(marker)
    transfer = raw[offset:]
    first.write_bytes(raw[:offset])
    second.write_bytes(second.read_bytes() + b'\n' + transfer)
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    cache.prepare(index, generation)
    with cache._open(create=False) as db:
        actual = list(select_entries(db, ['block:blk_zsource']))
        assert len(actual) == 1 and actual[0].resource_id == 'doc_atarget'
        assert actual[0].digest == block.digest and actual[0].title == '도착 제목'
        assert db.execute("SELECT count(*) FROM contexts WHERE key='block:blk_zsource'").fetchone()[0] == 1


@pytest.mark.parametrize('action', ['publish', 'abort'])
@pytest.mark.parametrize('existing', [False, True])
def test_replaced_stage_is_never_published_or_deleted_on_failure(engine: Any, action: str, existing: bool) -> None:
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    old = None
    if existing:
        cache.prepare(index, generation)
        with sqlite3.connect(cache.path) as db:
            db.execute("UPDATE metadata SET value='parkd-search-v1' WHERE key='version'")
        old = cache.path.read_bytes()
    foreign = b'owned fixture replacement whose original bytes must survive'
    replacement = []
    def finalize(publish: Any) -> None:
        stage = next(cache.root.glob('building-*.sqlite3'))
        stage.rename(stage.with_name('retained-original.sqlite3'))
        stage.write_bytes(foreign)
        stage.chmod(0o600)
        replacement.append(stage)
        if action == 'publish':
            publish()
        else:
            raise ProjectError('stage_fixture_abort', 'owned fixture interruption', 409)
    with pytest.raises(ProjectError) as error:
        cache.prepare(index, generation, rebuild=existing, finalize=finalize)
    assert error.value.code == ('search_cache_path' if action == 'publish' else 'stage_fixture_abort')
    assert replacement[0].read_bytes() == foreign
    assert (cache.path.read_bytes() if cache.path.exists() else None) == old
    assert not list(cache.root.glob('quarantine-*'))


def test_unproven_stage_journal_is_preserved_with_its_database(engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    original = cache._open
    retained = []
    def failed_open(*, create: bool, path: Path | None = None) -> Any:
        if create:
            assert path is not None
            journal = Path(str(path) + '-journal')
            journal.write_bytes(b'foreign fixture journal without invocation ownership proof')
            retained.extend([path, journal])
            raise ProjectError('stage_fixture_open', 'owned fixture interruption before SQLite open', 409)
        return original(create=create, path=path)
    monkeypatch.setattr(cache, '_open', failed_open)
    with pytest.raises(ProjectError) as error:
        cache.prepare(index, generation)
    assert error.value.code == 'stage_fixture_open'
    assert retained[0].is_file() and retained[1].read_bytes() == b'foreign fixture journal without invocation ownership proof'
    assert not cache.path.exists()


def test_existing_metadata_is_one_read_snapshot_while_other_builder_commits(engine: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    old_index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    cache.prepare(old_index, generation)
    with cache._open(create=False) as db:
        old_count = db.execute('SELECT count(*) FROM entries').fetchone()[0]
    add_document(engine, 'doc_concurrent_metadata', '동시 제목', '동시 본문')
    new_index, new_generation = captured(engine)
    ready, release, complete = threading.Event(), threading.Event(), threading.Event()
    errors = []
    def finalize(publish: Any) -> None:
        ready.set()
        assert release.wait(10)
        publish()
    def build() -> None:
        try:
            SearchIndex(engine.storage).prepare(new_index, new_generation, finalize=finalize)
        except BaseException as error:
            errors.append(error)
        finally:
            complete.set()
    original = cache._metadata
    def check(connection: Any) -> Any:
        assert connection.in_transaction
        assert int(connection.execute("SELECT value FROM metadata WHERE key='indexed_count'").fetchone()[0]) == old_count
        release.set()
        # A real SQLite commit must await this pinned reader. All subsequent
        # metadata/count queries continue seeing its complete original snapshot.
        assert not complete.wait(0.05)
        return original(connection)
    monkeypatch.setattr(cache, '_metadata', check)
    thread = threading.Thread(target=build)
    thread.start()
    try:
        assert ready.wait(10)
        metadata, invalid = cache._existing(rebuild=False)
        assert metadata is not None and not invalid and int(metadata['indexed_count']) == old_count
    finally:
        release.set()
        thread.join(10)
    assert not thread.is_alive() and complete.is_set() and not errors
    with cache._open(create=False) as db:
        assert db.execute('SELECT count(*) FROM entries').fetchone()[0] == old_count + 2


@pytest.mark.parametrize('bound', ['entries', 'text', 'postings'])
def test_b_first_block_move_uses_final_projection_budget_at_exact_logical_bound(engine: Any, bound: str) -> None:
    from gdp.search_index import compact_text, grams
    first = add_document(engine, 'doc_zsource', '출발 제목', '이동 고유내용')
    second = add_document(engine, 'doc_atarget', '도착 제목', '도착 원문')
    ask(engine, '이동')
    raw = first.read_bytes()
    offset = raw.index(b':::gd-block{#blk_zsource}')
    first.write_bytes(raw[:offset])
    second.write_bytes(second.read_bytes() + b'\n' + raw[offset:])
    index, generation = captured(engine)
    entries = list(projection(index))
    expected = {
        'entries': len(entries),
        'text': sum(len(value.encode()) for entry in entries for value in entry.fields.values()),
        'postings': sum(len(set().union(*(grams(compact_text(value)) for value in entry.fields.values()))) for entry in entries),
    }
    cache = SearchIndex(engine.storage, limits=limits(**{bound: expected[bound]}))
    assert cache.prepare(index, generation)
    assert cache.last_build_stats is not None
    assert cache.last_build_stats[{'entries': 'entries', 'text': 'text_bytes', 'postings': 'postings'}[bound]] == expected[bound]
    with cache._open(create=False) as db:
        assert sorted(select_entries(db, [entry.key for entry in entries]), key=lambda entry: entry.key) == sorted(entries, key=lambda entry: entry.key)


@pytest.mark.parametrize('remove_owner', [False, True])
def test_deletion_batches_retain_only_ids_and_read_one_normalized_value(engine: Any, monkeypatch: pytest.MonkeyPatch, remove_owner: bool) -> None:
    path = add_document(engine, 'doc_delete_memory', '삭제 제목', '긴삭제검색문자열 ' * 10000)
    ask(engine, '삭제')
    if remove_owner:
        path.unlink()
    else:
        source = path.read_bytes()
        path.write_bytes(source[:source.index(b':::gd-block{#blk_delete_memory}')])
    index, generation = captured(engine)
    cache = SearchIndex(engine.storage)
    statements = []
    original = cache._open
    def traced(*, create: bool, path: Path | None = None) -> Any:
        connection = original(create=create, path=path)
        connection.set_trace_callback(statements.append)
        return connection
    monkeypatch.setattr(cache, '_open', traced)
    assert cache.prepare(index, generation)
    batched = [sql.upper() for sql in statements if sql.lstrip().upper().startswith('SELECT') and 'LIMIT 400' in sql.upper()]
    assert batched and all('NORM' not in sql for sql in batched)
    assert any(sql.startswith('SELECT norm FROM entries WHERE entry_id=') for sql in statements)
