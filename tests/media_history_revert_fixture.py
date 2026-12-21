"""Owned temporary Git originals for one selected media reference undo."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from git_commit_helpers import commit_pending

from asset_history_git_fixture import commit, head, workspace, write_asset, write_document
from gdp.block_history_revert_checkpoint import readonly_batch
from gdp.codec import parse_document
from gdp.contracts import new_id
from gdp.media_history_revert_contracts import MediaHistoryRevertPrepareInput, MediaHistoryRevertView
from gdp.media_history_revert_service import MediaHistoryRevertService
from gdp.mutation import MutationEngine
from test_mutation import changes


@dataclass
class MediaRevertCase:
    engine: MutationEngine
    head_oid: str
    path: str
    before: bytes
    after: bytes

    @property
    def service(self) -> MediaHistoryRevertService:
        return MediaHistoryRevertService(self.engine, 'proj_media_revert')

    def payload(self, **overrides: Any) -> MediaHistoryRevertPrepareInput:
        raw = {'request_id': new_id('req'), 'head_oid': self.head_oid, 'commit_oid': self.head_oid,
               'block_id': 'blk_media', 'asset_id': 'asset_two',
               'expected_document_digest': hashlib.sha256((self.engine.storage.repo / self.path).read_bytes()).hexdigest()}
        raw.update(overrides)
        return MediaHistoryRevertPrepareInput.model_validate(raw)

    def prepare(self, **overrides: Any) -> MediaHistoryRevertView:
        result = self.service.prepare('doc_one', self.payload(**overrides), key='media-prepare-' + new_id('req'))
        assert isinstance(result, MediaHistoryRevertView), result
        return result


@pytest.fixture
def media_revert_case(tmp_path: Path) -> MediaRevertCase:
    storage = workspace(tmp_path, populated=False)
    write_asset(storage.repo, 'asset_one', b'first media bytes\x00')
    write_asset(storage.repo, 'asset_two', b'second media bytes\x00')
    path = write_document(storage.repo, 'asset_one', extra=(
        ':::gd-media{#blk_media_other asset=asset_one}\n다른 사용 위치 원문\n:::\n'
        ':::gd-block{#blk_text}\n다른 최신 편집 777\n:::\n'))
    commit(storage.repo, ['assets', 'docs', '.gitattributes'], '교체 전')
    before = (storage.repo / path).read_bytes()
    engine = MutationEngine(storage)
    block = next(value for value in parse_document(before).blocks if value.id == 'blk_media')
    target = {'resource_id': 'doc_one', 'kind': 'block', 'block_id': block.id, 'digest': block.digest}
    applied = engine.apply(changes({'op': 'replace_media_reference', 'target': target, 'asset_id': 'asset_two'}),
                           idempotency_key='historical-selected-media-replacement')
    assert applied['saved']
    commit_pending(storage)
    with readonly_batch(storage):
        engine._index()
    return MediaRevertCase(engine, head(storage), path, before, (storage.repo / path).read_bytes())


def snapshot(case: MediaRevertCase) -> dict[str, Any]:
    repo, state = case.engine.storage.repo, case.engine.storage.state
    return {'head': head(case.engine.storage), 'index': (repo / '.git/index').read_bytes(),
            'originals': {path.relative_to(repo).as_posix(): path.read_bytes() for path in repo.rglob('*')
                          if path.is_file() and '.git' not in path.relative_to(repo).parts},
            'journal': (state / 'storage.json').read_bytes() if (state / 'storage.json').exists() else None}
