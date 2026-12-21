"""Durable logical file transactions and an ordered exact-snapshot Git queue.

The state file is recovery state, never a second version history. Completed
snapshots are removed and duplicate requests are recovered from Git trailers.
All original-file reads share the same cross-process lock as publication.
Saved operations stay queued until the user commits selected files
(``commit_selected``, ADR 0111). Nothing commits on a caller's behalf: there is
no internal flush or checkpoint commit.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal

from gdp.blob_files import CHUNK_SIZE, FileSnapshot, hash_stream, regular_file
from gdp.git_snapshot import (
    GitAuthor,
    SnapshotConflictError,
    SnapshotError,
    SnapshotGit,
    UnsupportedSnapshotError,
    lfs_executable,
)
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.project_restore_binding import VerifiedProofIdentity
from gdp.external_edit import is_external_edit_connection

_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_JOURNAL_LIMIT = 64 * 1024 * 1024
#: Receipt trailer names of one saved operation, in their fixed commit order.
TRAILER_NAMES = ("Operation-ID", "Request-ID", "ParkD-Idempotency-Key", "ParkD-Fingerprint", "ParkD-Generation",
                 "ParkD-Contributor", "ParkD-Saved-At")
#: Lines a user commit message must not contain: they would be read as receipt evidence.
_RESERVED_LINE = re.compile(r"(?:Operation-ID|Request-ID|Actor|Resource-IDs|ParkD-[A-Za-z-]+):(?: |\Z)")
MAX_COMMIT_MESSAGE = 2000
MAX_COMMIT_RECEIPTS = 16
#: When the app accepted a save: UTC ISO 8601 with microseconds (ADR 0130).
_SAVED_AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z\Z")
#: ``initial_dirty`` was computed (or re-checked) with the rule that compares unmanaged files too (ADR 0130).
INITIAL_DIRTY_RULE = 2


def saved_now() -> str:
    """The save time written into a new queued operation (UTC, microseconds)."""
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def valid_saved_at(value: object) -> str:
    """A queued operation's save time, or ``ValueError``."""
    if not isinstance(value, str) or not _SAVED_AT.fullmatch(value):
        raise ValueError("Invalid save time")
    datetime.fromisoformat(value[:-1] + "+00:00")
    return value


def operation_trailers(entry: Mapping[str, Any]) -> str:
    """Receipt lines of one queued operation, including its optional contributor and save time."""
    contributor = entry.get("contributor")
    extra = "" if "contributor" not in entry else "ParkD-Contributor: " + (
        base64.urlsafe_b64encode(contributor.encode("utf-8")).decode("ascii") if contributor else "unknown") + "\n"
    if "saved_at" in entry:
        extra += f"ParkD-Saved-At: {entry['saved_at']}\n"
    return (f"Operation-ID: {entry['operation_id']}\n"
            f"Request-ID: {entry['request_id']}\n"
            f"ParkD-Idempotency-Key: {entry['key']}\n"
            f"ParkD-Fingerprint: {entry['fingerprint']}\n"
            f"ParkD-Generation: {entry['generation']}\n" + extra)


def trailer_groups(message: str) -> list[dict[str, str]]:
    """Receipt groups of a commit's final paragraph, in order (ADR 0111).

    A single-operation commit has one group. A commit of selected
    files repeats the receipt lines once per included operation in queue order. A
    new group starts at an ``Operation-ID`` line after a complete group. Earlier
    paragraphs (for example a mutation summary that quotes its own IDs) are not
    receipt authority. A name repeated with a different value inside one group
    is ambiguous evidence.
    """
    lines: list[str] = []
    for line in reversed(message.rstrip("\r\n").splitlines()):
        if not line.strip():
            break
        lines.append(line)
    groups: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in reversed(lines):
        name, separator, value = line.partition(": ")
        if not separator or name not in TRAILER_NAMES:
            continue
        if current is None or (name == "Operation-ID" and "ParkD-Generation" in current):
            current = {}
            groups.append(current)
        if name in current and current[name] != value:
            raise ProjectError("recovery_required", "Git 요청 영수증이 모호합니다. 원본은 보존됩니다.", 409)
        current[name] = value
    return groups


#: Paragraph a commit made through the planning MCP carries before its receipt lines (ADR 0121).
#: ``ParkD-*`` lines are reserved, so a user or agent message cannot forge it, the log hides it
#: and ``trailer_groups`` (final paragraph only) never reads it as receipt evidence.
COMMIT_VIA_LINE = "ParkD-Commit-Via: "
COMMIT_CLIENT_LINE = "ParkD-Commit-Client: "
COMMIT_REQUESTER_LINE = "ParkD-Commit-Requester: "


def commit_via_paragraph(via: Literal["mcp"], client_name: str = "", requester: str = "") -> str:
    """The app-written paragraph naming how a commit was requested (no trailing newline)."""
    if via != "mcp":
        raise ValueError("unsupported commit route")
    lines = [COMMIT_VIA_LINE + via]
    if client_name.strip():
        lines.append(COMMIT_CLIENT_LINE + base64.urlsafe_b64encode(client_name.strip().encode("utf-8")).decode("ascii"))
    if requester.strip():
        lines.append(COMMIT_REQUESTER_LINE + base64.urlsafe_b64encode(requester.strip().encode("utf-8")).decode("ascii"))
    return "\n".join(lines)


def commit_via(message: str) -> Literal["mcp"] | None:
    """The route an app-written via paragraph names; ``None`` for a web or older commit."""
    for paragraph in message.replace("\r\n", "\n").split("\n\n"):
        first = paragraph.strip("\n").split("\n", 1)[0]
        if first == COMMIT_VIA_LINE + "mcp":
            return "mcp"
    return None


def is_receipt_line(line: str) -> bool:
    """True for an app receipt line (operation/request IDs, ParkD-* trailers)."""
    return bool(_RESERVED_LINE.match(line.strip()))


def expected_trailers(entry: Mapping[str, Any]) -> dict[str, str]:
    result = {"Operation-ID": entry["operation_id"], "Request-ID": entry["request_id"],
            "ParkD-Idempotency-Key": entry["key"], "ParkD-Fingerprint": entry["fingerprint"],
            "ParkD-Generation": str(entry["generation"])}
    if "contributor" in entry:
        contributor = entry["contributor"]
        result["ParkD-Contributor"] = base64.urlsafe_b64encode(contributor.encode("utf-8")).decode("ascii") if contributor else "unknown"
    if "saved_at" in entry:
        result["ParkD-Saved-At"] = entry["saved_at"]
    return result


@dataclass(frozen=True)
class PendingOperation:
    """What one queued save tells about itself (ADR 0130): never its file contents."""

    operation_id: str
    generation: int
    saved_at: str | None
    contributor: str | None
    contributor_known: bool
    saved: bool
    files: Mapping[str, Any]

    def source(self, path: str) -> bytes | None:
        """The saved text of one file of this operation; ``None`` for a deletion or a media snapshot."""
        value = self.files.get(path)
        return base64.b64decode(value) if isinstance(value, str) else None


def pending_operation(entry: Mapping[str, Any]) -> PendingOperation:
    contributor = entry.get("contributor")
    return PendingOperation(
        operation_id=entry["operation_id"], generation=entry["generation"],
        saved_at=entry.get("saved_at"), contributor=contributor if isinstance(contributor, str) else None,
        contributor_known=isinstance(contributor, str), saved=entry["saved"], files=entry["files"])


def saved_facts(operations: list[PendingOperation]) -> dict[str, Any]:
    """First/last save time and editors of some queued operations, never guessed (ADR 0130)."""
    times = sorted(operation.saved_at for operation in operations if operation.saved_at is not None)
    names = list(dict.fromkeys(operation.contributor for operation in operations if operation.contributor is not None))
    return {"first_saved_at": times[0] if times else None, "last_saved_at": times[-1] if times else None,
            "saved_at_unknown": len(times) < len(operations),
            "contributors": names, "contributors_unknown": any(not operation.contributor_known for operation in operations)}


def commit_message(message: str) -> str:
    """Validate and normalize a user commit message (no receipt-like lines)."""
    if not isinstance(message, str):
        raise ProjectError("invalid_commit_message", "커밋 메시지를 입력해 주세요.", 422)
    text = message.replace("\r\n", "\n").strip()
    if not text:
        raise ProjectError("invalid_commit_message", "커밋 메시지를 입력해 주세요.", 422)
    if len(text) > MAX_COMMIT_MESSAGE:
        raise ProjectError("invalid_commit_message", f"커밋 메시지는 {MAX_COMMIT_MESSAGE}자 이하로 입력해 주세요.", 422)
    if any(ord(char) < 32 and char not in "\n\t" for char in text) or "\x7f" in text:
        raise ProjectError("invalid_commit_message", "커밋 메시지에 제어 문자를 넣을 수 없습니다.", 422)
    if any(is_receipt_line(line) for line in text.split("\n")):
        raise ProjectError("invalid_commit_message", "커밋 메시지에 앱 기록용 줄(Operation-ID 등)을 넣을 수 없습니다.", 422)
    return text


def digest(value: bytes | FileSnapshot | None) -> str | None:
    if isinstance(value, FileSnapshot):
        return value.sha256
    return hashlib.sha256(value).hexdigest() if value is not None else None


def _fsync_directory(path: Path) -> None:
    if os.name != "nt":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _regular(info: os.stat_result, *, private: bool = False) -> None:
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & 0x400):
        raise ProjectError("invalid_file", "연결·특수 파일 대신 일반 원본 파일만 사용할 수 있습니다.")
    if private and os.name != "nt" and (
        info.st_mode & 0o077 or info.st_uid != os.geteuid()
    ):
        raise ProjectError("state_permissions", "복구 상태 파일의 접근 권한을 확인해 주세요.", 503)


class _ProjectLock:
    def __init__(self) -> None:
        self.mutex = threading.RLock()
        self.local = threading.local()

    @contextmanager
    def acquire(self, path: Path) -> Iterator[None]:
        with self.mutex:
            depth = getattr(self.local, "depth", 0)
            descriptor: int | None = None
            if depth == 0:
                safe_path(path)
                descriptor = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                                     | getattr(os, "O_NONBLOCK", 0), 0o600)
                try:
                    _regular(os.fstat(descriptor), private=True)
                except BaseException:
                    os.close(descriptor)
                    raise
                if os.name == "nt":
                    import msvcrt

                    if os.fstat(descriptor).st_size == 0:
                        os.write(descriptor, b"\0")
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX)
            self.local.depth = depth + 1
            try:
                yield
            finally:
                self.local.depth = depth
                if descriptor is not None:
                    if os.name == "nt":
                        import msvcrt

                        os.lseek(descriptor, 0, os.SEEK_SET)
                        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(descriptor, fcntl.LOCK_UN)
                    os.close(descriptor)


_LOCKS: dict[str, _ProjectLock] = {}
_LOCKS_GUARD = threading.Lock()


@dataclass(frozen=True, slots=True, eq=False)
class ReadObservation:
    """Opaque, thread-bound access to one active recovered read scope."""

    _storage: WorkspaceStorage
    _thread_id: int
    _state: dict[str, Any]
    _git: dict[str, str | None]
    _external: tuple[str, ...]

    @property
    def generation(self) -> int:
        self._storage._require_observation(self)
        return int(self._state["generation"])


