"""Git-style working changes, selected-file commits and commit log (ADR 0111).

Saved work is no longer committed automatically. This module projects the
durable pending queue as changed files with line diffs against the recorded
HEAD, and reads the commit log with per-commit file lists and diffs. Reads never
write originals, the queue, Git or the user's index; the only write is the
explicit ``commit`` through ``WorkspaceStorage.commit_selected``.
"""

from __future__ import annotations

import base64
import binascii
import difflib
import re
from datetime import UTC, datetime
from typing import Annotated, Literal

from pydantic import Field

from gdp.blob_files import FileSnapshot
from gdp.codec import Block, ParsedDocument, parse_document
from gdp.contracts import StrictModel
from gdp.document_names import is_document_path, source_document_id
from gdp.history_contracts import GitOid
from gdp.history_git import HistoryGitReader
from gdp.markdown_outline import MarkdownHeading, markdown_headings
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.recent_changes import _key, _resource_keys
from gdp.storage import WorkspaceStorage, commit_via, is_receipt_line, trailer_groups

ChangeKind = Literal["added", "modified", "deleted"]
ResourceKind = Literal["doc", "sheet", "asset", "view"]
MAX_DIFF_SOURCE_BYTES = 1024 * 1024
MAX_DIFF_SOURCE_LINES = 20000
MAX_DIFF_LINES = 3000
MAX_COMMIT_FILES = 2000
MAX_LOG_LIMIT = 100
DEFAULT_LOG_LIMIT = 30
_MEDIA_PATH = re.compile(r"assets/blobs/[0-9a-f]{2}/[0-9a-f]{64}\.[a-z0-9]{1,12}\Z")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_CURSOR = re.compile(r"((?:[0-9a-f]{40}|[0-9a-f]{64})):([0-9]{1,7})\Z")


class GitWorkingStatus(StrictModel):
    generation: Annotated[int, Field(ge=0)]
    pending_count: Annotated[int, Field(ge=0)] = Field(
        description="커밋을 기다리는 저장 작업 수입니다. 파일 수가 아닙니다(한 파일을 여러 번 저장하면 여러 개).")  # i18n-ignore: API schema field description, not a runtime message
    pending_file_count: Annotated[int, Field(ge=0)] = Field(
        description="커밋을 기다리는 서로 다른 파일 수입니다(ADR 0130).")  # i18n-ignore: API schema field description, not a runtime message
    saved: bool
    committed: bool
    head: str | None
    synced: bool
    recovery_required: bool
    reconciliation_required: bool
    external_changes: list[str]
    initial_dirty_paths: list[str] = Field(
        description="앱이 이 프로젝트를 처음 관리할 때 이미 HEAD와 달랐던(수정·staging·미추적) 파일입니다. 앱은 이 파일을 "  # i18n-ignore: API schema field description, not a runtime message
                    "고치지 않습니다.")


class GitChangeResource(StrictModel):
    id: str
    kind: ResourceKind
    title: str


class GitRestorable(StrictModel):
    kind: Literal["document", "media"]
    id: str
    title: str = Field(description="HEAD에 기록된 제목입니다. 읽지 못하면 빈 문자열입니다.")  # i18n-ignore: API schema field description, not a runtime message


