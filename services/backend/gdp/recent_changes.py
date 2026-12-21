"""Read-only recent change facts: resources ordered by the last Git commit of their originals.

The time of a resource is the committer time of the newest commit that touched
one of its original files (a document's Markdown, a sheet's schema and row
shards, a media metadata file and its blob). Git is the only permanent history,
so file system times, which change on clone, restore and transfer, are never
used, and no timestamp is written into the originals (ADR 0109).

Changes that are not committed yet are reported from the same read observation:
``pending`` for app saves waiting for their Git commit and ``external`` for
files changed outside the app. A resource with no commit inside the scanned
history window is ``unknown`` and the coverage says whether the window reached
the first commit.

A commit that only moved a document file (same content, new file name) is not a
change of the document: the time before the move is kept (ADR 0126). A commit that
moved and also edited a document (a module move) is a change, and the document's
older commits are followed by the fixed document ID read from both blobs (ADR 0130).

Each scan keeps every commit that touched a resource, the commit that first added
it and the app receipt generation of each commit, so a period (``since``/``until``
or ``since_generation``) can be asked and a resource's own history listed. Saves
still waiting for a commit carry their app save time (ADR 0130).

Nothing here writes originals, the search cache, recovery queues, Git or jobs.
The commit scan for a HEAD is kept in memory and extended from the previous
HEAD of the same repository; history below a HEAD never changes, so the cache
can only be reused, not become stale.
"""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from gdp.codec import parse_document
from gdp.contracts import Digest, Id, Status, StrictModel
from gdp.document_names import source_document_id
from gdp.history_contracts import GitOid
from gdp.history_git import HistoryGitReader
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.resource_index import Resource
from gdp.storage import PendingOperation, ReadObservation, saved_facts

RecentKind = Literal["doc", "sheet", "asset"]
RECENT_KINDS: tuple[RecentKind, ...] = ("doc", "sheet", "asset")
RecentState = Literal["pending", "external", "committed", "unknown"]
CreatedState = Literal["committed", "pending", "unknown"]
TouchChange = Literal["added", "modified", "deleted", "moved"]
MAX_RECENT_LIMIT = 100
DEFAULT_RECENT_LIMIT = 20
MAX_SCAN_COMMITS = 2000
FALLBACK_SCAN_COMMITS = 200
MAX_LOG_BYTES = 16 * 1024 * 1024
MAX_EXCLUDES = 50
MAX_PERIOD_BLOCK_IDS = 200
#: Blobs read per scan to follow documents a commit moved and edited (fixed ID in both files).
MAX_FOLLOW_BLOBS = 256
MAX_FOLLOW_BLOB_BYTES = 1024 * 1024
_PATHSPEC = ("docs", "sheets", "assets/meta", "assets/blobs")
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_MOMENT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})\Z")
_CACHE_SIZE = 32
_STATE_RANK: dict[RecentState, int] = {"pending": 0, "external": 0, "committed": 1, "unknown": 2}


def _utc(value: str | None) -> str | None:
    if value is not None:
        if not value.endswith("Z"):
            raise ValueError("recent change times require UTC ISO 8601")
        datetime.fromisoformat(value[:-1] + "+00:00")
    return value


class PeriodBlockChanges(StrictModel):
    """How one document differs between the start of the asked period and its end (ADR 0130)."""

    state: Literal["compared", "unknown"] = Field(
        # i18n-ignore: schema field description, not a runtime message
        description="compared는 비교했습니다. unknown은 기간 시작 직전의 문서를 찾지 못했거나 읽지 못한 것입니다.")
    base: Literal["commit", "saved", "empty"] | None = Field(
        # i18n-ignore: schema field description, not a runtime message
        description="비교 시작점입니다. commit은 기간 전 마지막 커밋, saved는 기간 전 마지막 커밋 전 저장, "
                    "empty는 기간 안에 새로 생긴 문서(빈 문서와 비교)입니다.")
    # i18n-ignore: schema field description, not a runtime message
    base_commit_oid: GitOid | None = Field(description="base가 commit이면 그 커밋입니다.")
    # i18n-ignore: schema field description, not a runtime message
    changed_block_ids: list[str] = Field(description="기간 안에 새로 생겼거나 내용·속성이 바뀐 블록 ID입니다(문서 순서).")
    # i18n-ignore: schema field description, not a runtime message
    removed_block_ids: list[str] = Field(description="기간 안에 사라진 블록 ID입니다.")
    # i18n-ignore: schema field description, not a runtime message
    metadata_changed: bool | None = Field(description="제목·태그·상태 같은 문서 정보가 바뀌었는지입니다.")
    # i18n-ignore: schema field description, not a runtime message
    truncated: bool = Field(description=f"블록 ID 목록을 각각 {MAX_PERIOD_BLOCK_IDS}개에서 잘랐습니다.")


