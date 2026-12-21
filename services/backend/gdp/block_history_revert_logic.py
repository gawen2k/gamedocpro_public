"""Deterministic, one-body undo evidence, shared by service and signed storage.

The historical body is copied verbatim from Git evidence. It is never an AI
proposal, a current-path guess, or a whole-document restoration.
"""

from __future__ import annotations

import difflib
import hashlib
import html
import os
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from gdp.block_history_revert_contracts import (
    BlockHistoryRevertEnvelope, BlockHistoryRevertLocation, BlockHistoryRevertPrepareInput,
    BlockHistoryRevertPreview, BlockHistoryRevertUnavailableReason,
)
from gdp.codec import Block, ParsedDocument, _fence_state, parse_document, replace_block
from gdp.contracts import ChangeSet, json_digest
from gdp.document_names import same_folder
from gdp.history_contracts import DocumentHistoryBlock, DocumentHistoryDetail, DocumentHistoryVersion
from gdp.history_projection import (
    MAX_DOCUMENT_BYTES, document_change, document_version, snapshot_from_versions,
)
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.storage import _regular

_MAX_BODY_BYTES = 65536
_MAX_DIFF_BYTES = 131072
_INLINE_LINK = re.compile(r'\[[^\]\r\n]*\]\((?:<([^<>\r\n]*)>|([^\s()<>]+))(?:\s+(?:"[^"\r\n]*"|\'[^\'\r\n]*\'))?\)')


class BlockHistoryRevertUnavailableError(ProjectError):
    """An unsupported target carries location proof, never another body."""

    def __init__(
        self, reason: BlockHistoryRevertUnavailableReason, message: str,
        current_location: BlockHistoryRevertLocation | None = None,
    ) -> None:
        super().__init__("block_history_revert_" + reason, message, 409)
        self.reason = reason
        self.current_location = current_location


def _fail(code: str, message: str, status: int = 422) -> None:
    raise ProjectError("block_history_revert_" + code, message, status)


def _unavailable(reason: BlockHistoryRevertUnavailableReason, message: str) -> None:
    raise BlockHistoryRevertUnavailableError(reason, message)


def _blob_oid(source: bytes, length: int) -> str:
    encoded = b"blob " + str(len(source)).encode("ascii") + b"\0" + source
    return hashlib.sha1(encoded).hexdigest() if length == 40 else hashlib.sha256(encoded).hexdigest()


def _historical_version(version: DocumentHistoryVersion) -> DocumentHistoryVersion:
    raw = version.source.encode("utf-8")
    if _blob_oid(raw, len(version.blob_oid)) != version.blob_oid:
        _fail("evidence", "과거 원문 바이트와 Git blob 식별자가 다릅니다.")
    actual = DocumentHistoryVersion.model_validate(document_version(version.path, version.blob_oid, raw))
    if actual != version:
        _fail("evidence", "과거 원문과 메타데이터·블록 투영이 다릅니다.")
    return actual


