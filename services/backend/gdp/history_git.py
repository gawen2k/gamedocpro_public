"""Bounded Git-only document history reader, with no workspace publication.

Only Git objects reachable from a pinned current HEAD are consulted. Source,
index, refs, pending operations, and permanent history remain untouched.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

from gdp.history_projection import (
    MAX_DOCUMENT_BYTES, MAX_DOCUMENT_PATHS, MAX_SNAPSHOT_BYTES,
    HistorySnapshot, document_change, document_version, snapshot_from_versions,
)
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage

MAX_SCAN_COMMITS = 100
MAX_REQUEST_OBJECT_BYTES = 32 * 1024 * 1024
MAX_TREE_BYTES = 1024 * 1024
MAX_COMMIT_BYTES = 64 * 1024
MAX_RAW_DIFF_BYTES = 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 20
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_DOC_ID = re.compile(r"doc_[A-Za-z0-9][A-Za-z0-9_-]*\Z")


class HistoryGitReader:
    def __init__(self, storage: WorkspaceStorage) -> None:
        self.storage = storage
        self._deadline = time.monotonic() + REQUEST_TIMEOUT_SECONDS
        self._object_bytes = 0
        self._blobs: dict[str, bytes] = {}
        self._versions: dict[tuple[str, str], dict[str, Any]] = {}
        self._snapshots: dict[str, HistorySnapshot] = {}
        self._commits: dict[str, dict[str, Any]] = {}

    def _budget(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise ProjectError("history_budget", "Git 이력 조회 시간 한도를 넘었습니다. 범위를 줄여 주세요.", 413)
        return remaining

    def _git(self, *args: str, limit: int, allowed: tuple[int, ...] = (0,)) -> tuple[bytes, int]:
        """Bound both pipes while the child runs, rather than after capture."""
        remaining = self._budget()
        environment = self.storage._git_environment()
        environment["LC_ALL"] = "C"
        buffers = [bytearray(), bytearray()]
        overflow = threading.Event()
        try:
            child = subprocess.Popen(
                ["git", "--no-pager", "-c", f"core.hooksPath={os.devnull}",
                 "-c", "core.fsmonitor=false", "-c", "core.splitIndex=false",
                 "-c", "core.pager=cat", "-c", f"core.attributesFile={os.devnull}",
                 "-c", "diff.external=", "-c", f"diff.orderFile={os.devnull}",
                 "-c", "protocol.allow=never", *args],
                cwd=self.storage.repo, env=environment, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except OSError as error:
            raise ProjectError("history_git_unavailable", "Git 이력 조회 실행을 시작하지 못했습니다.", 503) from error

        def read(pipe: Any, position: int, cap: int) -> None:
            try:
                while chunk := pipe.read(8192):
                    available = cap - len(buffers[position])
                    buffers[position].extend(chunk[:max(0, available)])
                    if len(chunk) > available:
                        overflow.set()
                        child.kill()
                        break
            finally:
                pipe.close()

        assert child.stdout is not None and child.stderr is not None
        readers = [threading.Thread(target=read, args=(child.stdout, 0, limit), daemon=True),
                   threading.Thread(target=read, args=(child.stderr, 1, 64 * 1024), daemon=True)]
        for reader in readers:
            reader.start()
        try:
            status = child.wait(timeout=remaining)
        except subprocess.TimeoutExpired as error:
            child.kill()
            child.wait()
            raise ProjectError("history_budget", "Git 이력 조회 시간 한도를 넘었습니다. 범위를 줄여 주세요.", 413) from error
        finally:
            for reader in readers:
                reader.join(timeout=1)
        if overflow.is_set():
            raise ProjectError("history_budget", "Git 이력 출력이 조회 한도를 넘었습니다.", 413)
        if status not in allowed:
            raise ProjectError("history_git_failed", "Git 이력 원문을 확인하지 못했습니다. 원본은 보존됩니다.", 503)
        self._object_bytes += len(buffers[0])
        if self._object_bytes > MAX_REQUEST_OBJECT_BYTES:
            raise ProjectError("history_budget", "요청의 전체 Git 객체 출력이 조회 크기 한도를 넘었습니다.", 413)
        self._budget()
        return bytes(buffers[0]), status

    @staticmethod
    def _oid(value: str, name: str = "commit") -> str:
        if not isinstance(value, str) or not _OID.fullmatch(value):
            raise ProjectError(f"history_invalid_{name}", "전체 Git 커밋 ID를 지정해 주세요.", 400)
        return value

    def _head(self) -> str | None:
        raw, status = self._git("rev-parse", "--verify", "HEAD^{commit}", limit=256, allowed=(0, 128))
        if status == 128:
            # An unborn branch is distinct from a missing/corrupt object.
            branch, branch_status = self._git("symbolic-ref", "--quiet", "HEAD", limit=4096, allowed=(0, 1))
            if branch_status != 0 or not branch.startswith(b"refs/heads/"):
                raise ProjectError("history_git_failed", "프로젝트 HEAD 이력을 확인하지 못했습니다.", 503)
            _, exists_status = self._git("show-ref", "--verify", "--quiet", branch.strip().decode("utf-8"),
                                        limit=256, allowed=(0, 1))
            if exists_status == 0:
                raise ProjectError("history_git_failed", "프로젝트 HEAD 객체를 확인하지 못했습니다.", 503)
            return None
        try:
            return self._oid(raw.strip().decode("ascii"))
        except (UnicodeError, ProjectError) as error:
            raise ProjectError("history_git_failed", "Git HEAD 형식을 확인하지 못했습니다.", 503) from error

    def pin_head(self, head_oid: str | None = None) -> str | None:
        if head_oid is not None:
            self._oid(head_oid)
        current = self._head()
        if head_oid is not None and current != head_oid:
            raise ProjectError("history_head_changed", "Git 이력이 바뀌었습니다. 커밋 목록을 다시 열어 주세요.", 409)
        return current

    def _unchanged(self, head: str | None) -> None:
        if self._head() != head:
            raise ProjectError("history_head_changed", "조회 중 Git 이력이 바뀌었습니다. 목록을 다시 열어 주세요.", 409)

    def check_publication(self, head_oid: str | None) -> None:
        """Recheck the pinned HEAD and shared budget after response validation."""
        if head_oid is not None:
            self._oid(head_oid)
        self._unchanged(head_oid)
        self._budget()

    def _shallow(self) -> bool:
        raw, _ = self._git("rev-parse", "--is-shallow-repository", limit=16)
        if raw.strip() not in {b"true", b"false"}:
            raise ProjectError("history_git_failed", "Git 이력 범위를 확인하지 못했습니다.", 503)
        return raw.strip() == b"true"

    def _object(self, oid: str, kind: str, cap: int) -> bytes:
        self._oid(oid)
        actual, status = self._git("cat-file", "-t", oid, limit=32, allowed=(0, 128))
        if status or actual.strip() != kind.encode("ascii"):
            raise ProjectError("history_invalid_commit", "프로젝트 이력 객체를 찾을 수 없습니다.", 404)
        size, _ = self._git("cat-file", "-s", oid, limit=32)
        try:
            length = int(size.strip())
        except ValueError as error:
            raise ProjectError("history_git_failed", "Git 이력 객체 크기를 확인하지 못했습니다.", 503) from error
        if length < 0 or length > cap or self._object_bytes + length > MAX_REQUEST_OBJECT_BYTES:
            raise ProjectError("history_budget", "Git 이력 객체가 조회 크기 한도를 넘었습니다.", 413)
        raw, _ = self._git("cat-file", kind, oid, limit=cap)
        if len(raw) != length:
            raise ProjectError("history_git_failed", "Git 이력 객체의 전체 원문을 확인하지 못했습니다.", 503)
        return raw

    @staticmethod
    def _person(value: str) -> tuple[str, str, str]:
        identity, separator, time_zone = value.rpartition("> ")
        name, email_separator, email = identity.rpartition(" <")
        if not separator or not email_separator:
            raise ProjectError("history_git_failed", "과거 커밋 작성자 형식을 확인하지 못했습니다.", 422)
        try:
            epoch, zone = time_zone.split(" ", 1)
            if not re.fullmatch(r"[+-][0-9]{4}", zone):
                raise ValueError("invalid offset")
            timestamp = datetime.fromtimestamp(int(epoch), UTC).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError, OSError) as error:
            raise ProjectError("history_git_failed", "과거 커밋 시각을 확인하지 못했습니다.", 422) from error
        return name, email, timestamp

    def _commit(self, oid: str) -> dict[str, Any]:
        if oid in self._commits:
            return self._commits[oid]
        raw = self._object(oid, "commit", MAX_COMMIT_BYTES)
        try:
            headers, delimiter, message = raw.decode("utf-8").partition("\n\n")
        except UnicodeError as error:
            raise ProjectError("history_invalid_commit", "과거 커밋 메시지의 UTF-8 인코딩을 확인해 주세요.", 422) from error
        if not delimiter:
            raise ProjectError("history_invalid_commit", "과거 커밋 원문의 헤더를 확인해 주세요.", 422)
        fields: dict[str, list[str]] = {}
        for line in headers.splitlines():
            if line.startswith(" "):
                continue  # Signature continuations do not replace identity headers.
            field, _, value = line.partition(" ")
            fields.setdefault(field, []).append(value)
        try:
            if any(len(fields.get(name, [])) != 1 for name in ("tree", "author", "committer")):
                raise ValueError("ambiguous commit header")
            tree_oid = self._oid(fields["tree"][0])
            parents = [self._oid(parent) for parent in fields.get("parent", [])]
            if len(parents) > 32 or len(parents) != len(set(parents)):
                raise ValueError("invalid parent list")
            author, email, authored = self._person(fields["author"][0])
            committer, _, committed = self._person(fields["committer"][0])
        except (KeyError, ValueError, ProjectError) as error:
            raise ProjectError("history_invalid_commit", "과거 커밋의 고정 객체 정보를 확인해 주세요.", 422) from error
        value = {"commit_oid": oid, "parent_oids": parents, "author_name": author,
                 "author_email": email, "authored_at": authored, "committer_name": committer,
                 "committed_at": committed, "message": message,
                 "subject": message.split("\n", 1)[0]}
        self._commits[oid] = {**value, "tree_oid": tree_oid}
        return self._commits[oid]

    def _public_commit(self, oid: str) -> dict[str, Any]:
        return {key: value for key, value in self._commit(oid).items() if key != "tree_oid"}

    @staticmethod
    def _document_path(raw: bytes) -> str:
        try:
            path = raw.decode("utf-8")
        except UnicodeError as error:
            raise ProjectError("history_invalid_document", "과거 문서 경로의 UTF-8 인코딩을 확인해 주세요.", 422) from error
        pure = PurePosixPath(path)
        if (not path.startswith("docs/") or not path.endswith(".md") or pure.is_absolute()
                or any(part in {"", ".", ".."} or part.startswith(".") for part in path.split("/"))
                or any(ord(character) < 32 or ord(character) == 127 for character in path)
                or "\\" in path or len(raw) > 4096):
            raise ProjectError("history_invalid_document", "과거 문서 경로가 안전한 조회 형식이 아닙니다.", 422)
        return path

    def _snapshot(self, oid: str | None) -> HistorySnapshot:
        if oid is None:
            return HistorySnapshot({}, {})
        if oid in self._snapshots:
            return self._snapshots[oid]
        commit = self._commit(oid)
        tree, _ = self._git("ls-tree", "-r", "-z", "--full-tree", commit["tree_oid"], "--", "docs/",
                            limit=MAX_TREE_BYTES)
        entries = [entry for entry in tree.split(b"\0") if entry]
        if len(entries) > MAX_DOCUMENT_PATHS:
            raise ProjectError("history_budget", "과거 문서 트리의 경로 수가 조회 한도를 넘었습니다.", 413)
        versions: list[dict[str, Any]] = []
        total = 0
        for entry in entries:
            header, delimiter, raw_path = entry.partition(b"\t")
            if not delimiter:
                raise ProjectError("history_git_failed", "과거 Git 트리의 경로 정보를 확인하지 못했습니다.", 503)
            mode, kind, blob = header.split(b" ")
            if not raw_path.endswith(b".md"):
                continue
            path = self._document_path(raw_path)
            if mode not in {b"100644", b"100755"} or kind != b"blob":
                raise ProjectError("history_invalid_document", "과거 문서는 연결·특수 파일 대신 일반 원본이어야 합니다.", 422)
            blob_oid = self._oid(blob.decode("ascii"))
            if blob_oid not in self._blobs:
                self._blobs[blob_oid] = self._object(blob_oid, "blob", MAX_DOCUMENT_BYTES)
            source = self._blobs[blob_oid]
            total += len(source)
            if total > MAX_SNAPSHOT_BYTES:
                raise ProjectError("history_budget", "과거 문서 트리의 원문 크기가 조회 한도를 넘었습니다.", 413)
            cache_key = (path, blob_oid)
            if cache_key not in self._versions:
                self._versions[cache_key] = document_version(path, blob_oid, source)
            versions.append(self._versions[cache_key])
            self._budget()
        snapshot = snapshot_from_versions(versions)
        self._snapshots[oid] = snapshot
        return snapshot

    def _comparison_snapshot(self, parent: str | None, head: str, shallow: bool) -> HistorySnapshot:
        if shallow and parent is not None:
            _, reachable = self._git("merge-base", "--is-ancestor", parent, head,
                                     limit=256, allowed=(0, 1, 128))
            if reachable != 0:
                raise ProjectError("history_shallow_boundary", "비교할 과거 Git 객체가 로컬 이력 범위에 없습니다. 별도 동기화 후 조회해 주세요.", 409)
        try:
            return self._snapshot(parent)
        except ProjectError as error:
            if shallow and error.code == "history_invalid_commit" and error.status == 404:
                raise ProjectError("history_shallow_boundary", "비교할 과거 Git 객체가 로컬에 없습니다. 별도 동기화 후 조회해 주세요.", 409) from error
            raise

    def _reachable(self, oid: str, head: str) -> None:
        self._commit(oid)
        _, status = self._git("merge-base", "--is-ancestor", oid, head, limit=256, allowed=(0, 1))
        if status:
            raise ProjectError("history_invalid_commit", "현재 프로젝트 HEAD 이력의 커밋만 조회할 수 있습니다.", 404)

    @staticmethod
    def _document_id(value: str) -> str:
        if not isinstance(value, str) or not _DOC_ID.fullmatch(value):
            raise ProjectError("history_invalid_document", "고정 문서 ID를 지정해 주세요.", 400)
        return value

    def list_document(
        self, document_id: str, head_oid: str | None = None, *, limit: int = 20, offset: int = 0,
    ) -> dict[str, Any]:
        self._document_id(document_id)
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or not 0 <= offset <= 1000000:
            raise ProjectError("history_invalid_page", "이력 조회 범위와 페이지를 확인해 주세요.", 400)
        head = self.pin_head(head_oid)
        shallow = self._shallow()
        items: list[dict[str, Any]] = []
        scanned = 0
        more = False
        if head is not None:
            raw, _ = self._git("rev-list", "--first-parent", f"--max-count={MAX_SCAN_COMMITS + 1}",
                               f"--skip={offset}", head, "--", limit=8192)
            commits = [self._oid(line.decode("ascii")) for line in raw.splitlines()]
            for oid in commits[:MAX_SCAN_COMMITS]:
                commit = self._commit(oid)
                parent = commit["parent_oids"][0] if commit["parent_oids"] else None
                before = self._comparison_snapshot(parent, head, shallow)
                after = self._snapshot(oid)
                old, new = before.documents.get(document_id), after.documents.get(document_id)
                source_changed = (old["digest"] if old else None) != (new["digest"] if new else None)
                path_changed = (old["path"] if old else None) != (new["path"] if new else None)
                scanned += 1
                if source_changed or path_changed:
                    items.append({"commit": self._public_commit(oid), "before_path": old["path"] if old else None,
                                  "after_path": new["path"] if new else None,
                                  "source_changed": source_changed, "path_changed": path_changed})
                if len(items) == limit:
                    more = scanned < len(commits)
                    break
            else:
                more = len(commits) > MAX_SCAN_COMMITS
        self._unchanged(head)
        return {"head_oid": head, "document_id": document_id, "scope": "first_parent",
                "items": items, "offset": offset, "limit": limit, "scanned_commits": scanned,
                "next_offset": offset + scanned if more else None, "has_more": more, "shallow": shallow}

    def detail_document(
        self, document_id: str, head_oid: str, commit_oid: str, parent_oid: str | None = None,
    ) -> dict[str, Any]:
        self._document_id(document_id)
        self._oid(head_oid)
        self._oid(commit_oid)
        head = self.pin_head(head_oid)
        assert head is not None
        shallow = self._shallow()
        self._reachable(commit_oid, head)
        commit = self._commit(commit_oid)
        parents: list[str] = commit["parent_oids"]
        if parent_oid is None:
            if len(parents) > 1:
                raise ProjectError("history_parent_required", "병합 커밋은 비교할 직계 부모를 직접 선택해 주세요.", 409)
            parent = parents[0] if parents else None
        else:
            parent = self._oid(parent_oid, "parent")
            if parent not in parents:
                raise ProjectError("history_invalid_parent", "선택한 커밋의 실제 직계 부모만 비교할 수 있습니다.", 409)
        before = self._comparison_snapshot(parent, head, shallow)
        after = self._snapshot(commit_oid)
        projection = document_change(document_id, before, after)
        if projection["before"] is None and projection["after"] is None:
            raise ProjectError("history_document_not_found", "선택한 커밋과 부모에서 이 문서를 찾을 수 없습니다.", 404)
        old, new = projection["before"], projection["after"]
        options = ["--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
                   "--no-indent-heuristic", "--no-relative"]
        if old is not None and new is not None:
            # Paths may be reused by a different ID in the very same commit.
            # Diff the selected document's exact two blobs, never that reuse.
            raw, _ = self._git("diff", *options, old["blob_oid"], new["blob_oid"], limit=MAX_RAW_DIFF_BYTES)
        else:
            selected = old if old is not None else new
            assert selected is not None
            path = selected["path"]
            opposite = after if old is not None else before
            if any(version["path"] == path and identity != document_id
                   for identity, version in opposite.documents.items()):
                raise ProjectError("history_path_reused", "같은 경로를 다른 문서 ID가 재사용한 추가·삭제 비교는 지원하지 않습니다.", 409)
            revisions = [parent, commit_oid] if parent is not None else [commit_oid]
            raw, _ = self._git("diff-tree", "--root", *options, "--no-commit-id", "-r", "-p",
                                *revisions, "--", path, limit=MAX_RAW_DIFF_BYTES)
        try:
            raw_diff = raw.decode("utf-8")
        except UnicodeError as error:
            raise ProjectError("history_invalid_document", "과거 원시 diff의 UTF-8 인코딩을 확인해 주세요.", 422) from error
        self._unchanged(head)
        return {"head_oid": head, "document_id": document_id, "commit": self._public_commit(commit_oid),
                "parent_oid": parent, **projection, "raw_diff": raw_diff, "shallow": shallow}