class RecentResource(StrictModel):
    id: Id
    kind: RecentKind
    title: str
    module: str
    status: Status
    tags: list[str]
    digest: Digest
    modified_at: str | None = Field(
        # i18n-ignore: schema field description, not a runtime message
        description="원본 파일을 마지막으로 바꾼 Git 커밋의 시각(UTC)입니다. 조회한 이력 안에 없으면 null입니다.")
    # i18n-ignore: schema field description, not a runtime message
    commit_oid: GitOid | None = Field(description="modified_at의 커밋입니다.")
    modified_state: RecentState = Field(
        # i18n-ignore: schema field description, not a runtime message
        description="pending은 앱 저장 후 Git 기록 대기, external은 앱 밖에서 바뀐 원본, committed는 기록된 변경, "
                    "unknown은 조회한 이력 안에서 커밋을 찾지 못한 자료입니다.")
    first_saved_at: str | None = Field(
        # i18n-ignore: schema field description, not a runtime message
        default=None, description="커밋 전 저장 중 가장 이른 저장 시각(UTC)입니다. 커밋 전 저장이 없거나 시각을 기록하기 전 "
                                  "저장뿐이면 null입니다(ADR 0130).")
    # i18n-ignore: schema field description, not a runtime message
    last_saved_at: str | None = Field(default=None, description="커밋 전 저장 중 가장 늦은 저장 시각(UTC)입니다.")
    created_at: str | None = Field(
        # i18n-ignore: schema field description, not a runtime message
        default=None, description="자료를 처음 만든 시각(UTC)입니다. 커밋이면 그 커밋 시각, 아직 커밋 전이면 첫 저장 시각입니다.")
    # i18n-ignore: schema field description, not a runtime message
    created_commit_oid: GitOid | None = Field(default=None, description="자료를 처음 추가한 커밋입니다.")
    created_state: CreatedState = Field(
        # i18n-ignore: schema field description, not a runtime message
        default="unknown", description="committed는 조회한 이력에서 추가 커밋을 찾음, pending은 아직 커밋 전에 새로 만든 "
                                       "자료, unknown은 조회 범위 밖이라 모름입니다.")
    period_changes: PeriodBlockChanges | None = Field(
        # i18n-ignore: schema field description, not a runtime message
        default=None, description="기간 조건이 있을 때 문서의 블록 변화입니다. 문서가 아니거나 기간 조건이 없으면 null입니다.")

    @field_validator("modified_at", "first_saved_at", "last_saved_at", "created_at")
    @classmethod
    def utc_timestamp(cls, value: str | None) -> str | None:
        return _utc(value)

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.modified_at is None) != (self.commit_oid is None):
            raise ValueError("a change time names its commit")
        if self.modified_state == "committed" and self.commit_oid is None:
            raise ValueError("a committed change names its commit")
        if self.modified_state == "unknown" and self.commit_oid is not None:
            raise ValueError("an unknown change has no commit")
        if (self.created_state == "committed") != (self.created_commit_oid is not None):
            raise ValueError("a committed creation names its commit")
        if self.created_state == "committed" and self.created_at is None:
            raise ValueError("a committed creation has its time")
        if self.created_state == "unknown" and self.created_at is not None:
            raise ValueError("an unknown creation has no time")
        return self


class RecentCoverage(StrictModel):
    partial: bool
    total: Annotated[int, Field(ge=0)]
    returned: Annotated[int, Field(ge=0)]
    omitted_reason: Literal["limit", "char_budget", "byte_budget"] | None = None
    history_complete: bool = Field(
        # i18n-ignore: schema field description, not a runtime message
        description="true면 첫 커밋까지 확인했습니다. false면 조회 범위보다 오래 바뀌지 않은 자료가 unknown입니다.")
    scanned_commits: Annotated[int, Field(ge=0)]
    period_complete: bool | None = Field(
        # i18n-ignore: schema field description, not a runtime message
        default=None, description="기간 조건이 있을 때 그 기간 전체를 조회한 이력이 덮는지입니다. false면 기간 앞부분의 "
                                  "커밋 변경을 못 봤을 수 있습니다. 기간 조건이 없으면 null입니다.")
    undated: Annotated[int, Field(ge=0)] = Field(
        # i18n-ignore: schema field description, not a runtime message
        default=0, description="기간 조건이 있을 때 변경 시각·세대를 알 수 없어 뺀 자료 수입니다(앱 밖 변경, 시각 기록 전 "
                               "저장). 0이 아니면 '그 기간에 바뀌지 않았다'고 단정하지 않습니다.")