def _historical(
    history: DocumentHistoryDetail, payload: BlockHistoryRevertPrepareInput,
) -> tuple[DocumentHistoryBlock, DocumentHistoryBlock]:
    if (history.head_oid != payload.head_oid or history.commit.commit_oid != payload.commit_oid
            or len(history.commit.parent_oids) != 1 or history.parent_oid != history.commit.parent_oids[0]):
        _unavailable("unsupported_commit", "직계 부모가 하나인 일반 커밋의 본문 변경만 되돌릴 수 있습니다.")
    if history.before is None or history.after is None:
        _unavailable("unsupported_change", "블록·문서 추가나 삭제를 이 본문 되돌리기로 복원하지 않습니다.")
    before, applied = _historical_version(history.before), _historical_version(history.after)
    original = next((block for block in before.blocks if block.block_id == payload.block_id), None)
    updated = next((block for block in applied.blocks if block.block_id == payload.block_id), None)
    if original is None or updated is None:
        _unavailable("unsupported_change", "같은 고정 블록이 변경 전후 문서에 모두 있어야 합니다.")
    if (original.kind != "gd-block" or updated.kind != "gd-block"
            or not original.editable or not updated.editable or before.diagnostics or applied.diagnostics):
        _unavailable("unsupported_target", "변경 전후 모두 편집 가능한 일반 텍스트 블록이어야 합니다.")
    if not same_folder(before.path, applied.path) or original.attrs != updated.attrs:
        _unavailable("unsupported_change", "위치·종류·속성 변경은 본문 되돌리기의 범위가 아닙니다.")
    projection = document_change(history.document_id,
        snapshot_from_versions([before.model_dump(mode="json")]),
        snapshot_from_versions([applied.model_dump(mode="json")]))
    changes = next((change for change in projection["block_changes"] if change["block_id"] == payload.block_id), None)
    if changes is None:
        _unavailable("no_change", "선택한 블록의 과거 본문에 되돌릴 차이가 없습니다.")
    if changes["changes"] != ["body"]:
        _unavailable("unsupported_change", "선택한 블록의 본문만 바뀐 변경을 선택해 주세요.")
    claim = next((change for change in history.block_changes if change.block_id == payload.block_id), None)
    if claim is None or claim.changes != ["body"] or claim.before != original or claim.after != updated:
        _fail("evidence", "실제 과거 블록과 본문 변경 근거가 다릅니다.")
    old_raw, new_raw = original.source.encode(), updated.source.encode()
    if (old_raw[:original.body_start - original.start] != new_raw[:updated.body_start - updated.start]
            or old_raw[original.body_end - original.start:] != new_raw[updated.body_end - updated.start:]):
        _unavailable("unsupported_change", "블록 구분자·헤더가 함께 바뀐 변경은 본문 되돌리기로 처리하지 않습니다.")
    if any(len(block.body.encode()) > _MAX_BODY_BYTES for block in (original, updated)):
        _fail("budget", "선택한 블록 본문이 되돌리기 검토 크기 한도를 넘었습니다.", 413)
    return original, updated


def _visible_markdown(body: str) -> str:
    """Code literals do not acquire relative Markdown-link meaning."""
    fence: tuple[int, int] | None = None
    visible: list[str] = []
    for line in body.splitlines(keepends=True):
        prior = fence
        fence = _fence_state(line.encode(), fence)
        if prior is None and fence is None:
            visible.append(line)
    text = "".join(visible)
    runs = list(re.finditer(r"`+", text))
    next_same: dict[int, int] = {}
    last: dict[int, int] = {}
    for index in range(len(runs) - 1, -1, -1):
        length = runs[index].end() - runs[index].start()
        if length in last:
            next_same[index] = last[length]
        last[length] = index
    pieces: list[str] = []
    cursor = 0
    index = 0
    while index < len(runs):
        closing = next_same.get(index)
        if closing is None:
            # Unmatched backticks are literal Markdown: any contained link is
            # still visible. Never match a substring of a longer closing run.
            index += 1
            continue
        pieces.append(text[cursor:runs[index].start()])
        cursor = runs[closing].end()
        index = closing + 1
    pieces.append(text[cursor:])
    return "".join(pieces)


def _normalized_relative(base: PurePosixPath, target: str) -> str:
    parts: list[str] = list(base.parts)
    for part in target.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if not parts:
                _unavailable("ambiguous_references", "현재 위치에서 과거 상대 링크를 해석할 수 없습니다.")
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts)


def _check_relocated_references(body: str, historical_path: str, current_path: str) -> None:
    if historical_path == current_path:
        return
    text = _visible_markdown(body)
    remainder: list[str] = []
    end = 0
    for match in _INLINE_LINK.finditer(text):
        remainder.append(text[end:match.start()])
        end = match.end()
        target = match[1] if match[1] is not None else match[2]
        decoded = html.unescape(target)
        try:
            url = urlsplit(decoded)
        except ValueError:
            _unavailable("ambiguous_references", "과거 링크의 상대 위치 의미를 확인할 수 없습니다.")
        if url.scheme or decoded.startswith("//") or decoded.startswith("/"):
            continue  # Absolute targets do not depend on the containing file.
        if not url.path or "\\" in target or "%" in target or decoded != target:
            _unavailable("ambiguous_references", "이름·폴더 변경 후 과거 fragment·상대 링크를 안전하게 복원할 수 없습니다.")
        old_parent = PurePosixPath(historical_path).parent
        new_parent = PurePosixPath(current_path).parent
        if old_parent != new_parent or _normalized_relative(old_parent, url.path) == historical_path:
            _unavailable("ambiguous_references", "위치가 바뀐 문서의 과거 상대 링크 의미를 확인할 수 없습니다.")
    remainder.append(text[end:])
    if re.search(r"[\[\]]|\{\{gd-|\[\[", "".join(remainder)):
        _unavailable("ambiguous_references", "이 위치에서 복잡한 과거 참조 문법의 의미를 확인할 수 없습니다.")


