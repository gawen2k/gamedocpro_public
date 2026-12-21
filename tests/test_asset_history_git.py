"""Actual temporary Git media history; no original/index/queue publication."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

import gdp.asset_history_git as module
from asset_history_fixture import ASSET, CONTENT, PROJECT, document, metadata
from asset_history_git_fixture import commit, git, head, workspace, write_asset, write_document
from gdp.asset_history_contracts import AssetHistoryDetail, AssetHistoryList, AssetHistoryVersion
from gdp.asset_history_git import AssetHistoryGitReader
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage

pytestmark = pytest.mark.integration


@pytest.fixture
def media_workspace(tmp_path: Path) -> WorkspaceStorage:
    return workspace(tmp_path)


def detail(storage, oid=None, parent=None, asset_id=ASSET):
    current = head(storage)
    return AssetHistoryDetail.model_validate({"project_id": PROJECT,
        **AssetHistoryGitReader(storage).detail_asset(asset_id, current, oid or current, parent)})


def listing(storage, **kwargs):
    return AssetHistoryList.model_validate({"project_id": PROJECT, **AssetHistoryGitReader(storage).list_asset(ASSET, **kwargs)})


def test_reference_only_commit_is_listed_with_actual_counterpart_and_owner_raw_sources(media_workspace) -> None:
    storage = media_workspace
    write_asset(storage.repo, "asset_two", CONTENT)
    write_document(storage.repo, "asset_two")
    oid = commit(storage.repo, ["assets", "docs"], "참조만 새 asset으로 교체")
    page = listing(storage)
    assert page.items[0].commit.commit_oid == oid and page.items[0].reference_changed
    assert not page.items[0].source_changed and not page.items[0].blob_changed
    value = detail(storage, oid)
    assert value.reference_changes[0].changes == ["replaced"]
    assert value.reference_changes[0].before.asset_id == ASSET and value.reference_changes[0].after.asset_id == "asset_two"
    assert value.after_related_assets[0].asset_id == "asset_two"
    assert "asset=asset_two" in value.after_documents[0].source
    assert value.before.asset.blob == value.after_related_assets[0].asset.blob
    assert value.before.asset.id != value.after_related_assets[0].asset.id


def test_existing_counterpart_becoming_referenced_is_not_a_fake_metadata_addition(media_workspace) -> None:
    storage = media_workspace
    write_asset(storage.repo, "asset_two", description="기존 B의 바뀌지 않은 설명")
    commit(storage.repo, ["assets"], "B는 교체 이전부터 존재함")
    write_document(storage.repo, "asset_two")
    oid = commit(storage.repo, ["docs"], "기존 B로 참조만 교체")
    value = detail(storage, oid)
    assert value.reference_changes[0].changes == ["replaced"] and not value.source_changed
    assert value.after_related_assets[0].asset.description == "기존 B의 바뀌지 않은 설명"
    assert "assets/meta/asset_two.json" not in value.raw_diff
    assert "기존 B의 바뀌지 않은 설명" not in value.raw_diff
    assert "asset=asset_one" in value.raw_diff and "asset=asset_two" in value.raw_diff


def test_root_has_absent_parent_complete_metadata_reference_and_git_raw_diff(media_workspace) -> None:
    value = detail(media_workspace)
    assert value.parent_oid is None and value.before is None and value.before_documents == []
    assert value.after.asset_id == ASSET and value.reference_changes[0].changes == ["added"]
    assert value.after.source.encode() == (media_workspace.repo / value.after.path).read_bytes()
    assert "+++ b/assets/meta/asset_one.json" in value.raw_diff and "+++ b/docs/sample/a.md" in value.raw_diff
    assert value.after.content_blob_oid == git(media_workspace.repo, "rev-parse", "HEAD:" + value.after.blob_path).decode().strip()


def test_metadata_path_rename_and_current_deletion_follow_fixed_past_asset_id(media_workspace) -> None:
    storage = media_workspace
    original = head(storage)
    old = storage.repo / "assets/meta/asset_one.json"
    renamed = storage.repo / "assets/meta/nested/renamed.json"
    renamed.parent.mkdir()
    old.rename(renamed)
    oid = commit(storage.repo, ["assets/meta"], "metadata path rename")
    value = detail(storage, oid)
    assert value.before.path == "assets/meta/asset_one.json" and value.after.path == "assets/meta/nested/renamed.json"
    assert value.path_changed and not value.source_changed
    renamed.unlink()
    (storage.repo / "docs/sample/a.md").unlink()
    deleted = commit(storage.repo, ["assets/meta", "docs"], "미디어와 직접 참조 삭제")
    value = detail(storage, deleted)
    assert value.after is None and value.reference_changes[0].changes == ["removed"]
    assert detail(storage, original).after.path == "assets/meta/asset_one.json"
    assert len(listing(storage).items) == 3


@pytest.mark.parametrize("selected", [ASSET, "asset_new"])
def test_same_metadata_path_identity_reuse_diffs_only_selected_actual_sources(media_workspace, selected) -> None:
    storage = media_workspace
    raw = metadata("asset_new", description="UNRELATED NEW METADATA")
    write_asset(storage.repo, "asset_new", path="assets/meta/asset_one.json", raw=raw)
    (storage.repo / "docs/sample/a.md").unlink()
    oid = commit(storage.repo, ["assets/meta", "docs"], "metadata path reused by different identity")
    value = detail(storage, oid, asset_id=selected)
    if selected == ASSET:
        assert value.after is None and "UNRELATED NEW METADATA" not in value.raw_diff
        assert '"id": "asset_new"' not in value.raw_diff
    else:
        assert value.before is None and "UNRELATED NEW METADATA" in value.raw_diff
        assert '"id": "asset_one"' not in value.raw_diff


def test_fixed_media_block_relocation_preserves_old_and_new_document_owner(media_workspace) -> None:
    storage = media_workspace
    (storage.repo / "docs/sample/a.md").unlink()
    write_document(storage.repo, document_id="doc_new", path="docs/new/b.md")
    oid = commit(storage.repo, ["docs"], "고정 미디어 블록 소유 이동")
    value = detail(storage, oid)
    assert value.reference_changes[0].changes == ["relocated"]
    assert value.reference_changes[0].before.document_id == "doc_one" and value.reference_changes[0].after.document_id == "doc_new"
    assert [doc.document_id for doc in value.before_documents] == ["doc_one"]
    assert [doc.document_id for doc in value.after_documents] == ["doc_new"]


def test_actual_plain_pointer_text_is_unverified_content_not_automatically_lfs(media_workspace) -> None:
    storage = media_workspace
    pointer_text = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 99\n"
    write_asset(storage.repo, content=pointer_text)
    oid = commit(storage.repo, ["assets"], "일반 Git pointer처럼 보이는 원문")
    reader = AssetHistoryGitReader(storage)
    version = AssetHistoryVersion.model_validate(reader.selected_version(ASSET, head(storage), oid))
    assert version.asset.blob.size_bytes == len(pointer_text)
    assert reader.object_bytes(version.content_blob_oid, 8388608) == pointer_text
    assert version.content_git_size == len(pointer_text)


def test_missing_content_tree_is_explicit_and_current_working_blob_is_not_substituted(media_workspace) -> None:
    storage = media_workspace
    first = detail(storage)
    blob_path = first.after.blob_path
    (storage.repo / blob_path).unlink()
    oid = commit(storage.repo, [blob_path], "과거 blob 누락")
    (storage.repo / blob_path).write_bytes(CONTENT)  # An uncommitted current copy proves nothing about the tree.
    value = detail(storage, oid)
    assert value.after.content_blob_oid is None and value.after.content_git_size is None and value.blob_changed
    assert value.before.content_blob_oid is not None


def test_reader_never_uses_recovery_upload_or_current_originals_and_keeps_index_pending_bytes(media_workspace, monkeypatch) -> None:
    storage = media_workspace
    staged = storage.repo / "user-staged.txt"
    staged.write_text("사용자 staging 001")
    git(storage.repo, "add", "--", staged.name)
    storage.state.mkdir(parents=True, exist_ok=True)
    queue = storage.state / "queue-fixture.json"
    queue.write_bytes(b'{"saved":false,"pending":["do not pop"]}')
    before = {"head": head(storage), "index": (storage.repo / ".git/index").read_bytes(), "queue": queue.read_bytes(),
              "originals": {str(path.relative_to(storage.repo)): path.read_bytes() for folder in ("docs", "assets")
                            for path in (storage.repo / folder).rglob("*") if path.is_file()}}
    for name in ("_recover", "read_file", "read_batch", "commit_selected", "save", "recover"):
        monkeypatch.setattr(storage, name, lambda *args, **kwargs: pytest.fail("current publication/recovery path used"))
    assert len(listing(storage).items) == 1 and detail(storage).after.asset_id == ASSET
    assert before["head"] == head(storage) and before["index"] == (storage.repo / ".git/index").read_bytes()
    assert before["queue"] == queue.read_bytes()
    assert before["originals"] == {str(path.relative_to(storage.repo)): path.read_bytes() for folder in ("docs", "assets")
                                   for path in (storage.repo / folder).rglob("*") if path.is_file()}


@pytest.mark.parametrize("kind", ["asset_id", "document_id", "block_id"])
def test_actual_duplicate_fixed_ids_are_rejected_instead_of_picking_current_path(media_workspace, kind) -> None:
    storage = media_workspace
    if kind == "asset_id":
        write_asset(storage.repo, path="assets/meta/duplicate.json")
        paths = ["assets/meta"]
    else:
        write_document(storage.repo, path="docs/duplicate.md", document_id="doc_one" if kind == "document_id" else "doc_other",
                       block_id="blk_other" if kind == "document_id" else "blk_media")
        paths = ["docs"]
    commit(storage.repo, paths, "중복 ID 원문")
    with pytest.raises(ProjectError) as error:
        detail(storage)
    assert error.value.status == 409


@pytest.mark.parametrize("kind", ["metadata_symlink", "blob_symlink", "newline_path", "non_utf8_path", "unkeyed_media", "dangling_asset"])
def test_unsafe_paths_and_unprovable_document_references_fail_closed(media_workspace, kind, tmp_path) -> None:
    storage = media_workspace
    if kind.endswith("symlink"):
        selected = detail(storage).after
        target = storage.repo / (selected.path if kind == "metadata_symlink" else selected.blob_path)
        target.unlink()
        outside = tmp_path / "outside"
        outside.write_bytes(b"outside must never be read")
        target.symlink_to(outside)
        paths = [str(target.relative_to(storage.repo))]
    elif kind == "newline_path":
        path = storage.repo / "assets/meta/bad\nname.json"
        path.write_bytes(metadata("asset_other"))
        paths = ["assets/meta"]
    elif kind == "non_utf8_path":
        path = os.fsencode(storage.repo / "assets/meta") + b"/bad\xff.json"
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.write(descriptor, metadata("asset_other"))
        os.close(descriptor)
        paths = ["assets/meta"]
    else:
        path = storage.repo / "docs/sample/a.md"
        path.write_text(path.read_text().replace("#blk_media ", "") if kind == "unkeyed_media"
                        else path.read_text().replace("asset=asset_one", "asset=asset_missing"))
        paths = ["docs"]
    oid = commit(storage.repo, paths, "지원 밖 원문")
    with pytest.raises(ProjectError) as error:
        detail(storage, oid)
    assert error.value.status in {409, 422}


def test_pinned_head_and_unreachable_or_non_direct_parent_cannot_select_other_history(media_workspace) -> None:
    storage = media_workspace
    old = head(storage)
    write_asset(storage.repo, description="현재 설명")
    new = commit(storage.repo, ["assets/meta"], "현재 설명 변경")
    with pytest.raises(ProjectError) as error:
        AssetHistoryGitReader(storage).detail_asset(ASSET, old, old)
    assert error.value.code == "history_head_changed"
    with pytest.raises(ProjectError) as error:
        AssetHistoryGitReader(storage).detail_asset(ASSET, new, new, "f" * 40)
    assert error.value.code == "history_invalid_parent"
    git(storage.repo, "switch", "-c", "other-history", old)
    branch = commit(storage.repo, [], "다른 branch commit")
    git(storage.repo, "switch", "work/media-history")
    with pytest.raises(ProjectError):
        AssetHistoryGitReader(storage).selected_version(ASSET, new, branch)


def test_merge_requires_explicit_actual_parent_and_compares_that_parent(media_workspace) -> None:
    storage = media_workspace
    root = head(storage)
    git(storage.repo, "switch", "-c", "side", root)
    write_asset(storage.repo, description="side")
    side = commit(storage.repo, ["assets/meta"], "side change")
    git(storage.repo, "switch", "work/media-history")
    write_asset(storage.repo, description="main")
    main = commit(storage.repo, ["assets/meta"], "main change")
    git(storage.repo, "merge", "--no-ff", "-s", "ours", "side", "-m", "merge history")
    merged = head(storage)
    with pytest.raises(ProjectError) as error:
        detail(storage, merged)
    assert error.value.code == "history_parent_required"
    assert not detail(storage, merged, main).source_changed
    assert detail(storage, merged, side).before.asset.description == "side"
    assert detail(storage, merged, side).after.asset.description == "main"


def test_reader_publication_detects_head_race_without_rewriting_the_external_commit(media_workspace, monkeypatch) -> None:
    storage = media_workspace
    reader = AssetHistoryGitReader(storage)
    expected = head(storage)
    original = reader._comparison
    advanced = []
    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        if not advanced:
            advanced.append(commit(storage.repo, [], "외부 HEAD advance"))
        return result
    monkeypatch.setattr(reader, "_comparison", changed)
    with pytest.raises(ProjectError) as error:
        reader.detail_asset(ASSET, expected, expected)
    assert error.value.code == "history_head_changed" and head(storage) == advanced[0]


def test_unborn_and_actual_initial_scaffold_are_valid_without_asset_history(tmp_path) -> None:
    storage = workspace(tmp_path, populated=False)
    assert listing(storage).head_oid is None
    commit(storage.repo, ["assets", "docs", ".gitattributes"], "빈 실제 ProjectStore scaffold")
    page = listing(storage)
    assert page.items == [] and page.scanned_commits == 1


def test_selected_version_missing_metadata_is_404_even_if_document_mentions_it(media_workspace) -> None:
    storage = media_workspace
    (storage.repo / "assets/meta/asset_one.json").unlink()
    oid = commit(storage.repo, ["assets/meta"], "metadata absent with stale doc reference")
    with pytest.raises(ProjectError) as error:
        AssetHistoryGitReader(storage).selected_version(ASSET, head(storage), oid)
    assert error.value.status == 404
    with pytest.raises(ProjectError) as error:
        detail(storage, oid)
    assert error.value.code == "asset_history_invalid_reference"


def test_full_sha256_git_repository_and_content_primitive_proofs(tmp_path) -> None:
    storage = workspace(tmp_path, sha256=True)
    value = detail(storage)
    assert len(value.commit.commit_oid) == len(value.after.metadata_blob_oid) == len(value.after.content_blob_oid) == 64
    reader = AssetHistoryGitReader(storage)
    mode, kind, oid = reader.tree_entry(head(storage), value.after.blob_path)
    assert mode == "100644" and kind == "blob" and reader.object_bytes(oid, len(CONTENT)) == CONTENT
    assert reader.tree_entry(head(storage), ".gitattributes")[1] == "blob"


@pytest.mark.parametrize("boundary", ["metadata_index", "projected_source", "projected_blocks"])
def test_cumulative_catalog_and_projection_budgets_are_explicit(media_workspace, boundary, monkeypatch) -> None:
    variable = {"metadata_index": "MAX_METADATA_INDEX_BYTES", "projected_source": "MAX_PROJECTED_SOURCE_BYTES",
                "projected_blocks": "MAX_PROJECTED_BLOCKS"}[boundary]
    monkeypatch.setattr(module, variable, 0)
    with pytest.raises(ProjectError) as error:
        detail(media_workspace)
    assert error.value.status == 413


def test_same_manifest_reuses_projection_across_commits_without_growing_sources(media_workspace) -> None:
    storage = media_workspace
    for index in range(4):
        commit(storage.repo, [], f"동일 tree {index}")
    reader = AssetHistoryGitReader(storage)
    page = reader.list_asset(ASSET)
    assert len(page["items"]) == 1 and page["scanned_commits"] == 5
    assert len(reader._asset_versions) == len(reader._metadata) == len(reader._versions) == 1


def test_explicit_page_offsets_count_scanned_commits_and_filter_unrelated_changes(media_workspace) -> None:
    storage = media_workspace
    first = head(storage)
    commit(storage.repo, [], "무관한 커밋")
    write_asset(storage.repo, description="변경 설명")
    latest = commit(storage.repo, ["assets/meta"], "관련 커밋")
    page = listing(storage, limit=1)
    assert page.items[0].commit.commit_oid == latest and page.next_offset == 1
    rest = listing(storage, offset=page.next_offset, limit=1, head_oid=page.head_oid)
    assert rest.items[0].commit.commit_oid == first and rest.scanned_commits == 2 and not rest.has_more


@pytest.mark.parametrize("bad", ["HEAD", "--output=/tmp/escape", "a" * 39, "a" * 41])
def test_full_oid_argv_injection_cannot_reach_git_object_selection(media_workspace, bad) -> None:
    storage = media_workspace
    with pytest.raises(ProjectError):
        AssetHistoryGitReader(storage).selected_version(ASSET, head(storage), bad)


def test_git_output_and_deadline_limits_are_enforced_before_partial_history_returns(media_workspace) -> None:
    storage = media_workspace
    reader = AssetHistoryGitReader(storage)
    with pytest.raises(ProjectError) as error:
        reader._git("ls-tree", "-r", "HEAD", limit=1)
    assert error.value.status == 413
    reader = AssetHistoryGitReader(storage)
    reader._deadline = time.monotonic() - 1
    with pytest.raises(ProjectError) as error:
        reader.list_asset(ASSET)
    assert error.value.status == 413


def test_history_does_not_run_external_diff_textconv_fsmonitor_or_inherited_git_environment(media_workspace, tmp_path, monkeypatch) -> None:
    storage = media_workspace
    write_asset(storage.repo, description="변경된 사용자 설명")
    oid = commit(storage.repo, ["assets/meta"], "바뀐 실제 원문")
    marker = tmp_path / "external-was-run"
    for key in ("diff.external", "diff.evil.textconv", "core.fsmonitor"):
        git(storage.repo, "config", key, "touch " + str(marker))
    (storage.repo / ".gitattributes").write_text("*.json diff=evil\n*.md diff=evil\n")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other-git-dir-must-not-be-read"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "other-worktree-must-not-be-read"))
    index_path = tmp_path / "external-index"
    index_path.write_bytes(b"user external index")
    monkeypatch.setenv("GIT_INDEX_FILE", str(index_path))
    value = detail(storage, oid)
    assert value.after.asset.description == "변경된 사용자 설명" and not marker.exists()
    assert index_path.read_bytes() == b"user external index"


def test_real_local_shallow_clone_reports_missing_parent_without_fetch(tmp_path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    original = workspace(source)
    write_asset(original.repo, description="두 번째 원문")
    commit(original.repo, ["assets/meta"], "후속 미디어")
    destination = tmp_path / "shallow"
    git(tmp_path, "clone", "--no-local", "--depth=1", str(original.repo), str(destination))
    storage = WorkspaceStorage(destination, tmp_path / "shallow-state")
    before = head(storage)
    with pytest.raises(ProjectError) as error:
        detail(storage)
    assert error.value.code == "history_shallow_boundary" and head(storage) == before
