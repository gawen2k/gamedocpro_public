"""Real temporary Git tests for exact snapshot publication (T32/T33)."""

from __future__ import annotations

import os
import subprocess
import hashlib
from pathlib import Path

import pytest
from gdp.git_snapshot import (
    GitAuthor,
    SnapshotConflictError,
    SnapshotError,
    SnapshotGit,
    UnsupportedSnapshotError,
    lfs_executable,
)
from gdp.blob_files import FileSnapshot, hash_file

pytestmark = pytest.mark.integration


def git(repo: Path, *args: str) -> bytes:
    environment = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    environment.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull})
    result = subprocess.run(
        ["git", *args], cwd=repo, env=environment, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr.decode()
    return result.stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "--initial-branch=work/test", "--template=")
    git(path, "config", "user.name", "ParkD Snapshot Test")
    git(path, "config", "user.email", "snapshot@example.invalid")
    (path / "docs").mkdir()
    (path / "docs/design.md").write_bytes(b"initial\n")
    (path / "docs/unrelated.md").write_bytes(b"unrelated initial\n")
    git(path, "add", "docs/design.md", "docs/unrelated.md")
    git(path, "commit", "-m", "Initial isolated fixture")
    return path


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").decode().strip()


def media_snapshot(tmp_path: Path, value: bytes, mode: str) -> tuple[str, FileSnapshot, str, bytes]:
    root = tmp_path / ("snapshots-" + mode)
    root.mkdir(mode=0o700, exist_ok=True)
    sha256 = hashlib.sha256(value).hexdigest()
    source = root / sha256
    source.write_bytes(value)
    source.chmod(0o600)
    snapshot = FileSnapshot(root, sha256, sha256, len(value), mode)
    path = f"assets/blobs/{sha256[:2]}/{sha256}.bin"
    attr_path = f"assets/blobs/{sha256[:2]}/.gitattributes"
    rule = (f"{sha256}.bin " + ("filter=lfs diff=lfs merge=lfs -text\n" if mode == "lfs" else "-filter -text\n")).encode()
    return path, snapshot, attr_path, rule


def test_file_snapshot_raw_commit_preserves_saved_source_and_user_index(repo: Path, tmp_path: Path) -> None:
    value = b"raw media\r\n\0\xff" * 80000
    path, snapshot, attr_path, rule = media_snapshot(tmp_path, value, "plain_git")
    index = (repo / ".git/index").read_bytes()
    committed = SnapshotGit(repo).commit({path: snapshot, attr_path: rule}, head(repo), "File media")
    assert git(repo, "show", f"{committed}:{path}") == value
    assert git(repo, "show", f"{committed}:{attr_path}") == rule
    assert hash_file(snapshot.path, private=True) == (snapshot.sha256, snapshot.size)
    assert (repo / ".git/index").read_bytes() == index
    assert not (repo / path).exists()


