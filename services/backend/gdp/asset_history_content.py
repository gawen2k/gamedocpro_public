"""Verified immutable historical media, without checkout, fetch or current fallback."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from gdp.assets import detected_media
from gdp.blob_files import regular_file
from gdp.contracts import Asset
from gdp.project_config import ProjectError, safe_path
from gdp.asset_history_git import AssetHistoryGitReader
from gdp.storage import WorkspaceStorage

MAX_PLAIN_BYTES = 8 * 1024 * 1024
MAX_LFS_BYTES = 128 * 1024 * 1024
MAX_ATTRIBUTE_BYTES = 65536
_POINTER = re.compile(rb"version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize ([0-9]{1,20})\n\Z")


@contextmanager
def git_only(storage: WorkspaceStorage) -> Iterator[None]:
    """Forbid accidental M1 publication without loading/initializing a journal."""
    previous = getattr(storage._read_context, "readonly", None)
    storage._read_context.readonly = True
    try:
        yield
    finally:
        if previous is None: delattr(storage._read_context, "readonly")
        else: storage._read_context.readonly = previous


def _error(code: str, message: str, status: int = 409) -> ProjectError:
    return ProjectError("asset_history_" + code, message, status)


def _matches(pattern: str, candidate: str) -> bool:
    if pattern.startswith("//"):
        raise _error("unsupported_attributes", "중복 slash의 과거 attributes glob은 임의 정규화하지 않습니다.")
    pattern = pattern.removeprefix("/")
    if pattern.endswith("/"): return False
    pieces = pattern.split("/")
    if any(part in {"", ".", ".."} or "**" in part and part != "**" for part in pieces):
        raise _error("unsupported_attributes", "지원 범위 밖의 과거 attributes glob입니다.")
    # Keep untrusted attributes out of a backtracking regular expression.
    # Canonical content paths have four components; the DP retains at most
    # that many states even for a 64 KiB pattern containing repeated **/.
    components = candidate.split("/")
    states = [True] + [False] * len(components)
    for index, part in enumerate(pieces):
        if part == "**":
            # A trailing /** selects descendants, not the directory itself.
            # An interior **/ may select zero directories.
            current = [states[0] if index < len(pieces) - 1 else False]
            for position in range(1, len(states)):
                current.append(current[-1] or states[position if index < len(pieces) - 1 else position - 1])
        else:
            current = [False] + [states[position] and _component_matches(part, component)
                                 for position, component in enumerate(components)]
        states = current
    return states[-1]


def _component_matches(pattern: str, candidate: str) -> bool:
    """Match literal characters and * in O(pattern × candidate), no recursion."""
    if "*" not in pattern:
        return pattern == candidate
    if len(pattern) - pattern.count("*") > len(candidate):
        return False
    position = matched = 0
    star = -1
    retry = 0
    while matched < len(candidate):
        if position < len(pattern) and pattern[position] != "*" and pattern[position] == candidate[matched]:
            position += 1
            matched += 1
        elif position < len(pattern) and pattern[position] == "*":
            star, retry = position, matched
            position += 1
        elif star >= 0:
            position = star + 1
            retry += 1
            matched = retry
        else:
            return False
    return all(character == "*" for character in pattern[position:])


def historical_filter(reader: AssetHistoryGitReader, commit_oid: str, path: str) -> str:
    """Interpret a deliberately closed subset of committed attributes only.

    No working-tree/info/global attributes, macros, Git clean/smudge helpers,
    external filters or temporary index can change these historical bytes.
    """
    parts = path.split("/")
    if (len(parts) != 4 or parts[:2] != ["assets", "blobs"]
            or not re.fullmatch(r"[0-9a-f]{2}", parts[2])
            or not re.fullmatch(r"[0-9a-f]{64}\.[a-z0-9]{1,10}", parts[3])):
        raise _error("invalid_content", "과거 미디어의 고정 원문 경로를 확인할 수 없습니다.", 422)
    selected = "unspecified"
    for depth in range(4):
        directory = "/".join(parts[:depth])
        attribute_path = (directory + "/" if directory else "") + ".gitattributes"
        entry = reader.tree_entry(commit_oid, attribute_path)
        if entry is None:
            continue
        mode, kind, oid = entry
        if mode not in {"100644", "100755"} or kind != "blob":
            raise _error("unsupported_attributes", "일반 Git attributes 원문만 지원합니다.")
        raw = reader.object_bytes(oid, MAX_ATTRIBUTE_BYTES)
        try:
            source = raw.decode("utf-8")
        except UnicodeError as error:
            raise _error("unsupported_attributes", "과거 Git attributes의 문자 형식을 지원하지 않습니다.") from error
        if len(source.splitlines()) > 1024:
            raise _error("budget", "과거 attributes 규칙 수가 한도를 넘었습니다.", 413)
        relative = "/".join(parts[depth:])
        for line in source.split("\n"):
            reader._budget()
            line = line.strip(" \t\r")
            if not line or line.startswith("#"):
                continue
            tokens = line.split()
            pattern = tokens[0]
            if (len(tokens) < 2 or not line.isascii() or pattern.startswith(("!", "[attr]", '"'))
                    or any(character in pattern for character in ('\\', '"', '[', ']', '?'))
                    or any(ord(character) < 32 for character in line)):
                raise _error("unsupported_attributes", "지원 범위 밖의 과거 attributes 규칙입니다. 원문을 임의 해석하지 않습니다.")
            candidate = relative if "/" in pattern else PurePosixPath(relative).name
            matches = _matches(pattern, candidate)
            reader._budget()
            if not matches:
                continue
            for token in tokens[1:]:
                if token == "filter=lfs": selected = "lfs"
                elif token == "-filter": selected = "unset"
                elif token == "!filter": selected = "unspecified"
                elif token == "filter" or token.startswith("filter="):
                    raise _error("unsupported_filter", "과거 미디어의 사용자 정의 Git 필터는 실행하거나 우회하지 않습니다.")
                elif not re.fullmatch(r"[-!]?[A-Za-z][A-Za-z0-9_.-]*(?:=[A-Za-z0-9_.:/+-]+)?", token):
                    raise _error("unsupported_attributes", "지원 범위 밖의 과거 attributes 값입니다.")
    return selected


def _lfs_path(reader: AssetHistoryGitReader, sha256: str) -> Path:
    common, _ = reader._git("rev-parse", "--git-common-dir", limit=4096)
    try:
        directory = Path(common.decode("utf-8").strip())
        if not directory.is_absolute(): directory = reader.storage.repo / directory
        directory = safe_path(directory).resolve(strict=True)
        root = directory / "lfs"
        configured, code = reader._git("config", "--null", "--get-all", "lfs.storage", limit=8192, allowed=(0, 1))
        if code == 0:
            for value in configured.split(b"\0"):
                if not value: continue
                candidate = Path(value.decode("utf-8"))
                if not candidate.is_absolute(): candidate = reader.storage.repo / candidate
                if candidate.absolute() != root:
                    raise _error("unsupported_lfs_storage", "프로젝트 Git의 기본 로컬 LFS 저장소만 조회할 수 있습니다.")
        return safe_path(root / "objects" / sha256[:2] / sha256[2:4] / sha256)
    except ProjectError:
        raise
    except (OSError, ValueError, UnicodeError) as error:
        raise _error("content_missing", "과거 로컬 LFS 객체의 저장 위치를 확인할 수 없습니다.") from error


@dataclass
class VerifiedAssetContent:
    stream: BinaryIO
    reader: AssetHistoryGitReader
    authorize: Callable[[], None]
    asset: Asset
    asset_id: str
    head_oid: str
    commit_oid: str
    storage_mode: str
    size: int
    sha256: str
    prefix: bytes
    closed: bool = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.stream.close()

    def check_publication(self) -> None:
        try:
            self.reader.check_publication(self.head_oid)
        finally:
            self.authorize()

    def chunks(self, start: int, length: int) -> Iterator[bytes]:
        try:
            self.stream.seek(start)
            remaining = length
            while remaining:
                # Permission remains current throughout publication. Hash and
                # pinned HEAD/deadline were verified before response headers;
                # slow network transfer does not extend the verification work.
                self.authorize()
                block = self.stream.read(min(262144, remaining))
                if not block:
                    raise _error("content_changed", "검증한 과거 원문을 끝까지 전송하지 못했습니다.")
                remaining -= len(block)
                yield block
        finally:
            self.close()

    def media_type(self, download: bool) -> tuple[str, bool]:
        kind, mime, _ = detected_media(self.prefix)
        inline = not download and kind != "file" and kind == self.asset.kind and mime == self.asset.blob.mime_type
        return (mime if inline else "application/octet-stream"), inline


def _verified_content(
    reader: AssetHistoryGitReader, asset_id: str, head_oid: str, commit_oid: str,
    authorize: Callable[[], None] | None = None,
) -> VerifiedAssetContent:
    check = authorize or (lambda: None)
    check()
    output: BinaryIO | None = None
    complete = False
    try:
        version = reader.selected_version(asset_id, head_oid, commit_oid)
        asset = Asset.model_validate(version["asset"])
        oid = version["content_blob_oid"]
        if oid is None:
            raise _error("content_missing", "선택한 Git 버전의 미디어 원본이 없습니다. 현재 파일로 대체하지 않습니다.")
        mode = historical_filter(reader, commit_oid, version["blob_path"])
        expected_size, expected_sha = asset.blob.size_bytes, asset.blob.sha256
        storage_mode = "lfs" if mode == "lfs" else "plain_git"
        cap = MAX_LFS_BYTES if storage_mode == "lfs" else MAX_PLAIN_BYTES
        if expected_size > cap:
            raise _error("content_budget", "과거 미디어 원본이 열기 크기 한도를 넘었습니다.", 413)
        output = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
        hasher, size, prefix = hashlib.sha256(), 0, bytearray()

        def consume(block: bytes) -> None:
            nonlocal size
            reader._budget()
            check()
            size += len(block)
            if size > expected_size or size > cap:
                raise _error("content_integrity", "과거 원문의 실제 크기가 metadata와 다릅니다.")
            hasher.update(block)
            if len(prefix) < 512: prefix.extend(block[:512 - len(prefix)])
            assert output is not None
            output.write(block)

        if storage_mode == "lfs":
            pointer = reader.object_bytes(oid, 1024)
            matched = _POINTER.fullmatch(pointer)
            if matched is None or (matched[1].decode(), int(matched[2])) != (expected_sha, expected_size):
                raise _error("content_integrity", "과거 LFS 포인터의 hash·크기가 당시 metadata와 다릅니다.")
            path = _lfs_path(reader, expected_sha)
            try:
                with regular_file(path) as handle:
                    before = os.fstat(handle.fileno())
                    if before.st_size != expected_size:
                        raise _error("content_integrity", "과거 로컬 LFS 원문의 크기가 다릅니다.")
                    while block := handle.read(min(262144, expected_size - size + 1)):
                        consume(block)
                    after, current = os.fstat(handle.fileno()), path.stat(follow_symlinks=False)
                    identity = lambda info: (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
                    if identity(before) != identity(after) or identity(after) != identity(current):
                        raise _error("content_changed", "과거 로컬 LFS 원문이 검증 중 바뀌었습니다.")
            except FileNotFoundError as error:
                raise _error("content_missing", "과거 로컬 LFS 원문이 없습니다. 원격 fetch나 현재 파일 대체는 하지 않습니다.") from error
            except OSError as error:
                raise _error("content_missing", "과거 로컬 LFS 원문을 안전하게 읽을 수 없습니다.") from error
        else:
            source = reader.object_bytes(oid, MAX_PLAIN_BYTES)
            for offset in range(0, len(source), 262144): consume(source[offset:offset + 262144])
        if size != expected_size or hasher.hexdigest() != expected_sha:
            raise _error("content_integrity", "과거 원문의 실제 SHA256·크기가 당시 metadata와 다릅니다.")
        output.seek(0)
        result = VerifiedAssetContent(output, reader, check, asset, asset_id, head_oid, commit_oid,
            storage_mode, size, expected_sha, bytes(prefix))
        result.check_publication()
        complete = True
        return result
    finally:
        try:
            check()
        except BaseException:
            if output is not None: output.close()
            raise
        if not complete and output is not None: output.close()


def verified_content(reader: AssetHistoryGitReader, asset_id: str, head_oid: str, commit_oid: str,
                     authorize: Callable[[], None] | None = None) -> VerifiedAssetContent:
    with git_only(reader.storage):
        return _verified_content(reader, asset_id, head_oid, commit_oid, authorize)
