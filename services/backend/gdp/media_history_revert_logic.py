"""Source-proven inverse of one fixed gd-media reference; no asset restoration."""
from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from typing import Any

from gdp.asset_history_contracts import AssetHistoryDetail, AssetHistoryReference, AssetHistoryVersion
from gdp.asset_history_projection import git_blob_oid
from gdp.block_history_revert_logic import _bounded_source, _diff
from gdp.blob_files import regular_file
from gdp.media_history_revert_checkpoint import media_bytes
from gdp.media_history_revert_source import replaced_reference
from gdp.sheet_codec import load_json
from gdp.codec import ParsedDocument, parse_document
from gdp.contracts import Asset, ChangeSet, json_digest
from gdp.document_names import same_folder
from gdp.history_contracts import DocumentHistoryBlock, DocumentHistoryVersion
from gdp.history_projection import document_version
from gdp.media_history_revert_contracts import (
    MediaHistoryRevertEnvelope, MediaHistoryRevertLocation, MediaHistoryRevertPrepareInput,
    MediaHistoryRevertPreview, MediaHistoryRevertUnavailableReason,
)
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex



class MediaHistoryRevertUnavailableError(ProjectError):
    def __init__(self, reason: MediaHistoryRevertUnavailableReason, message: str,
                 current_location: MediaHistoryRevertLocation | None = None) -> None:
        super().__init__('media_history_revert_' + reason, message, 409)
        self.reason, self.current_location = reason, current_location


def _fail(code: str, message: str, status: int = 422) -> None:
    raise ProjectError('media_history_revert_' + code, message, status)


def _unavailable(reason: MediaHistoryRevertUnavailableReason, message: str) -> None:
    raise MediaHistoryRevertUnavailableError(reason, message)


def replaced(block: DocumentHistoryBlock, asset_id: str) -> bytes:
    try:
        return replaced_reference(block, asset_id)
    except ValueError:
        _unavailable('unsupported_change', '미디어 고정 참조 하나를 원문에서 확인할 수 없습니다.')
    raise AssertionError('unreachable')


@dataclass(frozen=True)
class Historical:
    original: AssetHistoryReference
    applied: AssetHistoryReference
    target: AssetHistoryVersion
    source: AssetHistoryVersion


def historical(history: AssetHistoryDetail, payload: MediaHistoryRevertPrepareInput,
               document_id: str) -> Historical:
    if (history.head_oid != payload.head_oid or history.asset_id != payload.asset_id
            or history.commit.commit_oid != payload.commit_oid or len(history.commit.parent_oids) != 1
            or history.parent_oid != history.commit.parent_oids[0]):
        _unavailable('unsupported_commit', '직계 부모가 하나인 일반 커밋의 참조 교체만 취소할 수 있습니다.')
    change = next((value for value in history.reference_changes if value.block_id == payload.block_id), None)
    if change is None:
        _unavailable('no_change', '선택한 위치의 과거 미디어 참조 교체가 없습니다.')
    assert change is not None
    old, new = change.before, change.after
    if old is None or new is None or old.asset_id == new.asset_id:
        _unavailable('unsupported_change', '미디어 추가·삭제 대신 기존 참조 A→B 교체 하나를 선택해 주세요.')
    assert old is not None and new is not None
    if (old.document_id != document_id or new.document_id != document_id or not same_folder(old.path, new.path)
            or old.block.kind != 'gd-media' or new.block.kind != 'gd-media'
            or old.block.body != new.block.body
            or {key: value for key, value in old.block.attrs.items() if key != 'asset'} !=
               {key: value for key, value in new.block.attrs.items() if key != 'asset'}
            or replaced(old.block, 'asset_placeholder') != replaced(new.block, 'asset_placeholder')):
        _unavailable('unsupported_change', '같은 문서의 고정 미디어 블록에서 참조만 교체한 변경이어야 합니다.')
    target = next((value for value in history.before_related_assets if value.asset_id == old.asset_id), None)
    source = next((value for value in history.after_related_assets if value.asset_id == new.asset_id), None)
    if target is None or source is None:
        _unavailable('asset_missing', '교체 전후의 당시 미디어 metadata가 모두 필요합니다.')
    assert target is not None and source is not None
    if any(value.content_blob_oid is None for value in (target, source)):
        _unavailable('content_unavailable', '당시 미디어 파일을 검증할 수 없습니다. 원본은 생성하거나 복구하지 않습니다.')
    return Historical(old, new, target, source)