class RecentChanges(StrictModel):
    generation: Annotated[int, Field(ge=0)]
    head: GitOid | None
    kind: RecentKind | None
    module: str | None
    # i18n-ignore: schema field description, not a runtime message
    since: str | None = Field(default=None, description="요청한 기간 시작(UTC, 이 시각 포함)입니다.")
    # i18n-ignore: schema field description, not a runtime message
    until: str | None = Field(default=None, description="요청한 기간 끝(UTC, 이 시각 제외)입니다.")
    since_generation: Annotated[int, Field(ge=0)] | None = Field(
        # i18n-ignore: schema field description, not a runtime message
        default=None, description="요청한 세대 기준입니다. 이 세대보다 뒤의 저장만 셉니다.")
    exclude_tags: list[str] = Field(default_factory=list)
    exclude_modules: list[str] = Field(default_factory=list)
    items: list[RecentResource]
    coverage: RecentCoverage

    @field_validator("since", "until")
    @classmethod
    def utc_period(cls, value: str | None) -> str | None:
        return _utc(value)

    @model_validator(mode="after")
    def counted(self) -> Self:
        coverage = self.coverage
        if coverage.returned != len(self.items) or coverage.returned > coverage.total:
            raise ValueError("recent coverage must count the returned entries")
        if coverage.partial != (coverage.returned < coverage.total) or (coverage.omitted_reason is None) == coverage.partial:
            raise ValueError("partial recent changes must name their omission")
        return self


RECENT_CHANGES_SCHEMAS = {"recent-changes": RecentChanges}


def parse_moment(value: str | None, name: str) -> datetime | None:
    """An ISO 8601 date-time with a UTC offset (``Z`` or ``+09:00``); a time without one is refused."""
    if value is None:
        return None
    if not isinstance(value, str) or not _MOMENT.fullmatch(value):
        raise ProjectError("resource_range", f"{name}은 시간대가 있는 ISO 8601 시각이어야 합니다(예: 2026-12-17T00:00:00+09:00).", 422)
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value).astimezone(UTC)
    except ValueError as error:
        raise ProjectError("resource_range", f"{name} 시각을 확인해 주세요.", 422) from error


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Period:
    """A change window: ``since`` ≤ time < ``until`` and generation > ``since_generation``."""

    since: datetime | None = None
    until: datetime | None = None
    since_generation: int | None = None

    @property
    def active(self) -> bool:
        return self.since is not None or self.until is not None or self.since_generation is not None

    def contains(self, moment: float | None, generation: int | None) -> bool | None:
        """Whether a change is inside; ``None`` when its time or generation is unknown."""
        if (self.since is not None or self.until is not None) and moment is None:
            return None
        if self.since_generation is not None and generation is None:
            return None
        if self.since is not None and moment is not None and moment < self.since.timestamp():
            return False
        if self.until is not None and moment is not None and moment >= self.until.timestamp():
            return False
        return not (self.since_generation is not None and generation is not None and generation <= self.since_generation)

    def before(self, moment: float | None, generation: int | None) -> bool:
        """Whether a change happened before the window starts (a known, earlier time or generation)."""
        if self.since is not None and (moment is None or moment >= self.since.timestamp()):
            return False
        if self.since_generation is not None and (generation is None or generation > self.since_generation):
            return False
        return self.since is not None or self.since_generation is not None


@dataclass(frozen=True)
class Touch:
    """One commit's change of one resource key; ``path`` is the file name at that commit."""

    epoch: int
    oid: str
    path: str
    change: TouchChange


@dataclass(frozen=True)
class _Scan:
    head: str
    touches: dict[str, list[Touch]]
    added: dict[str, Touch]
    generations: dict[str, int]
    commits: int
    complete: bool
    oldest_epoch: int | None = None
    min_generation: int | None = None

    def latest(self, key: str) -> Touch | None:
        found = self.touches.get(key)
        return found[0] if found else None


_EMPTY_SCAN = _Scan("", {}, {}, {}, 0, True)
_cache: OrderedDict[str, _Scan] = OrderedDict()
_cache_lock = threading.Lock()


def _key(path: str) -> str:
    """Every file of one sheet folds to its folder; other originals keep their path."""
    if path.startswith("sheets/"):
        parts = path.split("/")
        if len(parts) >= 3 and parts[1]:
            return f"sheets/{parts[1]}/"
    return path


def _resource_keys(resource: Resource) -> set[str]:
    keys = {_key(resource.path)}
    blob = resource.raw.get("blob") if resource.kind == "asset" else None
    if isinstance(blob, dict) and isinstance(blob.get("sha256"), str) and isinstance(blob.get("extension"), str):
        keys.add(f"assets/blobs/{blob['sha256'][:2]}/{blob['sha256']}.{blob['extension']}")
    return keys