def test_file_snapshot_expected_head_race_keeps_branch_and_index(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, snapshot, attr_path, rule = media_snapshot(tmp_path, b"media parent race\0" * 40000, "plain_git")
    snapshots = SnapshotGit(repo)
    original = snapshots._git
    concurrent: list[str] = []

    def racing(options: list[str], environment: dict[str, str], args: tuple[str, ...], data: bytes | None) -> bytes:
        if args[0] == "update-ref":
            git(repo, "commit", "--allow-empty", "-m", "External media race")
            concurrent.append(head(repo))
        return original(options, environment, args, data)

    monkeypatch.setattr(snapshots, "_git", racing)
    index = (repo / ".git/index").read_bytes()
    with pytest.raises(SnapshotConflictError):
        snapshots.commit({path: snapshot, attr_path: rule}, head(repo), "File media race")
    assert head(repo) == concurrent[0]
    assert (repo / ".git/index").read_bytes() == index


def test_file_snapshot_lfs_cannot_run_without_actual_lfs_attributes(repo: Path, tmp_path: Path) -> None:
    path, snapshot, _, _ = media_snapshot(tmp_path, b"requires actual LFS attribute", "lfs")
    previous = head(repo)
    with pytest.raises(UnsupportedSnapshotError, match="actual filter=lfs"):
        SnapshotGit(repo).commit({path: snapshot}, previous, "Missing LFS attributes")
    assert head(repo) == previous


def test_file_snapshot_custom_filter_is_rejected_before_exact_rule_override(repo: Path, tmp_path: Path) -> None:
    path, snapshot, attr_path, rule = media_snapshot(tmp_path, b"custom filter cannot be hidden", "plain_git")
    (repo / ".gitattributes").write_text("assets/blobs/** filter=sentinel\n")
    sentinel = repo / "unexpected-media-filter"
    git(repo, "config", "filter.sentinel.clean", f"touch {sentinel}")
    with pytest.raises(UnsupportedSnapshotError):
        SnapshotGit(repo).commit({path: snapshot, attr_path: rule}, head(repo), "Custom filter")
    assert not sentinel.exists()


@pytest.mark.skipif(lfs_executable() is None, reason="Real Git LFS executable is required")
def test_file_snapshot_lfs_uses_official_clean_and_verifies_local_object(repo: Path, tmp_path: Path) -> None:
    value = b"actual LFS media\0\r\n" * 30000
    path, snapshot, attr_path, rule = media_snapshot(tmp_path, value, "lfs")
    sentinel = repo / "untrusted-lfs-clean"
    git(repo, "config", "filter.lfs.clean", f"touch {sentinel}")
    index = (repo / ".git/index").read_bytes()
    committed = SnapshotGit(repo).commit({path: snapshot, attr_path: rule}, head(repo), "Trusted LFS")
    pointer = git(repo, "show", f"{committed}:{path}")
    assert pointer == (f"version https://git-lfs.github.com/spec/v1\noid sha256:{snapshot.sha256}\nsize {snapshot.size}\n").encode()
    actual = repo / ".git/lfs/objects" / snapshot.sha256[:2] / snapshot.sha256[2:4] / snapshot.sha256
    assert hash_file(actual) == (snapshot.sha256, snapshot.size)
    assert not sentinel.exists()
    assert (repo / ".git/index").read_bytes() == index


@pytest.mark.skipif(lfs_executable() is None, reason="Real Git LFS executable is required")
def test_lfs_custom_extension_and_external_object_store_are_refused(repo: Path, tmp_path: Path) -> None:
    path, snapshot, attr_path, rule = media_snapshot(tmp_path, b"explicit LFS cannot run custom extension", "lfs")
    sentinel = repo / "unexpected-lfs-extension"
    git(repo, "config", "lfs.extension.evil.clean", f"touch {sentinel}")
    previous = head(repo)
    with pytest.raises(UnsupportedSnapshotError, match="extensions"):
        SnapshotGit(repo).commit({path: snapshot, attr_path: rule}, previous, "Refuse LFS extension")
    assert not sentinel.exists()
    git(repo, "config", "--unset", "lfs.extension.evil.clean")
    outside = tmp_path / "external-lfs-cache"
    git(repo, "config", "lfs.storage", str(outside))
    with pytest.raises(UnsupportedSnapshotError, match="External LFS"):
        SnapshotGit(repo).commit({path: snapshot, attr_path: rule}, previous, "Refuse external LFS store")
    assert not outside.exists()
    assert head(repo) == previous


def test_delayed_a_then_b_preserves_exact_bytes_and_real_index(repo: Path) -> None:
    previous = head(repo)
    captured_a = "공격력: 10\r\n".encode()
    captured_b = "공격력: 20\r\n".encode()
    (repo / "docs/design.md").write_bytes(captured_b)
    (repo / "docs/unrelated.md").write_bytes(b"user staged\n")
    git(repo, "add", "docs/unrelated.md")
    (repo / "docs/unrelated.md").write_bytes(b"user unstaged\n")
    (repo / "docs/untracked.md").write_bytes(b"untracked\n")
    index = (repo / ".git/index").read_bytes()
    snapshots = SnapshotGit(repo)
    first = snapshots.commit({"docs/design.md": captured_a}, previous, "Operation A")
    assert git(repo, "show", f"{first}:docs/design.md") == captured_a
    assert git(repo, "show", f"{first}:docs/unrelated.md") == b"unrelated initial\n"
    assert b"untracked" not in git(repo, "ls-tree", "-r", first)
    assert (repo / ".git/index").read_bytes() == index
    assert (repo / "docs/design.md").read_bytes() == captured_b
    second = snapshots.commit({"docs/design.md": captured_b}, first, "Operation B")
    assert git(repo, "rev-parse", f"{second}^").decode().strip() == first
    assert git(repo, "rev-parse", f"{first}^").decode().strip() == previous
    assert git(repo, "show", f"{second}:docs/design.md") == captured_b
    assert git(repo, "show", ":docs/unrelated.md") == b"user staged\n"
    assert (repo / "docs/unrelated.md").read_bytes() == b"user unstaged\n"
    assert (repo / ".git/index").read_bytes() == index


def test_same_target_staging_is_preserved_and_never_consumed(repo: Path) -> None:
    previous = head(repo)
    (repo / "docs/design.md").write_bytes(b"user staged on same target\n")
    git(repo, "add", "docs/design.md")
    (repo / "docs/design.md").write_bytes(b"user latest disk\n")
    index = (repo / ".git/index").read_bytes()
    commit = SnapshotGit(repo).commit({"docs/design.md": b"captured earlier\n"}, previous, "A")
    assert git(repo, "show", f"{commit}:docs/design.md") == b"captured earlier\n"
    assert git(repo, "show", ":docs/design.md") == b"user staged on same target\n"
    assert (repo / ".git/index").read_bytes() == index
    assert (repo / "docs/design.md").read_bytes() == b"user latest disk\n"


def test_stale_parent_is_rejected(repo: Path) -> None:
    previous = head(repo)
    git(repo, "commit", "--allow-empty", "-m", "External advance")
    external = head(repo)
    with pytest.raises(SnapshotConflictError):
        SnapshotGit(repo).commit({"docs/design.md": b"A"}, previous, "Stale A")
    assert head(repo) == external


def test_parent_race_is_rejected_by_actual_update_ref_cas(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snapshots = SnapshotGit(repo)
    original = snapshots._git
    external: list[str] = []

    def racing_git(
        options: list[str], env: dict[str, str], args: tuple[str, ...], data: bytes | None
    ) -> bytes:
        if args[0] == "update-ref":
            current = head(repo)
            tree = git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
            concurrent = (
                git(repo, "commit-tree", tree, "-p", current, "-m", "Concurrent external advance")
                .decode()
                .strip()
            )
            git(repo, "update-ref", "refs/heads/work/test", concurrent, current)
            external.append(head(repo))
        return original(options, env, args, data)

    monkeypatch.setattr(snapshots, "_git", racing_git)
    index = (repo / ".git/index").read_bytes()
    with pytest.raises(SnapshotConflictError, match="Conditional ref"):
        snapshots.commit({"docs/design.md": b"A"}, head(repo), "Racing A")
    assert head(repo) == external[0]
    assert git(repo, "show", ":docs/design.md") == b"initial\n"
    assert (repo / ".git/index").read_bytes() == index


@pytest.mark.parametrize("rule", ["filter=lfs", "filter=sentinel", "filter"])
@pytest.mark.parametrize("committed", [False, True])
def test_filter_targets_are_rejected_without_executing_filter(
    repo: Path, rule: str, committed: bool
) -> None:
    (repo / ".gitattributes").write_text(f"docs/*.md {rule}\n", encoding="utf-8")
    if committed:
        git(repo, "add", ".gitattributes")
        git(repo, "commit", "-m", "Filter rule fixture")
        (repo / ".gitattributes").unlink()
    sentinel = repo / "unexpected-filter"
    git(repo, "config", "filter.sentinel.clean", f"touch {sentinel}")
    previous = head(repo)
    with pytest.raises(UnsupportedSnapshotError, match="Filter/LFS"):
        SnapshotGit(repo).commit({"docs/design.md": b"A"}, previous, "A")
    assert head(repo) == previous
    assert not sentinel.exists()


def test_repository_hooks_signing_and_fsmonitor_are_not_executed(repo: Path) -> None:
    hooks = repo / "untrusted-hooks"
    hooks.mkdir()
    sentinel = repo / "unexpected-hook"
    for name in ("pre-commit", "post-commit", "reference-transaction"):
        hook = hooks / name
        hook.write_text(f"#!/bin/sh\ntouch '{sentinel}'\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
    git(repo, "config", "core.hooksPath", str(hooks))
    git(repo, "config", "core.fsmonitor", str(hooks / "pre-commit"))
    git(repo, "config", "commit.gpgSign", "true")
    git(repo, "config", "gpg.program", str(hooks / "pre-commit"))
    old = head(repo)
    result = SnapshotGit(repo).commit({"docs/design.md": b"A"}, old, "A")
    assert result != old
    assert not sentinel.exists()


@pytest.mark.parametrize(
    "path",
    [
        "../outside",
        "/tmp/outside",
        ".git/config",
        "docs/../x",
        "docs/.git/config",
        "docs//x",
        "docs/",
        "src/app.py",
        "docs/x\nmd",
        "docs\\x.md",
        "docs/C:escape.md",
    ],
)
def test_invalid_paths_are_rejected_before_git_writes(repo: Path, path: str) -> None:
    previous = head(repo)
    with pytest.raises(ValueError):
        SnapshotGit(repo).commit({path: b"A"}, previous, "Invalid")
    assert head(repo) == previous


def test_symlink_and_tracked_symlink_paths_are_rejected(repo: Path, tmp_path: Path) -> None:
    (repo / "docs/link.md").symlink_to(tmp_path / "outside")
    with pytest.raises(ValueError, match="Symlink"):
        SnapshotGit(repo).commit({"docs/link.md": b"A"}, head(repo), "A")
    git(repo, "add", "docs/link.md")
    git(repo, "commit", "-m", "Symlink fixture")
    (repo / "docs/link.md").unlink()
    with pytest.raises(UnsupportedSnapshotError, match="Tree paths"):
        SnapshotGit(repo).commit({"docs/link.md": b"A"}, head(repo), "A")


def test_explicit_bot_identity_is_required_if_local_author_is_absent(repo: Path) -> None:
    git(repo, "config", "--unset", "user.name")
    git(repo, "config", "--unset", "user.email")
    previous = head(repo)
    with pytest.raises(SnapshotError):
        SnapshotGit(repo).commit({"docs/design.md": b"A"}, previous, "Missing identity")
    assert head(repo) == previous
    result = SnapshotGit(repo, author=GitAuthor("ParkD Test Bot", "bot@example.invalid")).commit(
        {"docs/design.md": b"A"}, previous, "Explicit fixture bot"
    )
    assert (
        git(repo, "show", "-s", "--format=%an <%ae>", result).strip()
        == b"ParkD Test Bot <bot@example.invalid>"
    )


def test_executable_mode_is_preserved_and_new_file_never_reads_disk(repo: Path) -> None:
    git(repo, "update-index", "--chmod=+x", "docs/design.md")
    git(repo, "commit", "-m", "Mode fixture")
    result = SnapshotGit(repo).commit(
        {"docs/design.md": b"A", "docs/new.md": b"captured new file\x00\xff"},
        head(repo),
        "Two captured files",
    )
    assert git(repo, "ls-tree", result, "docs/design.md").startswith(b"100755 ")
    assert git(repo, "show", f"{result}:docs/new.md") == b"captured new file\x00\xff"
    assert not (repo / "docs/new.md").exists()


def test_branch_switch_during_preparation_is_rejected(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous = head(repo)
    git(repo, "branch", "work/other")
    snapshot = SnapshotGit(repo)
    original = snapshot._git

    def switching_git(
        options: list[str], env: dict[str, str], args: tuple[str, ...], data: bytes | None
    ) -> bytes:
        result = original(options, env, args, data)
        if args[0] == "commit-tree":
            git(repo, "symbolic-ref", "HEAD", "refs/heads/work/other")
        return result

    monkeypatch.setattr(snapshot, "_git", switching_git)
    with pytest.raises(SnapshotConflictError, match="Active branch changed"):
        snapshot.commit({"docs/design.md": b"A"}, previous, "Branch switch race")
    assert head(repo) == previous
    assert git(repo, "rev-parse", "refs/heads/work/test").decode().strip() == previous


def test_detached_head_is_explicitly_unsupported(repo: Path) -> None:
    git(repo, "checkout", "--detach")
    with pytest.raises(UnsupportedSnapshotError, match="attached local branch"):
        SnapshotGit(repo).commit({"docs/design.md": b"A"}, head(repo), "Detached")


def test_partial_clone_is_rejected_before_missing_objects_can_trigger_fetch(repo: Path) -> None:
    git(repo, "config", "remote.origin.promisor", "true")
    with pytest.raises(UnsupportedSnapshotError, match="Partial clones"):
        SnapshotGit(repo).commit({"docs/design.md": b"A"}, head(repo), "Partial clone")


def test_inherited_git_environment_cannot_redirect_objects_or_index(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unrelated = tmp_path / "unrelated-index"
    unrelated.write_bytes(b"Keep this foreign file")
    monkeypatch.setenv("GIT_INDEX_FILE", str(unrelated))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "wrong-repository"))
    result = SnapshotGit(repo).commit({"docs/design.md": b"A"}, head(repo), "Isolated environment")
    assert git(repo, "show", f"{result}:docs/design.md") == b"A"
    assert unrelated.read_bytes() == b"Keep this foreign file"


def test_sha256_repository_is_supported(tmp_path: Path) -> None:
    git(tmp_path, "init", "--initial-branch=work/test", "--object-format=sha256", "--template=")
    git(tmp_path, "config", "user.name", "ParkD SHA256 Test")
    git(tmp_path, "config", "user.email", "sha256@example.invalid")
    git(tmp_path, "commit", "--allow-empty", "-m", "Initial")
    result = SnapshotGit(tmp_path).commit(
        {"docs/design.md": b"A"}, head(tmp_path), "SHA256 snapshot"
    )
    assert len(result) == 64
    assert git(tmp_path, "show", f"{result}:docs/design.md") == b"A"


def test_deletion_and_settings_redirects_preserve_user_index(repo: Path) -> None:
    index = (repo / ".git/index").read_bytes()
    result = SnapshotGit(repo).commit(
        {"docs/design.md": None, "settings/project.json": b"{}\n", "redirects/resources.json": b"[]\n"},
        head(repo),
        "Captured deletion and project settings",
    )
    assert git(repo, "ls-tree", result, "docs/design.md") == b""
    assert git(repo, "show", f"{result}:settings/project.json") == b"{}\n"
    assert git(repo, "show", f"{result}:redirects/resources.json") == b"[]\n"
    assert (repo / "docs/design.md").read_bytes() == b"initial\n"
    assert (repo / ".git/index").read_bytes() == index


def test_identical_snapshot_does_not_create_empty_commit(repo: Path) -> None:
    previous = head(repo)
    result = SnapshotGit(repo).commit({"docs/design.md": b"initial\n"}, previous, "No effective change")
    assert result == previous
    assert head(repo) == previous
