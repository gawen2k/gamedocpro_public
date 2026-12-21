"""Bounded Git originals for one fixed sheet, independent of current queries.

The document history transport owns subprocess isolation, object limits and
the pinned HEAD. This reader adds only historical schema/shard discovery.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from gdp.history_git import HistoryGitReader, MAX_RAW_DIFF_BYTES, MAX_SCAN_COMMITS, MAX_TREE_BYTES
from gdp.project_config import ProjectError
from gdp.sheet_codec import parse_schema
from gdp.sheet_history_projection import sheet_change, sheet_version
from gdp.storage import WorkspaceStorage

MAX_SCHEMA_BYTES = 256 * 1024
MAX_SHARD_BYTES = 1024 * 1024
MAX_VERSION_BYTES = 4 * 1024 * 1024
MAX_SCHEMA_INDEX_BYTES = 4 * 1024 * 1024
MAX_PROJECTED_SOURCE_BYTES = 8 * 1024 * 1024
MAX_PROJECTED_ROWS = 4000
MAX_PROJECTED_STORED_CELLS = 40000
MAX_SCHEMA_PATHS = 128
MAX_TREE_PATHS = 8192
_SHEET_ID = re.compile(r"sheet_[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_SHARD = re.compile(r"[0-9a-f]{2}\.jsonl\Z")


@dataclass(frozen=True)
class _SheetTree:
    schemas: dict[str, tuple[str, str, bytes]]
    files: dict[str, str]


class SheetHistoryGitReader(HistoryGitReader):
    def __init__(self, storage: WorkspaceStorage) -> None:
        super().__init__(storage)
        self._sheet_trees: dict[str, _SheetTree] = {}
        self._sheet_versions: dict[tuple[str, str], dict[str, Any] | None] = {}
        self._projection_cache: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._projected_source_bytes = 0
        self._projected_rows = 0
        self._projected_cells = 0

    @staticmethod
    def _sheet_id(value: str) -> str:
        if not isinstance(value, str) or not _SHEET_ID.fullmatch(value):
            raise ProjectError("history_invalid_sheet", "고정 시트 ID를 지정해 주세요.", 400)
        return value

    @staticmethod
    def _sheet_path(raw: bytes) -> str:
        try:
            path = raw.decode("utf-8")
        except UnicodeError as error:
            raise ProjectError("history_invalid_sheet", "과거 시트 경로의 UTF-8 인코딩을 확인해 주세요.", 422) from error
        if (not path.startswith("sheets/") or PurePosixPath(path).is_absolute()
                or any(part in {"", ".", ".."} or part.startswith(".") for part in path.split("/"))
                or any(ord(char) < 32 or ord(char) == 127 for char in path)
                or "\\" in path or len(raw) > 4096):
            raise ProjectError("history_invalid_sheet", "과거 시트 경로가 안전한 조회 형식이 아닙니다.", 422)
        return path

    def _sheet_blob(self, oid: str, cap: int) -> bytes:
        if oid not in self._blobs:
            self._blobs[oid] = self._object(oid, "blob", cap)
        source = self._blobs[oid]
        if len(source) > cap:
            raise ProjectError("history_budget", "과거 시트 원본 파일이 조회 크기 한도를 넘었습니다.", 413)
        return source

    def _sheet_tree(self, oid: str) -> _SheetTree:
        if oid in self._sheet_trees:
            return self._sheet_trees[oid]
        commit = self._commit(oid)
        raw, _ = self._git("ls-tree", "-r", "-z", "--full-tree", commit["tree_oid"], "--", "sheets/",
                           limit=MAX_TREE_BYTES)
        entries = [entry for entry in raw.split(b"\0") if entry]
        if len(entries) > MAX_TREE_PATHS:
            raise ProjectError("history_budget", "과거 시트 트리의 경로 수가 조회 한도를 넘었습니다.", 413)
        files: dict[str, str] = {}
        schema_paths: list[str] = []
        for entry in entries:
            try:
                header, delimiter, encoded = entry.partition(b"\t")
                mode, kind, blob = header.split(b" ")
                if not delimiter:
                    raise ValueError("missing tree path")
                blob_oid = self._oid(blob.decode("ascii"))
                if encoded == b"sheets/.gitkeep":
                    # ProjectStore tracks exactly this empty scaffold in a
                    # newly initialized project. It is not a sheet original.
                    empty = hashlib.new("sha1" if len(blob_oid) == 40 else "sha256", b"blob 0\0").hexdigest()
                    if mode not in {b"100644", b"100755"} or kind != b"blob" or blob_oid != empty:
                        raise ProjectError("invalid_layout", "초기 시트 폴더 표시는 비어 있는 일반 Git 원본이어야 합니다.", 422)
                    self._sheet_blob(blob_oid, 0)
                    continue
                path = self._sheet_path(encoded)
            except (ValueError, UnicodeError) as error:
                if isinstance(error, ProjectError):
                    raise
                raise ProjectError("history_git_failed", "과거 시트 트리 정보를 확인하지 못했습니다.", 503) from error
            if mode not in {b"100644", b"100755"} or kind != b"blob":
                raise ProjectError("history_invalid_sheet", "과거 시트는 연결·특수 파일 대신 일반 원본이어야 합니다.", 422)
            if path in files:
                raise ProjectError("history_duplicate_id", "과거 시트 원본 경로가 중복되었습니다.", 409)
            files[path] = blob_oid
            parts = path.split("/")
            if parts[-1] == "schema.json":
                if len(parts) != 3:
                    raise ProjectError("invalid_layout", "과거 시트 스키마 원본 위치가 정본 형식과 다릅니다.", 422)
                schema_paths.append(path)
            elif path.endswith(".jsonl"):
                if len(parts) != 4 or parts[2] != "rows" or not _SHARD.fullmatch(parts[3]):
                    raise ProjectError("invalid_layout", "과거 시트 JSONL shard 위치가 정본 형식과 다릅니다.", 422)
        if len(schema_paths) > MAX_SCHEMA_PATHS:
            raise ProjectError("history_budget", "과거 시트 스키마 목록이 조회 한도를 넘었습니다.", 413)
        schemas: dict[str, tuple[str, str, bytes]] = {}
        total = 0
        for path in sorted(schema_paths):
            blob_oid = files[path]
            source = self._sheet_blob(blob_oid, MAX_SCHEMA_BYTES)
            total += len(source)
            if total > MAX_SCHEMA_INDEX_BYTES:
                raise ProjectError("history_budget", "과거 시트 스키마 목록 원문이 조회 크기 한도를 넘었습니다.", 413)
            try:
                identity = parse_schema(source).schema.id
            except (ValueError, UnicodeError, RecursionError) as error:
                raise ProjectError("history_invalid_sheet", "과거 시트 스키마의 원문과 타입을 확인해 주세요.", 422) from error
            if identity in schemas:
                raise ProjectError("history_duplicate_id", "과거 트리에 같은 시트 ID가 중복되었습니다.", 409)
            schemas[identity] = (path, blob_oid, source)
            self._budget()
        # Validate identities after detecting duplicates, rather than guessing
        # an identity from the filename or silently choosing the first schema.
        if any(path != f"sheets/{identity}/schema.json" for identity, (path, _, _) in schemas.items()):
            raise ProjectError("invalid_layout", "과거 시트 ID와 정본 스키마 위치가 다릅니다.", 422)
        roots = {str(PurePosixPath(path).parent) for path, _, _ in schemas.values()}
        if any(path.endswith(".jsonl") and str(PurePosixPath(path).parent.parent) not in roots for path in files):
            raise ProjectError("invalid_layout", "과거 행 shard에 대응하는 스키마 원본이 없습니다.", 422)
        tree = _SheetTree(schemas, files)
        self._sheet_trees[oid] = tree
        return tree

    def _sheet_version(self, oid: str | None, sheet_id: str) -> dict[str, Any] | None:
        if oid is None:
            return None
        key = (oid, sheet_id)
        if key in self._sheet_versions:
            return self._sheet_versions[key]
        tree = self._sheet_tree(oid)
        selected = tree.schemas.get(sheet_id)
        if selected is None:
            self._sheet_versions[key] = None
            return None
        path, schema_blob, source = selected
        prefix = str(PurePosixPath(path).parent) + "/rows/"
        shards: dict[str, tuple[str, bytes]] = {}
        total = len(source)
        for shard_path, blob_oid in sorted(tree.files.items()):
            if shard_path.startswith(prefix) and shard_path.endswith(".jsonl"):
                content = self._sheet_blob(blob_oid, MAX_SHARD_BYTES)
                total += len(content)
                if len(shards) >= 256 or total > MAX_VERSION_BYTES:
                    raise ProjectError("history_budget", "과거 시트의 전체 원문·shard 수가 조회 한도를 넘었습니다.", 413)
                shards[shard_path] = (blob_oid, content)
                self._budget()
        manifest = (path, schema_blob, tuple((name, blob) for name, (blob, _) in shards.items()))
        if manifest in self._projection_cache:
            result = self._projection_cache[manifest]
            self._sheet_versions[key] = result
            return result
        # Git blob caching alone cannot bound allocations: a hundred commits
        # can share large unchanged shards but require distinct row dicts.
        # Reserve each unique complete projection independently before parsing.
        row_count = sum(len(content.splitlines()) for _, content in shards.values())
        stored_columns = sum(column.kind != "formula" for column in parse_schema(source).schema.columns)
        self._projected_source_bytes += total
        self._projected_rows += row_count
        self._projected_cells += row_count * stored_columns
        if (self._projected_source_bytes > MAX_PROJECTED_SOURCE_BYTES or self._projected_rows > MAX_PROJECTED_ROWS
                or self._projected_cells > MAX_PROJECTED_STORED_CELLS):
            raise ProjectError("history_budget", "요청에서 투영한 고유 시트 원문·행·셀의 누적 한도를 넘었습니다.", 413)
        result = sheet_version(path, schema_blob, source, shards)
        self._budget()
        self._projection_cache[manifest] = result
        self._sheet_versions[key] = result
        return result

    def _comparison_sheet(self, parent: str | None, head: str, shallow: bool, sheet_id: str) -> dict[str, Any] | None:
        if shallow and parent is not None:
            _, reachable = self._git("merge-base", "--is-ancestor", parent, head, limit=256, allowed=(0, 1, 128))
            if reachable:
                raise ProjectError("history_shallow_boundary", "비교할 과거 Git 객체가 로컬 이력 범위에 없습니다. 별도 동기화 후 조회해 주세요.", 409)
        try:
            return self._sheet_version(parent, sheet_id)
        except ProjectError as error:
            if shallow and error.code == "history_invalid_commit" and error.status == 404:
                raise ProjectError("history_shallow_boundary", "비교할 과거 Git 객체가 로컬에 없습니다. 별도 동기화 후 조회해 주세요.", 409) from error
            raise

    def list_sheet(self, sheet_id: str, head_oid: str | None = None, *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        self._sheet_id(sheet_id)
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
                old = self._comparison_sheet(parent, head, shallow, sheet_id)
                new = self._sheet_version(oid, sheet_id)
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
        self.check_publication(head)
        return {"head_oid": head, "sheet_id": sheet_id, "scope": "first_parent", "items": items,
                "offset": offset, "limit": limit, "scanned_commits": scanned,
                "next_offset": offset + scanned if more else None, "has_more": more, "shallow": shallow}

    @staticmethod
    def _version_files(version: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
        return {} if version is None else {value["path"]: value for value in [version["schema_file"], *version["shards"]]}

    def _raw_sheet_diff(self, parent: str | None, commit_oid: str, before: dict[str, Any] | None, after: dict[str, Any] | None) -> str:
        old_files, new_files = self._version_files(before), self._version_files(after)
        options = ["--no-ext-diff", "--no-textconv", "--no-renames", "--no-color", "--no-indent-heuristic",
                   "--no-relative", "--src-prefix=a/", "--dst-prefix=b/"]
        chunks: list[str] = []
        size = 0
        for path in sorted(old_files.keys() | new_files.keys()):
            old, new = old_files.get(path), new_files.get(path)
            if old is not None and new is not None and old["blob_oid"] == new["blob_oid"]:
                continue
            if old is not None and new is not None:
                raw, _ = self._git("diff", *options, old["blob_oid"], new["blob_oid"], limit=MAX_RAW_DIFF_BYTES - size)
            else:
                revisions = [parent, commit_oid] if parent is not None else [commit_oid]
                raw, _ = self._git("diff-tree", "--root", *options, "--no-commit-id", "-r", "-p",
                                   *revisions, "--", path, limit=MAX_RAW_DIFF_BYTES - size)
            try:
                text = raw.decode("utf-8")
            except UnicodeError as error:
                raise ProjectError("history_invalid_sheet", "과거 시트 원시 diff의 UTF-8 인코딩을 확인해 주세요.", 422) from error
            prefix = f"# {path}\n"
            size += len(prefix.encode()) + len(raw)
            if size > MAX_RAW_DIFF_BYTES:
                raise ProjectError("history_budget", "과거 시트 전체 원시 diff가 조회 크기 한도를 넘었습니다.", 413)
            chunks.append(prefix + text)
            self._budget()
        return "".join(chunks)

    def detail_sheet(self, sheet_id: str, head_oid: str, commit_oid: str, parent_oid: str | None = None) -> dict[str, Any]:
        self._sheet_id(sheet_id)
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
        old = self._comparison_sheet(parent, head, shallow, sheet_id)
        new = self._sheet_version(commit_oid, sheet_id)
        if old is None and new is None:
            raise ProjectError("history_sheet_not_found", "선택한 커밋과 부모에서 이 시트를 찾을 수 없습니다.", 404)
        projection = sheet_change(sheet_id, old, new)
        raw_diff = self._raw_sheet_diff(parent, commit_oid, old, new)
        self.check_publication(head)
        return {"head_oid": head, "sheet_id": sheet_id, "commit": self._public_commit(commit_oid),
                "parent_oid": parent, **projection, "raw_diff": raw_diff, "shallow": shallow}