@dataclass
class _Log:
    touches: dict[str, list[Touch]]
    added: dict[str, Touch]
    generations: dict[str, int]
    commits: int
    # What a path used before this range is called at its end; ``None``: another, replaced file.
    names: dict[str, str | None]
    oldest_epoch: int | None = None
    min_generation: int | None = None


@dataclass
class _Record:
    oid: str
    epoch: int
    generation: int | None
    changes: list[tuple[str, str, str, str]] = field(default_factory=list)


def _pure_moves(changes: list[tuple[str, str, str, str]]) -> dict[str, str]:
    """New path to old path for document files one commit moved without changing a byte."""
    removed: dict[str, list[str]] = {}
    added: dict[str, list[str]] = {}
    for status, before, after, path in changes:
        if path.startswith("docs/") and status in {"A", "D"}:
            (added if status == "A" else removed).setdefault(after if status == "A" else before, []).append(path)
    return {paths[0]: removed[blob][0] for blob, paths in added.items()
            if len(paths) == 1 and len(removed.get(blob, [])) == 1}


def _records(raw: bytes) -> list[_Record]:
    """Commits newest first, as ``git log`` lists them, with their raw file changes."""
    records: list[_Record] = []
    for record in raw.split(b"\x1e")[1:]:
        fields = record.split(b"\0")
        header = fields[0].decode("ascii", "replace").split("\x1f")
        if len(header) != 3 or not _OID.fullmatch(header[0]) or not header[1].isdigit():
            raise ProjectError("recent_git_failed", "Git 기록 형식을 확인하지 못했습니다. 원본은 보존됩니다.", 503)
        generations = [int(value) for value in header[2].strip().split(",") if value.strip().isdigit()]
        current = _Record(header[0], int(header[1]), max(generations) if generations else None)
        entries = [item.lstrip(b"\n") for item in fields[1:]]
        for meta, name in zip(entries[::2], entries[1::2], strict=False):
            parts = meta.decode("ascii", "replace").split(" ")
            if len(parts) != 5 or not parts[0].startswith(":") or not name:
                raise ProjectError("recent_git_failed", "Git 기록 형식을 확인하지 못했습니다. 원본은 보존됩니다.", 503)
            current.changes.append((parts[4][:1], parts[2], parts[3], name.decode("utf-8", "surrogateescape")))
        records.append(current)
    return records