class GitChangedFile(StrictModel):
    path: str
    change: ChangeKind = Field(description="기록된 HEAD 대비 변경 종류입니다.")  # i18n-ignore: API schema field description, not a runtime message
    size_bytes: Annotated[int, Field(ge=0)] | None = Field(description="저장된 내용의 크기입니다. 삭제면 null입니다.")
    operation_ids: list[str] = Field(description="이 파일을 바꾼 저장 작업(저장 순서)입니다.")  # i18n-ignore: API schema field description, not a runtime message
    linked_paths: list[str] = Field(
        description="같은 저장 작업으로 함께 바뀌어 같이 커밋해야 하는 다른 파일입니다.")  # i18n-ignore: API schema field description, not a runtime message
    saved: bool
    same_as_head: bool = Field(
        description="저장된 내용이 HEAD와 같습니다(예: 지웠다 되살린 파일). 커밋하면 새 기록 없이 목록에서 정리됩니다.")  # i18n-ignore: API schema field description, not a runtime message
    resource: GitChangeResource | None = Field(
        description="파일이 속한 자료입니다. 파일명·모듈이 바뀌어 사라진 옛 경로도 같은 문서를 가리킵니다. 확인할 수 없으면 null입니다.")  # i18n-ignore: API schema field description, not a runtime message
    renamed_from: str | None = Field(
        description="문서의 파일명·모듈이 바뀐 새 경로이면 HEAD에 있던 옛 경로입니다(ADR 0126). 옛 경로는 deleted로 함께 나옵니다.")  # i18n-ignore: API schema field description, not a runtime message
    restorable: GitRestorable | None = Field(
        description="커밋 전에 지운 문서·미디어의 원본 파일이면 HEAD 내용으로 되살릴 수 있는 자료입니다(ADR 0120).")  # i18n-ignore: API schema field description, not a runtime message
    first_saved_at: str | None = Field(
        description="이 파일을 바꾼 커밋 전 저장 중 가장 이른 저장 시각(UTC)입니다. 시각을 기록하기 전의 저장뿐이면 null입니다(ADR 0130).")  # i18n-ignore: API schema field description, not a runtime message
    last_saved_at: str | None = Field(description="이 파일을 바꾼 커밋 전 저장 중 가장 늦은 저장 시각(UTC)입니다.")
    saved_at_unknown: bool = Field(description="저장 시각이 기록되지 않은 예전 저장 작업이 섞여 있습니다.")  # i18n-ignore: API schema field description, not a runtime message
    contributors: list[str] = Field(description="이 파일을 바꾼 저장 작업의 수정자 이름입니다(저장 순서, 중복 없음).")
    contributors_unknown: bool = Field(description="수정자를 확인할 수 없는 저장 작업이 섞여 있습니다.")  # i18n-ignore: API schema field description, not a runtime message


class GitWorkingChanges(StrictModel):
    generation: Annotated[int, Field(ge=0)] = Field(description="커밋 요청의 expected_generation으로 보냅니다.")  # i18n-ignore: API schema field description, not a runtime message
    head: GitOid = Field(description="커밋의 부모가 될 기록된 HEAD입니다.")
    status: GitWorkingStatus
    files: list[GitChangedFile]


class GitDiffLine(StrictModel):
    kind: Literal["context", "add", "remove"]
    old_line: Annotated[int, Field(ge=1)] | None
    new_line: Annotated[int, Field(ge=1)] | None
    text: str


class GitDiffHunk(StrictModel):
    old_start: Annotated[int, Field(ge=0)]
    old_count: Annotated[int, Field(ge=0)]
    new_start: Annotated[int, Field(ge=0)]
    new_count: Annotated[int, Field(ge=0)]
    lines: list[GitDiffLine]


class GitFileDiff(StrictModel):
    path: str
    change: ChangeKind
    renamed_from: str | None = Field(
        description="커밋 전 문서의 파일명·모듈이 바뀌었으면 비교한 HEAD의 옛 경로입니다. 줄 차이는 옛 파일과 비교합니다.")  # i18n-ignore: API schema field description, not a runtime message
    base_oid: GitOid | None = Field(description="비교 기준 커밋입니다. 첫 커밋의 비교는 null입니다.")
    target_oid: GitOid | None = Field(description="비교 대상 커밋입니다. 커밋 전 변경이면 null입니다.")  # i18n-ignore: API schema field description, not a runtime message
    binary: bool = Field(description="줄 단위로 비교하지 않는 미디어·이진 파일입니다.")
    old_size: Annotated[int, Field(ge=0)] | None
    new_size: Annotated[int, Field(ge=0)] | None
    too_large: bool = Field(description="비교 한도보다 커서 줄 비교를 생략했습니다.")  # i18n-ignore: API schema field description, not a runtime message
    truncated: bool = Field(description="표시 한도에서 줄 목록을 잘랐습니다.")
    hunks: list[GitDiffHunk]


class GitCommitInput(StrictModel):
    paths: list[Annotated[str, Field(min_length=1, max_length=4096)]] = Field(min_length=1, max_length=10000)
    message: str = Field(min_length=1, max_length=4000)
    expected_generation: Annotated[int, Field(ge=0)]