class WorkspaceStorage:
    @staticmethod
    def _contributor_name(value: object) -> str:
        if (not isinstance(value, str) or not value.strip() or value != value.strip()
                or len(value) > 120 or any(ord(char) < 32 or ord(char) == 127 for char in value)):
            raise ValueError("Invalid contributor name")
        return value

    def local_contributor(self) -> str | None:
        with self.locked():
            if not self._journal.exists():
                return None
            value = self._load().get("local_contributor")
            return self._contributor_name(value) if value is not None else None

    def set_local_contributor(self, name: str, *, authorize: Callable[[], None] | None = None) -> str:
        try:
            name = self._contributor_name(name.strip())
        except (AttributeError, ValueError) as error:
            raise ProjectError("invalid_contributor", "수정자 이름을 1~80자로 입력해 주세요.", 422) from error
        self._require_writable()
        with self.locked():
            if authorize is not None:
                authorize()
            self._require_writable()
            state = self._load()
            state["local_contributor"] = name
            self._write_state(state)
        return name

    def __init__(self, repo: Path, state: Path, *, author: GitAuthor | None = None,
                 proof_identity: VerifiedProofIdentity | None = None) -> None:
        self.repo = safe_path(repo.absolute()).resolve(strict=True)
        self.state = safe_path(state.absolute())
        if self.state.is_relative_to(self.repo):
            raise ProjectError("invalid_state", "복구 상태는 원본 Git 저장소 밖에 보관해야 합니다.")
        self.snapshots = SnapshotGit(self.repo, author=author)
        self._journal = self.state / "storage.json"
        with _LOCKS_GUARD:
            self._lock = _LOCKS.setdefault(str(self.state), _ProjectLock())
        self._noop: dict[str, dict[str, Any]] = {}
        self._read_context = threading.local()
        if proof_identity is not None and (
            proof_identity.physical_repo != str(self.repo) or proof_identity.physical_state != str(self.state)
        ):
            raise ProjectError("restore_binding_invalid", "복원 증거의 현재 경로 연결을 확인해 주세요.", 409)
        self.proof_identity = proof_identity
        self._clean_memo: tuple[tuple[str, tuple[str, ...]], frozenset[str]] | None = None
        if proof_identity is not None:
            self._noop = {str(entry["key"]): dict(entry) for entry in proof_identity.noop_receipts}

    @property
    def proof_repo(self) -> str:
        return self.proof_identity.logical_repo if self.proof_identity else str(self.repo)

    @property
    def proof_state(self) -> str:
        return self.proof_identity.logical_state if self.proof_identity else str(self.state)

    @property
    def restore_stopped(self) -> bool:
        return self.proof_identity is not None and self.proof_identity.stopped

    def require_restore_active(self) -> None:
        if self.restore_stopped:
            raise ProjectError("restored_project_stopped", "복원 결과를 확인하고 ‘작업 시작’을 선택해 주세요. 이전 실행과 저장 대기는 중지돼 있습니다.", 409)

    @contextmanager
    def locked(self) -> Iterator[None]:
        private_directory(self.state)
        with self._lock.acquire(self.state / "storage.lock"):
            yield

    @contextmanager
    def _read_locked(self) -> Iterator[None]:
        readonly = getattr(self._read_context, "readonly", False) and getattr(self._read_context, "depth", 0) > 0
        if not readonly:
            with self.locked():
                yield
        else:
            # Cold observation must not initialize state or a kernel-lock file.
            # The enclosing read scope verifies journal/index/source identities.
            with self._lock.mutex:
                yield

    def _path(self, relative: str) -> Path:
        try:
            self.snapshots._validate_path(relative)
        except (AttributeError, TypeError, ValueError) as error:
            raise ProjectError("invalid_path", "허용된 프로젝트 원본 경로만 사용할 수 있습니다.") from error
        return safe_path(self.repo / relative)

    def _read(self, relative: str) -> bytes | None:
        path = self._path(relative)
        try:
            with self._parent(relative) as parent:
                descriptor = os.open(path.name if parent is not None else path,
                                     os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                     | getattr(os, "O_NONBLOCK", 0), dir_fd=parent)
                try:
                    info = os.fstat(descriptor)
                    _regular(info)
                    with os.fdopen(descriptor, "rb", closefd=False) as handle:
                        cap = getattr(self._read_context, "document_limit", None)
                        if cap is not None and relative.startswith("docs/") and relative.endswith(".md"):
                            if info.st_size > cap:
                                raise ProjectError("history_budget", "현재 문서 원문의 조회 크기 한도를 넘었습니다.", 413)
                            budget = getattr(self._read_context, "read_budget", None)
                            if budget is not None:
                                budget(info.st_size)
                            content = handle.read(cap + 1)
                            if len(content) > cap:
                                raise ProjectError("history_budget", "현재 문서 원문의 조회 크기 한도를 넘었습니다.", 413)
                            if budget is not None:
                                budget(0)
                                self._unchanged_read(relative, descriptor, parent, info)
                                if len(content) != info.st_size:
                                    raise ProjectError("revision_conflict", "읽는 중 현재 원문 크기가 바뀌었습니다.", 412)
                            return content
                        budget = getattr(self._read_context, "read_budget", None)
                        if budget is not None:
                            budget(info.st_size)
                            content = handle.read(info.st_size + 1)
                            budget(0)
                            self._unchanged_read(relative, descriptor, parent, info)
                            if len(content) != info.st_size:
                                raise ProjectError("revision_conflict", "읽는 중 현재 원문 크기가 바뀌었습니다.", 412)
                            return content
                        return handle.read()
                finally:
                    os.close(descriptor)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise ProjectError("invalid_file", "원본 파일 경로와 접근 권한을 확인해 주세요.") from error

    def _file_digest(self, relative: str) -> str | None:
        path = self._path(relative)
        try:
            with self._parent(relative) as parent:
                descriptor = os.open(path.name if parent is not None else path,
                                     os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                     | getattr(os, "O_NONBLOCK", 0), dir_fd=parent)
                try:
                    info = os.fstat(descriptor)
                    _regular(info)
                    budget = getattr(self._read_context, "read_budget", None)
                    if budget is not None:
                        budget(info.st_size)
                    with os.fdopen(descriptor, "rb", closefd=False) as handle:
                        if budget is None:
                            value = hash_stream(handle)[0]
                        else:
                            hasher = hashlib.sha256()
                            count = 0
                            while True:
                                budget(0)
                                chunk = handle.read(min(CHUNK_SIZE, info.st_size - count + 1))
                                if not chunk:
                                    break
                                count += len(chunk)
                                if count > info.st_size:
                                    raise ProjectError("revision_conflict", "해시 검증 중 원문 크기가 바뀌었습니다.", 412)
                                hasher.update(chunk)
                            self._unchanged_read(relative, descriptor, parent, info)
                            if count != info.st_size:
                                raise ProjectError("revision_conflict", "해시 검증 중 원문 크기가 바뀌었습니다.", 412)
                            value = hasher.hexdigest()
                    if budget is not None:
                        budget(0)
                    return value
                finally:
                    os.close(descriptor)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise ProjectError("invalid_file", "원본 파일 경로와 접근 권한을 확인해 주세요.") from error

    def _unchanged_read(self, relative: str, descriptor: int, parent: int | None, before: os.stat_result) -> None:
        target = self._path(relative)
        try:
            current = os.stat(target.name if parent is not None else target, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError as error:
            raise ProjectError("revision_conflict", "검증 중 원문 파일이 이동했습니다.", 412) from error
        _regular(current)
        identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        if identity(before) != identity(os.fstat(descriptor)) or identity(before) != identity(current):
            raise ProjectError("revision_conflict", "검증 중 원문 파일이 바뀌었습니다.", 412)

    def file_digest(self, relative: str) -> str | None:
        """Hash originals incrementally without retaining blob bytes in memory."""
        with self.read_batch():
            return self._file_digest(relative)

    def capture_file(self, source: Path, *, sha256: str, size: int, storage_mode: str) -> FileSnapshot:
        """Capture only a completed upload from this workspace's private spool."""
        self._require_writable()
        source = safe_path(source.absolute())
        uploads = self.state / "uploads"
        if not source.is_relative_to(uploads) or source == uploads:
            raise ProjectError("invalid_path", "이 프로젝트의 완료된 업로드만 저장할 수 있습니다.")
        try:
            captured = FileSnapshot(self.state / "snapshots", os.urandom(32).hex(), sha256, size, storage_mode)
        except (TypeError, ValueError) as error:
            raise ProjectError("invalid_content", "미디어 해시·크기·저장 방식을 확인해 주세요.") from error
        with self.locked():
            self._require_writable()
            private_directory(captured.root)
            descriptor, name = tempfile.mkstemp(prefix="capture-", dir=captured.root)
            temporary = Path(name)
            try:
                with os.fdopen(descriptor, "wb") as target, regular_file(source, private=True) as original:
                    hasher = hashlib.sha256()
                    count = 0
                    while chunk := original.read(CHUNK_SIZE):
                        count += len(chunk)
                        if count > captured.size:
                            raise ProjectError("invalid_content", "업로드 크기가 검증 결과와 다릅니다.")
                        hasher.update(chunk)
                        target.write(chunk)
                    if (hasher.hexdigest(), count) != (sha256, size):
                        raise ProjectError("invalid_content", "업로드 해시·크기가 검증 결과와 다릅니다.")
                    target.flush()
                    os.fsync(target.fileno())
                self._require_writable()
                os.replace(temporary, captured.path)
                _fsync_directory(captured.root)
            finally:
                temporary.unlink(missing_ok=True)
            return captured

    def media_attributes(self, blob_path: str, storage_mode: str) -> tuple[dict[str, bytes], dict[str, str | None]]:
        """Append an exact blob rule under its shard with an expected digest.

        Existing root rules and the user's index remain untouched. Existing
        filters are inspected before a more-specific rule can be introduced.
        """
        self._path(blob_path)
        if not re.fullmatch(r"assets/blobs/([0-9a-f]{2})/([0-9a-f]{64})\.[a-z0-9]{1,12}", blob_path):
            raise ProjectError("invalid_path", "내용 해시를 사용하는 미디어 경로가 필요합니다.")
        if storage_mode not in {"lfs", "plain_git"}:
            raise ProjectError("invalid_content", "미디어 저장 방식을 지정해 주세요.")
        if storage_mode == "lfs" and lfs_executable() is None:
            raise ProjectError("lfs_unavailable", "Git LFS를 설치한 후 다시 시도해 주세요.", 422)
        with self.read_batch():
            source_paths = blob_path.encode() + b"\0"
            attributes = self._git("check-attr", "-z", "--stdin", "filter", data=source_paths).split(b"\0")
            filter_value = attributes[2]
            if filter_value not in {b"unspecified", b"unset"} and not (storage_mode == "lfs" and filter_value == b"lfs"):
                raise ProjectError("unsupported_snapshot", "기존 Git 필터·LFS 대상의 저장 방식을 우회할 수 없습니다.", 422)
            # A completed immutable blob's mode cannot silently change.
            if self._file_digest(blob_path) is not None:
                current_mode = "lfs" if filter_value == b"lfs" else "plain_git"
                if current_mode != storage_mode:
                    raise ProjectError("storage_mode_conflict", "이미 저장한 동일 파일의 Git 저장 방식이 다릅니다.", 409)
            attr_path = str(Path(blob_path).parent / ".gitattributes")
            previous = self._read(attr_path)
            rule = (Path(blob_path).name + (" filter=lfs diff=lfs merge=lfs -text\n"
                                             if storage_mode == "lfs" else " -filter -text\n")).encode()
            if previous is not None and rule in previous.splitlines(keepends=True):
                return {}, {}
            updated = (previous or b"") + (b"\n" if previous and not previous.endswith(b"\n") else b"") + rule
            return {attr_path: updated}, {attr_path: digest(previous)}

    def release_capture(self, snapshot: FileSnapshot) -> None:
        """Reclaim an unqueued capture; durable pending snapshots stay intact."""
        if snapshot.root != self.state / "snapshots":
            raise ProjectError("invalid_path", "이 프로젝트의 snapshot만 회수할 수 있습니다.")
        with self.locked():
            state = self._load() if self._journal.exists() else {"pending": []}
            retained = {value["ref"] for entry in state["pending"] for value in entry["files"].values()
                        if isinstance(value, dict) and value.get("type") == "file"}
            if snapshot.ref not in retained:
                safe_path(snapshot.path)
                snapshot.path.unlink(missing_ok=True)

    @contextmanager
    def _parent(self, relative: str, *, create: bool = False) -> Iterator[int | None]:
        self._path(relative)
        if os.name == "nt":
            parent = (self.repo / relative).parent
            if create:
                parent.mkdir(parents=True, exist_ok=True)
            safe_path(parent)
            yield None
            return
        descriptors: list[int] = []
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            current = os.open(self.repo, flags)
            descriptors.append(current)
            for part in relative.split("/")[:-1]:
                try:
                    child = os.open(part, flags, dir_fd=current)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(part, 0o755, dir_fd=current)
                    os.fsync(current)
                    child = os.open(part, flags, dir_fd=current)
                descriptors.append(child)
                current = child
            yield current
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    @staticmethod
    def _git_environment(index: Path | None = None) -> dict[str, str]:
        environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        environment.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_ATTR_NOSYSTEM="1",
            GIT_NO_REPLACE_OBJECTS="1",
            GIT_NO_LAZY_FETCH="1",
            GIT_LITERAL_PATHSPECS="1",
            GIT_TERMINAL_PROMPT="0",
            GIT_OPTIONAL_LOCKS="0",
        )
        if index is not None:
            environment["GIT_INDEX_FILE"] = str(index)
        return environment

    def _git(self, *args: str, data: bytes | None = None, index: Path | None = None) -> bytes:
        environment = self._git_environment(index)
        try:
            completed = subprocess.run(
                ["git", "--no-pager", "-c", f"core.hooksPath={os.devnull}",
                 "-c", "core.fsmonitor=false", "-c", "core.splitIndex=false",
                 "-c", "core.pager=cat", "-c", "diff.external=", *args],
                cwd=self.repo, env=environment, input=data, capture_output=True,
                check=False, timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ProjectError("git_unavailable", "Git 실행을 완료하지 못했습니다.", 503) from error
        if completed.returncode:
            raise ProjectError("git_failed", "Git 상태를 확인하지 못했습니다. 원본은 보존됩니다.", 503)
        return completed.stdout

    def _git_state(self) -> dict[str, str | None]:
        top = Path(self._git("rev-parse", "--show-toplevel").decode().strip()).resolve()
        if top != self.repo:
            raise ProjectError("invalid_project", "프로젝트 Git 최상위 폴더를 지정해야 합니다.")
        self._check_partial_clone()
        head = self._git("rev-parse", "HEAD").decode().strip()
        branch = self._git("symbolic-ref", "--quiet", "HEAD").decode().strip()
        index_path = Path(self._git("rev-parse", "--git-path", "index").decode().strip())
        if not index_path.is_absolute():
            index_path = self.repo / index_path
        safe_path(index_path)
        index = digest(index_path.read_bytes()) if index_path.exists() else None
        return {"head": head, "branch": branch, "index": index}

    def _check_partial_clone(self) -> None:
        for setting in self._git("config", "--null", "--list").split(b"\0"):
            key, _, value = setting.partition(b"\n")
            if key.lower() == b"extensions.partialclone" or (
                key.lower().startswith(b"remote.") and key.lower().endswith(b".promisor")
                and value.lower() not in {b"false", b"no", b"off", b"0"}
            ):
                raise ProjectError("unsupported_snapshot", "Partial clone은 승인된 별도 fetch 절차가 필요합니다.", 422)

    def _initial_dirty(self, head: str | None) -> set[str]:
        """Compare raw objects/index/bytes without invoking clean or diff drivers."""
        assert head is not None
        tree: dict[str, tuple[bytes, bytes]] = {}
        for record in self._git("ls-tree", "-rz", "--full-tree", head).split(b"\0"):
            if record:
                metadata, encoded = record.split(b"\t", 1)
                mode, _, oid = metadata.split()
                tree[encoded.decode("utf-8", "surrogateescape")] = (mode, oid)
        index: dict[str, tuple[bytes, bytes]] = {}
        dirty = set()
        for record in self._git("ls-files", "--stage", "-z").split(b"\0"):
            if record:
                metadata, encoded = record.split(b"\t", 1)
                mode, oid, stage = metadata.split()
                path = encoded.decode("utf-8", "surrogateescape")
                index[path] = (mode, oid)
                if stage != b"0":
                    dirty.add(path)
        for path in set(tree) | set(index):
            if tree.get(path) != index.get(path):
                dirty.add(path)
            if path in index:
                if index[path][0] not in {b"100644", b"100755"}:
                    dirty.add(path)
                    continue
                try:
                    matches = self._matches_index_blob(path, index[path][1])
                except (ProjectError, OSError):
                    matches = False
                if not matches:
                    dirty.add(path)
        dirty.update(path.decode("utf-8", "surrogateescape")
                     for path in self._git("ls-files", "--others", "--exclude-standard", "-z").split(b"\0")
                     if path)
        return dirty

    def _matches_quietly(self, relative: str, oid: bytes) -> bool:
        """``_matches_index_blob``; a link or unreadable file counts as changed."""
        try:
            return self._matches_index_blob(relative, oid)
        except (ProjectError, OSError):
            return False

    def _matches_index_blob(self, relative: str, oid: bytes) -> bool:
        """Compare raw Git object IDs or verified local LFS content incrementally."""
        # Unmanaged tracked files (``.gitignore``, ``docs/.gitkeep``) are compared too: they are
        # only read here, never written, and ``safe_path``/``regular_file`` refuse links (ADR 0130).
        path = self._path(relative) if self._is_data_path(relative) else safe_path(self.repo / relative)
        if not path.exists():
            return False
        size = int(self._git("cat-file", "-s", oid.decode()).strip())
        if relative.startswith("assets/blobs/") and size <= 1024:
            pointer = self._git("cat-file", "blob", oid.decode())
            match = re.fullmatch(rb"version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize ([0-9]+)\n", pointer)
            if match:
                with regular_file(path) as handle:
                    return hash_stream(handle) == (match[1].decode(), int(match[2]))
        algorithm = "sha1" if len(oid) == 40 else "sha256"
        with regular_file(path) as handle:
            original_size = os.fstat(handle.fileno()).st_size
            if original_size != size:
                return False
            hasher = hashlib.new(algorithm)
            hasher.update(f"blob {original_size}\0".encode())
            while chunk := handle.read(CHUNK_SIZE):
                hasher.update(chunk)
            return hasher.hexdigest().encode() == oid

    def _load(self) -> dict[str, Any]:
        safe_path(self._journal)
        if not self._journal.exists():
            if getattr(self._read_context, "readonly", False):
                raise ProjectError("storage_uninitialized", "먼저 문서를 열어 현재 저장 상태를 확인해 주세요.", 409)
            baseline = self._git_state()
            dirty = self._initial_dirty(baseline["head"])
            generation = 0
            for line in self._git("log", "--format=%B", "HEAD").decode("utf-8", "replace").splitlines():
                if line.startswith("ParkD-Generation: "):
                    try:
                        generation = max(generation, int(line.split(": ", 1)[1]))
                    except ValueError:
                        continue
            state: dict[str, Any] = {
                "version": 1, "repo": str(self.repo), "generation": generation,
                "baseline": baseline, "managed": {}, "initial_dirty": sorted(dirty),
                "pending": [], "problem": None, "initial_dirty_rule": INITIAL_DIRTY_RULE,
            }
            self._write_state(state)
            return state
        try:
            _regular(self._journal.stat(), private=True)
            if self._journal.stat().st_size > _JOURNAL_LIMIT:
                raise ValueError("Oversized journal")
            descriptor = os.open(self._journal, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                 | getattr(os, "O_NONBLOCK", 0))
            try:
                _regular(os.fstat(descriptor), private=True)
                with os.fdopen(descriptor, "rb", closefd=False) as handle:
                    state = json.load(handle)
            finally:
                os.close(descriptor)
            if (state["version"] != 1 or state["repo"] != str(self.repo)
                    or type(state["generation"]) is not int or state["generation"] < 0
                    or not isinstance(state["pending"], list)
                    or not isinstance(state["managed"], dict)
                    or not isinstance(state["initial_dirty"], list)
                    or not isinstance(state["baseline"], dict)
                    or not _OID.fullmatch(state["baseline"]["head"])):
                raise ValueError("Invalid journal")
            for entry in state["pending"]:
                for name in ("operation_id", "request_id", "key", "fingerprint"):
                    self._text(entry[name])
                if not isinstance(entry["message"], str) or not entry["message"].strip() or "\0" in entry["message"]:
                    raise ValueError("Invalid message")
                if (type(entry["generation"]) is not int
                        or type(entry["saved"]) is not bool
                        or not isinstance(entry["files"], dict)
                        or not isinstance(entry["expected"], dict)
                        or set(entry["files"]) != set(entry["expected"])):
                    raise ValueError("Invalid transaction")
                self._decode(entry)
                if "contributor" in entry and entry["contributor"] is not None:
                    self._contributor_name(entry["contributor"])
                if "saved_at" in entry:
                    valid_saved_at(entry["saved_at"])
                for path, expected in entry["expected"].items():
                    self._path(path)
                    if expected is not None and not _DIGEST.fullmatch(expected):
                        raise ValueError("Invalid digest")
            for path, expected in state["managed"].items():
                self._path(path)
                if expected is not None and not _DIGEST.fullmatch(expected):
                    raise ValueError("Invalid digest")
            if state.get("initial_dirty_rule", 1) not in {1, INITIAL_DIRTY_RULE}:
                raise ValueError("Invalid initial dirty rule")
        except (KeyError, TypeError, ValueError, OSError) as error:
            raise ProjectError("recovery_required", "복구 저널을 확인해야 합니다. 원본은 변경하지 않았습니다.", 409) from error
        if state.get("initial_dirty_rule", 1) != INITIAL_DIRTY_RULE:
            self._recheck_initial_dirty(state)
        return state

    def _normalize_initial_dirty(self, state: dict[str, Any]) -> bool:
        """Apply the ADR 0130 unmanaged-path check in memory without writing the journal."""
        if not isinstance(state.get("initial_dirty"), list) or state.get("initial_dirty_rule", 1) == INITIAL_DIRTY_RULE:
            return False
        unmanaged = [path for path in state["initial_dirty"] if isinstance(path, str) and not self._is_data_path(path)]
        clean: set[str] = set()
        if unmanaged:
            try:
                clean = self._clean_paths(unmanaged)
            except (ProjectError, OSError, ValueError, subprocess.SubprocessError):
                return False
        state["initial_dirty"] = [path for path in state["initial_dirty"] if path not in clean]
        state["initial_dirty_rule"] = INITIAL_DIRTY_RULE
        return True

    def _recheck_initial_dirty(self, state: dict[str, Any]) -> None:
        """Drop unmanaged files an older rule listed as changed although they match HEAD (ADR 0130).

        The first rule could not compare files outside the data folders (``.gitignore``,
        ``docs/.gitkeep``), so every project listed them. Only those paths are re-checked:
        the app never writes them, so dropping a clean one changes no write guard. Data paths
        keep their original verdict. The result is kept in memory and written with the next
        journal write; a local writable project writes it now."""
        if not self._normalize_initial_dirty(state):
            return
        if not getattr(self._read_context, "readonly", False):
            with suppress(ProjectError, OSError):
                self._write_state(state)

    def _is_data_path(self, relative: str) -> bool:
        try:
            self._path(relative)
        except ProjectError:
            return False
        return True

    def _clean_paths(self, paths: list[str]) -> set[str]:
        """Which of ``paths`` are tracked, unstaged-clean and equal to HEAD (raw object compare)."""
        head = self._git_state()["head"]
        if head is None:
            return set()
        memo = self._clean_memo
        if memo is not None and memo[0] == (head, tuple(paths)):
            return set(memo[1])
        tree: dict[str, tuple[bytes, bytes]] = {}
        for record in self._git("--literal-pathspecs", "ls-tree", "-z", "--full-tree", head, "--", *paths).split(b"\0"):
            if record:
                metadata, encoded = record.split(b"\t", 1)
                mode, _, oid = metadata.split()
                tree[encoded.decode("utf-8", "surrogateescape")] = (mode, oid)
        index: dict[str, tuple[bytes, bytes]] = {}
        for record in self._git("--literal-pathspecs", "ls-files", "--stage", "-z", "--", *paths).split(b"\0"):
            if record:
                metadata, encoded = record.split(b"\t", 1)
                mode, oid, stage = metadata.split()
                if stage == b"0":
                    index[encoded.decode("utf-8", "surrogateescape")] = (mode, oid)
        clean = {path for path in paths
                 if path in index and tree.get(path) == index[path] and index[path][0] in {b"100644", b"100755"}
                 and self._matches_quietly(path, index[path][1])}
        # Read-only loads re-check until the next journal write; remember one answer.
        self._clean_memo = ((head, tuple(paths)), frozenset(clean))
        return clean

    @staticmethod
    def _serialize_state(state: dict[str, Any]) -> bytes:
        source = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode()
        # A conflict may be diagnosed before publication changes managed hashes
        # (notably when deleting files). Reserve that longest diagnostic too.
        problem_size = len(json.dumps(state["problem"], ensure_ascii=False).encode())
        diagnostic_room = max(0, len(b'"reconciliation_required"') - problem_size)
        if len(source) + diagnostic_room > _JOURNAL_LIMIT:
            raise ProjectError(
                "storage_queue_full",
                "저장 대기 저널의 용량이 부족합니다. 기존 저장을 Git에 기록한 뒤 다시 시도해 주세요.",
                503,
            )
        return source

    def _write_state(self, state: dict[str, Any]) -> None:
        self._require_writable()
        source = self._serialize_state(state)
        safe_path(self._journal)
        descriptor, name = tempfile.mkstemp(prefix="storage-", suffix=".tmp", dir=self.state)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(source)
                handle.flush()
                os.fsync(handle.fileno())
            self._require_writable()
            os.replace(temporary, self._journal)
            _fsync_directory(self.state)
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _text(value: str) -> None:
        if not isinstance(value, str) or not value.strip() or len(value) > 4096 or any(
            char in value for char in "\r\n\0"
        ):
            raise ProjectError("invalid_request", "요청 식별자와 메시지 형식을 확인해 주세요.")

    def _decode(self, entry: dict[str, Any]) -> dict[str, bytes | FileSnapshot | None]:
        files: dict[str, bytes | FileSnapshot | None] = {}
        for path, value in entry["files"].items():
            self._path(path)
            if isinstance(value, dict):
                if set(value) != {"type", "ref", "sha256", "size", "storage_mode"} or value["type"] != "file":
                    raise ValueError("Invalid file snapshot descriptor")
                snapshot = FileSnapshot(self.state / "snapshots", value["ref"], value["sha256"], value["size"], value["storage_mode"])
                self.snapshots._validate_media(path, snapshot)
                # Completed snapshots can be cleaned after the matching commit
                # becomes durable; queued descriptors must still be present.
                if not getattr(self._read_context, "readonly", False):
                    snapshot.verify()
                files[path] = snapshot
            else:
                files[path] = base64.b64decode(value, validate=True) if value is not None else None
        return files

    def _release_snapshots(self, entry: dict[str, Any], state: dict[str, Any]) -> None:
        """Reclaim only this completed operation's captures, after durable pop."""
        retained = {
            value["ref"] for pending in state["pending"] for value in pending["files"].values()
            if isinstance(value, dict) and value.get("type") == "file"
        }
        for value in entry["files"].values():
            if isinstance(value, dict) and value.get("type") == "file" and value["ref"] not in retained:
                snapshot = self.state / "snapshots" / value["ref"]
                safe_path(snapshot)
                try:
                    snapshot.unlink(missing_ok=True)
                except OSError:
                    # Failure to reclaim a completed capture must not turn a
                    # durable successful commit into a failed request.
                    pass

    def _replace_file(self, relative: str, content: bytes | FileSnapshot | None) -> None:
        """A narrow injection point for real process-termination recovery tests."""
        self._require_writable()
        target = self._path(relative)
        if content is None and not target.parent.exists():
            return
        with self._parent(relative, create=content is not None) as parent:
            try:
                info = os.stat(target.name if parent is not None else target, dir_fd=parent,
                               follow_symlinks=False)
                _regular(info)
                mode = info.st_mode & 0o777
            except FileNotFoundError:
                mode = 0o644
            if content is None:
                try:
                    self._require_writable()
                    os.unlink(target.name if parent is not None else target, dir_fd=parent)
                except FileNotFoundError:
                    pass
                if parent is not None:
                    os.fsync(parent)
                else:
                    _fsync_directory(target.parent)
                return
            if parent is None:
                descriptor, name = tempfile.mkstemp(prefix=".parkd-save-", dir=target.parent)
                temporary: str | Path = Path(name)
            else:
                temporary = ".parkd-save-" + os.urandom(16).hex()
                descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                                     mode, dir_fd=parent)
            try:
                if os.name != "nt":
                    os.fchmod(descriptor, mode)
                with os.fdopen(descriptor, "wb") as handle:
                    if isinstance(content, FileSnapshot):
                        with regular_file(content.path, private=True) as source:
                            while chunk := source.read(CHUNK_SIZE):
                                handle.write(chunk)
                    else:
                        handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                self._require_writable()
                os.replace(temporary, target.name if parent is not None else target,
                           src_dir_fd=parent, dst_dir_fd=parent)
                if parent is not None:
                    os.fsync(parent)
                else:
                    _fsync_directory(target.parent)
            finally:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass

    def _problem(self, state: dict[str, Any], code: str) -> None:
        state["problem"] = code
        self._write_state(state)
        raise ProjectError(code, "외부 변경과 저장 대기 작업을 확인해야 합니다. 원본은 보존됩니다.", 409)

    def _final_files(self, entries: list[dict[str, Any]]) -> dict[str, bytes | FileSnapshot | None]:
        """The latest content of every path of ``entries`` (queue order)."""
        files: dict[str, bytes | FileSnapshot | None] = {}
        for entry in entries:
            files.update(self._decode(entry))
        return files

    def _complete_commit(self, state: dict[str, Any], included: list[dict[str, Any]], oid: str) -> None:
        """Pop the operations that one published commit recorded."""
        state["baseline"]["head"] = oid
        identities = {id(entry) for entry in included}
        state["pending"] = [entry for entry in state["pending"] if id(entry) not in identities]

    def _finish_published_commit(self, state: dict[str, Any]) -> None:
        """Finish a selected-file commit whose ref moved immediately before termination.

        Only the direct child of the recorded baseline is considered, and only
        when every receipt group in its final paragraph names a queued operation
        with identical trailers. Anything else is left for reconciliation.
        """
        if not state["pending"]:
            return
        baseline = state["baseline"]["head"]
        try:
            head = self._git("rev-parse", "HEAD").decode().strip()
            if head == baseline:
                return
            parents = self._git("rev-list", "--parents", "-n", "1", head).decode().split()
            if parents[1:] != [baseline]:
                return
            groups = trailer_groups(self._git("log", "-1", "--format=%B", head).decode("utf-8", "replace"))
        except ProjectError:
            return
        queued = {entry["operation_id"]: entry for entry in state["pending"]}
        included: list[dict[str, Any]] = []
        for group in groups:
            entry = queued.get(group.get("Operation-ID", ""))
            if entry is None or group != expected_trailers(entry) or any(entry is item for item in included):
                return
            included.append(entry)
        if not included:
            return
        if not all(entry["saved"] for entry in included):
            self._problem(state, "recovery_required")
        order = {id(entry): position for position, entry in enumerate(state["pending"])}
        included.sort(key=lambda entry: order[id(entry)])
        self._complete_commit(state, included, head)
        self._write_state(state)
        for entry in included:
            self._release_snapshots(entry, state)

    def _recover(self, state: dict[str, Any], *, authorize: Callable[[], None] | None = None,
                 through_operation_id: str | None = None) -> None:
        self._require_writable()
        if state["problem"]:
            raise ProjectError(state["problem"], "복구 상태를 확인해야 합니다. 원본은 보존됩니다.", 409)
        if any(not entry["saved"] for entry in state["pending"]):
            self._check_git(state)
        for entry in state["pending"]:
            if entry["saved"]:
                if entry["operation_id"] == through_operation_id:
                    break
                continue
            files = self._decode(entry)
            # The entire bounded file set shares one check before the first write.
            for path, content in files.items():
                if self._file_digest(path) not in {entry["expected"][path], digest(content)}:
                    self._problem(state, "recovery_required")
            for path, content in files.items():
                if self._file_digest(path) not in {entry["expected"][path], digest(content)}:
                    self._problem(state, "recovery_required")
                if self._file_digest(path) != digest(content):
                    if authorize is not None:
                        authorize()
                    self._replace_file(path, content)
            if any(self._file_digest(path) != digest(content) for path, content in files.items()):
                self._problem(state, "recovery_required")
            entry["saved"] = True
            state["generation"] = entry["generation"]
            state["managed"].update({path: digest(content) for path, content in files.items()})
            self._write_state(state)
            if entry["operation_id"] == through_operation_id:
                break
        # A ref can have been published immediately before process termination.
        self._finish_published_commit(state)
        while state["pending"]:
            entry = state["pending"][0]
            completed = self._find_committed(entry["key"], entry["request_id"], entry["fingerprint"])
            if completed is None:
                break
            if completed["operation_id"] != entry["operation_id"]:
                self._problem(state, "recovery_required")
            state["baseline"]["head"] = completed["commit_oid"]
            state["pending"].pop(0)
            self._write_state(state)
            self._release_snapshots(entry, state)
            if entry["operation_id"] == through_operation_id:
                break

    def _external(self, state: dict[str, Any]) -> list[str]:
        watched = state["managed"]
        if getattr(self._read_context, "readonly", False):
            # A body review checks its target's complete source separately.
            # Only pending originals can obstruct queue/checkpoint consistency;
            # unrelated committed media must not be hashed by this read scope.
            pending_paths = {path for entry in state["pending"] for path in entry["files"]}
            watched = {path: expected for path, expected in watched.items() if path in pending_paths}
        return [path for path, expected in watched.items()
                if self._file_digest(path) != expected]

    def _check_git(self, state: dict[str, Any]) -> None:
        if self._git_state() != state["baseline"]:
            self._problem(state, "reconciliation_required")

    def _status(self, state: dict[str, Any]) -> dict[str, Any]:
        current = self._git_state()
        external = self._external(state)
        return self._status_view(state, current, external)

    @staticmethod
    def _status_view(state: dict[str, Any], current: dict[str, str | None],
                     external: list[str]) -> dict[str, Any]:
        pending_paths = {path for entry in state["pending"] for path in entry["files"]}
        return {
            "generation": state["generation"], "pending_count": len(state["pending"]),
            "pending_file_count": len(pending_paths),
            "saved": not any(not entry["saved"] for entry in state["pending"]),
            "committed": not state["pending"], "head": current["head"], "synced": False,
            "recovery_required": state["problem"] == "recovery_required"
                or bool(pending_paths.intersection(external)),
            "reconciliation_required": state["problem"] == "reconciliation_required"
                or current != state["baseline"],
            "external_changes": external, "initial_dirty_paths": state["initial_dirty"],
        }

    def status(self) -> dict[str, Any]:
        with self._read_locked():
            state = self._load()
            if getattr(self._read_context, "readonly", False):
                return self._status(state)
            try:
                self._recover(state)
            except ProjectError as error:
                if error.code not in {"recovery_required", "reconciliation_required"}:
                    raise
            return self._status(state)

    def recover(self, *, authorize: Callable[[], None] | None = None) -> dict[str, Any]:
        self._require_writable()
        with self.locked():
            if authorize is not None:
                authorize()
            state = self._load()
            self._recover(state, authorize=authorize)
            return self._status(state)

    @contextmanager
    def read_batch(self) -> Iterator[None]:
        """Read one locked generation, performing recovery once for the batch.

        Only this instance's current thread receives the fast path. Other
        threads still acquire the project lock and other instances perform
        their own recovery checks, including when their lock is reentrant.
        """
        with self._read_locked():
            depth = getattr(self._read_context, "depth", 0)
            if depth == 0:
                state = self._load()
                self._recover(state)
                pending_paths = {path for entry in state["pending"] for path in entry["files"]}
                external = self._external(state)
                if pending_paths.intersection(external):
                    self._problem(state, "recovery_required")
                self._read_context.batch_state = state
                self._read_context.batch_external = tuple(external)
            self._read_context.depth = depth + 1
            try:
                yield
            finally:
                self._read_context.depth = depth
                if depth == 0:
                    del self._read_context.batch_state
                    del self._read_context.batch_external

    @staticmethod
    def _observation_identity(info: os.stat_result) -> tuple[int, ...]:
        return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid,
                info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    @staticmethod
    def _observation_conflict() -> ProjectError:
        return ProjectError("revision_conflict", "읽는 동안 원본이나 저장 상태가 변경되었습니다. 다시 열어 주세요.", 412)

    def _journal_observation(self, state: dict[str, Any]) -> tuple[tuple[int, ...], str]:
        """Bind the recovered in-memory state to its bounded regular journal."""
        safe_path(self._journal)
        try:
            before = self._journal.lstat()
            _regular(before, private=True)
            if before.st_size > _JOURNAL_LIMIT:
                raise ProjectError("recovery_required", "복구 상태 파일의 크기를 확인해 주세요.", 409)
            descriptor = os.open(self._journal, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                                 | getattr(os, "O_NONBLOCK", 0))
            try:
                opened = os.fstat(descriptor)
                _regular(opened, private=True)
                if self._observation_identity(opened) != self._observation_identity(before):
                    raise self._observation_conflict()
                with os.fdopen(descriptor, "rb", closefd=False) as handle:
                    raw = handle.read(_JOURNAL_LIMIT + 1)
                after = os.fstat(descriptor)
                safe_path(self._journal)
                published = self._journal.lstat()
            finally:
                os.close(descriptor)
        except FileNotFoundError as error:
            raise self._observation_conflict() from error
        identity = self._observation_identity(before)
        if (len(raw) > _JOURNAL_LIMIT or self._observation_identity(after) != identity
                or self._observation_identity(published) != identity):
            raise self._observation_conflict()
        try:
            disk = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as error:
            raise self._observation_conflict() from error
        if isinstance(disk, dict) and disk.get("initial_dirty_rule", 1) != INITIAL_DIRTY_RULE:
            self._normalize_initial_dirty(disk)
        if disk != state:
            raise self._observation_conflict()
        return identity, hashlib.sha256(raw).hexdigest()

    def _git_observation(self) -> tuple[dict[str, str | None], str, tuple[int, ...] | None]:
        """Keep index physical identity in addition to the existing Git digests."""
        index_path = Path(self._git("rev-parse", "--git-path", "index").decode().strip())
        if not index_path.is_absolute():
            index_path = self.repo / index_path
        safe_path(index_path)

        def identity() -> tuple[int, ...] | None:
            safe_path(index_path)
            try:
                info = index_path.lstat()
            except FileNotFoundError:
                return None
            _regular(info)
            return self._observation_identity(info)

        before = identity()
        current = self._git_state()
        if identity() != before:
            raise self._observation_conflict()
        return current, str(index_path), before

    def _require_observation(self, observation: ReadObservation) -> None:
        if (type(observation) is not ReadObservation or observation._storage is not self
                or observation._thread_id != threading.get_ident()
                or getattr(self._read_context, "observation", None) is not observation
                or not getattr(self._read_context, "depth", 0)):
            raise ProjectError("read_observation_expired", "현재 읽기 범위에서 발급한 관측만 사용할 수 있습니다.", 409)

    @contextmanager
    def read_observation(self) -> Iterator[ReadObservation]:
        """Recover once and discard every section if the common proof changes."""
        with self.read_batch():
            state = copy.deepcopy(self._read_context.batch_state)
            external = tuple(self._read_context.batch_external)
            journal = self._journal_observation(state)
            git = self._git_observation()
            observation = ReadObservation(self, threading.get_ident(), state, git[0], external)
            previous = getattr(self._read_context, "observation", None)
            self._read_context.observation = observation
            try:
                yield observation
                self._require_observation(observation)
                # These checks deliberately sit outside all section error catches.
                if (self._journal_observation(state) != journal
                        or self._git_observation() != git
                        or tuple(self._external(state)) != external):
                    raise self._observation_conflict()
            finally:
                self._read_context.observation = previous

    def observation_status(self, observation: ReadObservation) -> dict[str, Any]:
        """Project GitStatus without another load, recovery, or Git subprocess."""
        self._require_observation(observation)
        return copy.deepcopy(self._status_view(
            observation._state, observation._git, list(observation._external),
        ))

    def observation_changes(self, observation: ReadObservation) -> tuple[str | None, frozenset[str], frozenset[str]]:
        """HEAD, app-saved paths still waiting for a commit, and externally changed paths
        of one observation, without another load, recovery, or Git subprocess."""
        self._require_observation(observation)
        pending = frozenset(path for entry in observation._state["pending"] for path in entry["files"])
        return observation._git["head"], pending, frozenset(observation._external)

    def observation_pending(self, observation: ReadObservation) -> list[PendingOperation]:
        """The queued operations of one observation in save order, without file contents
        (``source`` decodes one text file), another load, recovery or Git subprocess."""
        self._require_observation(observation)
        return [pending_operation(entry) for entry in observation._state["pending"]]

    def read_file(self, relative: str) -> bytes | None:
        if getattr(self._read_context, "depth", 0):
            return self._read(relative)
        with self._read_locked():
            state = self._load()
            self._recover(state)
            pending_paths = {path for entry in state["pending"] for path in entry["files"]}
            if pending_paths.intersection(self._external(state)):
                self._problem(state, "recovery_required")
            return self._read(relative)

    @contextmanager
    def open_at_commit(self, oid: str, relative: str) -> Iterator[BinaryIO | None]:
        """Open historical original bytes without fetching or buffering media.

        Only canonical media paths with committed ``filter=lfs`` attributes
        resolve LFS pointers. The local object's opened descriptor is hashed
        before use; a missing or corrupt object is an explicit recovery error.
        """
        self._path(relative)
        if not _OID.fullmatch(oid):
            raise ProjectError("invalid_commit", "전체 Git 커밋 ID를 지정해 주세요.")
        with self._read_locked():
            self._check_partial_clone()
            entries = self._git("ls-tree", "-z", oid, "--", relative)
            if not entries:
                yield None
                return
            metadata, _ = entries.rstrip(b"\0").split(b"\t", 1)
            mode, kind, blob = metadata.split()
            if mode not in {b"100644", b"100755"} or kind != b"blob":
                raise ProjectError("invalid_path", "일반 원본 파일만 복원할 수 있습니다.")
            object_size = int(self._git("cat-file", "-s", blob.decode()).strip())
            if re.fullmatch(r"assets/blobs/[0-9a-f]{2}/[0-9a-f]{64}\.[a-z0-9]{1,10}", relative):
                with tempfile.TemporaryDirectory(prefix="parkd-history-", dir=self.state) as directory:
                    index = Path(directory) / "index"
                    self._git("read-tree", oid, index=index)
                    attributes = self._git("check-attr", "--cached", "-z", "--stdin", "filter",
                                           data=relative.encode() + b"\0", index=index).split(b"\0")
                if attributes[2] == b"lfs":
                    if object_size > 1024:
                        raise ProjectError("attachment_incomplete", "Git LFS 포인터가 올바르지 않습니다.", 409)
                    pointer = self._git("cat-file", "blob", blob.decode())
                    match = re.fullmatch(rb"version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize ([0-9]+)\n", pointer)
                    if match is None:
                        raise ProjectError("attachment_incomplete", "Git LFS 포인터가 올바르지 않습니다.", 409)
                    sha256, size = match[1].decode(), int(match[2])
                    if (relative.split("/")[2] != sha256[:2]
                            or not Path(relative).name.startswith(sha256 + ".")
                            or size > 128 * 1024 * 1024):
                        raise ProjectError("attachment_incomplete", "Git LFS 경로·크기가 올바르지 않습니다.", 409)
                    common = Path(self._git("rev-parse", "--git-common-dir").decode().strip())
                    if not common.is_absolute():
                        common = self.repo / common
                    lfs_root = common.resolve(strict=True) / "lfs"
                    for setting in self._git("config", "--null", "--list").split(b"\0"):
                        key, _, value = setting.partition(b"\n")
                        if key.lower() == b"lfs.storage" and value:
                            configured = Path(value.decode())
                            if not configured.is_absolute():
                                configured = self.repo / configured
                            if configured.absolute() != lfs_root:
                                raise ProjectError("unsupported_snapshot", "외부 Git LFS 저장소는 지원하지 않습니다.", 409)
                    object_path = lfs_root / "objects" / sha256[:2] / sha256[2:4] / sha256
                    with ExitStack() as stack:
                        try:
                            handle = stack.enter_context(regular_file(object_path))
                            verified = hash_stream(handle)
                        except (OSError, ProjectError) as error:
                            raise ProjectError("attachment_incomplete", "과거 Git LFS 파일이 없습니다. 로컬 파일을 복구해 주세요.", 409) from error
                        if verified != (sha256, size):
                            raise ProjectError("attachment_incomplete", "과거 Git LFS 파일이 손상됐습니다.", 409)
                        handle.seek(0)
                        yield handle
                        return
                elif attributes[2] not in {b"unspecified", b"unset"}:
                    raise ProjectError("unsupported_snapshot", "과거 원본의 Git 필터는 지원하지 않습니다.", 409)
            # The explicit bytes compatibility wrapper below consumes this
            # stream. Other callers can use it without loading an entire blob.
            with tempfile.TemporaryFile() as errors:
                try:
                    process = subprocess.Popen(
                        ["git", "--no-pager", "-c", f"core.hooksPath={os.devnull}",
                         "-c", "core.fsmonitor=false", "cat-file", "blob", blob.decode()],
                        cwd=self.repo, env=self._git_environment(), stdout=subprocess.PIPE, stderr=errors,
                    )
                except OSError as error:
                    raise ProjectError("git_unavailable", "과거 원본을 열지 못했습니다.", 503) from error
                assert process.stdout is not None
                failed = False
                try:
                    yield process.stdout
                except BaseException:
                    failed = True
                    raise
                finally:
                    process.stdout.close()
                    try:
                        code = process.wait(timeout=30)
                    except subprocess.TimeoutExpired as error:
                        process.kill()
                        process.wait()
                        if not failed:
                            raise ProjectError("git_unavailable", "과거 원본 읽기를 완료하지 못했습니다.", 503) from error
                    else:
                        # A caller may intentionally read only a file range.
                        if code not in {0, -13, 141} and not failed:
                            raise ProjectError("git_failed", "과거 원본 읽기를 완료하지 못했습니다.", 503)

    def read_at_commit(self, oid: str, relative: str) -> bytes | None:
        """Explicit legacy bytes read; upload/queue/cache use streaming paths."""
        with self.open_at_commit(oid, relative) as handle:
            return handle.read() if handle is not None else None

    def parent_commit(self, oid: str) -> str:
        """Return the sole parent of a commit in the current branch's history."""
        if not isinstance(oid, str) or not _OID.fullmatch(oid):
            raise ProjectError("invalid_commit", "전체 Git 커밋 ID를 지정해 주세요.")
        with self._read_locked():
            try:
                if self._git("cat-file", "-t", oid).strip() != b"commit":
                    raise ProjectError("invalid_commit", "취소 대상은 Git 커밋이어야 합니다.", 409)
                ancestor = self._git("merge-base", oid, "HEAD").strip().decode()
                parents = self._git("rev-list", "--parents", "-n", "1", oid).strip().decode().split()
            except ProjectError as error:
                raise ProjectError("invalid_commit", "현재 프로젝트 이력에서 취소 대상을 확인할 수 없습니다.", 409) from error
            if ancestor != oid:
                raise ProjectError("invalid_commit", "현재 HEAD 이력에 포함된 커밋만 취소할 수 있습니다.", 409)
            if len(parents) != 2 or not _OID.fullmatch(parents[1]):
                raise ProjectError("unsupported_revert", "초기·병합 커밋은 부분 취소를 지원하지 않습니다.", 409)
            return parents[1]

    @staticmethod
    def _result(entry: dict[str, Any], oid: str | None = None) -> dict[str, Any]:
        return {"operation_id": entry["operation_id"], "request_id": entry["request_id"],
                "generation": entry["generation"], "saved": entry["saved"],
                "committed": oid is not None, "commit_oid": oid,
                "changed_paths": sorted(entry["files"])}

    def _find_committed(self, key: str, request: str, fingerprint: str) -> dict[str, Any] | None:
        # Commit evidence remains authoritative after deleting any lookup cache.
        # A commit of selected files carries one receipt group per operation.
        history = self._git("log", "--format=%H%x00%B%x00", "HEAD")
        records = history.split(b"\0")
        for offset in range(0, len(records) - 1, 2):
            oid = records[offset].strip().decode()
            message = records[offset + 1].decode("utf-8", "replace")
            try:
                groups = trailer_groups(message)
            except ProjectError:
                if key in message or request in message:
                    raise
                continue
            for trailers in groups:
                if trailers.get("ParkD-Idempotency-Key") != key and trailers.get("Request-ID") != request:
                    continue
                if (trailers.get("ParkD-Idempotency-Key") != key
                        or trailers.get("Request-ID") != request
                        or trailers.get("ParkD-Fingerprint") != fingerprint):
                    raise ProjectError("idempotency_conflict", "이미 처리한 요청 식별자를 다른 내용에 사용할 수 없습니다.", 409)
                try:
                    generation = int(trailers["ParkD-Generation"])
                    operation = trailers["Operation-ID"]
                except (KeyError, ValueError) as error:
                    raise ProjectError("recovery_required", "커밋의 요청 증거를 확인해야 합니다.", 409) from error
                changed = self._git("diff-tree", "--no-ext-diff", "--no-textconv", "--no-commit-id", "--name-only", "-r", "-z", oid)
                # For a commit of several operations these are all of its paths.
                return {"operation_id": operation, "request_id": request, "generation": generation,
                        "saved": True, "committed": True, "commit_oid": oid,
                        "changed_paths": sorted(path.decode("utf-8", "surrogateescape")
                                                for path in changed.split(b"\0") if path)}
        return None

    def lookup(self, idempotency_key: str, request_id: str, fingerprint: str) -> dict[str, Any] | None:
        for value in (idempotency_key, request_id, fingerprint):
            self._text(value)
        readonly_lookup = getattr(self._read_context, "receipt_lookup", None)
        if readonly_lookup is not None:
            return readonly_lookup(idempotency_key, request_id, fingerprint)
        key = hashlib.sha256(idempotency_key.encode()).hexdigest()
        with self._read_locked():
            state = self._load()
            self._recover(state)
            for entry in [*state["pending"], *self._noop.values()]:
                if entry["key"] == key or entry["request_id"] == request_id:
                    if entry["key"] != key or entry["request_id"] != request_id or entry["fingerprint"] != fingerprint:
                        raise ProjectError("idempotency_conflict", "이미 처리한 요청 식별자를 다른 내용에 사용할 수 없습니다.", 409)
                    result = self._result(entry)
                    if not entry["files"]:
                        result["committed"] = True
                    return result
            return self._find_committed(key, request_id, fingerprint)

    def _preflight(self, files: Mapping[str, bytes | FileSnapshot | None], head: str) -> None:
        try:
            self._check_partial_clone()
            modes = SnapshotGit._tree_modes(self._git("ls-tree", "-rz", "--full-tree", head))
            for path in files:
                SnapshotGit._validate_tree_path(path, modes)
            paths = b"".join(path.encode() + b"\0" for path in files)
            with tempfile.TemporaryDirectory(prefix="parkd-check-") as folder:
                index = Path(folder) / "index"
                self._git("read-tree", head, index=index)
                SnapshotGit._check_filters(self._git("check-attr", "--cached", "-z", "--stdin", "filter", data=paths, index=index), files, require_lfs=False)
                SnapshotGit._check_filters(self._git("check-attr", "-z", "--stdin", "filter", data=paths, index=index), files, require_lfs=False)
                for path, value in files.items():
                    if path.endswith("/.gitattributes") and isinstance(value, bytes):
                        oid = self._git("hash-object", "-w", "--no-filters", "--stdin", data=value, index=index).strip()
                        self._git("update-index", "-z", "--index-info", index=index,
                                  data=b"100644 " + oid + b"\t" + path.encode() + b"\0")
                SnapshotGit._check_filters(self._git("check-attr", "--cached", "-z", "--stdin", "filter", data=paths, index=index), files, require_lfs=True)
                if any(isinstance(value, FileSnapshot) and value.storage_mode == "lfs" for value in files.values()) and lfs_executable() is None:
                    raise UnsupportedSnapshotError("Git LFS is not installed")
        except UnsupportedSnapshotError as error:
            raise ProjectError("unsupported_snapshot", "이 파일은 전용 필터·LFS 저장 경로가 필요합니다.", 422) from error

    def save(
        self, files: Mapping[str, bytes | FileSnapshot | None], expected: Mapping[str, str | None], *,
        operation_id: str, request_id: str, idempotency_key: str, fingerprint: str,
        message: str, authorize: Callable[[], None] | None = None,
        publish_authorize: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        self._require_writable()
        for value in (operation_id, request_id, idempotency_key, fingerprint):
            self._text(value)
        if not isinstance(message, str) or not message.strip() or "\0" in message:
            raise ProjectError("invalid_request", "커밋 설명을 입력해 주세요.")
        captured = dict(files)
        for path, content in captured.items():
            self._path(path)
            if content is not None and not isinstance(content, (bytes, FileSnapshot)):
                raise ProjectError("invalid_content", "저장 내용은 변경 불가능한 bytes여야 합니다.")
            if isinstance(content, FileSnapshot):
                if content.root != self.state / "snapshots":
                    raise ProjectError("invalid_path", "다른 프로젝트·외부 파일의 snapshot은 사용할 수 없습니다.")
                try:
                    self.snapshots._validate_media(path, content)
                except ValueError as error:
                    raise ProjectError("invalid_path", "검증한 미디어 해시에 해당하는 경로가 필요합니다.") from error
                content.verify()
        if not set(captured).issubset(expected):
            raise ProjectError("expected_digest_required", "저장 대상의 기대 digest가 필요합니다.")
        for path, value in expected.items():
            self._path(path)
            if value is not None and (not isinstance(value, str) or not _DIGEST.fullmatch(value)):
                raise ProjectError("invalid_digest", "파일 전체 SHA256 digest를 지정해 주세요.")
        with self.locked():
            if authorize is not None:
                authorize()
            previous = self.lookup(idempotency_key, request_id, fingerprint)
            if previous is not None:
                return previous
            state = self._load()
            self._recover(state)
            self._check_git(state)
            if any(entry["operation_id"] == operation_id for entry in state["pending"]):
                raise ProjectError("idempotency_conflict", "이미 사용한 Operation-ID입니다.", 409)
            history = self._git("log", "--format=%B", "HEAD").decode("utf-8", "replace")
            if f"Operation-ID: {operation_id}" in history.splitlines():
                raise ProjectError("idempotency_conflict", "이미 사용한 Operation-ID입니다.", 409)
            pending_paths = {path for entry in state["pending"] for path in entry["files"]}
            if pending_paths.intersection(self._external(state)):
                self._problem(state, "recovery_required")
            for path, value in expected.items():
                if self._file_digest(path) != value:
                    raise ProjectError("revision_conflict", "원본이 변경되어 저장하지 않았습니다.", 412)
            changed = {path: content for path, content in captured.items()
                       if digest(content) != self._file_digest(path)}
            lfs_captures = {path: content for path, content in captured.items()
                            if isinstance(content, FileSnapshot) and content.storage_mode == "lfs"}
            if changed:
                # Deduplication of immutable working blobs must not skip the
                # LFS object needed by the exact Git snapshot. Keep the file
                # capture in the queue; recovery skips the equal-hash write
                # and Git LFS clean verifies or recreates the local object.
                changed.update(lfs_captures)
            elif lfs_captures:
                self._preflight(lfs_captures, state["baseline"]["head"])
                for path, content in lfs_captures.items():
                    with self.open_at_commit(state["baseline"]["head"], path) as handle:
                        if handle is None or hash_stream(handle) != (content.sha256, content.size):
                            raise ProjectError("attachment_incomplete", "Git LFS 파일 검증이 완료되지 않았습니다.", 409)
            if set(changed).intersection(state["initial_dirty"]):
                raise ProjectError("external_changes", "앱이 관리하기 전 수정·staging된 대상입니다. 사용자 원본을 먼저 확인해 주세요.", 409)
            for path in changed:
                if path in state["managed"] and self._file_digest(path) != state["managed"][path]:
                    raise ProjectError("external_changes", "외부에서 수정한 원본입니다. 변경을 먼저 확인해 주세요.", 409)
            self._preflight(changed, state["baseline"]["head"])
            entry: dict[str, Any] = {
                "operation_id": operation_id, "request_id": request_id,
                "key": hashlib.sha256(idempotency_key.encode()).hexdigest(),
                "fingerprint": fingerprint, "message": message,
                "generation": state["generation"] + bool(changed),
                "files": {path: (content.descriptor() if isinstance(content, FileSnapshot)
                                 else base64.b64encode(content).decode() if content is not None else None)
                          for path, content in changed.items()},
                "expected": {path: expected[path] for path in changed}, "saved": not changed,
                # When the app accepted this save; the commit receipt keeps it (ADR 0130).
                "saved_at": saved_now(),
            }
            contributor = state.get("local_contributor")
            if contributor is not None and is_external_edit_connection():
                contributor = f"외부 AI 연결자: {contributor}"
            entry["contributor"] = self._contributor_name(contributor) if contributor is not None else None
            if not changed:
                self._noop[entry["key"]] = entry
                result = self._result(entry)
                result["committed"] = True
                for content in captured.values():
                    if isinstance(content, FileSnapshot):
                        self.release_capture(content)
                return result
            state["pending"].append(entry)
            # Admission must leave room for publication and failure diagnostics,
            # while all captured snapshots still remain in the pending queue.
            # Keep saved=False here: it is one byte longer than the final flag.
            self._serialize_state({
                **state,
                "generation": entry["generation"],
                "managed": {**state["managed"],
                            **{path: digest(content) for path, content in changed.items()}},
                "problem": "reconciliation_required",
            })
            self._write_state(state)  # durable intent precedes the first original-file write
            self._recover(state, authorize=publish_authorize)
            for path, content in captured.items():
                if path not in changed and isinstance(content, FileSnapshot):
                    self.release_capture(content)
            from gdp.workspace_events import publish_storage
            fields = {"operation_id": operation_id, "request_id": request_id, "generation": entry["generation"]}
            publish_storage(self, "resource.saved", **fields)
            if any(path.startswith("catalog/") for path in changed):
                publish_storage(self, "catalog.updated", **fields)
            publish_storage(self, "git.commit_queued", **fields)
            return self._result(entry)

    def require_current_write(self) -> None:
        self.require_restore_active()

    def _require_writable(self) -> None:
        self.require_current_write()
        if getattr(self._read_context, "readonly", False):
            raise ProjectError("readonly_operation", "이력 검토에서는 원본·저장 대기 상태를 변경할 수 없습니다.", 409)

    # -- Git-style working changes (ADR 0111) ---------------------------------

    @staticmethod
    def _linked(pending: list[dict[str, Any]]) -> dict[str, frozenset[str]]:
        """Every pending path mapped to the paths that must be committed with it.

        Operations are atomic, and committing a later operation on a file before
        an earlier one would regress its bytes, so every operation touching a
        path joins one closure (union of operation file sets, transitively).
        """
        parent: dict[str, str] = {}

        def find(path: str) -> str:
            while parent[path] != path:
                parent[path] = parent[parent[path]]
                path = parent[path]
            return path

        for entry in pending:
            paths = list(entry["files"])
            for path in paths:
                parent.setdefault(path, path)
            for path in paths[1:]:
                parent[find(path)] = find(paths[0])
        groups: dict[str, set[str]] = {}
        for path in parent:
            groups.setdefault(find(path), set()).add(path)
        return {path: frozenset(groups[find(path)]) for path in parent}

    def head_paths(self, paths: list[str]) -> set[str]:
        """Which of ``paths`` exist in the recorded baseline HEAD (ADR 0120 ``in_head``).

        The caller holds the project lock; nothing is written."""
        if not paths:
            return set()
        for path in paths:
            self._path(path)
        return self._head_paths(self._load()["baseline"]["head"], paths)

    def pending_deletions(self) -> tuple[str, set[str]]:
        """The recorded HEAD and the files the uncommitted queue deletes that exist in it.

        Restoring such a file from HEAD is an ordinary new save (ADR 0120 되살리기). The caller
        holds the project lock; nothing is written."""
        state = self._load()
        final: dict[str, Any] = {}
        for entry in state["pending"]:
            final.update(entry["files"])
        head = state["baseline"]["head"]
        return head, self._head_paths(head, sorted(path for path, value in final.items() if value is None))

    def blob_storage_mode(self, blob_path: str) -> str:
        """``lfs`` or ``plain_git`` for a content-hash media path, from the current attributes."""
        self._path(blob_path)
        with self.read_batch():
            attributes = self._git("check-attr", "-z", "--stdin", "filter", data=blob_path.encode() + b"\0").split(b"\0")
        return "lfs" if attributes[2] == b"lfs" else "plain_git"

    def capture_from_commit(self, oid: str, relative: str, *, sha256: str, size: int, storage_mode: str) -> FileSnapshot:
        """Capture a committed media file (LFS resolved and verified) like a completed upload.

        Used only to restore a content file whose uncommitted deletion is being undone; the
        stream's hash and size must match the asset metadata. Release with ``release_capture``."""
        self._require_writable()
        try:
            captured = FileSnapshot(self.state / "snapshots", os.urandom(32).hex(), sha256, size, storage_mode)
        except (TypeError, ValueError) as error:
            raise ProjectError("invalid_content", "미디어 해시·크기·저장 방식을 확인해 주세요.") from error
        with self.locked():
            self._require_writable()
            private_directory(captured.root)
            descriptor, name = tempfile.mkstemp(prefix="capture-", dir=captured.root)
            temporary = Path(name)
            try:
                with os.fdopen(descriptor, "wb") as target, self.open_at_commit(oid, relative) as original:
                    if original is None:
                        raise ProjectError("asset_blob_missing", "HEAD에 미디어 내용 파일이 없어 되살릴 수 없습니다.", 409)
                    hasher = hashlib.sha256()
                    count = 0
                    while chunk := original.read(CHUNK_SIZE):
                        count += len(chunk)
                        if count > captured.size:
                            break
                        hasher.update(chunk)
                        target.write(chunk)
                    if (hasher.hexdigest(), count) != (sha256, size):
                        raise ProjectError("asset_blob_missing", "HEAD의 미디어 내용이 미디어 정보와 달라 되살릴 수 없습니다.", 409)
                    target.flush()
                    os.fsync(target.fileno())
                self._require_writable()
                os.replace(temporary, captured.path)
                _fsync_directory(captured.root)
            finally:
                temporary.unlink(missing_ok=True)
            return captured

    def _same_as_head(self, head: str, values: dict[str, Any]) -> set[str]:
        """Which saved files (path → journal value) hold exactly the HEAD file's content.

        Inline bytes compare Git object IDs; an LFS capture compares the HEAD pointer; a plain
        capture is hashed only when its size matches. A file deleted and then restored shows
        as unchanged this way and its commit records nothing (ADR 0120 되살리기)."""
        if not values:
            return set()
        paths = sorted(values)
        output = self._git("cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
                           data=b"".join(f"{head}:{path}\n".encode() for path in paths))
        same: set[str] = set()
        for path, line in zip(paths, output.decode("utf-8", "replace").splitlines(), strict=False):
            parts = line.split()
            if len(parts) != 3 or parts[1] != "blob":
                continue
            oid, size = parts[0], int(parts[2])
            algorithm = hashlib.sha1 if len(oid) == 40 else hashlib.sha256
            value = values[path]
            if isinstance(value, str):
                data = base64.b64decode(value)
                if size == len(data) and algorithm(f"blob {len(data)}\0".encode() + data).hexdigest() == oid:
                    same.add(path)
                continue
            if not isinstance(value, dict):
                continue
            if value.get("storage_mode") == "lfs":
                if size > 1024:
                    continue
                pointer = self._git("cat-file", "blob", oid)
                expected = (f"version https://git-lfs.github.com/spec/v1\noid sha256:{value['sha256']}\n"
                            f"size {value['size']}\n").encode()
                if pointer == expected:
                    same.add(path)
                continue
            if size != value.get("size"):
                continue
            hasher = algorithm(f"blob {size}\0".encode())
            try:
                with regular_file(self.state / "snapshots" / str(value["ref"]), private=True) as handle:
                    while chunk := handle.read(CHUNK_SIZE):
                        hasher.update(chunk)
            except (OSError, ProjectError):
                continue
            if hasher.hexdigest() == oid:
                same.add(path)
        return same

    def _head_paths(self, head: str, paths: list[str]) -> set[str]:
        """Which of ``paths`` exist as files in ``head`` (one batch Git call)."""
        if not paths:
            return set()
        output = self._git("cat-file", "--batch-check=%(objecttype)",
                           data=b"".join(f"{head}:{path}\n".encode() for path in paths))
        lines = output.decode("utf-8", "replace").splitlines()
        return {path for path, line in zip(paths, lines, strict=False) if line == "blob"}

    def document_sources(self, oid: str, paths: list[str]) -> dict[str, bytes]:
        """Committed document originals at ``oid`` in one Git call; absent paths are left out.

        Only ``docs/`` text originals: media and LFS content never go through this read."""
        if not _OID.fullmatch(oid):
            raise ProjectError("invalid_commit", "전체 Git 커밋 ID를 지정해 주세요.")
        wanted = [path for path in dict.fromkeys(paths) if path.startswith("docs/") and "\n" not in path]
        if not wanted:
            return {}
        output = self._git("cat-file", "--batch", data=b"".join(f"{oid}:{path}\n".encode() for path in wanted))
        found: dict[str, bytes] = {}
        offset = 0
        for path in wanted:
            end = output.index(b"\n", offset)
            header = output[offset:end].split(b" ")
            offset = end + 1
            if len(header) == 3 and header[2].isdigit() and len(header[0]) == len(oid):
                size = int(header[2])
                if header[1] == b"blob":
                    found[path] = output[offset:offset + size]
                offset += size + 1
        return found

    def removed_documents(self) -> tuple[str, dict[str, bytes], dict[str, bytes]]:
        """The recorded HEAD and the originals of document files the uncommitted queue removes.

        The first map is HEAD's content; the second is the last queued content of files that were
        created and removed (or renamed) before any commit. Nothing is written."""
        with self._read_locked():
            state = self._load()
            final: dict[str, Any] = {}
            last: dict[str, str] = {}
            for entry in state["pending"]:
                for path, value in entry["files"].items():
                    if path.startswith("docs/") and path.endswith(".md"):
                        final[path] = value
                        if isinstance(value, str):
                            last[path] = value
            removed = sorted(path for path, value in final.items() if value is None)
            head = state["baseline"]["head"]
            committed = self.document_sources(head, removed)
            return head, committed, {path: base64.b64decode(last[path]) for path in removed
                                     if path not in committed and path in last}

    def working_changes(self) -> dict[str, Any]:
        """Saved but uncommitted files, as one consistent read (no new commit).

        Recovery runs exactly as ``status()`` does; nothing else is written.
        """
        with self._read_locked():
            state = self._load()
            if not getattr(self._read_context, "readonly", False):
                try:
                    self._recover(state)
                except ProjectError as error:
                    if error.code not in {"recovery_required", "reconciliation_required"}:
                        raise
            status = self._status(state)
            linked = self._linked(state["pending"])
            operations: dict[str, list[str]] = {}
            touched: dict[str, list[PendingOperation]] = {}
            final: dict[str, Any] = {}
            for entry in state["pending"]:
                described = pending_operation(entry)
                for path, value in entry["files"].items():
                    operations.setdefault(path, []).append(entry["operation_id"])
                    touched.setdefault(path, []).append(described)
                    final[path] = value
            head = state["baseline"]["head"]
            paths = sorted(operations)
            existing = self._head_paths(head, paths)
            same = self._same_as_head(head, {path: final[path] for path in paths
                                             if path in existing and final[path] is not None})
            files = []
            for path in paths:
                value = final[path]
                size = (None if value is None else int(value["size"]) if isinstance(value, dict)
                        else len(value) * 3 // 4 - value[-2:].count("="))
                files.append({
                    "path": path,
                    "change": "deleted" if value is None else "modified" if path in existing else "added",
                    "size_bytes": size,
                    "operation_ids": operations[path],
                    "linked_paths": sorted(linked[path] - {path}),
                    "saved": all(entry["saved"] for entry in state["pending"] if path in entry["files"]),
                    "same_as_head": path in same,
                    **saved_facts(touched[path]),
                })
            return {"generation": state["generation"], "head": head, "status": status, "files": files}

    @contextmanager
    def working_source(self, relative: str) -> Iterator[tuple[str, bytes | FileSnapshot | None, bool]]:
        """The saved content a commit would record for one pending path.

        Yields ``(baseline_head, saved_content, existed_at_head)`` under the read
        lock; ``None`` content means the save deletes the file.
        """
        self._path(relative)
        with self._read_locked():
            state = self._load()
            entries = [entry for entry in state["pending"] if relative in entry["files"]]
            if not entries:
                raise ProjectError("change_missing", "커밋 전 변경 목록에 없는 파일입니다. 목록을 새로 고쳐 주세요.", 404)
            content = self._decode(entries[-1])[relative]
            head = state["baseline"]["head"]
            yield head, content, relative in self._head_paths(head, [relative])

    def commit_trailers(self, operation_ids: list[str], *, expected_generation: int) -> str:
        """Receipt lines a commit of these queued operations would carry, in queue order.

        A read for a commit preview (ADR 0121): nothing is recovered or written. A newer
        generation than the listed one is ``changes_changed`` so the preview is read again.
        """
        wanted = set(operation_ids)
        with self._read_locked():
            state = self._load()
            if state["generation"] != expected_generation:
                raise ProjectError("changes_changed", "확인한 뒤 새 저장이 생겼습니다. 변경 사항을 다시 확인해 주세요.", 412,
                                   details={"reason": "generation", "head": state["baseline"]["head"],
                                            "generation": state["generation"]})
            return "".join(operation_trailers(entry) for entry in state["pending"] if entry["operation_id"] in wanted)

    def commit_selected(
        self, paths: list[str] | None, message: str, *, expected_generation: int,
        idempotency_key: str | None = None, authorize: Callable[[], None] | None = None,
        expected_head: str | None = None, via: str | None = None, refuse_external: bool = False,
    ) -> dict[str, Any]:
        """Record the saved bytes of the selected files as one user commit (ADR 0111).

        The selection must be closed: every queued operation touching a selected
        path must have all its files selected. The commit message is the user's
        text plus the receipt trailers of every included operation in queue
        order; a single operation keeps the exact single-operation format.
        Unselected operations stay queued in their relative order.

        The planning MCP (ADR 0121) uses the same path with optional checks: ``paths=None``
        selects every pending file after the replay check and the generation check, so a
        retry of "everything" returns the first result; ``expected_head`` must equal the
        recorded HEAD; ``via`` is the app paragraph (``commit_via_paragraph``) placed
        between the user's text and the receipts; ``refuse_external`` refuses any change
        made outside the app, not only one on a pending path. Without them the web
        request, fingerprint and message are exactly as before.
        """
        self._require_writable()
        if paths is not None and (not isinstance(paths, list) or not paths or len(paths) > 10000
                                  or any(not isinstance(path, str) for path in paths)
                                  or len(set(paths)) != len(paths)):
            raise ProjectError("invalid_commit_paths", "커밋할 파일을 하나 이상 골라 주세요.", 422)
        for path in paths or []:
            self._path(path)
        text = commit_message(message)
        if type(expected_generation) is not int or expected_generation < 0:
            raise ProjectError("invalid_commit_paths", "확인한 변경 목록의 세대가 필요합니다.", 422)
        if expected_head is not None and not _OID.fullmatch(expected_head):
            raise ProjectError("invalid_commit_paths", "확인한 기준 커밋 ID가 올바르지 않습니다.", 422)
        if via is not None and (not via.strip() or "\n\n" in via
                                or not all(is_receipt_line(line) for line in via.split("\n"))):
            raise ValueError("The commit route paragraph must be app receipt lines")
        key_hash = hashlib.sha256(idempotency_key.encode()).hexdigest() if idempotency_key is not None else None
        request: dict[str, Any] = {"paths": sorted(paths) if paths is not None else None, "message": text,
                                   "generation": expected_generation}
        if paths is None or expected_head is not None or via is not None or refuse_external:
            # The web request keeps its exact earlier fingerprint.
            request.update(head=expected_head, via=via, refuse_external=refuse_external)
        fingerprint = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        with self.locked():
            if authorize is not None:
                authorize()
            state = self._load()
            receipts = state.get("commit_receipts", [])
            if not isinstance(receipts, list):
                raise ProjectError("recovery_required", "커밋 영수증 형식을 확인해야 합니다.", 409)
            if key_hash is not None:
                for receipt in receipts:
                    if isinstance(receipt, dict) and receipt.get("key") == key_hash:
                        if receipt.get("fingerprint") != fingerprint:
                            raise ProjectError("idempotency_conflict", "이미 처리한 요청 식별자를 다른 커밋에 사용할 수 없습니다.", 409)
                        if not isinstance(receipt.get("result"), dict):
                            raise ProjectError("recovery_required", "커밋 영수증 형식을 확인해야 합니다.", 409)
                        return {**copy.deepcopy(receipt["result"]), "status": self._status(state)}
            self._recover(state, authorize=authorize)
            current = {"head": state["baseline"]["head"], "generation": state["generation"]}
            if state["generation"] != expected_generation:
                raise ProjectError("changes_changed", "확인한 뒤 새 저장이 생겼습니다. 변경 사항을 다시 확인해 주세요.", 412,
                                   details={"reason": "generation", **current})
            if expected_head is not None and state["baseline"]["head"] != expected_head:
                raise ProjectError("changes_changed", "확인한 뒤 기준 커밋이 바뀌었습니다. 변경 사항을 다시 확인해 주세요.", 412,
                                   details={"reason": "head", **current})
            if refuse_external and (external := self._external(state)):
                raise ProjectError("commit_blocked", "앱 밖에서 바뀐 파일이 있어 커밋하지 않았습니다. 원본은 보존됩니다.", 409,
                                   details={"reasons": ["external_changes"], "paths": sorted(external)})
            linked = self._linked(state["pending"])
            if paths is None:
                if not linked:
                    raise ProjectError("nothing_to_commit", "커밋할 커밋 전 변경이 없습니다.", 409, details=current)
                paths = sorted(linked)
            selection = set(paths)
            if not selection.issubset(linked):
                raise ProjectError("changes_changed", "고른 파일 중 커밋 전 변경이 아닌 파일이 있습니다. 목록을 새로 고쳐 주세요.", 412)
            required = set().union(*(linked[path] for path in selection))
            if required != selection:
                missing = sorted(required - selection)
                raise ProjectError("linked_files_required", "함께 저장된 파일을 같이 커밋해야 합니다.", 409,
                                   details={"paths": missing})
            included = [entry for entry in state["pending"] if selection.intersection(entry["files"])]
            if not all(entry["saved"] for entry in included):
                self._problem(state, "recovery_required")
            self._check_git(state)
            pending_paths = {path for entry in state["pending"] for path in entry["files"]}
            if pending_paths.intersection(self._external(state)):
                self._problem(state, "recovery_required")
            trailers = "".join(operation_trailers(entry) for entry in included)
            full = text + "\n\n" + (via + "\n\n" if via is not None else "") + trailers
            files = self._final_files(included)
            if authorize is not None:
                authorize()
            try:
                self._require_writable()
                oid = self.snapshots.commit(files, state["baseline"]["head"], full)
            except SnapshotConflictError:
                self._problem(state, "reconciliation_required")
            except SnapshotError as error:
                raise ProjectError("commit_failed", "파일은 저장돼 있지만 커밋하지 못했습니다. 다시 시도해 주세요.", 503) from error
            self._complete_commit(state, included, oid)
            result = {
                "commit_oid": oid, "paths": sorted(selection),
                "operations": [{"operation_id": entry["operation_id"], "request_id": entry["request_id"],
                                "generation": entry["generation"]} for entry in included],
            }
            if key_hash is not None:
                state["commit_receipts"] = [*receipts, {"key": key_hash, "fingerprint": fingerprint,
                                                        "result": result}][-MAX_COMMIT_RECEIPTS:]
            self._write_state(state)
            for entry in included:
                self._release_snapshots(entry, state)
            from gdp.workspace_events import publish_storage
            for entry in included:
                publish_storage(self, "git.committed", operation_id=entry["operation_id"],
                                request_id=entry["request_id"], generation=entry["generation"])
            return {**copy.deepcopy(result), "status": self._status(state)}
