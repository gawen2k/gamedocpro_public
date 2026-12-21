"""Temporary Git/process integration tests for durable M1 transactions."""

from __future__ import annotations

from git_commit_helpers import commit_pending
import hashlib
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import gdp.storage as storage_module
from gdp.git_snapshot import GitAuthor, SnapshotError
from gdp.project_config import ProjectError, private_directory
from gdp.storage import WorkspaceStorage, digest
from gdp.blob_files import FileSnapshot, hash_file
from gdp.git_snapshot import lfs_executable

pytestmark = pytest.mark.integration


def git(repo: Path, *args: str) -> bytes:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    completed = subprocess.run(["git", *args], cwd=repo, env=environment, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr.decode()
    return completed.stdout


@pytest.fixture
def workspace(tmp_path: Path) -> WorkspaceStorage:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "--initial-branch=work/test", "--template=")
    git(repo, "config", "user.name", "ParkD Storage Test")
    git(repo, "config", "user.email", "storage@example.invalid")
    (repo / "docs").mkdir()
    (repo / "docs/a.md").write_bytes(b"initial a\n")
    (repo / "docs/b.md").write_bytes(b"initial b\n")
    git(repo, "add", "docs/a.md", "docs/b.md")
    git(repo, "commit", "-m", "Isolated fixture")
    return WorkspaceStorage(repo, tmp_path / "state")


def save(storage: WorkspaceStorage, value: bytes, label: str = "a") -> dict[str, object]:
    return storage.save(
        {"docs/a.md": value}, {"docs/a.md": digest(storage.read_file("docs/a.md"))},
        operation_id=f"op_{label}", request_id=f"req_{label}", idempotency_key=f"key_{label}",
        fingerprint=hashlib.sha256(value).hexdigest(), message=f"Storage {label}",
    )


def capture_media(storage: WorkspaceStorage, value: bytes, label: str, mode: str = "plain_git") -> tuple[str, FileSnapshot]:
    directory = storage.state / "uploads" / label
    private_directory(directory)
    source = directory / "content.blob"
    source.write_bytes(value)
    source.chmod(0o600)
    sha256 = hashlib.sha256(value).hexdigest()
    captured = storage.capture_file(source, sha256=sha256, size=len(value), storage_mode=mode)
    return f"assets/blobs/{sha256[:2]}/{sha256}.bin", captured


def save_media(storage: WorkspaceStorage, path: str, snapshot: FileSnapshot, label: str) -> dict[str, object]:
    attributes, expected = storage.media_attributes(path, snapshot.storage_mode)
    return storage.save(
        {path: snapshot, **attributes}, {path: storage.file_digest(path), **expected},
        operation_id=f"op_media_{label}", request_id=f"req_media_{label}",
        idempotency_key=f"key_media_{label}", fingerprint=f"media-{label}", message=f"Media {label}",
    )