def _id_candidates(record: _Record, pure: dict[str, str]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Added and removed document files (path, blob) a commit did not purely move."""
    sources = set(pure.values())
    added = [(path, after) for status, _, after, path in record.changes
             if status == "A" and path.startswith("docs/") and path.endswith(".md") and path not in pure]
    removed = [(path, before) for status, before, _, path in record.changes
               if status == "D" and path.startswith("docs/") and path.endswith(".md") and path not in sources]
    return (added, removed) if added and removed else ([], [])


def _document_ids(reader: HistoryGitReader, blobs: list[str]) -> dict[str, str]:
    """Fixed document IDs written in some blobs; unreadable or oversized blobs are left out."""
    wanted = list(dict.fromkeys(blob for blob in blobs if _OID.fullmatch(blob)))[:MAX_FOLLOW_BLOBS]
    if not wanted:
        return {}
    storage = reader.storage
    checked = storage._git("cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
                           data="".join(f"{blob}\n" for blob in wanted).encode())
    small = [line.split(" ")[0] for line in checked.decode("ascii", "replace").splitlines()
             if line.count(" ") == 2 and line.split(" ")[1] == "blob"
             and line.split(" ")[2].isdigit() and int(line.split(" ")[2]) <= MAX_FOLLOW_BLOB_BYTES]
    if not small:
        return {}
    output = storage._git("cat-file", "--batch", data="".join(f"{blob}\n" for blob in small).encode())
    found: dict[str, str] = {}
    offset = 0
    for blob in small:
        end = output.index(b"\n", offset)
        header = output[offset:end].decode("ascii", "replace").split(" ")
        size = int(header[2])
        content = output[end + 1:end + 1 + size]
        offset = end + 1 + size + 1
        document_id = source_document_id(content)
        if document_id is not None:
            found[blob] = document_id
    return found


def _parse(raw: bytes, reader: HistoryGitReader | None = None) -> _Log:
    """Newest first: an older path is followed under its newer name.

    A pure move (same bytes) is not a change. A document moved and edited in one commit is a
    change of its new path and is followed by the fixed ID in both blobs (``reader`` reads them)."""
    records = _records(raw)
    pures = [_pure_moves(record.changes) for record in records]
    candidates = [_id_candidates(record, pure) for record, pure in zip(records, pures, strict=True)]
    ids: dict[str, str] = {}
    if reader is not None:
        blobs = [blob for added, removed in candidates for _, blob in (*added, *removed)]
        if blobs:
            try:
                ids = _document_ids(reader, blobs)
            except (ProjectError, ValueError, IndexError):
                ids = {}
    log = _Log({}, {}, {}, 0, {})
    names = log.names
    for record, pure, (added_files, removed_files) in zip(records, pures, candidates, strict=True):
        log.commits += 1
        log.oldest_epoch = record.epoch
        if record.generation is not None:
            log.generations[record.oid] = record.generation
            log.min_generation = record.generation if log.min_generation is None else min(log.min_generation, record.generation)
        edited: dict[str, str] = {}
        if added_files:
            by_id: dict[str, tuple[list[str], list[str]]] = {}
            for path, blob in added_files:
                if blob in ids:
                    by_id.setdefault(ids[blob], ([], []))[0].append(path)
            for path, blob in removed_files:
                if blob in ids:
                    by_id.setdefault(ids[blob], ([], []))[1].append(path)
            edited = {new[0]: old[0] for new, old in by_id.values() if len(new) == 1 and len(old) == 1}
        moves = {**pure, **edited}
        sources = set(moves.values())
        changed: dict[str, tuple[str, TouchChange]] = {}
        for status, _, _, path in record.changes:
            if path in pure or path in sources:
                continue
            key = _key(path)
            current = names.get(key, key)
            if current is None:
                continue
            change: TouchChange = ("moved" if path in edited else "added" if status == "A"
                                   else "deleted" if status == "D" else "modified")
            if key.startswith("sheets/") and not path.endswith("/schema.json"):
                changed.setdefault(current, (path, "modified"))
                continue
            changed[current] = (path, change)
        for current, (path, change) in changed.items():
            touch = Touch(record.epoch, record.oid, path, change)
            log.touches.setdefault(current, []).append(touch)
            if change == "added":
                log.added[current] = touch  # newest first: the oldest addition stays
        followed = {old: names.get(new, new) for new, old in moves.items()}
        names.update(dict.fromkeys(moves))
        names.update(followed)
    return log


def _log(reader: HistoryGitReader, head: str, stop: str | None, count: int) -> tuple[_Log, bool]:
    args = ["log", "-z", "--no-renames", "--raw", "--no-abbrev",
            "--format=%x1e%H%x1f%ct%x1f%(trailers:key=ParkD-Generation,valueonly,separator=%x2C)",
            f"--max-count={count + 1}", head]
    if stop is not None:
        args.append("^" + stop)
    raw, _ = reader._git(*args, "--", *_PATHSPEC, limit=MAX_LOG_BYTES)
    if raw.count(b"\x1e") <= count:
        return _parse(raw, reader), True
    # The extra commit only proves that older history exists; drop it.
    cut = raw.split(b"\x1e")
    return _parse(b"\x1e".join(cut[:-1]), reader), False


def _fresh(reader: HistoryGitReader, head: str) -> _Scan:
    try:
        log, complete = _log(reader, head, None, MAX_SCAN_COMMITS)
    except ProjectError as error:
        if error.code != "history_budget":
            raise
        # A history of very large commits: keep a shorter window instead of failing the list.
        reader = HistoryGitReader(reader.storage)
        log, complete = _log(reader, head, None, FALLBACK_SCAN_COMMITS)
    return _Scan(head, log.touches, log.added, log.generations, log.commits, complete,
                 log.oldest_epoch, log.min_generation)


def _extend(cached: _Scan, log: _Log, head: str) -> _Scan:
    """The cached scan of an ancestor HEAD followed by the newer commits up to ``head``."""
    touches = {key: list(values) for key, values in log.touches.items()}
    added = dict(log.added)
    for key, values in cached.touches.items():
        current = log.names.get(key, key)
        if current is not None:
            touches.setdefault(current, []).extend(values)
    for key, touch in cached.added.items():
        current = log.names.get(key, key)
        if current is not None:
            added[current] = touch  # the older addition stays
    generations = {**cached.generations, **log.generations}
    known = [value for value in (cached.min_generation, log.min_generation) if value is not None]
    return _Scan(head, touches, added, generations, cached.commits + log.commits, cached.complete,
                 cached.oldest_epoch if cached.commits else log.oldest_epoch, min(known) if known else None)


def _scan(engine: MutationEngine, head: str) -> _Scan:
    repo = str(engine.storage.repo)
    with _cache_lock:
        cached = _cache.get(repo)
    if cached is not None and cached.head == head:
        return cached
    reader = HistoryGitReader(engine.storage)
    scan: _Scan | None = None
    if cached is not None:
        _, status = reader._git("merge-base", "--is-ancestor", cached.head, head, limit=4096, allowed=(0, 1))
        if status == 0:
            log, complete = _log(reader, head, cached.head, MAX_SCAN_COMMITS)
            if complete:
                scan = _extend(cached, log, head)
    if scan is None:
        scan = _fresh(reader, head)
    with _cache_lock:
        _cache[repo] = scan
        _cache.move_to_end(repo)
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)
    return scan


def _timestamp(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _saved_epoch(value: str | None) -> float | None:
    return None if value is None else datetime.fromisoformat(value[:-1] + "+00:00").timestamp()


@dataclass(frozen=True)
class ResourceFacts:
    """What one observation knows about one resource's changes (shared with its history, ADR 0130)."""

    keys: frozenset[str]
    touches: list[Touch]
    pending: list[PendingOperation]
    created: Touch | None
    created_state: CreatedState
    created_at: str | None


@dataclass(frozen=True)
class Observed:
    """One read observation of the queue, HEAD and the scanned history."""

    head: str | None
    generation: int
    scan: _Scan
    pending: list[PendingOperation]
    pending_keys: frozenset[str]
    external_keys: frozenset[str]
    moved_from: dict[str, str]  # document ID -> HEAD path the queue removed (a pending rename)


def observe(engine: MutationEngine, observation: ReadObservation) -> Observed:
    storage = engine.storage
    head, pending_paths, external = storage.observation_changes(observation)
    operations = storage.observation_pending(observation)
    scan = _scan(engine, head) if head is not None else _EMPTY_SCAN
    final: dict[str, bool] = {}
    for operation in operations:
        for path, value in operation.files.items():
            if path.startswith("docs/") and path.endswith(".md"):
                final[path] = value is None
    removed = sorted(path for path, gone in final.items() if gone)
    moved_from: dict[str, str] = {}
    if removed and head is not None:
        for path, source in storage.document_sources(head, removed).items():
            document_id = source_document_id(source)
            if document_id is not None:
                moved_from.setdefault(document_id, path)
    return Observed(head, observation.generation, scan, operations, frozenset(_key(path) for path in pending_paths),
                    frozenset(_key(path) for path in external), moved_from)


def resource_facts(engine: MutationEngine, observed: Observed, resource: Resource,
                   head_paths: set[str] | None = None) -> ResourceFacts:
    """Commits and queued saves of one resource; ``head_paths`` caches which primary files HEAD has."""
    keys = set(_resource_keys(resource))
    primary = {_key(resource.path)}
    old = observed.moved_from.get(resource.id) if resource.kind == "doc" else None
    if old is not None and old != resource.path:
        keys.add(old)
        primary.add(old)
    seen: set[str] = set()
    touches: list[Touch] = []
    for key in keys:
        for touch in observed.scan.touches.get(key, ()):
            if touch.oid not in seen:
                seen.add(touch.oid)
                touches.append(touch)
    touches.sort(key=lambda touch: touch.epoch, reverse=True)
    pending = [operation for operation in observed.pending if any(_key(path) in keys for path in operation.files)]
    created = min((observed.scan.added[key] for key in primary if key in observed.scan.added),
                  key=lambda touch: touch.epoch, default=None)
    state: CreatedState = "unknown"
    created_at: str | None = None
    if created is not None:
        state, created_at = "committed", _timestamp(created.epoch)
    elif observed.head is not None or observed.pending:
        paths = {resource.path} | ({old} if old is not None else set())
        if head_paths is None:
            head_paths = engine.storage._head_paths(observed.head, sorted(paths)) if observed.head is not None else set()
        if not paths & head_paths:
            adding = [operation for operation in pending if any(path in operation.files for path in paths)]
            if adding:
                state = "pending"
                created_at = saved_facts(adding[:1])["first_saved_at"]
    return ResourceFacts(frozenset(keys), touches, pending, created, state, created_at)


def _changed_blocks(base: bytes | None, end: bytes | None) -> tuple[list[str], list[str], bool | None]:
    old = parse_document(base, allow_tables=True) if base is not None else None
    new = parse_document(end, allow_tables=True) if end is not None else None
    old_blocks = {block.id: block for block in (old.blocks if old else ()) if block.id is not None}
    new_blocks = {block.id: block for block in (new.blocks if new else ()) if block.id is not None}
    changed = [block_id for block_id, block in new_blocks.items()
               if block_id not in old_blocks or (old_blocks[block_id].body, old_blocks[block_id].attrs) != (block.body, block.attrs)]
    removed = [block_id for block_id in old_blocks if block_id not in new_blocks]
    metadata = None if old is None or new is None else old.metadata != new.metadata
    return changed, removed, metadata


def period_changes(engine: MutationEngine, observed: Observed, resource: Resource, facts: ResourceFacts,
                   period: Period, current: bytes | None) -> PeriodBlockChanges:
    """Blocks of a document that differ between the last version before the period and its end.

    Versions are commits (commit time, receipt generation) followed by the queued saves
    (save time, generation): a queued save of a path is always newer than the commits of it."""
    unknown = PeriodBlockChanges(state="unknown", base=None, base_commit_oid=None, changed_block_ids=[],
                                 removed_block_ids=[], metadata_changed=None, truncated=False)
    events: list[tuple[float | None, int | None, Touch | None, PendingOperation | None, str]] = [
        (touch.epoch, observed.scan.generations.get(touch.oid), touch, None, touch.path)
        for touch in reversed(facts.touches)]
    for operation in facts.pending:
        path = next((path for path in operation.files if _key(path) in facts.keys and path.endswith(".md")), None)
        if path is not None:
            events.append((_saved_epoch(operation.saved_at), operation.generation, None, operation, path))
    base_event = None
    for event in events:
        if period.before(event[0], event[1]):
            base_event = event
    end_source = current
    if period.until is not None:
        cutoff = period.until.timestamp()
        ending = [event for event in events if event[0] is not None and event[0] < cutoff]
        if not ending:
            return unknown
        end_event = ending[-1]
        try:
            end_source = _event_source(engine, end_event)
        except (ProjectError, ValueError):
            return unknown
    try:
        if base_event is not None:
            base_source = _event_source(engine, base_event)
            kind: Literal["commit", "saved", "empty"] = "commit" if base_event[2] is not None else "saved"
            oid = base_event[2].oid if base_event[2] is not None else None
        elif facts.created_state != "unknown" or observed.scan.complete:
            base_source, kind, oid = None, "empty", None
        else:
            return unknown
        changed, removed, metadata = _changed_blocks(base_source, end_source)
    except (ProjectError, ValueError, UnicodeError):
        return unknown
    truncated = len(changed) > MAX_PERIOD_BLOCK_IDS or len(removed) > MAX_PERIOD_BLOCK_IDS
    return PeriodBlockChanges(state="compared", base=kind, base_commit_oid=oid,
                              changed_block_ids=changed[:MAX_PERIOD_BLOCK_IDS],
                              removed_block_ids=removed[:MAX_PERIOD_BLOCK_IDS], metadata_changed=metadata,
                              truncated=truncated)


def _event_source(engine: MutationEngine,
                  event: tuple[float | None, int | None, Touch | None, PendingOperation | None, str]) -> bytes | None:
    _, _, touch, operation, path = event
    if operation is not None:
        return operation.source(path)
    assert touch is not None
    if touch.change == "deleted":
        return None
    return engine.storage.document_sources(touch.oid, [path]).get(path)


def _in_period(observed: Observed, facts: ResourceFacts, period: Period) -> bool | None:
    """Whether the resource changed inside the period; ``None`` when only undated changes could say."""
    undated = False
    for touch in facts.touches:
        # A commit without app receipts (made outside the app) has no generation.
        inside = period.contains(touch.epoch, observed.scan.generations.get(touch.oid))
        if inside:
            return True
        undated = undated or inside is None
    for operation in facts.pending:
        inside = period.contains(_saved_epoch(operation.saved_at), operation.generation)
        if inside:
            return True
        undated = undated or inside is None
    if facts.keys & observed.external_keys:
        undated = True
    return None if undated else False


def _period_complete(scan: _Scan, period: Period) -> bool | None:
    if not period.active:
        return None
    if scan.complete:
        return True
    complete = True
    if period.since is None and period.since_generation is None:
        return False
    if period.since is not None:
        complete = scan.oldest_epoch is not None and scan.oldest_epoch < period.since.timestamp()
    if period.since_generation is not None:
        complete = complete and scan.min_generation is not None and scan.min_generation <= period.since_generation
    return complete


def _strings(values: list[str] | None, name: str) -> list[str]:
    values = list(values or [])
    if len(values) > MAX_EXCLUDES or any(not isinstance(value, str) or not 1 <= len(value) <= 100 for value in values):
        raise ProjectError("resource_range", f"{name} 값을 확인해 주세요.", 422)
    return list(dict.fromkeys(values))


def build_recent_changes(engine: MutationEngine, *, kind: RecentKind | None = None, module: str | None = None,
                         limit: int = DEFAULT_RECENT_LIMIT, period: Period | None = None,
                         exclude_tags: list[str] | None = None,
                         exclude_modules: list[str] | None = None) -> RecentChanges:
    """Current documents, sheets and media of one read observation, newest change first.

    A ``period`` keeps resources changed inside it: commits by commit time and receipt
    generation, queued saves by save time and generation (ADR 0130)."""
    if type(limit) is not int or not 1 <= limit <= MAX_RECENT_LIMIT or kind not in {None, *RECENT_KINDS}:
        raise ProjectError("resource_range", "자료 조회 범위가 올바르지 않습니다.", 422)
    period = period or Period()
    if (period.since is not None and period.until is not None and period.since >= period.until) or (
            period.since_generation is not None and (type(period.since_generation) is not int or period.since_generation < 0)):
        raise ProjectError("resource_range", "기간의 시작이 끝보다 앞서야 합니다.", 422)
    tags = _strings(exclude_tags, "exclude_tags")
    modules = _strings(exclude_modules, "exclude_modules")
    undated = 0
    with engine.storage.read_observation() as observation:
        index = engine._index()
        observed = observe(engine, observation)
        selected = [resource for resource in index.resources.values()
                    if resource.kind in RECENT_KINDS and (kind is None or resource.kind == kind)
                    and (module is None or resource.raw.get("module") == module)
                    and resource.raw.get("module") not in modules
                    and not set(resource.raw.get("tags", []) or []) & set(tags)]
        # One Git call tells which primary files HEAD has, for resources without a found addition.
        missing = sorted({resource.path for resource in selected if _key(resource.path) not in observed.scan.added}
                         | set(observed.moved_from.values()))
        head_paths = (engine.storage._head_paths(observed.head, missing)
                      if missing and observed.head is not None else set())
        found: list[tuple[RecentResource, Resource, ResourceFacts]] = []
        for resource in selected:
            facts = resource_facts(engine, observed, resource, head_paths)
            if period.active:
                inside = _in_period(observed, facts, period)
                if inside is None:
                    undated += 1
                if not inside:
                    continue
            latest = facts.touches[0] if facts.touches else None
            state: RecentState = ("external" if facts.keys & observed.external_keys
                                  else "pending" if facts.keys & observed.pending_keys
                                  else "committed" if latest is not None else "unknown")
            raw = resource.raw
            saves = saved_facts(facts.pending) if facts.pending else {"first_saved_at": None, "last_saved_at": None}
            found.append((RecentResource(
                id=resource.id, kind=resource.kind,  # type: ignore[arg-type]
                title=str(raw.get("title", "")), module=str(raw.get("module", "")), status=raw["status"],
                tags=list(raw.get("tags", [])), digest=resource.digest,
                modified_at=_timestamp(latest.epoch) if latest is not None else None,
                commit_oid=latest.oid if latest is not None else None, modified_state=state,
                first_saved_at=saves["first_saved_at"], last_saved_at=saves["last_saved_at"],
                created_at=facts.created_at, created_state=facts.created_state,
                created_commit_oid=facts.created.oid if facts.created is not None else None,
            ), resource, facts))
        order = {item.id: (_STATE_RANK[item.modified_state], -(_epoch(item.last_saved_at or item.modified_at)
                                                                if item.modified_state == "pending" else _epoch(item.modified_at)),
                           item.title, item.id) for item, _, _ in found}
        found.sort(key=lambda entry: order[entry[0].id])
        total = len(found)
        shown = found[:limit]
        items: list[RecentResource] = []
        for item, resource, facts in shown:
            if period.active and resource.kind == "doc":
                current = engine.storage.read_file(resource.path) if period.until is None else None
                item = item.model_copy(update={"period_changes": period_changes(
                    engine, observed, resource, facts, period, current)})
            items.append(item)
        if not index.is_current():
            raise ProjectError("stale_digest", "최근 변경 조회 중 원본이 변경되었습니다. 다시 시도해 주세요.", 412)
    scan = observed.scan
    return RecentChanges(
        generation=observed.generation, head=observed.head, kind=kind, module=module,
        since=_iso(period.since) if period.since is not None else None,
        until=_iso(period.until) if period.until is not None else None,
        since_generation=period.since_generation, exclude_tags=tags, exclude_modules=modules, items=items,
        coverage=RecentCoverage(partial=len(items) < total, total=total, returned=len(items),
                                omitted_reason="limit" if len(items) < total else None,
                                history_complete=scan.complete, scanned_commits=scan.commits,
                                period_complete=_period_complete(scan, period), undated=undated),
    )


def _epoch(value: str | None) -> int:
    return 0 if value is None else int(datetime.fromisoformat(value[:-1] + "+00:00").timestamp())


def bounded_recent(result: RecentChanges, fits: Callable[[RecentChanges], bool | str]) -> RecentChanges:
    """Shrink to a size limit, keeping the newest entries first."""
    verdict = fits(result)
    shown = len(result.items)
    current = result
    while verdict is not True and shown:
        shown = max(0, min(shown - 1, shown * 9 // 10))
        reason: Literal["char_budget", "byte_budget"] = "byte_budget" if verdict == "byte_budget" else "char_budget"
        current = result.model_copy(update={
            "items": result.items[:shown],
            "coverage": result.coverage.model_copy(update={
                "partial": True, "returned": shown, "omitted_reason": reason}),
        })
        verdict = fits(current)
    return current