def _current(project_id: str, document_id: str, payload: MediaHistoryRevertPrepareInput,
             index: ResourceIndex) -> tuple[str, ParsedDocument, DocumentHistoryBlock]:
    if any(item.get('path', '').startswith('docs/') for item in index.diagnostics):
        _fail('invalid_original', '현재 문서의 고정 ID·원문 형식을 확인해 주세요.')
    owner = index.blocks.get(payload.block_id)
    if owner is None:
        _unavailable('target_missing', '현재 자료에 선택한 고정 블록이 없습니다.')
    assert owner is not None
    if owner[0] != document_id:
        resource = index.get(owner[0], 'doc')
        location = None
        if len(str(resource.raw['title'])) <= 1000:
            location = MediaHistoryRevertLocation(project_id=project_id, document_id=resource.id,
                block_id=payload.block_id, title=str(resource.raw['title']), path=resource.path)
        raise MediaHistoryRevertUnavailableError('moved_owner', '고정 블록이 다른 문서로 이동했습니다.', location)
    resource = index.get(document_id, 'doc')
    document = index.documents[document_id]
    if (document.digest != payload.expected_document_digest or resource.digest != document.digest
            or _bounded_source(index, resource.path) != document.source):
        _fail('stale_document', '열린 문서 원문이 바뀌었습니다. 최신 문서에서 다시 검토해 주세요.', 412)
    if resource.raw.get('status') == 'archived' or document.diagnostics:
        _unavailable('unsupported_target', '보관·진단 상태의 문서는 참조 취소로 수정하지 않습니다.')
    version = DocumentHistoryVersion.model_validate(document_version(resource.path,
        git_blob_oid(document.source, len(payload.head_oid)), document.source))
    block = next((value for value in version.blocks if value.block_id == payload.block_id), None)
    if block is None or block.kind != 'gd-media':
        _unavailable('unsupported_target', '현재 고정 미디어 블록 하나를 선택해 주세요.')
    assert block is not None
    if len(block.source.encode()) > 65536 or len(str(document.metadata.get('title', ''))) > 1000:
        _fail('budget', '현재 미디어 검토 원문이 크기 한도를 넘었습니다.', 413)
    return resource.path, document, block


def _asset(index: ResourceIndex, asset_id: str) -> tuple[Asset, str, str]:
    try:
        resource = index.get(asset_id, 'asset')
        asset = Asset.model_validate(resource.raw)
        if asset.blob.size_bytes > 134217728:
            _fail('budget', '현재 선택 미디어가 파일 크기 한도를 넘었습니다.', 413)
        path = index.storage._path(resource.path)
        with regular_file(path) as handle:
            before = os.fstat(handle.fileno())
            if before.st_size > 1048576:
                _fail('budget', '현재 미디어 metadata가 원문 크기 한도를 넘었습니다.', 413)
            raw = handle.read(1048577)
            after, current = os.fstat(handle.fileno()), path.stat(follow_symlinks=False)
            identity = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
            if identity(before) != identity(after) or identity(after) != identity(current) or len(raw) != after.st_size:
                _fail('stale_asset', '현재 미디어 metadata가 검증 중 바뀌었습니다.', 412)
        budget = getattr(index.storage._read_context, 'read_budget', None)
        if budget is not None:
            budget(len(raw))
        if (resource.digest != hashlib.sha256(raw).hexdigest() or Asset.model_validate(load_json(raw)) != asset):
            _fail('stale_asset', '현재 미디어 metadata가 검증 중 바뀌었습니다.', 412)
        with media_bytes(index.storage):
            index.verify_asset(asset_id)
    except FileNotFoundError:
        _unavailable('asset_missing', '현재 미디어 metadata·원본이 없습니다. 자동으로 복구하지 않습니다.')
    except ProjectError as error:
        if error.code in {'resource_missing', 'asset_incomplete'}:
            _unavailable('asset_missing', '현재 미디어 metadata·원본이 없습니다. 자동으로 복구하지 않습니다.')
        raise
    return asset, resource.digest, raw.decode('utf-8')