class GitCommitOperation(StrictModel):
    operation_id: str
    request_id: str
    generation: Annotated[int, Field(ge=0)]


class GitCommitResult(StrictModel):
    commit_oid: GitOid
    paths: list[str]
    operations: list[GitCommitOperation]
    status: GitWorkingStatus


class GitLogCommit(StrictModel):
    oid: GitOid
    short_oid: str
    parent_oids: list[GitOid]
    subject: str
    body: str = Field(description="앱 기록용 줄(Operation-ID·ParkD-* 등)을 뺀 나머지 메시지입니다.")  # i18n-ignore: API schema field description, not a runtime message
    author_name: str
    contributors: list[str] = Field(description="저장 당시 기록된 수정자 이름입니다.")  # i18n-ignore: API schema field description, not a runtime message
    contributors_unknown: bool = Field(description="수정자를 확인할 수 없는 변경이 포함되었는지 여부입니다.")
    committed_at: str = Field(description="커밋 시각(UTC ISO 8601)입니다.")  # i18n-ignore: API schema field description, not a runtime message
    changed_files: Annotated[int, Field(ge=0)]
    committed_via: Literal["mcp"] | None = Field(
        default=None, description="MCP 도구(commit_working_changes)로 만든 커밋이면 mcp, 웹 화면이나 이전 커밋이면 null입니다(ADR 0121).")  # i18n-ignore: API schema field description, not a runtime message


class GitLog(StrictModel):
    head: GitOid | None
    commits: list[GitLogCommit]
    next_cursor: str | None


class GitCommitFile(StrictModel):
    path: str
    change: ChangeKind


class GitCommitDetail(StrictModel):
    commit: GitLogCommit
    parent_oid: GitOid | None = Field(description="비교 기준인 첫 부모입니다. 첫 커밋이면 null입니다.")  # i18n-ignore: API schema field description, not a runtime message
    files: list[GitCommitFile]
    truncated: bool


GIT_CHANGES_SCHEMAS = {
    "git-working-changes": GitWorkingChanges,
    "git-file-diff": GitFileDiff,
    "git-commit-input": GitCommitInput,
    "git-commit-result": GitCommitResult,
    "git-log": GitLog,
    "git-commit-detail": GitCommitDetail,
}


# -- message and diff helpers ------------------------------------------------

def visible_message(message: str) -> tuple[str, str]:
    """Subject and body without paragraphs made only of app receipt lines."""
    paragraphs = [paragraph.strip("\n") for paragraph in message.replace("\r\n", "\n").strip().split("\n\n")]
    kept = [paragraph for paragraph in paragraphs if paragraph.strip()
            and not all(is_receipt_line(line) for line in paragraph.split("\n") if line.strip())]
    text = "\n\n".join(kept).strip()
    subject, _, body = text.partition("\n")
    return subject.strip(), body.strip()


def _contributors(message: str) -> tuple[list[str], bool]:
    names: list[str] = []
    try:
        groups = trailer_groups(message)
    except ProjectError:
        return [], True
    unknown = not groups
    for group in groups:
        if not {"Operation-ID", "Request-ID", "ParkD-Idempotency-Key", "ParkD-Fingerprint", "ParkD-Generation"} <= group.keys():
            unknown = True
            continue
        raw = group.get("ParkD-Contributor")
        if raw is None or raw == "unknown":
            unknown = True
            continue
        try:
            name = base64.b64decode(raw.encode("ascii"), altchars=b"-_", validate=True).decode("utf-8")
            WorkspaceStorage._contributor_name(name)
        except (ValueError, UnicodeError, binascii.Error):
            unknown = True
            continue
        if name not in names:
            names.append(name)
    return names, unknown