def test_file_media_journal_has_only_private_descriptor_and_raw_git_is_exact(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A newline-rich binary also verifies that core.autocrlf cannot alter bytes.
    value = (b"media\r\n" + b"\0\xff\x01") * 70000
    git(workspace.repo, "config", "core.autocrlf", "true")
    path, snapshot = capture_media(workspace, value, "raw")
    original_read = workspace._read

    def refuse_blob_read(relative: str) -> bytes | None:
        assert not relative.startswith("assets/blobs/") or relative.endswith(".gitattributes")
        return original_read(relative)

    monkeypatch.setattr(workspace, "_read", refuse_blob_read)
    index = (workspace.repo / ".git/index").read_bytes()
    result = save_media(workspace, path, snapshot, "raw")
    assert result["saved"] and not result["committed"]
    journal = (workspace.state / "storage.json").read_bytes()
    descriptor = json.loads(journal)["pending"][0]["files"][path]
    assert descriptor == snapshot.descriptor()
    assert len(journal) < 4096 and str(snapshot.root).encode() not in journal
    assert hash_file(workspace.repo / path) == (snapshot.sha256, snapshot.size)
    committed = commit_pending(workspace)["operations"][0]["commit_oid"]
    assert git(workspace.repo, "show", f"{committed}:{path}") == value
    assert (workspace.repo / ".git/index").read_bytes() == index
    assert not snapshot.path.exists()


def test_file_media_recovery_after_interrupted_original_publication(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, snapshot = capture_media(workspace, b"recover media\0" * 90000, "recover")
    original = workspace._replace_file

    def interrupted(relative: str, content: bytes | FileSnapshot | None) -> None:
        original(relative, content)
        if relative == path:
            raise OSError("Simulated termination immediately after blob publication")

    monkeypatch.setattr(workspace, "_replace_file", interrupted)
    with pytest.raises(OSError):
        save_media(workspace, path, snapshot, "recover")
    assert snapshot.path.exists()
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    assert restarted.recover()["saved"]
    assert hash_file(workspace.repo / path) == (snapshot.sha256, snapshot.size)
    result = commit_pending(restarted)["operations"][0]
    assert git(workspace.repo, "show", f"{result['commit_oid']}:{path}").startswith(b"recover media\0")
    assert not snapshot.path.exists()


def test_two_file_media_captures_keep_exact_queue_and_user_staging(workspace: WorkspaceStorage) -> None:
    (workspace.repo / "docs/b.md").write_bytes(b"user stage survives media")
    git(workspace.repo, "add", "docs/b.md")
    index = (workspace.repo / ".git/index").read_bytes()
    first_path, first = capture_media(workspace, b"A\0" * 200000, "first")
    second_path, second = capture_media(workspace, b"B\0" * 200000, "second")
    save_media(workspace, first_path, first, "first")
    save_media(workspace, second_path, second, "second")
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    operations = commit_pending(restarted)["operations"]
    assert git(workspace.repo, "show", f"{operations[0]['commit_oid']}:{first_path}") == b"A\0" * 200000
    assert second_path.encode() not in git(workspace.repo, "ls-tree", "-r", operations[0]["commit_oid"])
    assert git(workspace.repo, "show", f"{operations[1]['commit_oid']}:{second_path}") == b"B\0" * 200000
    assert git(workspace.repo, "show", f"{operations[1]['commit_oid']}:docs/b.md") == b"initial b\n"
    assert (workspace.repo / ".git/index").read_bytes() == index


def test_file_media_external_original_or_private_snapshot_is_preserved(workspace: WorkspaceStorage) -> None:
    path, snapshot = capture_media(workspace, b"captured immutable media", "external")
    save_media(workspace, path, snapshot, "external")
    (workspace.repo / path).write_bytes(b"user external media")
    with pytest.raises(ProjectError) as problem:
        commit_pending(workspace)
    assert problem.value.code == "recovery_required"
    assert (workspace.repo / path).read_bytes() == b"user external media"
    assert snapshot.path.exists()


def test_file_media_tampered_private_capture_cannot_publish(workspace: WorkspaceStorage) -> None:
    path, snapshot = capture_media(workspace, b"validated media", "tampered")
    save_media(workspace, path, snapshot, "tampered")
    snapshot.path.write_bytes(b"unexpected capture change")
    with pytest.raises(ProjectError) as problem:
        commit_pending(WorkspaceStorage(workspace.repo, workspace.state))
    assert problem.value.code == "recovery_required"
    assert (workspace.repo / path).read_bytes() == b"validated media"


def test_media_capture_external_path_and_journal_path_injection_are_rejected(
    workspace: WorkspaceStorage, tmp_path: Path,
) -> None:
    outside = tmp_path / "outside.blob"
    outside.write_bytes(b"outside")
    outside.chmod(0o600)
    with pytest.raises(ProjectError) as problem:
        workspace.capture_file(outside, sha256=hashlib.sha256(b"outside").hexdigest(), size=7, storage_mode="plain_git")
    assert problem.value.code == "invalid_path"
    path, snapshot = capture_media(workspace, b"safe media", "injection")
    save_media(workspace, path, snapshot, "injection")
    journal_path = workspace.state / "storage.json"
    journal = json.loads(journal_path.read_bytes())
    journal["pending"][0]["files"][path]["ref"] = "../outside.blob"
    journal_path.write_text(json.dumps(journal))
    with pytest.raises(ProjectError) as invalid:
        commit_pending(WorkspaceStorage(workspace.repo, workspace.state))
    assert invalid.value.code == "recovery_required"
    assert outside.read_bytes() == b"outside"


@pytest.mark.parametrize("filter_name", ["lfs", "custom"])
def test_plain_media_cannot_bypass_existing_filter_rules(workspace: WorkspaceStorage, filter_name: str) -> None:
    (workspace.repo / ".gitattributes").write_text(f"assets/blobs/** filter={filter_name}\n")
    path, _ = capture_media(workspace, b"explicit plain must respect existing filter", filter_name)
    with pytest.raises(ProjectError) as problem:
        workspace.media_attributes(path, "plain_git")
    assert problem.value.code == "unsupported_snapshot"
    assert not (workspace.repo / path).exists()


def test_file_snapshot_from_other_workspace_is_rejected(workspace: WorkspaceStorage, tmp_path: Path) -> None:
    sha256 = hashlib.sha256(b"external snapshot").hexdigest()
    root = tmp_path / "other-snapshots"
    root.mkdir(mode=0o700)
    (root / sha256).write_bytes(b"external snapshot")
    (root / sha256).chmod(0o600)
    snapshot = FileSnapshot(root, sha256, sha256, 17, "plain_git")
    path = f"assets/blobs/{sha256[:2]}/{sha256}.bin"
    with pytest.raises(ProjectError) as problem:
        save_media(workspace, path, snapshot, "other")
    assert problem.value.code == "invalid_path"
    assert not (workspace.repo / path).exists()


@pytest.mark.skipif(lfs_executable() is None, reason="Real Git LFS executable is required")
def test_large_lfs_media_keeps_real_object_and_pointer_after_restart(workspace: WorkspaceStorage) -> None:
    value = b"actual LFS large blob\0\r\n" * 450000
    path, snapshot = capture_media(workspace, value, "lfs", "lfs")
    assert snapshot.size > 8 * 1024 * 1024
    save_media(workspace, path, snapshot, "lfs")
    assert (workspace.state / "storage.json").stat().st_size < 4096
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    committed = commit_pending(restarted)["operations"][0]["commit_oid"]
    pointer = git(workspace.repo, "show", f"{committed}:{path}")
    assert pointer == (f"version https://git-lfs.github.com/spec/v1\noid sha256:{snapshot.sha256}\nsize {snapshot.size}\n").encode()
    object_path = workspace.repo / ".git/lfs/objects" / snapshot.sha256[:2] / snapshot.sha256[2:4] / snapshot.sha256
    assert hash_file(object_path) == (snapshot.sha256, snapshot.size)
    assert hash_file(workspace.repo / path) == (snapshot.sha256, snapshot.size)
    # Rebuild disposable recovery state while retaining the user's unmodified
    # index, then confirm immutable blob verification still uses actual bytes.
    assert WorkspaceStorage(workspace.repo, workspace.state).file_digest(path) == snapshot.sha256


@pytest.mark.skipif(lfs_executable() is None, reason="Real Git LFS executable is required")
def test_historical_lfs_open_uses_verified_object_without_executable_or_current_blob(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = b"historical media\0\r\n" * 70000
    path, snapshot = capture_media(workspace, value, "history", "lfs")
    save_media(workspace, path, snapshot, "history")
    oid = commit_pending(workspace)["operations"][0]["commit_oid"]
    (workspace.repo / path).unlink()
    attr_path = (workspace.repo / path).parent / ".gitattributes"
    attr_path.write_text(Path(path).name + " -filter -text\n")
    monkeypatch.setenv("GDP_GIT_LFS_EXECUTABLE", str(workspace.state / "unavailable-lfs"))
    with workspace.open_at_commit(oid, path) as handle:
        assert handle is not None
        assert handle.read(19) == value[:19]
        # The historical object is independent of uncommitted current attrs.
        assert handle.read() == value[19:]
    assert workspace.read_at_commit(oid, path) == value


@pytest.mark.skipif(lfs_executable() is None, reason="Real Git LFS executable is required")
@pytest.mark.parametrize("problem", ["missing", "corrupt", "linked"])
def test_historical_lfs_missing_or_corrupt_object_does_not_fetch(
    workspace: WorkspaceStorage, problem: str, tmp_path: Path,
) -> None:
    path, snapshot = capture_media(workspace, b"local past media" * 30000, problem, "lfs")
    save_media(workspace, path, snapshot, problem)
    oid = commit_pending(workspace)["operations"][0]["commit_oid"]
    actual = workspace.repo / ".git/lfs/objects" / snapshot.sha256[:2] / snapshot.sha256[2:4] / snapshot.sha256
    if problem == "missing":
        actual.unlink()
    elif problem == "corrupt":
        actual.write_bytes(b"corrupt local LFS file")
    else:
        outside = tmp_path / "linked-lfs-object"
        outside.write_bytes(b"external data must not be read")
        actual.unlink()
        actual.symlink_to(outside)
    before = git(workspace.repo, "rev-parse", "HEAD")
    with pytest.raises(ProjectError) as failure:
        workspace.read_at_commit(oid, path)
    assert failure.value.status == 409
    assert failure.value.code in {"attachment_incomplete", "linked_path"}
    assert git(workspace.repo, "rev-parse", "HEAD") == before


def test_plain_git_pointer_text_is_preserved_without_lfs_attribute(workspace: WorkspaceStorage) -> None:
    value = b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 99\n"
    path, snapshot = capture_media(workspace, value, "pointer-text")
    save_media(workspace, path, snapshot, "pointer-text")
    oid = commit_pending(workspace)["operations"][0]["commit_oid"]
    assert workspace.read_at_commit(oid, path) == value


@pytest.mark.skipif(lfs_executable() is None, reason="Real Git LFS executable is required")
def test_duplicate_lfs_blob_with_new_metadata_recreates_missing_object_without_original_write(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = b"shared immutable LFS content\0" * 30000
    path, first = capture_media(workspace, value, "dup-first", "lfs")
    save_media(workspace, path, first, "dup-first")
    commit_pending(workspace)
    object_path = workspace.repo / ".git/lfs/objects" / first.sha256[:2] / first.sha256[2:4] / first.sha256
    object_path.unlink()
    same_path, second = capture_media(workspace, value, "dup-second", "lfs")
    assert same_path == path
    attributes, attribute_expected = workspace.media_attributes(path, "lfs")
    written: list[str] = []
    original = workspace._replace_file

    def record_write(relative: str, content: bytes | FileSnapshot | None) -> None:
        written.append(relative)
        original(relative, content)

    monkeypatch.setattr(workspace, "_replace_file", record_write)
    metadata_path = "assets/meta/asset_duplicate.json"
    index = (workspace.repo / ".git/index").read_bytes()
    workspace.save(
        {path: second, metadata_path: b'{"title":"Different use"}\n', **attributes},
        {path: second.sha256, metadata_path: None, **attribute_expected},
        operation_id="op_dup_second", request_id="req_dup_second", idempotency_key="key_dup_second",
        fingerprint="same-lfs-new-metadata", message="Another use of the same immutable blob",
    )
    assert path not in written
    journal = json.loads((workspace.state / "storage.json").read_bytes())
    assert journal["pending"][0]["files"][path] == second.descriptor()
    committed = commit_pending(workspace)["operations"][0]["commit_oid"]
    assert hash_file(object_path) == (second.sha256, second.size)
    assert workspace.read_at_commit(committed, path) == value
    assert (workspace.repo / ".git/index").read_bytes() == index
    assert path not in written


@pytest.mark.skipif(lfs_executable() is None, reason="Real Git LFS executable is required")
@pytest.mark.parametrize("object_present", [True, False])
def test_pure_lfs_noop_requires_verified_local_object_and_keeps_generation(
    workspace: WorkspaceStorage, object_present: bool,
) -> None:
    value = b"existing LFS no-op\0" * 30000
    path, first = capture_media(workspace, value, "noop-first", "lfs")
    save_media(workspace, path, first, "noop-first")
    commit_pending(workspace)
    before = workspace.status()
    object_path = workspace.repo / ".git/lfs/objects" / first.sha256[:2] / first.sha256[2:4] / first.sha256
    if not object_present:
        object_path.unlink()
    _, second = capture_media(workspace, value, "noop-second", "lfs")
    if object_present:
        result = save_media(workspace, path, second, "noop-second")
        assert result["saved"] and result["committed"]
        assert not second.path.exists()
    else:
        with pytest.raises(ProjectError) as problem:
            save_media(workspace, path, second, "noop-second")
        assert problem.value.code == "attachment_incomplete" and problem.value.status == 409
    after = workspace.status()
    assert after["head"] == before["head"]
    assert after["generation"] == before["generation"]
    assert after["pending_count"] == 0
    assert hash_file(workspace.repo / path) == (first.sha256, first.size)


def test_saved_then_one_user_commit_records_the_latest_bytes_of_a_and_b(workspace: WorkspaceStorage) -> None:
    first_head = git(workspace.repo, "rev-parse", "HEAD").strip().decode()
    index = (workspace.repo / ".git/index").read_bytes()
    a = save(workspace, "체력: 100\r\n".encode(), "a")
    b = save(workspace, "체력: 120\r\n".encode(), "b")
    assert a["saved"] and not a["committed"]
    assert a["generation"] == 1 and b["generation"] == 2
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    assert restarted.status()["pending_count"] == 2
    result = commit_pending(restarted)
    # Both operations touch docs/a.md: the closed selection records them in one commit (ADR 0111).
    first, second = result["operations"]
    assert first["commit_oid"] == second["commit_oid"]
    assert git(workspace.repo, "show", f"{second['commit_oid']}:docs/a.md") == "체력: 120\r\n".encode()
    assert git(workspace.repo, "rev-parse", f"{second['commit_oid']}^").strip().decode() == first_head
    assert (workspace.repo / ".git/index").read_bytes() == index
    assert restarted.status()["committed"]
    assert json.loads((workspace.state / "storage.json").read_bytes())["pending"] == []


def test_pending_and_git_evidence_reject_duplicate_with_changed_payload(workspace: WorkspaceStorage) -> None:
    value = b"new a\n"
    first = save(workspace, value)
    duplicate = workspace.lookup("key_a", "req_a", hashlib.sha256(value).hexdigest())
    assert duplicate == first
    with pytest.raises(ProjectError, match="다른 내용") as conflict:
        workspace.lookup("key_a", "req_a", "other-fingerprint")
    assert conflict.value.code == "idempotency_conflict"
    committed = commit_pending(workspace)["operations"][0]
    # No completed-operation records are needed in state or a history database.
    (workspace.state / "storage.json").unlink()
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    assert restarted.lookup("key_a", "req_a", hashlib.sha256(value).hexdigest()) == committed
    assert restarted.status()["generation"] == 1


def test_merged_second_parent_operation_is_found_after_cache_rebuild(workspace: WorkspaceStorage) -> None:
    initial = git(workspace.repo, "rev-parse", "HEAD").strip().decode()
    value = b"app operation from merged branch\n"
    save(workspace, value)
    committed = commit_pending(workspace)["operations"][0]
    # This is an explicit isolated test Git operation, not user-data cleanup.
    git(workspace.repo, "add", "docs/a.md")
    git(workspace.repo, "checkout", "-b", "work/merge-target", initial)
    git(workspace.repo, "commit", "--allow-empty", "-m", "Divergent first parent")
    git(workspace.repo, "merge", "--no-ff", "work/test", "-m", "Merge app operation as second parent")
    (workspace.state / "storage.json").unlink()
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    assert restarted.lookup("key_a", "req_a", hashlib.sha256(value).hexdigest()) == committed


def test_commit_failure_preserves_saved_bytes_and_retry_queue(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    save(workspace, b"survives commit failure\n")
    original = workspace.snapshots.commit

    def fail(*args: object, **kwargs: object) -> str:
        raise SnapshotError("Unavailable writer")

    monkeypatch.setattr(workspace.snapshots, "commit", fail)
    with pytest.raises(ProjectError) as error:
        commit_pending(workspace)
    assert error.value.code == "commit_failed"
    assert workspace.read_file("docs/a.md") == b"survives commit failure\n"
    assert workspace.status()["pending_count"] == 1
    monkeypatch.setattr(workspace.snapshots, "commit", original)
    assert commit_pending(workspace)["committed"]


def test_external_head_and_index_changes_are_preserved(workspace: WorkspaceStorage) -> None:
    save(workspace, b"saved a\n")
    (workspace.repo / "docs/b.md").write_bytes(b"user staging\n")
    git(workspace.repo, "add", "docs/b.md")
    index = (workspace.repo / ".git/index").read_bytes()
    assert workspace.status()["reconciliation_required"]
    with pytest.raises(ProjectError) as error:
        commit_pending(workspace)
    assert error.value.code == "reconciliation_required"
    assert (workspace.repo / ".git/index").read_bytes() == index
    assert (workspace.repo / "docs/a.md").read_bytes() == b"saved a\n"


def test_external_commit_blocks_pending_queue(workspace: WorkspaceStorage) -> None:
    save(workspace, b"saved a\n")
    git(workspace.repo, "commit", "--allow-empty", "-m", "External head advance")
    external = git(workspace.repo, "rev-parse", "HEAD")
    with pytest.raises(ProjectError) as error:
        commit_pending(workspace)
    assert error.value.code == "reconciliation_required"
    assert git(workspace.repo, "rev-parse", "HEAD") == external


def test_external_pending_file_is_never_overwritten_or_committed(workspace: WorkspaceStorage) -> None:
    save(workspace, b"saved a\n")
    (workspace.repo / "docs/a.md").write_bytes(b"external user value\n")
    initial = git(workspace.repo, "rev-parse", "HEAD")
    with pytest.raises(ProjectError) as error:
        commit_pending(workspace)
    assert error.value.code == "recovery_required"
    assert (workspace.repo / "docs/a.md").read_bytes() == b"external user value\n"
    assert git(workspace.repo, "rev-parse", "HEAD") == initial


def test_unrelated_managed_external_edit_preserves_pending_save_and_commit(workspace: WorkspaceStorage) -> None:
    workspace.save(
        {"docs/a.md": b"managed a\n", "docs/b.md": b"managed b\n"},
        {"docs/a.md": digest(b"initial a\n"), "docs/b.md": digest(b"initial b\n")},
        operation_id="op_manage", request_id="req_manage", idempotency_key="key_manage",
        fingerprint="manage-two-files", message="Manage fixture originals",
    )
    commit_pending(workspace)
    first = save(workspace, b"queued a one\n", "one")
    (workspace.repo / "docs/b.md").write_bytes(b"unrelated user edit\n")
    second = save(workspace, b"queued a two\n", "two")
    assert first["saved"] and second["saved"]
    assert workspace.status()["external_changes"] == ["docs/b.md"]
    assert not workspace.status()["recovery_required"]
    with pytest.raises(ProjectError) as error:
        workspace.save(
            {"docs/b.md": b"must not overwrite user\n"},
            {"docs/b.md": digest(b"unrelated user edit\n")},
            operation_id="op_b", request_id="req_b", idempotency_key="key_b",
            fingerprint="b-conflict", message="Rejected overlapping user edit",
        )
    assert error.value.code == "external_changes"
    committed = commit_pending(workspace)["operations"]
    assert len(committed) == 2 and committed[0]["commit_oid"] == committed[1]["commit_oid"]
    assert git(workspace.repo, "show", f"{committed[1]['commit_oid']}:docs/a.md") == b"queued a two\n"
    assert git(workspace.repo, "show", f"{committed[1]['commit_oid']}:docs/b.md") == b"managed b\n"
    assert (workspace.repo / "docs/b.md").read_bytes() == b"unrelated user edit\n"


def test_original_staging_is_preserved_and_dirty_target_is_rejected(workspace: WorkspaceStorage) -> None:
    (workspace.repo / "docs/b.md").write_bytes(b"staged by user\n")
    git(workspace.repo, "add", "docs/b.md")
    (workspace.repo / "docs/b.md").write_bytes(b"unstaged by user\n")
    index = (workspace.repo / ".git/index").read_bytes()
    save(workspace, b"app a\n")
    commit = commit_pending(workspace)["operations"][0]["commit_oid"]
    assert git(workspace.repo, "show", f"{commit}:docs/b.md") == b"initial b\n"
    assert (workspace.repo / ".git/index").read_bytes() == index
    with pytest.raises(ProjectError) as error:
        workspace.save(
            {"docs/b.md": b"replace user\n"}, {"docs/b.md": digest(b"unstaged by user\n")},
            operation_id="op_b", request_id="req_b", idempotency_key="key_b", fingerprint="b", message="B",
        )
    assert error.value.code == "external_changes"
    assert (workspace.repo / "docs/b.md").read_bytes() == b"unstaged by user\n"


def test_stale_full_file_digest_and_authorization_fail_before_journaling(workspace: WorkspaceStorage) -> None:
    with pytest.raises(ProjectError) as error:
        workspace.save(
            {"docs/a.md": b"bad"}, {"docs/a.md": digest(b"outdated")},
            operation_id="op", request_id="req", idempotency_key="key", fingerprint="f", message="A",
        )
    assert error.value.status == 412

    def deny() -> None:
        raise ProjectError("forbidden", "권한 없음", 403)

    with pytest.raises(ProjectError) as error:
        workspace.save(
            {"docs/a.md": b"bad"}, {"docs/a.md": digest(b"initial a\n")},
            operation_id="op", request_id="req", idempotency_key="key", fingerprint="f", message="A", authorize=deny,
        )
    assert error.value.status == 403
    assert workspace.status()["pending_count"] == 0
    assert workspace.read_file("docs/a.md") == b"initial a\n"


def test_noop_produces_no_commit_and_no_generation_change(workspace: WorkspaceStorage) -> None:
    initial = git(workspace.repo, "rev-parse", "HEAD")
    result = save(workspace, b"initial a\n")
    assert result["changed_paths"] == [] and result["generation"] == 0
    assert commit_pending(workspace)["operations"] == []
    assert git(workspace.repo, "rev-parse", "HEAD") == initial


def test_journal_capacity_rejects_next_save_and_preserves_retryable_pending_queue(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exercise the real admission/read/write paths with a small byte budget;
    # production retains the same 64 MiB limit for every path.
    monkeypatch.setattr(storage_module, "_JOURNAL_LIMIT", 4096)
    initial_head = git(workspace.repo, "rev-parse", "HEAD")
    index = (workspace.repo / ".git/index").read_bytes()
    accepted: list[bytes] = []
    journal = workspace.state / "storage.json"

    def unexpected_commit(*args: object, **kwargs: object) -> str:
        raise AssertionError("saving must not automatically flush the queue")

    with monkeypatch.context() as context:
        context.setattr(workspace.snapshots, "commit", unexpected_commit)
        for number in range(12):
            current = workspace.read_file("docs/a.md")
            prior_journal = journal.read_bytes()
            value = bytes([65 + number]) * 512
            try:
                saved = save(workspace, value, f"capacity_{number}")
            except ProjectError as error:
                assert error.code == "storage_queue_full" and error.status == 503
                assert journal.read_bytes() == prior_journal
                assert workspace.read_file("docs/a.md") == current
                break
            assert saved["saved"] and not saved["committed"]
            accepted.append(value)
            assert journal.stat().st_size <= 4096
        else:
            pytest.fail("repeated snapshots exceeded the bounded queue without rejection")

    assert len(accepted) >= 2
    assert git(workspace.repo, "rev-parse", "HEAD") == initial_head
    assert (workspace.repo / ".git/index").read_bytes() == index
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    assert restarted.recover()["pending_count"] == len(accepted)
    committed = commit_pending(restarted)["operations"]
    assert len(committed) == len(accepted) and len({result["commit_oid"] for result in committed}) == 1
    assert git(workspace.repo, "show", f"{committed[-1]['commit_oid']}:docs/a.md") == accepted[-1]
    assert save(restarted, value, f"capacity_{number}")["saved"]
    assert commit_pending(restarted)["committed"]
    assert (workspace.repo / ".git/index").read_bytes() == index


def test_journal_capacity_reserves_new_managed_paths_before_first_publication(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace.status()
    state = workspace._load()
    state["generation"] = 9  # publication also expands the generation to two digits
    workspace._write_state(state)
    journal = workspace.state / "storage.json"
    previous = journal.read_bytes()
    monkeypatch.setattr(storage_module, "_JOURNAL_LIMIT", 5120)
    files = {f"docs/{'x' * 150}-{number}.md": b"" for number in range(10)}
    with pytest.raises(ProjectError) as error:
        workspace.save(
            files, dict.fromkeys(files), operation_id="op_headroom", request_id="req_headroom",
            idempotency_key="key_headroom", fingerprint="headroom", message="Metadata headroom",
        )
    assert error.value.code == "storage_queue_full"
    assert journal.read_bytes() == previous
    assert all(not (workspace.repo / path).exists() for path in files)
    assert workspace.recover()["generation"] == 9
    assert workspace.status()["pending_count"] == 0


def test_internal_journal_write_checks_utf8_bytes_and_preserves_existing_state(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    save(workspace, b"pending original\n")
    journal = workspace.state / "storage.json"
    previous = journal.read_bytes()
    state = workspace._load()
    state["capacity_fixture"] = "\uac00" * 2000
    monkeypatch.setattr(storage_module, "_JOURNAL_LIMIT", 4096)
    assert len(json.dumps(state, ensure_ascii=False, separators=(",", ":"))) < 4096
    with pytest.raises(ProjectError) as error:
        workspace._write_state(state)
    assert error.value.code == "storage_queue_full"
    assert journal.read_bytes() == previous
    assert workspace.read_file("docs/a.md") == b"pending original\n"
    assert workspace.recover()["pending_count"] == 1
    assert not list(workspace.state.glob("storage-*.tmp"))


def test_journal_capacity_reserves_diagnosis_before_deletion_shrinks_metadata(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    save(workspace, b"managed original\n")
    commit_pending(workspace)
    journal = workspace.state / "storage.json"
    previous = journal.read_bytes()

    def delete() -> dict[str, object]:
        return workspace.save(
            {"docs/a.md": None}, {"docs/a.md": digest(b"managed original\n")},
            operation_id="op_delete_boundary", request_id="req_delete_boundary",
            idempotency_key="key_delete_boundary", fingerprint="delete-boundary",
            message="Deletion capacity boundary",
        )

    def stop_before_publication(*args: object, **kwargs: object) -> None:
        raise OSError("fixture interruption before replacing the original")

    with monkeypatch.context() as context:
        context.setattr(workspace, "_replace_file", stop_before_publication)
        with pytest.raises(OSError):
            delete()
    intent = journal.read_bytes()
    assert json.loads(intent)["pending"][0]["saved"] is False
    assert (workspace.repo / "docs/a.md").read_bytes() == b"managed original\n"
    # Rewind only this isolated interrupted fixture to retry at the measured
    # intent size. Final hash->null metadata is smaller, but an early diagnostic
    # still needs space before any file can be deleted.
    journal.write_bytes(previous)
    monkeypatch.setattr(storage_module, "_JOURNAL_LIMIT", len(intent))
    with pytest.raises(ProjectError) as error:
        delete()
    assert error.value.code == "storage_queue_full"
    assert journal.read_bytes() == previous
    assert workspace.read_file("docs/a.md") == b"managed original\n"
    assert workspace.recover()["pending_count"] == 0


def test_delete_create_and_read_previous_exact_bytes(workspace: WorkspaceStorage) -> None:
    initial = git(workspace.repo, "rev-parse", "HEAD").strip().decode()
    result = workspace.save(
        {"docs/a.md": None, "settings/rules.json": b"{}\n", "redirects/resources.json": b"[]\n"},
        {"docs/a.md": digest(b"initial a\n"), "settings/rules.json": None, "redirects/resources.json": None},
        operation_id="op_delete", request_id="req_delete", idempotency_key="key_delete",
        fingerprint="deletion-fingerprint", message="Explicit isolated deletion fixture",
    )
    assert result["generation"] == 1
    assert workspace.read_file("docs/a.md") is None
    committed = commit_pending(workspace)["operations"][0]["commit_oid"]
    assert workspace.read_at_commit(initial, "docs/a.md") == b"initial a\n"
    assert workspace.read_at_commit(committed, "docs/a.md") is None
    assert workspace.read_at_commit(committed, "settings/rules.json") == b"{}\n"


@pytest.mark.parametrize("path", ["../outside", ".git/config", "docs/../a.md", "/etc/passwd", "docs/link.md"])
def test_paths_and_symlinks_are_rejected(workspace: WorkspaceStorage, path: str, tmp_path: Path) -> None:
    (workspace.repo / "docs/link.md").symlink_to(tmp_path / "outside")
    with pytest.raises(ProjectError):
        workspace.read_file(path)
    assert not (tmp_path / "outside").exists()


def test_filters_fail_before_original_file_save(workspace: WorkspaceStorage) -> None:
    (workspace.repo / ".gitattributes").write_text("docs/*.md filter=lfs\n")
    with pytest.raises(ProjectError) as error:
        save(workspace, b"raw content must not bypass lfs")
    assert error.value.code == "unsupported_snapshot"
    assert (workspace.repo / "docs/a.md").read_bytes() == b"initial a\n"


def test_dirty_detection_never_runs_external_diff_textconv_or_clean_filter(workspace: WorkspaceStorage) -> None:
    sentinel = workspace.repo / "unexpected-command"
    helper = workspace.repo / "fixture-helper.sh"
    helper.write_text(f"#!/bin/sh\ntouch '{sentinel}'\ncat\n")
    helper.chmod(0o755)
    git(workspace.repo, "config", "diff.external", str(helper))
    git(workspace.repo, "config", "diff.sentinel.textconv", str(helper))
    git(workspace.repo, "config", "filter.sentinel.clean", str(helper))
    git(workspace.repo, "config", "filter.sentinel.smudge", str(helper))
    (workspace.repo / ".gitattributes").write_text("docs/*.md diff=sentinel filter=sentinel\n")
    (workspace.repo / "docs/a.md").write_bytes(b"changed outside app\n")
    status = workspace.status()
    assert "docs/a.md" in status["initial_dirty_paths"]
    assert not sentinel.exists()


def test_hardlinked_originals_are_not_read_or_replaced(workspace: WorkspaceStorage, tmp_path: Path) -> None:
    outside = tmp_path / "private-file"
    outside.write_bytes(b"private outside content")
    target = workspace.repo / "docs/a.md"
    target.unlink()
    os.link(outside, target)
    with pytest.raises(ProjectError):
        workspace.read_file("docs/a.md")
    assert outside.read_bytes() == b"private outside content"


@pytest.mark.skipif(os.name == "nt", reason="POSIX FIFO and private permission fixture")
def test_fifo_and_public_state_lock_are_rejected(workspace: WorkspaceStorage) -> None:
    os.mkfifo(workspace.repo / "docs/pipe.md")
    with pytest.raises(ProjectError):
        workspace.read_file("docs/pipe.md")
    (workspace.state / "storage.lock").chmod(0o644)
    with pytest.raises(ProjectError) as error:
        workspace.status()
    assert error.value.code == "state_permissions"


def test_two_instances_serialize_same_expected_revision(workspace: WorkspaceStorage) -> None:
    expected = digest(workspace.read_file("docs/a.md"))

    def update(label: str) -> str:
        storage = WorkspaceStorage(workspace.repo, workspace.state)
        try:
            storage.save(
                {"docs/a.md": label.encode()}, {"docs/a.md": expected},
                operation_id=f"op_{label}", request_id=f"req_{label}", idempotency_key=f"key_{label}",
                fingerprint=label, message=label,
            )
            return "saved"
        except ProjectError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(update, ["one", "two"]))
    assert sorted(results) == ["revision_conflict", "saved"]
    assert workspace.status()["pending_count"] == 1


def test_independent_processes_serialize_same_expected_revision(workspace: WorkspaceStorage) -> None:
    script = """
import sys
from pathlib import Path
from gdp.storage import WorkspaceStorage, digest
from gdp.project_config import ProjectError
s = WorkspaceStorage(Path(sys.argv[1]), Path(sys.argv[2]))
label = sys.argv[3]
try:
    s.save({'docs/a.md': label.encode()}, {'docs/a.md': digest(b'initial a\\n')},
           operation_id='op_'+label, request_id='req_'+label, idempotency_key='key_'+label,
           fingerprint=label, message=label)
    print('saved')
except ProjectError as error:
    print(error.code)
"""
    processes = [subprocess.Popen(
        [sys.executable, "-c", script, str(workspace.repo), str(workspace.state), label],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) for label in ("one", "two")]
    results = []
    for process in processes:
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr.decode()
        results.append(stdout.strip().decode())
    assert sorted(results) == ["revision_conflict", "saved"]
    assert workspace.status()["pending_count"] == 1


def test_corrupt_journal_never_resets_or_discards_pending_files(workspace: WorkspaceStorage) -> None:
    save(workspace, b"saved before corruption\n")
    journal = workspace.state / "storage.json"
    journal.write_bytes(b"{corrupt")
    with pytest.raises(ProjectError) as error:
        WorkspaceStorage(workspace.repo, workspace.state).recover()
    assert error.value.code == "recovery_required"
    assert (workspace.repo / "docs/a.md").read_bytes() == b"saved before corruption\n"
    assert journal.read_bytes() == b"{corrupt"


def _crash_child(workspace: WorkspaceStorage, script: str) -> None:
    completed = subprocess.run(
        [sys.executable, "-c", script, str(workspace.repo), str(workspace.state)],
        capture_output=True, check=False, timeout=30,
    )
    assert completed.returncode == 73, completed.stderr.decode()


_SAVE_TWO_CRASH = """
import os, sys
from pathlib import Path
from gdp.storage import WorkspaceStorage, digest
class CrashStorage(WorkspaceStorage):
    def _replace_file(self, path, content):
        super()._replace_file(path, content)
        os._exit(73)
s = CrashStorage(Path(sys.argv[1]), Path(sys.argv[2]))
s.save({'docs/a.md': b'new a\\n', 'docs/b.md': b'new b\\n'},
       {'docs/a.md': digest(b'initial a\\n'), 'docs/b.md': digest(b'initial b\\n')},
       operation_id='op_crash', request_id='req_crash', idempotency_key='key_crash',
       fingerprint='crash-two-files', message='Crash two-file transaction')
"""


def test_actual_child_exit_between_replaces_recovers_entire_generation(workspace: WorkspaceStorage) -> None:
    _crash_child(workspace, _SAVE_TWO_CRASH)
    assert (workspace.repo / "docs/a.md").read_bytes() == b"new a\n"
    assert (workspace.repo / "docs/b.md").read_bytes() == b"initial b\n"
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    # The first shared-lock read finishes recovery before publishing either file.
    assert restarted.read_file("docs/b.md") == b"new b\n"
    assert restarted.read_file("docs/a.md") == b"new a\n"
    assert restarted.status()["generation"] == 1
    assert commit_pending(restarted)["committed"]


def test_actual_child_exit_and_unexpected_bytes_require_manual_recovery(workspace: WorkspaceStorage) -> None:
    _crash_child(workspace, _SAVE_TWO_CRASH)
    (workspace.repo / "docs/b.md").write_bytes(b"user rescue edit\n")
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    with pytest.raises(ProjectError) as error:
        restarted.read_file("docs/a.md")
    assert error.value.code == "recovery_required"
    assert (workspace.repo / "docs/a.md").read_bytes() == b"new a\n"
    assert (workspace.repo / "docs/b.md").read_bytes() == b"user rescue edit\n"
    assert restarted.status()["generation"] == 0
    assert restarted.status()["recovery_required"]


def test_actual_child_exit_after_ref_update_does_not_recommit(workspace: WorkspaceStorage) -> None:
    save(workspace, b"committed at crash\n")
    script = """
import os, sys
from pathlib import Path
from gdp.storage import WorkspaceStorage
from gdp.git_snapshot import SnapshotGit
class CrashGit(SnapshotGit):
    def _git(self, options, environment, args, data):
        result = super()._git(options, environment, args, data)
        if args[0] == 'update-ref':
            os._exit(73)
        return result
s = WorkspaceStorage(Path(sys.argv[1]), Path(sys.argv[2]))
s.snapshots = CrashGit(s.repo)
changes = s.working_changes()
s.commit_selected([item["path"] for item in changes["files"]], "crash", expected_generation=changes["generation"])
"""
    _crash_child(workspace, script)
    count = git(workspace.repo, "rev-list", "--count", "HEAD")
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    assert restarted.recover()["pending_count"] == 0
    assert commit_pending(restarted)["operations"] == []
    assert git(workspace.repo, "rev-list", "--count", "HEAD") == count
    assert restarted.lookup("key_a", "req_a", hashlib.sha256(b"committed at crash\n").hexdigest())["committed"]


def test_explicit_app_identity_is_recorded(workspace: WorkspaceStorage) -> None:
    storage = WorkspaceStorage(workspace.repo, workspace.state, author=GitAuthor("ParkD", "parkd@localhost"))
    save(storage, b"app-author\n")
    oid = commit_pending(storage)["operations"][0]["commit_oid"]
    assert git(workspace.repo, "show", "-s", "--format=%an <%ae>", oid).strip() == b"ParkD <parkd@localhost>"


def test_parent_commit_rejects_root_and_other_branch_commit(workspace: WorkspaceStorage) -> None:
    initial = git(workspace.repo, "rev-parse", "HEAD").strip().decode()
    with pytest.raises(ProjectError) as error:
        workspace.parent_commit(initial)
    assert error.value.code == "unsupported_revert"
    tree = git(workspace.repo, "rev-parse", "HEAD^{tree}").strip().decode()
    other = git(workspace.repo, "commit-tree", tree, "-p", initial, "-m", "Other branch").strip().decode()
    with pytest.raises(ProjectError) as error:
        workspace.parent_commit(other)
    assert error.value.code == "invalid_commit"
    save(workspace, b"new\n")
    current = commit_pending(workspace)["operations"][0]["commit_oid"]
    assert workspace.parent_commit(current) == initial


def test_read_batch_checks_255_files_once_and_scopes_fast_path_to_instance(
    workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = {f"docs/batch-{number:03d}.md": f"body {number}\n".encode() for number in range(255)}
    workspace.save(
        files, dict.fromkeys(files), operation_id="op_batch", request_id="req_batch",
        idempotency_key="key_batch", fingerprint="batch-255", message="Managed batch fixture",
    )
    calls = {"load": 0, "recover": 0, "external": 0}
    for method, label in (("_load", "load"), ("_recover", "recover"), ("_external", "external")):
        original = getattr(workspace, method)

        def counted(*args: object, _original: object = original, _label: str = label, **kwargs: object) -> object:
            calls[_label] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(workspace, method, counted)
    with workspace.read_batch():
        for path, content in files.items():
            assert workspace.read_file(path) == content
        with workspace.read_batch():
            assert workspace.read_file("docs/a.md") == b"initial a\n"
        other = WorkspaceStorage(workspace.repo, workspace.state)
        loads: list[bool] = []
        other_load = other._load

        def load_other() -> dict[str, object]:
            loads.append(True)
            return other_load()

        monkeypatch.setattr(other, "_load", load_other)
        assert other.read_file("docs/a.md") == b"initial a\n"
        assert loads == [True]
    assert calls == {"load": 1, "recover": 1, "external": 1}
    assert workspace.read_file("docs/a.md") == b"initial a\n"
    assert calls == {"load": 2, "recover": 2, "external": 2}


def test_read_batch_blocks_other_thread_until_entire_batch_finishes(workspace: WorkspaceStorage) -> None:
    started, finished = threading.Event(), threading.Event()

    def read_in_other_thread() -> bytes | None:
        started.set()
        content = workspace.read_file("docs/a.md")
        finished.set()
        return content

    with ThreadPoolExecutor(max_workers=1) as pool:
        with workspace.read_batch():
            future = pool.submit(read_in_other_thread)
            assert started.wait(timeout=5)
            assert not finished.wait(timeout=0.05)
            assert workspace.read_file("docs/b.md") == b"initial b\n"
        assert future.result(timeout=5) == b"initial a\n"


def test_read_batch_recovers_crash_before_reading_first_file(workspace: WorkspaceStorage) -> None:
    _crash_child(workspace, _SAVE_TWO_CRASH)
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    with restarted.read_batch():
        assert restarted.read_file("docs/a.md") == b"new a\n"
        assert restarted.read_file("docs/b.md") == b"new b\n"
    assert restarted.status()["generation"] == 1


def test_read_batch_rejects_external_overlap_before_publishing_any_file(workspace: WorkspaceStorage) -> None:
    save(workspace, b"pending a\n")
    (workspace.repo / "docs/a.md").write_bytes(b"user external a\n")
    entered: list[bool] = []
    with pytest.raises(ProjectError) as error:
        with workspace.read_batch():
            entered.append(True)
            workspace.read_file("docs/b.md")
    assert error.value.code == "recovery_required"
    assert entered == []
    assert (workspace.repo / "docs/a.md").read_bytes() == b"user external a\n"
