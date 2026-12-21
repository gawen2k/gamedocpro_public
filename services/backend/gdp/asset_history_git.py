"""Bounded Git-only media metadata and complete fixed document references."""

from __future__ import annotations

import hashlib
from typing import Any

from gdp.asset_history_projection import (
    MAX_CONTENT_BYTES, MAX_METADATA_BYTES, MAX_METADATA_INDEX_BYTES, MAX_METADATA_PATHS,
    MAX_PROJECTED_BLOCKS, MAX_PROJECTED_SOURCE_BYTES, asset_change, asset_version, fail,
    git_blob_oid, media_references, metadata_path, selected_documents,
)
from gdp.contracts import Asset, canonical_json
from gdp.history_git import HistoryGitReader, MAX_RAW_DIFF_BYTES, MAX_SCAN_COMMITS, MAX_TREE_BYTES
from gdp.history_projection import HistorySnapshot
from gdp.project_config import ProjectError
from gdp.sheet_codec import load_json
from gdp.storage import WorkspaceStorage


class AssetHistoryGitReader(HistoryGitReader):
    def __init__(self, storage: WorkspaceStorage) -> None:
        super().__init__(storage)
        self._asset_trees: dict[str, dict[str, tuple[str, str, str]]] = {}
        self._catalogs: dict[str, dict[str, tuple[str, str, bytes]]] = {}
        self._metadata: dict[str, Asset] = {}
        self._asset_versions: dict[tuple[str, str, str | None, int | None], dict[str, Any]] = {}
        self._sizes: dict[str, int] = {}
        self._projected_source_bytes = 0
        self._projected_blocks = 0

    @staticmethod
    def _asset_id(value: str) -> str:
        import re
        if not isinstance(value, str) or not re.fullmatch(r"asset_[A-Za-z0-9][A-Za-z0-9_-]*", value):
            fail("invalid_id", "고정 asset ID를 지정해 주세요.", 400)
        return value

    def object_bytes(self, oid: str, max_bytes: int) -> bytes:
        self._oid(oid)
        if oid not in self._blobs:
            self._blobs[oid] = self._object(oid, "blob", max_bytes)
        raw = self._blobs[oid]
        if len(raw) > max_bytes:
            fail("budget", "과거 미디어 객체가 조회 크기 한도를 넘었습니다.", 413)
        if git_blob_oid(raw, len(oid)) != oid:
            fail("invalid_source", "과거 Git blob의 실제 바이트와 객체 ID가 다릅니다.")
        self._budget()
        return raw

    def _size(self, oid: str) -> int:
        if oid not in self._sizes:
            raw, _ = self._git("cat-file", "-s", self._oid(oid), limit=32)
            try:
                size = int(raw.strip())
            except ValueError as error:
                raise ProjectError("asset_history_invalid_source", "과거 미디어 객체의 크기를 확인할 수 없습니다.", 422) from error
            if not 0 <= size <= MAX_CONTENT_BYTES:
                fail("budget", "과거 미디어 파일이 원본 열기 크기 한도를 넘었습니다.", 413)
            self._sizes[oid] = size
        return self._sizes[oid]

    @staticmethod
    def _safe_tree_path(path: str) -> None:
        if (not isinstance(path, str) or path != ".gitattributes" and not path.startswith("assets/")
                or "\\" in path or len(path.encode("utf-8")) > 4096
                or any(ord(char) < 32 or ord(char) == 127 for char in path)
                or any(part in {"", ".", ".."} or part.startswith(".") and part not in {".gitattributes", ".gitkeep"}
                       for part in path.split("/"))):
            fail("invalid_path", "과거 미디어 경로가 안전한 조회 형식이 아닙니다.")

    def tree_entry(self, commit_oid: str, path: str) -> tuple[str, str, str] | None:
        self._safe_tree_path(path)
        self._commit(self._oid(commit_oid))
        if commit_oid in self._asset_trees and path.startswith("assets/"):
            return self._asset_trees[commit_oid].get(path)
        raw, _ = self._git("ls-tree", "-z", "--full-tree", commit_oid, "--", path, limit=8192)
        entries = [entry for entry in raw.split(b"\0") if entry]
        if not entries:
            return None
        if len(entries) != 1:
            fail("invalid_path", "과거 미디어 경로를 유일하게 확인할 수 없습니다.")
        header, delimiter, actual_path = entries[0].partition(b"\t")
        try:
            mode, kind, oid = header.decode("ascii").split(" ")
            if not delimiter or actual_path.decode("utf-8") != path:
                raise ValueError("different path")
            return mode, kind, self._oid(oid)
        except (ValueError, UnicodeError) as error:
            raise ProjectError("asset_history_invalid_path", "과거 Git 미디어 경로의 형식을 확인할 수 없습니다.", 422) from error

    def _asset_tree(self, commit_oid: str) -> dict[str, tuple[str, str, str]]:
        if commit_oid in self._asset_trees:
            return self._asset_trees[commit_oid]
        tree = self._commit(commit_oid)["tree_oid"]
        raw, _ = self._git("ls-tree", "-r", "-z", "--full-tree", tree, "--", "assets/", limit=MAX_TREE_BYTES)
        entries = [entry for entry in raw.split(b"\0") if entry]
        if len(entries) > 8192:
            fail("budget", "과거 미디어 트리의 경로 수가 조회 한도를 넘었습니다.", 413)
        result = {}
        for entry in entries:
            header, delimiter, raw_path = entry.partition(b"\t")
            try:
                mode, kind, oid = header.decode("ascii").split(" ")
                path = raw_path.decode("utf-8")
                if not delimiter or path in result:
                    raise ValueError("ambiguous path")
                self._safe_tree_path(path)
                result[path] = mode, kind, self._oid(oid)
            except (ValueError, UnicodeError) as error:
                raise ProjectError("asset_history_invalid_path", "과거 미디어 트리의 경로를 확인할 수 없습니다.", 422) from error
        self._asset_trees[commit_oid] = result
        return result

    def _catalog(self, commit_oid: str) -> dict[str, tuple[str, str, bytes]]:
        if commit_oid in self._catalogs:
            return self._catalogs[commit_oid]
        tree = self._asset_tree(commit_oid)
        paths = [path for path in sorted(tree) if path.startswith("assets/meta/") and path.endswith(".json")]
        marker = tree.get("assets/meta/.gitkeep")
        if marker is not None:
            if marker[:2] not in {("100644", "blob"), ("100755", "blob")} or self.object_bytes(marker[2], 0) != b"":
                fail("invalid_metadata", "빈 미디어 초기화 표식의 원문 형식이 올바르지 않습니다.")
        if len(paths) > MAX_METADATA_PATHS:
            fail("budget", "과거 미디어 메타데이터 경로 수가 조회 한도를 넘었습니다.", 413)
        result = {}
        total = 0
        for path in paths:
            try:
                metadata_path(path)
                mode, kind, oid = tree[path]
                if mode not in {"100644", "100755"} or kind != "blob":
                    raise ValueError("metadata is not a regular blob")
                source = self.object_bytes(oid, MAX_METADATA_BYTES)
                total += len(source)
                if total > MAX_METADATA_INDEX_BYTES:
                    fail("budget", "과거 미디어 메타데이터 인덱스가 조회 크기 한도를 넘었습니다.", 413)
                if oid not in self._metadata:
                    if self._projected_source_bytes + len(source) > MAX_PROJECTED_SOURCE_BYTES:
                        fail("budget", "과거 미디어 고유 메타데이터가 요청 메모리 한도를 넘었습니다.", 413)
                    self._projected_source_bytes += len(source)
                    self._metadata[oid] = Asset.model_validate(load_json(source))
                    canonical_json(self._metadata[oid].model_dump(mode="json"))
                asset = self._metadata[oid]
            except ProjectError:
                raise
            except (ValueError, UnicodeError, TypeError, RecursionError) as error:
                raise ProjectError("asset_history_invalid_metadata", "과거 미디어 메타데이터의 고정 ID·원문 형식을 확인할 수 없습니다.", 422) from error
            if asset.id in result:
                fail("ambiguous_id", "과거 미디어 메타데이터에 중복 asset ID가 있습니다.", 409)
            result[asset.id] = path, oid, source
            self._budget()
        self._catalogs[commit_oid] = result
        return result

    def _asset_version(self, commit_oid: str | None, asset_id: str) -> dict[str, Any] | None:
        if commit_oid is None:
            return None
        item = self._catalog(commit_oid).get(asset_id)
        if item is None:
            return None
        path, oid, source = item
        asset = self._metadata[oid]
        blob = asset.blob
        entry = self._asset_tree(commit_oid).get(f"assets/blobs/{blob.sha256[:2]}/{blob.sha256}.{blob.extension}")
        content_oid, content_size = None, None
        if entry is not None:
            if entry[0] not in {"100644", "100755"} or entry[1] != "blob":
                fail("invalid_source", "과거 미디어 콘텐츠는 일반 Git blob이어야 합니다.")
            content_oid, content_size = entry[2], self._size(entry[2])
        key = path, oid, content_oid, content_size
        if key not in self._asset_versions:
            if self._projected_source_bytes + len(source) > MAX_PROJECTED_SOURCE_BYTES:
                fail("budget", "과거 미디어의 고유 투영 원문이 요청 메모리 한도를 넘었습니다.", 413)
            self._projected_source_bytes += len(source)
            self._asset_versions[key] = asset_version(path, oid, source, content_oid, content_size)
        return self._asset_versions[key]

    def _snapshot(self, oid: str | None) -> HistorySnapshot:
        prior = set(self._versions)
        snapshot = super()._snapshot(oid)
        for key in self._versions.keys() - prior:
            version = self._versions[key]
            self._projected_source_bytes += len(version["source"].encode("utf-8"))
            self._projected_blocks += len(version["blocks"])
            if (self._projected_source_bytes > MAX_PROJECTED_SOURCE_BYTES
                    or self._projected_blocks > MAX_PROJECTED_BLOCKS):
                fail("budget", "과거 문서·미디어의 고유 투영이 요청 메모리 한도를 넘었습니다.", 413)
        return snapshot

    def _comparison_asset(self, parent: str | None, head: str, shallow: bool, asset_id: str) -> dict[str, Any] | None:
        if parent is not None and shallow:
            _, status = self._git("merge-base", "--is-ancestor", parent, head, limit=256, allowed=(0, 1, 128))
            if status:
                raise ProjectError("history_shallow_boundary", "비교할 과거 Git 객체가 로컬 이력 범위에 없습니다.", 409)
        try:
            return self._asset_version(parent, asset_id)
        except ProjectError as error:
            if shallow and error.code == "history_invalid_commit":
                raise ProjectError("history_shallow_boundary", "비교할 과거 Git 객체가 로컬 이력 범위에 없습니다.", 409) from error
            raise

    def _comparison(self, asset_id: str, parent: str | None, commit_oid: str, shallow: bool) -> dict[str, Any]:
        before = self._comparison_asset(parent, commit_oid, shallow, asset_id)
        after = self._asset_version(commit_oid, asset_id)
        old_snapshot, new_snapshot = self._comparison_snapshot(parent, commit_oid, shallow), self._snapshot(commit_oid)
        old_refs, new_refs = media_references(old_snapshot), media_references(new_snapshot)
        selected = {key for key in old_refs.keys() | new_refs.keys()
                    if any(value is not None and value["asset_id"] == asset_id for value in (old_refs.get(key), new_refs.get(key)))}
        related = []
        for oid, refs in ((parent, old_refs), (commit_oid, new_refs)):
            identities = sorted({refs[key]["asset_id"] for key in selected if key in refs})
            versions = []
            for identity in identities:
                version = self._asset_version(oid, identity)
                if version is None:
                    fail("invalid_reference", "당시 미디어 블록이 참조하는 실제 asset 메타데이터가 없습니다.")
                versions.append(version)
            related.append(versions)
        documents = selected_documents(asset_id, old_snapshot, new_snapshot)
        return asset_change(asset_id, before, after, documents[0], documents[1], related[0], related[1])

    def selected_version(self, asset_id: str, head_oid: str, commit_oid: str) -> dict[str, Any]:
        self._asset_id(asset_id)
        head = self.pin_head(head_oid)
        assert head is not None
        self._reachable(self._oid(commit_oid), head)
        version = self._asset_version(commit_oid, asset_id)
        if version is None:
            fail("missing", "선택한 커밋에 해당 고정 미디어가 없습니다.", 404)
        self.check_publication(head)
        return version

    def list_asset(self, asset_id: str, head_oid: str | None = None, *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        self._asset_id(asset_id)
        if type(limit) is not int or type(offset) is not int or not 1 <= limit <= 100 or not 0 <= offset <= 1000000:
            fail("invalid_page", "지원하는 미디어 이력 조회 범위를 지정해 주세요.", 400)
        head = self.pin_head(head_oid)
        shallow, items, scanned, more = self._shallow(), [], 0, False
        if head is not None:
            raw, _ = self._git("rev-list", "--first-parent", f"--max-count={MAX_SCAN_COMMITS + 1}", f"--skip={offset}", head,
                               limit=16384)
            commits = [self._oid(line.decode("ascii")) for line in raw.splitlines()]
            for oid in commits[:MAX_SCAN_COMMITS]:
                commit = self._public_commit(oid)
                parent = commit["parent_oids"][0] if commit["parent_oids"] else None
                change = self._comparison(asset_id, parent, oid, shallow)
                scanned += 1
                if any(change[field] for field in ("source_changed", "blob_changed", "path_changed", "reference_changed")):
                    items.append({"commit": commit, "before_path": change["before"]["path"] if change["before"] else None,
                        "after_path": change["after"]["path"] if change["after"] else None,
                        **{field: change[field] for field in ("source_changed", "blob_changed", "path_changed", "reference_changed")}})
                if len(items) >= limit:
                    more = scanned < len(commits)
                    break
            else:
                more = len(commits) > MAX_SCAN_COMMITS
        self.check_publication(head)
        return {"head_oid": head, "asset_id": asset_id, "scope": "first_parent", "items": items,
                "offset": offset, "limit": limit, "scanned_commits": scanned, "has_more": more,
                "next_offset": offset + scanned if more else None, "shallow": shallow}

    def _raw_diff(self, parent: str | None, commit_oid: str, comparison: dict[str, Any]) -> str:
        selected = comparison["before"] or comparison["after"]
        identities = {selected["asset_id"]} | {
            version["asset_id"] for field in ("before_related_assets", "after_related_assets") for version in comparison[field]}
        # Reference-side evidence is not file-existence evidence. An existing
        # counterpart becoming referenced must not look like a new file.
        sides = []
        for oid in (parent, commit_oid):
            versions = [self._asset_version(oid, identity) for identity in sorted(identities)]
            sides.append({version["path"]: (version["metadata_blob_oid"], version) for version in versions if version is not None})
        old, new = sides
        # Pair by fixed identity rather than path so rename+path reuse cannot
        # mix another asset or document's raw source into the selected diff.
        old_items = {("asset", value[1]["asset_id"]): (path, value[0]) for path, value in old.items()}
        new_items = {("asset", value[1]["asset_id"]): (path, value[0]) for path, value in new.items()}
        for side, mapping in (("before_documents", old_items), ("after_documents", new_items)):
            mapping.update({("doc", version["document_id"]): (version["path"], version["blob_oid"]) for version in comparison[side]})
        parts, size = [], 0
        options = ("--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--no-relative", "--no-indent-heuristic",
                   "--diff-algorithm=myers", "--unified=3")
        empty = (hashlib.sha1(b"tree 0\0") if len(commit_oid) == 40 else hashlib.sha256(b"tree 0\0")).hexdigest()
        for key in sorted(old_items.keys() | new_items.keys()):
            previous, current = old_items.get(key), new_items.get(key)
            if previous and current and previous[1] == current[1]:
                continue
            if previous and current:
                raw, _ = self._git("diff", *options, previous[1], current[1], limit=MAX_RAW_DIFF_BYTES - size)
                label = f"# {previous[0]} -> {current[0]}\n".encode("utf-8")
            else:
                present = current or previous
                assert present is not None
                tree = self._commit(commit_oid if current else parent)["tree_oid"]
                revisions = (empty, tree) if current else (tree, empty)
                raw, _ = self._git("diff-tree", *options, "--no-commit-id", "--full-index", "-p", *revisions,
                                   "--", present[0], limit=MAX_RAW_DIFF_BYTES - size)
                label = b""
            size += len(label) + len(raw)
            if size > MAX_RAW_DIFF_BYTES:
                fail("budget", "미디어 이력 raw diff가 조회 크기 한도를 넘었습니다.", 413)
            try:
                parts.append((label + raw).decode("utf-8"))
            except UnicodeError as error:
                raise ProjectError("asset_history_invalid_source", "미디어 이력 raw diff의 UTF-8 형식을 확인해 주세요.", 422) from error
        return "".join(parts)

    def detail_asset(self, asset_id: str, head_oid: str, commit_oid: str, parent_oid: str | None = None) -> dict[str, Any]:
        self._asset_id(asset_id)
        head = self.pin_head(head_oid)
        assert head is not None
        self._reachable(self._oid(commit_oid), head)
        commit, shallow = self._public_commit(commit_oid), self._shallow()
        parents = commit["parent_oids"]
        if parent_oid is not None:
            self._oid(parent_oid, "parent")
            if parent_oid not in parents:
                raise ProjectError("history_invalid_parent", "실제 직계 부모 커밋을 지정해 주세요.", 400)
        elif len(parents) > 1:
            raise ProjectError("history_parent_required", "병합 커밋은 비교할 직계 부모 한 개를 지정해 주세요.", 409)
        else:
            parent_oid = parents[0] if parents else None
        comparison = self._comparison(asset_id, parent_oid, commit_oid, shallow)
        if comparison["before"] is None and comparison["after"] is None:
            fail("missing", "선택한 커밋과 부모에 해당 고정 미디어가 없습니다.", 404)
        raw = self._raw_diff(parent_oid, commit_oid, comparison)
        self.check_publication(head)
        return {"asset_id": asset_id, "head_oid": head, "commit": commit, "parent_oid": parent_oid,
                **comparison, "raw_diff": raw, "shallow": shallow}