def _current(
    project_id: str, document_id: str, payload: BlockHistoryRevertPrepareInput, index: ResourceIndex,
) -> tuple[str, ParsedDocument, DocumentHistoryBlock]:
    if any(item.get("path", "").startswith("docs/") for item in index.diagnostics):
        _fail("invalid_original", "현재 문서 원문의 고정 ID·형식을 확인할 수 없습니다.")
    owner = index.blocks.get(payload.block_id)
    if owner is None:
        _unavailable("target_missing", "선택한 고정 블록이 현재 자료에 없습니다.")
    assert owner is not None
    if owner[0] != document_id:
        resource = index.get(owner[0], "doc")
        location = None
        if len(str(resource.raw["title"])) <= 1000:
            location = BlockHistoryRevertLocation(project_id=project_id, document_id=resource.id,
                block_id=payload.block_id, title=str(resource.raw["title"]), path=resource.path)
        raise BlockHistoryRevertUnavailableError("moved_owner", "블록이 다른 문서로 이동했습니다. 이 문서에서 과거 본문을 복사하지 않습니다.", location)
    resource = index.get(document_id, "doc")
    document = index.documents[document_id]
    if _bounded_source(index, resource.path) != document.source:
        _fail("stale_document", "현재 문서 원문이 검증 중 바뀌었습니다. 최신 내용을 다시 확인해 주세요.", 412)
    if document.digest != payload.expected_document_digest or resource.digest != document.digest:
        _fail("stale_document", "열린 문서 원문이 바뀌었습니다. 최신 문서를 확인한 뒤 다시 검토해 주세요.", 412)
    if len(document.source) > MAX_DOCUMENT_BYTES:
        _fail("budget", "현재 전체 원문이 되돌리기 검토 크기 한도를 넘었습니다.", 413)
    if resource.raw.get("status") == "archived" or document.diagnostics:
        _unavailable("unsupported_target", "보관·진단 상태의 현재 문서는 본문 되돌리기로 수정하지 않습니다.")
    current = DocumentHistoryVersion.model_validate(document_version(resource.path,
        _blob_oid(document.source, len(payload.head_oid)), document.source))
    block = next((value for value in current.blocks if value.block_id == payload.block_id), None)
    if block is None or block.kind != "gd-block" or not block.editable:
        _unavailable("unsupported_target", "현재 편집 가능한 일반 텍스트 블록 하나만 되돌릴 수 있습니다.")
    assert block is not None
    if not current.metadata.get("title") or len(str(current.metadata["title"])) > 1000:
        _unavailable("unsupported_target", "현재 문서 제목을 제한된 검토 화면에 표시할 수 없습니다.")
    if len(block.body.encode()) > _MAX_BODY_BYTES:
        _fail("budget", "현재 블록 본문이 되돌리기 검토 크기 한도를 넘었습니다.", 413)
    return resource.path, document, block


def _bounded_source(index: ResourceIndex, relative: str) -> bytes:
    """Recheck actual current bytes without recovery or an unbounded read."""
    storage = index.storage
    path = storage._path(relative)
    try:
        with storage._parent(relative) as parent:
            descriptor = os.open(path.name if parent is not None else path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=parent)
            try:
                before = os.fstat(descriptor)
                _regular(before)
                if before.st_size > MAX_DOCUMENT_BYTES:
                    _fail("budget", "현재 문서 원문이 되돌리기 조회 크기 한도를 넘었습니다.", 413)
                with os.fdopen(descriptor, "rb", closefd=False) as handle:
                    source = handle.read(MAX_DOCUMENT_BYTES + 1)
                after = os.fstat(descriptor)
                current = os.stat(path.name if parent is not None else path,
                                  dir_fd=parent, follow_symlinks=False)
                _regular(current)
                identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                if identity(before) != identity(after) or identity(after) != identity(current):
                    _fail("stale_document", "현재 원문 파일이 검증 중 바뀌었습니다.", 412)
                if len(source) > MAX_DOCUMENT_BYTES or len(source) != after.st_size:
                    _fail("budget", "현재 원문을 크기 한도 안에서 완전히 읽지 못했습니다.", 413)
                return source
            finally:
                os.close(descriptor)
    except FileNotFoundError as error:
        raise ProjectError("block_history_revert_stale_document", "현재 문서 경로가 바뀌었습니다.", 412) from error
    except OSError as error:
        raise ProjectError("block_history_revert_invalid_original", "현재 원문 파일의 안전한 접근을 확인해 주세요.", 422) from error


