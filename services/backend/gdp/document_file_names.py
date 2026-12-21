"""Bring document file names in line with their titles (ADR 0126).

Used by the web (``POST /file-names``) for one document or the whole project. The rename itself is
the shared ``sync_file_name`` operation of ``edit_documents``: one ordinary save that the user
reviews and commits. Content bytes, fixed IDs and folders never change, and nothing is renamed
automatically when a title changes.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field

from gdp.contracts import Digest, Id, StrictModel
from gdp.document_edit_mutation import _batch_plan, _save, relative_link_sources
from gdp.document_names import NameStyle, aligned_path
from gdp.project_config import ProjectError

if TYPE_CHECKING:
    from gdp.mutation import MutationEngine, _Plan
    from gdp.resource_index import ResourceIndex

MAX_RENAMED_DOCUMENTS = 200
MAX_LISTED_SKIPS = 100
_DOMAIN = b"gdp-document-file-names-v1\0"
NameScope = Literal["project", "documents"]


class FileNameChange(StrictModel):
    document_id: Id
    title: str
    expected_digest: Digest = Field(description="미리 본 문서 digest입니다. 실행할 때 그대로 보냅니다.")  # i18n-ignore: API schema field description, not a runtime message
    from_path: str
    to_path: str


class FileNameSkip(StrictModel):
    document_id: Id
    title: str
    path: str
    reason: Literal["relative_links", "readonly"] = Field(
        description="relative_links는 파일 경로로 이 문서를 가리키는 링크가 있음, readonly는 문서 원문에 진단이 있음입니다.")  # i18n-ignore: API schema field description, not a runtime message
    linking_document_ids: list[Id]


class FileNameBlocker(StrictModel):
    code: Literal["uncommitted_changes", "external_changes", "recovery_required"]
    message: str


class FileNamesPreview(StrictModel):
    scope: NameScope
    style: NameStyle
    items: list[FileNameChange] = Field(description="이름을 바꿀 문서입니다. 한 번에 최대 200개입니다.")  # i18n-ignore: API schema field description, not a runtime message
    total: int = Field(ge=0, description="이름을 바꿀 수 있는 문서 전체 수입니다.")  # i18n-ignore: API schema field description, not a runtime message
    skipped: list[FileNameSkip] = Field(description="이름을 바꾸지 못하는 문서입니다. 최대 100개를 보여 줍니다.")  # i18n-ignore: API schema field description, not a runtime message
    skipped_total: int = Field(ge=0)
    blockers: list[FileNameBlocker] = Field(description="비어 있지 않으면 실행이 거부됩니다.")  # i18n-ignore: API schema field description, not a runtime message


def _blockers(engine: MutationEngine, scope: NameScope, paths: set[str]) -> list[FileNameBlocker]:
    """Why renaming the files at ``paths`` would be refused.

    A whole-project run starts from a committed project, so its commit holds renames only and
    never drags earlier unfinished edits along."""
    status = engine.storage.working_changes()["status"]
    found: list[FileNameBlocker] = []
    if status["recovery_required"] or status["reconciliation_required"] or not status["saved"]:
        found.append(FileNameBlocker(code="recovery_required", message="중단된 저장이나 Git 상태를 먼저 확인해 주세요."))
    # Files that were already staged or edited when the app first opened the project stay listed as
    # initial dirty paths for good, so only the renamed files themselves count.
    if status["external_changes"] or paths.intersection(status["initial_dirty_paths"]):
        found.append(FileNameBlocker(code="external_changes", message="앱 밖에서 바뀐 파일을 먼저 확인해 주세요."))
    if scope == "project" and status["pending_count"]:
        found.append(FileNameBlocker(code="uncommitted_changes",
                                     message="커밋 전 변경이 있습니다. 먼저 커밋해 주세요. 남은 변경이 파일명 변경과 한 커밋에 섞입니다."))
    return found


def preview(engine: MutationEngine, *, document_ids: list[str] | None, style: NameStyle,
            authorize: Callable[[], None]) -> FileNamesPreview:
    """The renames a run would save, the documents it leaves out and what blocks it. Reads only."""
    scope: NameScope = "project" if document_ids is None else "documents"
    with engine.storage.locked():
        authorize()
        index = engine._index()
        paths = {document_id: index.get(document_id, "doc").path for document_id in document_ids or index.documents}
        linked = relative_link_sources(index)
        taken = set(index.files)
        items: list[FileNameChange] = []
        skipped: list[FileNameSkip] = []
        total = skipped_total = 0
        for document_id, path in sorted(paths.items(), key=lambda item: (item[1], item[0])):
            document = index.documents[document_id]
            title = str(document.metadata.get("title", ""))
            target = aligned_path(path, document_id, title, taken, style)
            if target == path:
                continue
            reason: Literal["relative_links", "readonly"] | None = (
                "readonly" if document.diagnostics else "relative_links" if path in linked else None)
            if reason is not None:
                skipped_total += 1
                if len(skipped) < MAX_LISTED_SKIPS:
                    skipped.append(FileNameSkip(document_id=document_id, title=title, path=path, reason=reason,
                                                linking_document_ids=sorted(linked.get(path, set()))[:20]))
                continue
            total += 1
            if len(items) < MAX_RENAMED_DOCUMENTS:
                items.append(FileNameChange(document_id=document_id, title=title, expected_digest=document.digest,
                                            from_path=path, to_path=target))
                taken.add(target)
        return FileNamesPreview(scope=scope, style=style, items=items, total=total, skipped=skipped,
                                skipped_total=skipped_total,
                                blockers=_blockers(engine, scope, {item.from_path for item in items}))


def _plan(engine: MutationEngine, project_id: str, outcome: dict[str, Any], index: ResourceIndex, issued: set[str],
          payload: dict[str, Any]) -> _Plan:
    paths = {index.get(str(item["document_id"]), "doc").path for item in payload["documents"]}
    blockers = _blockers(engine, payload["scope"], paths)
    if blockers:
        raise ProjectError("file_names_blocked", blockers[0].message, 409,
                           details={"blockers": [item.model_dump(mode="json") for item in blockers]})
    plan = _batch_plan(engine, project_id, outcome, index, issued, payload)
    if not outcome["renamed_paths"]:
        raise ProjectError("no_change", "파일명이 이미 제목과 맞습니다.", 409)
    return plan


def apply(engine: MutationEngine, project_id: str, *, scope: NameScope, style: NameStyle,
          documents: list[dict[str, str]], request_id: str, idempotency_key: str,
          authorize: Callable[[], None]) -> tuple[dict[str, Any], dict[str, str]]:
    """Rename the previewed documents as one uncommitted save. Returns the receipt and the new
    path per document (empty when the request is replayed)."""
    outcome: dict[str, Any] = {}
    # i18n-ignore: commit summary stored in Git history
    payload = {"request_id": request_id, "summary": f"문서 {len(documents)}개 파일명 맞추기", "scope": scope,
               "documents": [{**item, "operations": [{"op": "sync_file_name", "style": style}]} for item in documents]}
    receipt, _ = _save(engine, payload, partial(_plan, engine, project_id, outcome), idempotency_key=idempotency_key,
                       authorize=authorize, domain=_DOMAIN)
    renamed: dict[str, str] = outcome.get("renamed_paths", {})
    return receipt, renamed