def _timestamp(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _text_lines(source: bytes) -> list[str] | None:
    if b"\0" in source:
        return None
    try:
        text = source.decode("utf-8")
    except UnicodeDecodeError:
        return None
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def _hunks(old: list[str], new: list[str]) -> tuple[list[GitDiffHunk], bool]:
    hunks: list[GitDiffHunk] = []
    shown = 0
    truncated = False
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for group in matcher.get_grouped_opcodes(3):
        if truncated:
            break
        lines: list[GitDiffLine] = []
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                lines.extend(GitDiffLine(kind="context", old_line=i1 + k + 1, new_line=j1 + k + 1, text=old[i1 + k])
                             for k in range(i2 - i1))
                continue
            if tag in {"replace", "delete"}:
                lines.extend(GitDiffLine(kind="remove", old_line=i + 1, new_line=None, text=old[i]) for i in range(i1, i2))
            if tag in {"replace", "insert"}:
                lines.extend(GitDiffLine(kind="add", old_line=None, new_line=j + 1, text=new[j]) for j in range(j1, j2))
        if shown + len(lines) > MAX_DIFF_LINES:
            lines = lines[:max(0, MAX_DIFF_LINES - shown)]
            truncated = True
        shown += len(lines)
        first, last = group[0], group[-1]
        old_count, new_count = last[2] - first[1], last[4] - first[3]
        if lines:
            hunks.append(GitDiffHunk(old_start=first[1] + 1 if old_count else first[1], old_count=old_count,
                                     new_start=first[3] + 1 if new_count else first[3], new_count=new_count,
                                     lines=lines))
    return hunks, truncated


def _diff(path: str, change: ChangeKind, base: str | None, target: str | None,
          old: bytes | None, new: bytes | None, old_size: int | None, new_size: int | None,
          binary: bool, renamed_from: str | None = None) -> GitFileDiff:
    def result(*, is_binary: bool = False, large: bool = False, truncated: bool = False,
               hunks: list[GitDiffHunk] | None = None) -> GitFileDiff:
        return GitFileDiff(path=path, change=change, renamed_from=renamed_from, base_oid=base, target_oid=target, old_size=old_size,
                           new_size=new_size, binary=is_binary, too_large=large, truncated=truncated,
                           hunks=hunks or [])

    too_large = any(size is not None and size > MAX_DIFF_SOURCE_BYTES for size in (old_size, new_size))
    if binary or too_large:
        return result(is_binary=binary, large=too_large and not binary)
    old_lines = _text_lines(old or b"") if old is not None else []
    new_lines = _text_lines(new or b"") if new is not None else []
    if old_lines is None or new_lines is None:
        return result(is_binary=True)
    if len(old_lines) > MAX_DIFF_SOURCE_LINES or len(new_lines) > MAX_DIFF_SOURCE_LINES:
        return result(large=True)
    hunks, truncated = _hunks(old_lines, new_lines)
    return result(truncated=truncated, hunks=hunks)


def _blob(reader: HistoryGitReader, oid: str, path: str) -> tuple[int | None, bytes | None, bool]:
    """Size, bytes (when small text) and media flag of ``oid:path``; (None, None) when absent."""
    spec = f"{oid}:{path}"
    kind, status = reader._git("cat-file", "-t", spec, limit=64, allowed=(0, 128))
    if status or kind.strip() != b"blob":
        return None, None, False
    raw, _ = reader._git("cat-file", "-s", spec, limit=64)
    size = int(raw.strip())
    media = bool(_MEDIA_PATH.fullmatch(path))
    if media or size > MAX_DIFF_SOURCE_BYTES:
        return size, None, media
    content, _ = reader._git("cat-file", "blob", spec, limit=MAX_DIFF_SOURCE_BYTES)
    return size, content, media


# -- working changes -------------------------------------------------------------

def _resources(engine: MutationEngine) -> dict[str, GitChangeResource]:
    """Map path keys (a sheet folds to its folder) to current resources, best effort."""
    try:
        index = engine._index()
    except ProjectError:
        return {}
    mapped: dict[str, GitChangeResource] = {}
    for resource in index.resources.values():
        if resource.kind not in {"doc", "sheet", "asset", "view"}:
            continue
        identity = GitChangeResource(id=resource.id, kind=resource.kind,  # type: ignore[arg-type]
                                     title=str(resource.raw.get("title", resource.raw.get("name", ""))))
        for key in _resource_keys(resource):
            mapped.setdefault(key, identity)
    return mapped


def _restorable(engine: MutationEngine, head: str, files: list[dict[str, object]],
                current: set[str], sources: dict[str, bytes]) -> dict[str, GitRestorable]:
    """Deleted document/asset-metadata rows whose resource is gone now: restorable from HEAD."""
    from gdp.resource_restore import deleted_resource, head_title

    found: dict[str, GitRestorable] = {}
    reader: HistoryGitReader | None = None
    for item in files:
        path = str(item["path"])
        target = deleted_resource(path, sources.get(path)) if item["change"] == "deleted" else None
        if target is None or target[1] in current:
            continue
        title = head_title(target[0], sources.get(path))
        if path not in sources and len(found) < MAX_RESTORE_TITLES:
            reader = reader or HistoryGitReader(engine.storage)
            try:
                _, content, _ = _blob(reader, head, path)
            except ProjectError:
                content = None
            title = head_title(target[0], content)
        found[path] = GitRestorable(kind=target[0], id=target[1], title=title)
    return found


MAX_RESTORE_TITLES = 100


def build_working_changes(engine: MutationEngine) -> GitWorkingChanges:
    raw = engine.storage.working_changes()
    resources = _resources(engine) if raw["files"] else {}
    current = {resource.id for resource in resources.values()}
    _, sources, uncommitted = engine.storage.removed_documents() if raw["files"] else ("", {}, {})
    restorable = _restorable(engine, raw["head"], raw["files"], current, sources) if raw["files"] else {}
    # A document whose file name or module changed: the old path is a deletion of the same document.
    identities = {resource.id: resource for resource in resources.values() if resource.kind == "doc"}
    moved = {path: identities[document_id] for path, source in {**uncommitted, **sources}.items()
             if (document_id := source_document_id(source)) is not None and document_id in identities}
    old_paths = {resource.id: path for path, resource in moved.items() if path in sources}
    files = []
    for item in raw["files"]:
        path = item["path"]
        resource = resources.get(_key(path)) or moved.get(path)
        renamed = (old_paths.get(resource.id) if resource is not None and resource.kind == "doc"
                   and item["change"] == "added" else None)
        files.append(GitChangedFile(**item, resource=resource, renamed_from=renamed, restorable=restorable.get(path)))
    return GitWorkingChanges(generation=raw["generation"], head=raw["head"],
                             status=GitWorkingStatus(**raw["status"]), files=files)


def _renamed_source(engine: MutationEngine, path: str, content: bytes) -> tuple[str, bytes] | None:
    """HEAD's path and original of the same document, when this new file replaces a deleted one.

    The caller holds the project read lock (``working_source``)."""
    document_id = source_document_id(content) if is_document_path(path) else None
    if document_id is None:
        return None
    _, sources, _ = engine.storage.removed_documents()
    return next(((old, source) for old, source in sources.items() if source_document_id(source) == document_id), None)


def build_working_diff(engine: MutationEngine, path: str) -> GitFileDiff:
    storage = engine.storage
    with storage.working_source(path) as (head, content, existed):
        reader = HistoryGitReader(storage)
        old_size, old, media = _blob(reader, head, path) if existed else (None, None, False)
        change: ChangeKind = "deleted" if content is None else "modified" if existed else "added"
        if isinstance(content, FileSnapshot):
            return _diff(path, change, head, None, old, None, old_size, content.size, True)
        new_size = None if content is None else len(content)
        renamed = _renamed_source(engine, path, content) if content is not None and not existed else None
        if renamed is not None:
            return _diff(path, change, head, None, renamed[1], content, len(renamed[1]), new_size, False, renamed[0])
        binary = media or bool(_MEDIA_PATH.fullmatch(path))
        return _diff(path, change, head, None, old, content, old_size, new_size, binary)


# -- commit log --------------------------------------------------------------------

def _counts(reader: HistoryGitReader, head: str, skip: int, count: int) -> dict[str, int]:
    raw, _ = reader._git("log", "-z", "--no-renames", "--name-only", "--format=%x1e%H", f"--skip={skip}",
                         f"--max-count={count}", head, limit=16 * 1024 * 1024)
    counts: dict[str, int] = {}
    for record in raw.split(b"\x1e")[1:]:
        fields = record.split(b"\0")
        oid = fields[0].strip().decode("ascii", "replace")
        counts[oid] = sum(1 for name in fields[1:] if name.strip(b"\n"))
    return counts


def _log_commits(reader: HistoryGitReader, head: str, skip: int, count: int) -> list[GitLogCommit]:
    raw, _ = reader._git("log", "--format=%H%x00%P%x00%an%x00%ct%x00%B%x00", f"--skip={skip}",
                         f"--max-count={count}", head, limit=16 * 1024 * 1024)
    counts = _counts(reader, head, skip, count)
    fields = raw.split(b"\0")
    commits: list[GitLogCommit] = []
    for offset in range(0, len(fields) - 4, 5):
        oid = fields[offset].strip().decode("ascii", "replace")
        if not _OID.fullmatch(oid):
            raise ProjectError("history_git_failed", "Git 기록 형식을 확인하지 못했습니다. 원본은 보존됩니다.", 503)
        parents = fields[offset + 1].decode("ascii", "replace").split()
        message = fields[offset + 4].decode("utf-8", "replace")
        subject, body = visible_message(message)
        contributors, contributors_unknown = _contributors(message)
        author = fields[offset + 2].decode("utf-8", "replace")
        commits.append(GitLogCommit(
            oid=oid, short_oid=oid[:7], parent_oids=parents, subject=subject or "(메시지 없음)", body=body,  # i18n-ignore: data value shown by the UI, not a message or detail field
            author_name=author, contributors=contributors, contributors_unknown=contributors_unknown,
            committed_at=_timestamp(int(fields[offset + 3].decode("ascii", "replace") or "0")),
            changed_files=counts.get(oid, 0), committed_via=commit_via(message)))
    return commits


def build_log(engine: MutationEngine, *, limit: int = DEFAULT_LOG_LIMIT, cursor: str | None = None) -> GitLog:
    if type(limit) is not int or not 1 <= limit <= MAX_LOG_LIMIT:
        raise ProjectError("history_range", "커밋 이력 조회 범위가 올바르지 않습니다.", 422)
    reader = HistoryGitReader(engine.storage)
    current = reader.pin_head()
    if current is None:
        return GitLog(head=None, commits=[], next_cursor=None)
    head, skip = current, 0
    if cursor is not None:
        match = _CURSOR.fullmatch(cursor)
        if match is None:
            raise ProjectError("history_cursor", "커밋 이력 위치를 다시 열어 주세요.", 422)
        head, skip = match[1], int(match[2])
        reader._reachable(head, current)
    commits = _log_commits(reader, head, skip, limit + 1)
    more = len(commits) > limit
    return GitLog(head=current, commits=commits[:limit], next_cursor=f"{head}:{skip + limit}" if more else None)


def _commit_files(reader: HistoryGitReader, oid: str, parent: str | None) -> tuple[list[GitCommitFile], bool]:
    args = ["diff-tree", "-r", "-z", "--no-renames", "--no-ext-diff", "--no-textconv", "--name-status",
            "--no-commit-id"]
    args += [parent, oid] if parent is not None else ["--root", oid]
    raw, _ = reader._git(*args, limit=4 * 1024 * 1024)
    fields = [field for field in raw.split(b"\0")]
    files: list[GitCommitFile] = []
    kinds: dict[str, ChangeKind] = {"A": "added", "D": "deleted"}
    for offset in range(0, len(fields) - 1, 2):
        status = fields[offset].decode("ascii", "replace")
        if not status:
            continue
        files.append(GitCommitFile(path=fields[offset + 1].decode("utf-8", "replace"),
                                   change=kinds.get(status[0], "modified")))
    return files[:MAX_COMMIT_FILES], len(files) > MAX_COMMIT_FILES


def _resolve(reader: HistoryGitReader, oid: str) -> tuple[GitLogCommit, str | None]:
    reader._oid(oid)
    head = reader.pin_head()
    if head is None:
        raise ProjectError("history_invalid_commit", "현재 프로젝트 HEAD 이력의 커밋만 조회할 수 있습니다.", 404)
    reader._reachable(oid, head)
    commit = _log_commits(reader, oid, 0, 1)[0]
    return commit, commit.parent_oids[0] if commit.parent_oids else None


def build_commit_detail(engine: MutationEngine, oid: str) -> GitCommitDetail:
    reader = HistoryGitReader(engine.storage)
    commit, parent = _resolve(reader, oid)
    files, truncated = _commit_files(reader, oid, parent)
    return GitCommitDetail(commit=commit, parent_oid=parent, files=files, truncated=truncated)


def build_commit_diff(engine: MutationEngine, oid: str, path: str) -> GitFileDiff:
    reader = HistoryGitReader(engine.storage)
    _, parent = _resolve(reader, oid)
    files, _ = _commit_files(reader, oid, parent)
    target = next((item for item in files if item.path == path), None)
    if target is None:
        raise ProjectError("change_missing", "이 커밋에서 바뀐 파일이 아닙니다.", 404)
    old_size, old, old_media = _blob(reader, parent, path) if parent is not None else (None, None, False)
    new_size, new, new_media = _blob(reader, oid, path)
    return _diff(path, target.change, parent, oid, old, new, old_size, new_size, old_media or new_media)


# -- compact link groups and document change summaries (ADR 0121) -------------------

class GitLinkGroup(StrictModel):
    id: str = Field(description="이 응답 안에서만 쓰는 묶음 ID(g1, g2…)입니다. 호출마다 다시 매깁니다.")  # i18n-ignore: API schema field description, not a runtime message
    paths: list[str] = Field(description="같은 저장 작업으로 함께 바뀌어 함께 커밋해야 하는 파일입니다.")


def link_groups(files: list[GitChangedFile]) -> tuple[list[GitLinkGroup], dict[str, str]]:
    """Each closure of two or more files once, and each grouped path's group ID.

    ``linked_paths`` is the storage closure minus the file itself, so equal closures are one group.
    Groups are numbered by their first path, so the same changes give the same IDs."""
    closures: dict[tuple[str, ...], None] = {}
    for item in files:
        if item.linked_paths:
            closures.setdefault(tuple(sorted({item.path, *item.linked_paths})), None)
    groups: list[GitLinkGroup] = []
    member: dict[str, str] = {}
    for number, paths in enumerate(sorted(closures), start=1):
        group = GitLinkGroup(id=f"g{number}", paths=list(paths))
        groups.append(group)
        for path in paths:
            member[path] = group.id
    return groups, member


BEFORE_FIRST_HEADING = "(첫 제목 앞)"  # i18n-ignore: data value shown by the UI, not a message or detail field


class GitDocumentSummary(StrictModel):
    added_lines: Annotated[int, Field(ge=0)] | None = Field(description="추가된 줄 수입니다. 비교하지 못하면 null입니다.")  # i18n-ignore: API schema field description, not a runtime message
    removed_lines: Annotated[int, Field(ge=0)] | None = Field(description="삭제된 줄 수입니다. 비교하지 못하면 null입니다.")
    changed_sections: list[str] | None = Field(
        description="바뀐 줄이 속한 제목 절(상위 > 하위)입니다. 첫 제목 앞이면 '(첫 제목 앞)'입니다. 읽지 못하면 null입니다.")  # i18n-ignore: API schema field description, not a runtime message
    metadata_changed: bool | None = Field(description="제목·요약·태그·상태 같은 문서 정보가 바뀌었는지입니다.")


def _heading_paths(document: ParsedDocument | None) -> dict[str, tuple[list[tuple[int, str]], tuple[MarkdownHeading, ...]]]:
    """For each block ID: the heading stack in effect before it and the block's own headings."""
    stack: list[tuple[int, str]] = []
    found: dict[str, tuple[list[tuple[int, str]], tuple[MarkdownHeading, ...]]] = {}
    for block in document.blocks if document is not None else ():
        headings: tuple[MarkdownHeading, ...] = ()
        if block.kind == "gd-block":
            try:
                headings = markdown_headings(block.body.encode("utf-8"))
            except (UnicodeError, ValueError):
                headings = ()
        if block.id is not None:
            found[block.id] = (list(stack), headings)
        for heading in headings:
            _push(stack, heading)
    return found


def _push(stack: list[tuple[int, str]], heading: MarkdownHeading) -> None:
    while stack and stack[-1][0] >= heading.level:
        stack.pop()
    stack.append((heading.level, heading.text.replace("\n", " ")))


def _section_at(start: list[tuple[int, str]], headings: tuple[MarkdownHeading, ...], line: int) -> str:
    stack = list(start)
    for heading in headings:
        if heading.line > line:
            break
        _push(stack, heading)
    return " > ".join(text for _, text in stack) or BEFORE_FIRST_HEADING


def _changed_sections(old_source: bytes | None, new_source: bytes | None) -> tuple[list[str], bool]:
    old = parse_document(old_source) if old_source is not None else None
    new = parse_document(new_source) if new_source is not None else None
    old_paths, new_paths = _heading_paths(old), _heading_paths(new)
    old_blocks = {block.id: block for block in (old.blocks if old is not None else ()) if block.id is not None}
    new_blocks = {block.id: block for block in (new.blocks if new is not None else ()) if block.id is not None}
    sections: dict[str, None] = {}

    def lines(block: Block | None) -> list[str]:
        return [] if block is None else block.body.split("\n")

    for block_id in [*new_blocks, *(key for key in old_blocks if key not in new_blocks)]:
        before, after = old_blocks.get(block_id), new_blocks.get(block_id)
        if before is not None and after is not None and before.body == after.body and before.attrs == after.attrs:
            continue
        old_lines, new_lines = lines(before), lines(after)
        if before is not None and after is not None and old_lines == new_lines:
            # Only attributes changed (for example a media layout): the block's own place.
            sections.setdefault(_section_at(new_paths[block_id][0], (), 1), None)
            continue
        matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            if tag in {"replace", "insert"} and after is not None:
                start, headings = new_paths[block_id]
                for line in range(j1 + 1, j2 + 1):
                    sections.setdefault(_section_at(start, headings, line), None)
            if tag in {"replace", "delete"} and before is not None:
                start, headings = old_paths[block_id]
                for line in range(i1 + 1, i2 + 1):
                    sections.setdefault(_section_at(start, headings, line), None)
    metadata_changed = old is not None and new is not None and old.metadata != new.metadata
    return list(sections), metadata_changed


def working_document_summary(engine: MutationEngine, path: str) -> GitDocumentSummary:
    """Added/removed line counts of a pending document and the heading sections they touch.

    Counts come from the whole file, not the bounded display diff; a source over the diff
    limits or that cannot be parsed gives ``null`` values instead of a guess."""
    unknown = GitDocumentSummary(added_lines=None, removed_lines=None, changed_sections=None, metadata_changed=None)
    with engine.storage.working_source(path) as (head, content, existed):
        if isinstance(content, FileSnapshot):
            return unknown
        old_size, old, _ = _blob(HistoryGitReader(engine.storage), head, path) if existed else (None, None, False)
        if content is not None and not existed and (renamed := _renamed_source(engine, path, content)) is not None:
            old_size, old = len(renamed[1]), renamed[1]
    if (existed and old is None) or any(size is not None and size > MAX_DIFF_SOURCE_BYTES
                                        for size in (old_size, None if content is None else len(content))):
        return unknown
    old_lines = _text_lines(old) if old is not None else []
    new_lines = _text_lines(content) if content is not None else []
    if (old_lines is None or new_lines is None or len(old_lines) > MAX_DIFF_SOURCE_LINES
            or len(new_lines) > MAX_DIFF_SOURCE_LINES):
        return unknown
    added = removed = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False).get_opcodes():
        if tag in {"replace", "delete"}:
            removed += i2 - i1
        if tag in {"replace", "insert"}:
            added += j2 - j1
    try:
        sections, metadata_changed = _changed_sections(old, content)
    except (UnicodeError, ValueError):
        return GitDocumentSummary(added_lines=added, removed_lines=removed, changed_sections=None,
                                  metadata_changed=None)
    return GitDocumentSummary(added_lines=added, removed_lines=removed, changed_sections=sections,
                              metadata_changed=metadata_changed)