@dataclass(frozen=True)
class _Evidence:
    document: ParsedDocument
    current: Block
    original: DocumentHistoryBlock
    applied: DocumentHistoryBlock


def _evidence(envelope: BlockHistoryRevertEnvelope) -> _Evidence:
    original, applied = _historical(envelope.history, envelope.input)
    source = envelope.current_source.encode()
    actual = DocumentHistoryVersion.model_validate(document_version(envelope.current_path,
        _blob_oid(source, len(envelope.input.head_oid)), source))
    block = next((item for item in actual.blocks if item.block_id == envelope.input.block_id), None)
    if (actual.document_id != envelope.document_id or actual.digest != envelope.source_digest
            or block != envelope.current_block or block is None):
        _fail("evidence", "현재 전체 원문과 고정 블록 검토 근거가 다릅니다.")
    if actual.metadata.get("status") == "archived" or actual.diagnostics or block.kind != "gd-block" or not block.editable:
        _unavailable("unsupported_target", "현재 검토 근거가 편집 가능한 텍스트 블록이 아닙니다.")
    if block.kind != applied.kind or block.attrs != applied.attrs or block.body.encode() != applied.body.encode():
        _unavailable("changed_block", "선택한 블록의 현재 본문이 해당 커밋 이후 바뀌었습니다.")
    _check_relocated_references(original.body, applied.path, envelope.current_path)
    parsed = parse_document(source, allow_tables=True)
    current = next(item for item in parsed.blocks if item.id == envelope.input.block_id)
    return _Evidence(parsed, current, original, applied)


def envelope_for(
    project_id: str, document_id: str, payload: BlockHistoryRevertPrepareInput,
    history: DocumentHistoryDetail, index: ResourceIndex,
) -> BlockHistoryRevertEnvelope:
    if history.project_id != project_id or history.document_id != document_id:
        _fail("scope", "다른 프로젝트·문서의 과거 근거를 사용할 수 없습니다.")
    _historical(history, payload)
    path, document, block = _current(project_id, document_id, payload, index)
    envelope = BlockHistoryRevertEnvelope(project_id=project_id, document_id=document_id,
        input=payload, history=history, current_path=path, current_source=document.source.decode(),
        source_digest=document.digest, current_block=block)
    _evidence(envelope)
    return envelope


def prepare_fingerprint(project_id: str, document_id: str, payload: BlockHistoryRevertPrepareInput) -> str:
    return json_digest({"purpose": "block_history_revert", "project_id": project_id,
                        "document_id": document_id, "input": payload.model_dump(mode="json")})


def changes_for(envelope: BlockHistoryRevertEnvelope) -> ChangeSet:
    evidence = _evidence(envelope)
    return ChangeSet.model_validate({"format_version": 1,
        "change_set_id": "changeset_" + prepare_fingerprint(envelope.project_id, envelope.document_id, envelope.input)[:32],
        "request_id": envelope.input.request_id,
        "summary": f"블록 본문 되돌리기 · 원커밋 {envelope.input.commit_oid} · 부모 {envelope.history.commit.parent_oids[0]} · 블록 {envelope.input.block_id}",  # i18n-ignore: stored change-set summary, not shown as an API message
        "reason": f"Git 커밋 {envelope.input.commit_oid}의 블록 {envelope.input.block_id} 본문 변경을 명시적으로 되돌립니다.",  # i18n-ignore: stored change-set reason, not shown as an API message
        "read_set": [{"resource_id": envelope.document_id, "kind": "resource", "digest": envelope.source_digest},
                     {"resource_id": envelope.document_id, "kind": "block", "block_id": envelope.input.block_id,
                      "digest": evidence.current.digest}],
        "operations": [{"op": "replace_block", "resource_id": envelope.document_id,
                        "block_id": envelope.input.block_id, "expected_digest": evidence.current.digest,
                        "body": evidence.original.body}], "warnings": []})