def _evidence(envelope: MediaHistoryRevertEnvelope) -> tuple[Historical, ParsedDocument]:
    evidence = historical(envelope.history, envelope.input, envelope.document_id)
    source = envelope.current_source.encode()
    version = DocumentHistoryVersion.model_validate(document_version(envelope.current_path,
        git_blob_oid(source, len(envelope.input.head_oid)), source))
    block = next((value for value in version.blocks if value.block_id == envelope.input.block_id), None)
    if (version.document_id != envelope.document_id or version.digest != envelope.source_digest
            or block != envelope.current_block or block is None):
        _fail('evidence', '현재 전체 원문과 선택 고정 블록의 검토 근거가 다릅니다.')
    if (version.diagnostics or version.metadata.get('status') == 'archived'
            or block.kind != 'gd-media'):
        _unavailable('unsupported_target', '검토한 원문이 현재 수정 가능한 미디어 블록이 아닙니다.')
    if block.source != evidence.applied.block.source:
        _unavailable('changed_block', '선택한 미디어 블록이 해당 교체 커밋 이후 바뀌었습니다.')
    if (envelope.target_asset.id != evidence.target.asset_id or envelope.source_asset.id != evidence.source.asset_id
            or envelope.target_asset.blob != evidence.target.asset.blob
            or envelope.target_asset.kind != evidence.target.asset.kind):
        _unavailable('asset_changed', '교체 전 미디어의 현재 파일이 당시 파일과 달라 자동으로 참조하지 않습니다.')
    if envelope.target_asset.status == 'archived' or envelope.source_asset.status == 'archived':
        _unavailable('unsupported_target', '보관된 미디어의 참조 교체는 취소하지 않습니다.')
    return evidence, parse_document(source, allow_tables=True)


def envelope_for(project_id: str, document_id: str, payload: MediaHistoryRevertPrepareInput,
                 history: AssetHistoryDetail, index: ResourceIndex) -> MediaHistoryRevertEnvelope:
    if history.project_id != project_id:
        _fail('scope', '다른 프로젝트의 이력을 사용할 수 없습니다.')
    evidence = historical(history, payload, document_id)
    path, document, block = _current(project_id, document_id, payload, index)
    target, target_digest, target_source = _asset(index, evidence.target.asset_id)
    current, current_digest, current_source = _asset(index, evidence.source.asset_id)
    envelope = MediaHistoryRevertEnvelope(project_id=project_id, document_id=document_id, input=payload,
        history=history, current_path=path, current_source=document.source.decode(), source_digest=document.digest,
        current_block=block, source_asset=current, source_asset_digest=current_digest,
        target_asset=target, target_asset_digest=target_digest,
        target_asset_source=target_source, source_asset_source=current_source)
    _evidence(envelope)
    return envelope


def prepare_fingerprint(project_id: str, document_id: str, payload: MediaHistoryRevertPrepareInput) -> str:
    return json_digest({'purpose': 'media_history_revert', 'project_id': project_id,
                        'document_id': document_id, 'input': payload.model_dump(mode='json')})


def changes_for(envelope: MediaHistoryRevertEnvelope) -> ChangeSet:
    evidence, _ = _evidence(envelope)
    target = {'resource_id': envelope.document_id, 'kind': 'block', 'block_id': envelope.input.block_id,
              'digest': envelope.current_block.digest}
    return ChangeSet.model_validate({'format_version': 1,
        'change_set_id': 'changeset_' + prepare_fingerprint(envelope.project_id, envelope.document_id, envelope.input)[:32],
        'request_id': envelope.input.request_id,
        'summary': f'미디어 참조 취소 · 원커밋 {envelope.input.commit_oid} · 블록 {envelope.input.block_id}',
        'reason': f'Git 커밋 {envelope.input.commit_oid}의 선택 위치 미디어 참조 교체를 명시적으로 취소합니다.',
        'read_set': [{'resource_id': envelope.document_id, 'kind': 'resource', 'digest': envelope.source_digest}, target,
                     {'resource_id': evidence.target.asset_id, 'kind': 'resource', 'digest': envelope.target_asset_digest},
                     {'resource_id': evidence.source.asset_id, 'kind': 'resource', 'digest': envelope.source_asset_digest}],
        'operations': [{'op': 'replace_media_reference', 'target': target, 'asset_id': evidence.target.asset_id}], 'warnings': []})


