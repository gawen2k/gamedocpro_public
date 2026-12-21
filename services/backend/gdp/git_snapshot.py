"""Exact-byte Git snapshots without modifying the user's index or working tree.

WorkspaceStorage supplies durable ordering and recovery. Media snapshots use a
bounded-memory pipeline; only explicit Git LFS clean is a permitted filter.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from gdp.blob_files import CHUNK_SIZE, FileSnapshot, hash_file, regular_file
from gdp.project_config import ProjectError, safe_path

_DOMAINS = frozenset(
    {"docs", "sheets", "assets", "summaries", "catalog", "views", "captures", "conversations", "settings", "redirects"}
)
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_MEDIA_PATH = re.compile(r"assets/blobs/[0-9a-f]{2}/[0-9a-f]{64}\.[a-z0-9]{1,12}\Z")
_MEDIA_ATTRIBUTES = re.compile(r"assets/blobs/[0-9a-f]{2}/\.gitattributes\Z")
_LFS_POINTER = re.compile(
    rb"version https://git-lfs.github.com/spec/v1\noid sha256:([0-9a-f]{64})\nsize ([0-9]+)\n\Z"
)


def lfs_executable() -> str | None:
    """Use the explicitly selected executable or an actual installed Git LFS."""
    configured = os.environ.get("GDP_GIT_LFS_EXECUTABLE")
    candidate = configured or shutil.which("git-lfs")
    if not candidate:
        return None
    path = Path(candidate)
    if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        return None
    return str(path.resolve())


class SnapshotError(RuntimeError):
    """The snapshot could not be committed; saved working files are untouched."""


class SnapshotConflictError(SnapshotError):
    """The expected parent or active branch changed; the caller must reconcile."""


class UnsupportedSnapshotError(SnapshotError):
    """The operation needs a capability outside this M0 experiment."""


@dataclass(frozen=True)
class GitAuthor:
    """Explicit attribution; there is intentionally no implicit bot identity."""

    name: str
    email: str

    def __post_init__(self) -> None:
        if any(
            not value.strip() or any(char in value for char in "\r\n\0<>")
            for value in (self.name, self.email)
        ):
            raise ValueError("Git author name and email must be explicit single-line values")


class SnapshotGit:
    """Commit supplied bytes on the current branch without reading file content.

    Identity comes from explicit ``author`` or this repository's local config.
    Global/system Git config and inherited GIT_* variables are isolated. No
    hooks, configured shell filters, signing commands, fsmonitor, or network
    fetch are executed. Explicit media LFS uses the selected Git LFS binary.
    Other configured filters are rejected for their target files.
    A caller must also coordinate external branch checkouts: the pre-publication
    branch check is not an atomic symbolic-ref compare on Git 2.43.
    """

    def __init__(self, repo: Path, *, author: GitAuthor | None = None) -> None:
        if repo.is_symlink():
            raise ValueError("Repository root must not be a symlink")
        self.repo = repo.resolve(strict=True)
        self.author = author

    def commit(self, files: Mapping[str, bytes | FileSnapshot | None], expected_head: str, message: str) -> str:
        """Publish an exact snapshot, or reject a changed expected parent.

        An unsuccessful final compare-and-swap can leave unreachable Git
        objects, but it never moves the branch to the rejected commit.
        """
        if not _OID.fullmatch(expected_head):
            raise ValueError("expected_head must be a full hexadecimal commit ID")
        if not message.strip() or "\0" in message:
            raise ValueError("A nonempty commit message without NUL is required")
        captured = dict(files)
        if not captured:
            raise ValueError("At least one captured file is required")
        for path, value in captured.items():
            self._validate_path(path)
            if value is not None and not isinstance(value, (bytes, FileSnapshot)):
                raise TypeError("Snapshots must contain captured immutable bytes")
            if isinstance(value, FileSnapshot):
                self._validate_media(path, value)
                value.verify()

        with tempfile.TemporaryDirectory(prefix="parkd-snapshot-") as directory:
            temporary = Path(directory)
            hooks = temporary / "empty-hooks"
            hooks.mkdir()
            environment = {
                key: value for key, value in os.environ.items() if not key.startswith("GIT_")
            }
            environment.update(
                {
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_ATTR_NOSYSTEM": "1",
                    "GIT_INDEX_FILE": str(temporary / "index"),
                    "GIT_NO_REPLACE_OBJECTS": "1",
                    "GIT_NO_LAZY_FETCH": "1",
                    "GIT_LITERAL_PATHSPECS": "1",
                    "GIT_TERMINAL_PROMPT": "0",
                }
            )
            options = [
                "-c",
                f"core.hooksPath={hooks}",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.splitIndex=false",
                "-c",
                "commit.gpgSign=false",
                "-c",
                "user.useConfigOnly=true",
            ]

            def git(*args: str, data: bytes | None = None) -> bytes:
                return self._git(options, environment, args, data)

            top_level = Path(git("rev-parse", "--show-toplevel").decode().strip()).resolve()
            if top_level != self.repo:
                raise ValueError("Repository must be its worktree root")
            # Older Git releases do not all honor GIT_NO_LAZY_FETCH. Reject
            # partial clones before reading trees instead of risking a fetch.
            for setting in git("config", "--null", "--list").split(b"\0"):
                key, _, value = setting.partition(b"\n")
                if key.lower() == b"extensions.partialclone" or (
                    key.lower().startswith(b"remote.")
                    and key.lower().endswith(b".promisor")
                    and value.lower() not in {b"false", b"no", b"off", b"0"}
                ):
                    raise UnsupportedSnapshotError(
                        "Partial clones require a separately approved fetch policy"
                    )
            try:
                branch = git("symbolic-ref", "--quiet", "HEAD").decode().strip()
            except SnapshotError as error:
                raise UnsupportedSnapshotError("An attached local branch is required") from error
            if not branch.startswith("refs/heads/"):
                raise UnsupportedSnapshotError("Only an existing local branch is supported")
            if git("rev-parse", "HEAD").decode().strip() != expected_head:
                raise SnapshotConflictError("HEAD no longer matches the captured parent")
            if git("cat-file", "-t", expected_head).strip() != b"commit":
                raise ValueError("expected_head must identify a commit")
            if self.author is not None:
                environment.update(
                    {
                        "GIT_AUTHOR_NAME": self.author.name,
                        "GIT_AUTHOR_EMAIL": self.author.email,
                        "GIT_COMMITTER_NAME": self.author.name,
                        "GIT_COMMITTER_EMAIL": self.author.email,
                    }
                )
            # Fail before writing objects when there is no explicit local identity.
            git("var", "GIT_AUTHOR_IDENT")
            git("var", "GIT_COMMITTER_IDENT")
            git("read-tree", expected_head)
            modes = self._tree_modes(git("ls-tree", "-rz", "--full-tree", expected_head))
            paths = b"".join(path.encode("utf-8") + b"\0" for path in captured)
            # Both committed and working attributes are inspected without invoking
            # a filter. This also protects against uncommitted LFS rules.
            self._check_filters(
                git("check-attr", "--cached", "-z", "--stdin", "filter", data=paths), captured,
                require_lfs=False,
            )
            self._check_filters(git("check-attr", "-z", "--stdin", "filter", data=paths), captured,
                                require_lfs=False)
            # Evaluate the exact attributes captured for this operation. The
            # real user index is never consulted or changed by this overlay.
            for path, value in captured.items():
                if _MEDIA_ATTRIBUTES.fullmatch(path) and isinstance(value, bytes):
                    self._validate_tree_path(path, modes)
                    blob = git("hash-object", "-w", "--no-filters", "--stdin", data=value).strip()
                    git("update-index", "-z", "--index-info", data=b"100644 " + blob + b"\t" + path.encode() + b"\0")
            filters = self._check_filters(
                git("check-attr", "--cached", "-z", "--stdin", "filter", data=paths), captured,
                require_lfs=True,
            )
            for path, value in captured.items():
                self._validate_tree_path(path, modes)
                if value is None:
                    entry = b"0 " + b"0" * len(expected_head) + b"\t" + path.encode("utf-8") + b"\0"
                    git("update-index", "-z", "--index-info", data=entry)
                    continue
                if isinstance(value, FileSnapshot):
                    if filters.get(path) == b"lfs":
                        pointer = self._clean_lfs(path, value, environment, options)
                        blob = git("hash-object", "-w", "--no-filters", "--stdin", data=pointer).strip()
                    else:
                        blob = self._hash_file(value, environment, options)
                else:
                    blob = git("hash-object", "-w", "--no-filters", "--stdin", data=value).strip()
                mode = modes.get(path, "100644")
                entry = mode.encode() + b" " + blob + b"\t" + path.encode("utf-8") + b"\0"
                git("update-index", "-z", "--index-info", data=entry)
            tree = git("write-tree").decode().strip()
            if tree == git("rev-parse", expected_head + "^{tree}").decode().strip():
                return expected_head
            commit = (
                git("commit-tree", tree, "-p", expected_head, "-F", "-", data=message.encode())
                .decode()
                .strip()
            )
            try:
                current_branch = git("symbolic-ref", "--quiet", "HEAD").decode().strip()
            except SnapshotError as error:
                raise SnapshotConflictError("Active branch became detached") from error
            if current_branch != branch:
                raise SnapshotConflictError("Active branch changed while preparing the snapshot")
            try:
                git("update-ref", "-m", "ParkD captured snapshot", branch, commit, expected_head)
            except SnapshotError as error:
                raise SnapshotConflictError(
                    "Conditional ref update failed; reconciliation is required"
                ) from error
            return commit

    def _git(
        self,
        options: list[str],
        environment: dict[str, str],
        args: tuple[str, ...],
        data: bytes | None,
    ) -> bytes:
        try:
            result = subprocess.run(
                ["git", "--no-pager", *options, *args],
                cwd=self.repo,
                env=environment,
                input=data,
                capture_output=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SnapshotError(f"Git {args[0]} could not finish") from error
        if result.returncode:
            # Do not copy arbitrary repository configuration or identity into UI errors.
            raise SnapshotError(f"Git {args[0]} failed with exit code {result.returncode}")
        return result.stdout

    def _validate_path(self, path: str) -> None:
        parts = path.split("/")
        if (
            not path
            or "\\" in path
            or ":" in path
            or any(ord(char) < 32 for char in path)
            or any(not part or (part.startswith(".") and not (
                part == ".gitattributes" and _MEDIA_ATTRIBUTES.fullmatch(path)
            )) for part in parts)
            or PurePosixPath(path).is_absolute()
            or (path != "project.yaml" and (len(parts) < 2 or parts[0] not in _DOMAINS))
        ):
            raise ValueError("Snapshot paths must be relative project data files")
        current = self.repo
        for part in parts:
            current /= part
            if current.is_symlink():
                raise ValueError("Symlink paths are not supported")
        if current.exists() and not current.is_file():
            raise ValueError("Snapshot target must be a regular file")

    @staticmethod
    def _tree_modes(tree: bytes) -> dict[str, str]:
        result: dict[str, str] = {}
        for entry in tree.split(b"\0"):
            if entry:
                metadata, path = entry.split(b"\t", 1)
                result[path.decode("utf-8", errors="surrogateescape")] = metadata.split()[
                    0
                ].decode()
        return result

    @staticmethod
    def _validate_tree_path(path: str, modes: Mapping[str, str]) -> None:
        for tracked, mode in modes.items():
            if (
                (tracked == path and mode not in {"100644", "100755"})
                or path.startswith(tracked + "/")
                or tracked.startswith(path + "/")
            ):
                raise UnsupportedSnapshotError(
                    "Tree paths must be regular files without symlink/submodule ancestors"
                )

    @staticmethod
    def _reject_filters(attributes: bytes) -> None:
        records = attributes.split(b"\0")
        for offset in range(0, len(records) - 1, 3):
            if records[offset + 2] not in {b"unspecified", b"unset"}:
                raise UnsupportedSnapshotError(
                    "Filter/LFS targets need the dedicated filter pipeline"
                )

    @staticmethod
    def _validate_media(path: str, value: FileSnapshot) -> None:
        if not _MEDIA_PATH.fullmatch(path) or path.split("/")[2] != value.sha256[:2] or not path.split("/")[-1].startswith(value.sha256 + "."):
            raise ValueError("File snapshots must target their content-addressed media blob")

    @staticmethod
    def _check_filters(
        attributes: bytes, files: Mapping[str, bytes | FileSnapshot | None], *, require_lfs: bool,
    ) -> dict[str, bytes]:
        result: dict[str, bytes] = {}
        records = attributes.split(b"\0")
        for offset in range(0, len(records) - 1, 3):
            path = records[offset].decode("utf-8")
            value = records[offset + 2]
            source = files[path]
            if source is None:
                # Removing a file runs no clean/smudge filter: an LFS media deletion (ADR 0120)
                # only drops the path; the local LFS object stays for history.
                result[path] = value
                continue
            if value not in {b"unspecified", b"unset"} and not (
                value == b"lfs" and isinstance(source, FileSnapshot) and source.storage_mode == "lfs"
            ):
                raise UnsupportedSnapshotError("Filter/LFS targets need the dedicated filter pipeline")
            if require_lfs and isinstance(source, FileSnapshot) and source.storage_mode == "lfs" and value != b"lfs":
                raise UnsupportedSnapshotError("Git LFS snapshots require an actual filter=lfs attribute")
            result[path] = value
        return result

    def _hash_file(self, source: FileSnapshot, environment: dict[str, str], options: list[str]) -> bytes:
        sha1 = hashlib.sha1()
        sha256 = hashlib.sha256()
        content_hash = hashlib.sha256()
        size = 0
        header = f"blob {source.size}\0".encode()
        sha1.update(header)
        sha256.update(header)
        with regular_file(source.path, private=True) as handle:
            while chunk := handle.read(CHUNK_SIZE):
                sha1.update(chunk)
                sha256.update(chunk)
                content_hash.update(chunk)
                size += len(chunk)
        if (content_hash.hexdigest(), size) != (source.sha256, source.size):
            raise SnapshotError("Media capture changed before Git hashing")
        expected = {sha1.hexdigest().encode(), sha256.hexdigest().encode()}
        with regular_file(source.path, private=True) as handle:
            try:
                result = subprocess.run(
                    ["git", "--no-pager", *options, "hash-object", "-w", "--no-filters", "--stdin"],
                    cwd=self.repo, env=environment, stdin=handle, capture_output=True, check=False, timeout=60,
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                raise SnapshotError("Git media hashing could not finish") from error
        if result.returncode:
            raise SnapshotError("Git media hashing failed")
        source.verify()
        if result.stdout.strip() not in expected:
            raise SnapshotError("Media capture changed during Git hashing")
        return result.stdout.strip()

    def _clean_lfs(
        self, path: str, source: FileSnapshot, environment: dict[str, str], options: list[str],
    ) -> bytes:
        executable = lfs_executable()
        if executable is None:
            raise UnsupportedSnapshotError("Git LFS is not installed")
        config = self._git(options, environment, ("config", "--null", "--list"), None)
        common = Path(self._git(options, environment, ("rev-parse", "--git-common-dir"), None).decode().strip())
        if not common.is_absolute():
            common = self.repo / common
        lfs_root = common.resolve(strict=True) / "lfs"
        object_path = lfs_root / "objects" / source.sha256[:2] / source.sha256[2:4] / source.sha256
        try:
            safe_path(object_path)
        except ProjectError as error:
            raise UnsupportedSnapshotError("Linked LFS object storage is not supported") from error
        for setting in config.split(b"\0"):
            key, _, value = setting.partition(b"\n")
            if key.lower().startswith(b"lfs.extension."):
                raise UnsupportedSnapshotError("Custom LFS extensions are not supported")
            if key.lower() == b"lfs.storage" and value:
                configured = Path(value.decode("utf-8"))
                if not configured.is_absolute():
                    configured = self.repo / configured
                if configured.absolute() != lfs_root:
                    raise UnsupportedSnapshotError("External LFS object storage is not supported")
        # Call the selected binary directly. Repository filter.lfs.clean is
        # arbitrary shell configuration and is intentionally never executed.
        clean_environment = {**environment, "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "lfs.storage",
                             "GIT_CONFIG_VALUE_0": str(lfs_root)}
        with regular_file(source.path, private=True) as handle:
            try:
                result = subprocess.run([executable, "clean", "--", path], cwd=self.repo,
                                        env=clean_environment, stdin=handle, capture_output=True,
                                        check=False, timeout=120)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise SnapshotError("Git LFS clean could not finish") from error
        if result.returncode or len(result.stdout) > 1024:
            raise SnapshotError("Git LFS clean failed")
        pointer = _LFS_POINTER.fullmatch(result.stdout)
        if pointer is None or (pointer[1].decode(), int(pointer[2])) != (source.sha256, source.size):
            raise SnapshotError("Git LFS returned an invalid pointer")
        try:
            actual_object = hash_file(object_path)
        except (OSError, ProjectError) as error:
            raise SnapshotError("The Git LFS local object is missing or invalid") from error
        if actual_object != (source.sha256, source.size):
            raise SnapshotError("The Git LFS local object is missing or invalid")
        source.verify()
        return result.stdout