def materialized(envelope: BlockHistoryRevertEnvelope) -> bytes:
    evidence = _evidence(envelope)
    source = replace_block(evidence.document.source, envelope.input.block_id, evidence.current.digest,
                           evidence.original.body, allow_tables=True)
    if len(source) > MAX_DOCUMENT_BYTES:
        _fail("budget", "복원 후 전체 원문이 되돌리기 크기 한도를 넘었습니다.", 413)
    document = parse_document(source, allow_tables=True)
    selected = [block for block in document.blocks if block.id == envelope.input.block_id]
    if len(selected) != 1:
        _fail("preservation", "복원 후 고정 블록을 유일하게 확인할 수 없습니다.")
    block = selected[0]
    if (document.diagnostics or document.metadata != evidence.document.metadata
            or block.kind != evidence.current.kind or block.attrs != evidence.current.attrs
            or block.body.encode() != evidence.original.body.encode()
            or source[:block.body_start] != evidence.document.source[:evidence.current.body_start]
            or source[block.body_end:] != evidence.document.source[evidence.current.body_end:]
            or [value.id for value in document.blocks] != [value.id for value in evidence.document.blocks]):
        _fail("preservation", "선택한 본문 밖 원문·ID·참조·메타데이터를 바꿀 수 없습니다.")
    return source


def _diff(before: bytes, after: bytes, path: str) -> str:
    parts: list[str] = []
    count = 0
    for part in difflib.unified_diff(before.decode().splitlines(keepends=True),
                                     after.decode().splitlines(keepends=True), fromfile=path, tofile=path):
        count += len(part.encode())
        if count > _MAX_DIFF_BYTES:
            _fail("budget", "되돌리기 diff가 검토 크기 한도를 넘었습니다.", 413)
        parts.append(part)
    return "".join(parts)


def preview_for(envelope: BlockHistoryRevertEnvelope, actual: dict[str, Any]) -> BlockHistoryRevertPreview:
    evidence = _evidence(envelope)
    expected = changes_for(envelope)
    projected = materialized(envelope)
    diff = _diff(evidence.document.source, projected, envelope.current_path)
    try:
        actual_changes = ChangeSet.model_validate(actual["change_set"])
    except (KeyError, ValueError) as error:
        raise ProjectError("block_history_revert_preview", "실제 Mutation Engine 변경안을 확인할 수 없습니다.", 422) from error
    if (actual_changes != expected or actual.get("id_map") != {}
            or actual.get("changed_paths") != [envelope.current_path]
            or actual.get("resource_ids") != [envelope.document_id]
            or actual.get("diffs") != [{"path": envelope.current_path, "diff": diff}]
            or actual.get("warnings") != [] or type(actual.get("generation")) is not int):
        _fail("preview", "실제 변경안·diff가 선택한 본문 하나의 결정적 복원과 다릅니다.")
    digest = json_digest({"envelope": envelope.model_dump(mode="json"), "actual": actual,
                         "projected_source_digest": hashlib.sha256(projected).hexdigest()})
    return BlockHistoryRevertPreview(digest=digest, document_id=envelope.document_id,
        block_id=envelope.input.block_id, path=envelope.current_path,
        title=str(evidence.document.metadata["title"]), head_oid=envelope.input.head_oid,
        commit_oid=envelope.input.commit_oid, parent_oid=envelope.history.commit.parent_oids[0],
        source_digest=envelope.source_digest, projected_source_digest=hashlib.sha256(projected).hexdigest(),
        target_digest=evidence.current.digest, before=evidence.current.body, after=evidence.original.body,
        current_source=envelope.current_source, projected_source=projected.decode(), current_block=envelope.current_block,
        diff=diff, warnings=["Git에 기록된 과거 본문을 복원합니다. 현재 문서의 선택 밖 원문은 유지합니다."])


def verify_current(envelope: BlockHistoryRevertEnvelope, index: ResourceIndex) -> None:
    _evidence(envelope)
    path, document, block = _current(envelope.project_id, envelope.document_id, envelope.input, index)
    if (path != envelope.current_path or document.source != envelope.current_source.encode()
            or block != envelope.current_block):
        _fail("stale_document", "검토 이후 현재 원문·블록·위치가 바뀌었습니다. 새 검토가 필요합니다.", 412)
