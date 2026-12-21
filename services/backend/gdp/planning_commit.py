"""``commit_working_changes``: preview or commit the uncommitted changes (ADR 0121).

The commit itself is the web's ``POST /git/commit`` path, ``WorkspaceStorage.commit_selected``,
with the same closed-selection rule, lock, authorizer and receipt lines. The tool adds only
checks a connected agent needs: the HEAD and generation it previewed, a refusal of any change
made outside the app, a short subject line, and an app-written paragraph marking the MCP
route. ``dry_run`` (the default) reads only and needs the read scope; a real commit needs the
write scope. Nothing here pushes or syncs a remote.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from typing import Annotated, Self

from pydantic import Field, model_validator

from gdp.contracts import Id, StrictModel
from gdp.document_names import is_document_path
from gdp.git_changes import (
    GitChangedFile,
    GitCommitResult,
    GitFileDiff,
    build_working_changes,
    build_working_diff,
    link_groups,
    visible_message,
    working_document_summary,
)
from gdp.history_contracts import GitOid
from gdp.mutation import MutationEngine
from gdp.planning_documents import MAX_DIFF_PATHS, ExpectedServer, RequestKey, _scoped
from gdp.project_config import ProjectError
from gdp.storage import commit_message, commit_via_paragraph

Json = dict[str, object]
MAX_SUBJECT = 200
MAX_DOCUMENT_SUMMARIES = 200
CommitPath = Annotated[str, Field(min_length=1, max_length=4096)]


class CommitWorkingChangesTool(StrictModel):
    project_id: Id
    expected_server: Annotated[ExpectedServer, Field(
        description="이 커밋을 보낼 서버 이름(serverInfo.name, open_project의 server.name)입니다. 필수이며 연결된 서버와 "
        "다르면 environment_mismatch(409)로 거부합니다.")]
    message: str = Field(
        min_length=1, max_length=4000,
        description="커밋 메시지입니다. 첫 줄이 제목(200자 이하)이고 빈 줄 뒤가 본문입니다. 앞뒤 공백을 빼고 2000자 이하이며, "
        "앱 기록용 줄(Operation-ID·Request-ID·ParkD-* 등)은 넣을 수 없습니다. 사용자가 준 메시지나 사용자에게 보여 준 메시지를 씁니다.")
    expected_head: GitOid | None = Field(
        default=None, description="미리 보기에서 받은 head(기준 커밋 OID)입니다. 실제 커밋(dry_run false)에는 필수이며, "
        "지금 HEAD와 다르면 changes_changed(412)로 커밋하지 않습니다.")
    expected_generation: Annotated[int, Field(ge=0)] | None = Field(
        default=None, description="미리 보기에서 받은 generation입니다. 실제 커밋에는 필수이며, 그 뒤 새 저장이 있으면 "
        "changes_changed(412)로 커밋하지 않습니다.")
    paths: list[CommitPath] | None = Field(
        default=None, min_length=1, max_length=10000,
        description="커밋할 파일 경로입니다. 없으면 커밋 전 변경 전체입니다. 같은 묶음(link_groups)의 파일이 빠지면 "
        "linked_files_required(409)로 거부하며 자동으로 넓히지 않습니다.")
    dry_run: bool = Field(
        default=True, description="true(기본)면 커밋하지 않고 미리 보기만 돌려줍니다(읽기 범위). false면 실제로 커밋합니다"
        "(쓰기 범위). 사용자가 커밋을 명시적으로 요청하고 미리 보기를 확인한 뒤에만 false로 부릅니다.")
    idempotency_key: RequestKey | None = Field(
        default=None, description="멱등 키입니다. 없으면 서버가 만들어 돌려줍니다. 미리 보기가 준 키를 실제 커밋에 그대로 "
        "넣고, 응답을 잃으면 같은 키와 같은 입력으로 다시 부르면 두 번 커밋하지 않고 처음 결과를 줍니다.")
    include_diff_for: list[CommitPath] = Field(
        default_factory=list, max_length=MAX_DIFF_PATHS,
        description="미리 보기에서 줄 diff를 함께 받을 커밋 대상 경로입니다(최대 10개). 실제 커밋에는 쓰지 않습니다.")
    max_result_chars: Annotated[int, Field(
        ge=8_000, le=120_000, description="구조화 값과 텍스트 사본을 합친 최대 글자 수입니다. MCP 기본값은 40,000자입니다.",
    )] | None = None

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.paths is not None and len(set(self.paths)) != len(self.paths):
            raise ValueError("duplicate path")
        if len(set(self.include_diff_for)) != len(self.include_diff_for):
            raise ValueError("duplicate diff path")
        if not self.dry_run and (self.expected_head is None or self.expected_generation is None):
            raise ValueError("a commit needs expected_head and expected_generation")
        if not self.dry_run and self.include_diff_for:
            raise ValueError("include_diff_for is for a preview")
        return self


def message_problem(message: str) -> ProjectError | None:
    """The shared web rule (``commit_message``) plus the MCP subject limit."""
    try:
        text = commit_message(message)
    except ProjectError as error:
        return error
    if len(text.split("\n", 1)[0].strip()) > MAX_SUBJECT:
        return ProjectError("invalid_commit_message", f"커밋 메시지 첫 줄(제목)은 {MAX_SUBJECT}자 이하로 입력해 주세요.", 422)
    return None


def _key(payload: CommitWorkingChangesTool) -> str:
    return payload.idempotency_key or "cmt_" + secrets.token_urlsafe(24)


def _file(item: GitChangedFile, group: str | None) -> Json:
    resource: Json | None = None
    if item.resource is not None:
        resource = item.resource.model_dump(mode="json")
    elif item.restorable is not None:
        resource = {"id": item.restorable.id, "kind": "doc" if item.restorable.kind == "document" else "asset",
                    "title": item.restorable.title}
    return {"path": item.path, "change": item.change, "size_bytes": item.size_bytes, "link_group": group,
            "operation_ids": item.operation_ids, "same_as_head": item.same_as_head, "resource": resource,
            "renamed_from": item.renamed_from}


def preview(engine: MutationEngine, payload: CommitWorkingChangesTool, *, client_name: str,
            char_cap: int | None, byte_cap: int, size: Callable[[object], tuple[int, int]],
            can_commit: bool = False, requester: str = "") -> Json:
    """What a commit with these inputs would record, and every reason it would be refused. Reads only."""
    changes = build_working_changes(engine)
    pending = {item.path: item for item in changes.files}
    chosen = list(payload.paths) if payload.paths is not None else sorted(pending)
    known = [path for path in chosen if path in pending]
    missing_diffs = [path for path in payload.include_diff_for if path not in known]
    if missing_diffs:
        raise ProjectError("change_missing", "커밋 대상이 아닌 파일입니다: " + ", ".join(missing_diffs), 404,
                           details={"paths": missing_diffs})
    current = {"head": changes.head, "generation": changes.generation}
    status = changes.status
    blockers: list[Json] = []
    if not pending:
        blockers.append({"code": "nothing_to_commit", "message": "커밋할 커밋 전 변경이 없습니다."})
    unknown = [path for path in chosen if path not in pending]
    if unknown:
        blockers.append({"code": "change_missing", "message": "커밋 전 변경이 아닌 경로가 있습니다.", "paths": unknown})
    required = set().union(*({path, *pending[path].linked_paths} for path in known)) if known else set()
    missing = sorted(required - set(chosen))
    if missing:
        blockers.append({"code": "linked_files_required", "paths": missing,
                         "message": "같은 저장 작업으로 함께 바뀐 파일이 빠졌습니다. paths에 함께 넣어야 커밋합니다."})
    if status.recovery_required or not status.saved:
        blockers.append({"code": "recovery_required", "message": "중단된 저장을 먼저 확인해야 합니다. 원본은 보존됩니다."})
    if status.reconciliation_required:
        blockers.append({"code": "reconciliation_required",
                         "message": "Git 기준 커밋이 앱 밖에서 바뀌어 확인이 필요합니다."})
    if status.external_changes:
        blockers.append({"code": "external_changes", "paths": sorted(status.external_changes),
                         "message": "앱 밖에서 바뀐 파일이 있어 커밋하지 않습니다."})
    if payload.expected_generation is not None and payload.expected_generation != changes.generation:
        blockers.append({"code": "changes_changed", "reason": "generation", **current,
                         "message": "확인한 뒤 새 저장이 생겼습니다. 이 미리 보기를 다시 확인해 주세요."})
    if payload.expected_head is not None and payload.expected_head != changes.head:
        blockers.append({"code": "changes_changed", "reason": "head", **current,
                         "message": "확인한 뒤 기준 커밋이 바뀌었습니다. 이 미리 보기를 다시 확인해 주세요."})
    selected_operations = list(dict.fromkeys(op for path in known for op in pending[path].operation_ids))
    problem = message_problem(payload.message)
    message: Json | None = None
    if problem is not None:
        blockers.append({"code": problem.code, "message": problem.message})
    else:
        text = commit_message(payload.message)
        subject, body = visible_message(text)
        trailers = (engine.storage.commit_trailers(selected_operations, expected_generation=changes.generation)
                    if selected_operations else "")
        via = commit_via_paragraph("mcp", client_name, requester=requester)
        message = {"subject": subject, "body": body,
                   "final": text + "\n\n" + via + "\n\n" + trailers if trailers else None}

    groups, member = link_groups(changes.files)
    selected_groups = {member[path] for path in known if path in member}
    by_path = {path: _file(pending[path], member.get(path)) for path in sorted(known)}
    files = list(by_path.values())
    documents: list[Json] = []
    # The old path of a renamed document is summarized with its new path (ADR 0126).
    replaced = {pending[path].renamed_from for path in known}
    document_paths = [path for path in by_path if is_document_path(path) and path not in replaced]
    for path in document_paths[:MAX_DOCUMENT_SUMMARIES]:
        changed = pending[path]
        identity = changed.resource or changed.restorable
        summary = working_document_summary(engine, path)
        documents.append({"id": identity.id if identity is not None else path.rsplit("/", 1)[-1].removesuffix(".md"),
                          "title": identity.title if identity is not None else "", "change": changed.change,
                          "renamed_from": changed.renamed_from,
                          **summary.model_dump(mode="json")})
    summarized = len(documents)
    total_documents = len(document_paths)
    diffs: list[GitFileDiff] = [build_working_diff(engine, path) for path in payload.include_diff_for]
    shown_diffs, shown_documents, shown_files = len(diffs), len(documents), len(files)
    final_shown = True
    reason: str | None = None

    def output() -> Json:
        shown_message = message if message is None or final_shown else {**message, "final": None}
        return {
            "project_id": payload.project_id, "dry_run": True, "committed": False, "can_commit": not blockers,
            "commit_allowed": can_commit, "synced": status.synced,
            "blockers": blockers, **current, "status": status.model_dump(mode="json"),
            "idempotency_key": idempotency_key, "selection": "all" if payload.paths is None else "paths",
            "message": shown_message,
            "link_groups": [group.model_dump(mode="json") for group in groups if group.id in selected_groups],
            "link_check": {"complete": not missing and not unknown, "missing_paths": missing},
            "files": files[:shown_files], "not_selected_count": len(pending) - len(known),
            "documents": documents[:shown_documents],
            "diffs": [item.model_dump(mode="json") for item in diffs[:shown_diffs]],
            "coverage": {
                "partial": (shown_files < len(files) or shown_documents < total_documents
                            or shown_diffs < len(diffs) or not final_shown),
                "total_files": len(files), "returned_files": shown_files,
                "total_documents": total_documents, "returned_documents": shown_documents,
                "summarized_documents_limit": MAX_DOCUMENT_SUMMARIES if summarized < total_documents else None,
                "final_message_omitted": not final_shown,
                "omitted_diffs": [{"path": item.path, "reason": reason or "char_budget"} for item in diffs[shown_diffs:]],
                "limited_by": reason,
            },
        }

    idempotency_key = _key(payload)
    result = output()
    while True:
        byte_size, char_size = size(result)
        if byte_size > byte_cap:
            reason = "byte_budget"
        elif char_cap is not None and char_size > char_cap:
            reason = "char_budget"
        else:
            return result
        if shown_diffs:
            shown_diffs -= 1
        elif shown_documents:
            over, cap = (byte_size, byte_cap) if reason == "byte_budget" else (char_size, char_cap or 1)
            shown_documents = max(0, min(shown_documents - 1, shown_documents * cap // over - 1))
        elif final_shown and message is not None and message.get("final") is not None:
            final_shown = False
        elif shown_files:
            over, cap = (byte_size, byte_cap) if reason == "byte_budget" else (char_size, char_cap or 1)
            shown_files = max(0, min(shown_files - 1, shown_files * cap // over - 1))
        else:
            return result
        result = output()


def commit(engine: MutationEngine, payload: CommitWorkingChangesTool, authorize: Callable[[], None], *,
           key_scope: str, client_name: str, requester: str = "") -> Json:
    """One commit through the web's ``commit_selected`` with the previewed HEAD and generation."""
    assert payload.expected_head is not None and payload.expected_generation is not None
    problem = message_problem(payload.message)
    if problem is not None:
        raise problem
    normalized_message = commit_message(payload.message)
    idempotency_key = _key(payload)
    scoped, _ = _scoped(key_scope, payload.project_id, "commit_working_changes", idempotency_key)
    result = GitCommitResult.model_validate(engine.storage.commit_selected(
        payload.paths, payload.message, expected_generation=payload.expected_generation, idempotency_key=scoped,
        authorize=authorize, expected_head=payload.expected_head,
        via=commit_via_paragraph("mcp", client_name, requester=requester),
        refuse_external=True))
    remaining_paths = sorted(item.path for item in build_working_changes(engine).files)
    return {
        "project_id": payload.project_id, "dry_run": False, "committed": True,
        **result.model_dump(mode="json"),
        "commit_hash": result.commit_oid,
        "short_oid": result.commit_oid[:7],
        "message": normalized_message,
        "committed_paths": list(result.paths),
        "remaining_paths": remaining_paths,
        "generation": result.status.generation,
        "synced": result.status.synced,
        "error": None,
        "operation_ids": [item.operation_id for item in result.operations],
        "idempotency_key": idempotency_key,
    }