def materialized(envelope: MediaHistoryRevertEnvelope) -> bytes:
    evidence, document = _evidence(envelope)
    block = envelope.current_block
    source = document.source[:block.start] + replaced(block, evidence.target.asset_id) + document.source[block.end:]
    if len(source) > 262144:
        _fail('budget', '취소 후 문서 원문이 크기 한도를 넘었습니다.', 413)
    parsed = parse_document(source, allow_tables=True)
    if parsed.diagnostics or parsed.metadata != document.metadata or [b.id for b in parsed.blocks] != [b.id for b in document.blocks]:
        _fail('preservation', '참조 밖 현재 원문·ID·메타데이터를 유지하지 못했습니다.')
    return source


def preview_for(envelope: MediaHistoryRevertEnvelope, actual: dict[str, Any]) -> MediaHistoryRevertPreview:
    evidence, document = _evidence(envelope)
    projected = materialized(envelope)
    diff = _diff(document.source, projected, envelope.current_path)
    try:
        changes = ChangeSet.model_validate(actual['change_set'])
    except (KeyError, ValueError) as error:
        raise ProjectError('media_history_revert_preview', '실제 공통 변경안을 확인할 수 없습니다.', 422) from error
    if (changes != changes_for(envelope) or actual.get('id_map') != {}
            or actual.get('changed_paths') != [envelope.current_path] or actual.get('resource_ids') != [envelope.document_id]
            or actual.get('diffs') != [{'path': envelope.current_path, 'diff': diff}]
            or actual.get('warnings') != [] or type(actual.get('generation')) is not int):
        _fail('preview', '실제 변경안이 선택한 미디어 참조 하나의 취소와 다릅니다.')
    return MediaHistoryRevertPreview(digest=json_digest({'envelope': envelope.model_dump(mode='json'), 'actual': actual,
        'projected_source_digest': hashlib.sha256(projected).hexdigest()}), document_id=envelope.document_id,
        block_id=envelope.input.block_id, path=envelope.current_path, title=str(document.metadata['title']),
        head_oid=envelope.input.head_oid, commit_oid=envelope.input.commit_oid, parent_oid=envelope.history.parent_oid,
        source_digest=envelope.source_digest, projected_source_digest=hashlib.sha256(projected).hexdigest(),
        target_digest=envelope.current_block.digest, current_source=envelope.current_source,
        projected_source=projected.decode(), current_block=envelope.current_block,
        before=envelope.current_block.source, after=replaced(envelope.current_block, evidence.target.asset_id).decode(),
        source_asset_id=evidence.source.asset_id, target_asset_id=evidence.target.asset_id,
        historical_before_asset=evidence.target, historical_after_asset=evidence.source,
        source_asset=envelope.source_asset, source_asset_digest=envelope.source_asset_digest,
        target_asset=envelope.target_asset, target_asset_digest=envelope.target_asset_digest,
        diff=diff, warnings=['선택 위치의 미디어 참조만 취소합니다. 다른 사용 위치·현재 설명·원본 파일은 유지합니다.'])


def verify_current(envelope: MediaHistoryRevertEnvelope, index: ResourceIndex) -> None:
    _evidence(envelope)
    path, document, block = _current(envelope.project_id, envelope.document_id, envelope.input, index)
    if path != envelope.current_path or document.source != envelope.current_source.encode() or block != envelope.current_block:
        _fail('stale_document', '검토 이후 원문·블록·위치가 바뀌었습니다. 새 검토가 필요합니다.', 412)
    verify_assets(envelope, index)


def verify_assets(envelope: MediaHistoryRevertEnvelope, index: ResourceIndex) -> None:
    """Unpublished retries still require the reviewed current A/B metadata."""
    for asset_id, expected, digest in ((envelope.source_asset.id, envelope.source_asset, envelope.source_asset_digest),
                                       (envelope.target_asset.id, envelope.target_asset, envelope.target_asset_digest)):
        current, current_digest, _ = _asset(index, asset_id)
        if current != expected or current_digest != digest:
            _fail('stale_asset', '검토 이후 미디어 metadata·설명이 바뀌었습니다. 새 검토가 필요합니다.', 412)
