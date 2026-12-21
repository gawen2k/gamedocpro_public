"""Local Git/object/LFS closure capture; no checkout, filters, hooks or fetch."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from typing import BinaryIO

from gdp.project_backup_archive import (
    ArchiveGit, ArchiveLFS, ArchiveRef, BackupBudget, MAX_FILE_BYTES, MAX_OBJECTS,
    archive_path, copy_file, failure, hash_file, inventory, stamp,
)
from gdp.project_config import make_private

_OID = re.compile(rb"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
_POINTER = re.compile(rb"version https://git-lfs.github.com/spec/v1\noid sha256:([a-f0-9]{64})\nsize ([0-9]+)\n\Z")
_MAX_OUTPUT = 32 * 1024**2


@dataclass(frozen=True)
class GitCapture:
    manifest: ArchiveGit
    source_inventory: dict[str, tuple[int, ...]]


class LocalGit:
    def __init__(self, repo: Path, budget: BackupBudget) -> None:
        self.repo, self.budget = repo, budget

    def run(self, *args: str, limit: int = _MAX_OUTPUT, allowed: tuple[int, ...] = (0,),
            data: bytes | None = None, index: Path | None = None, output: Path | None = None) -> tuple[bytes, int]:
        self.budget.check()
        environment = {"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}
        if index is not None:
            environment["GIT_INDEX_FILE"] = str(index)
        options = ["-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false",
            "-c", "core.splitIndex=false", "-c", "core.commitGraph=false", "-c", "core.multiPackIndex=false",
            "-c", f"core.attributesFile={os.devnull}", "-c", "credential.helper=", "-c", "protocol.allow=never"]
        with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as errors:
            if data is not None:
                if len(data) > _MAX_OUTPUT:
                    raise failure("git_limit", 413)
                source.write(data)
                source.seek(0)
            destination = output.open("xb") if output is not None else tempfile.TemporaryFile()
            with destination:
                try:
                    child = subprocess.Popen(["git", "--no-pager", *options, *args], cwd=self.repo,
                        env=environment, stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                except OSError as error:
                    raise failure("git_unavailable", 503) from error
                exceeded = threading.Event()
                read_errors: list[BaseException] = []
                def spool(pipe: BinaryIO, target: BinaryIO, cap: int) -> None:
                    count = 0
                    try:
                        while chunk := pipe.read(65536):
                            self.budget.check()
                            count += len(chunk)
                            if count > cap:
                                exceeded.set()
                                return
                            target.write(chunk)
                    except BaseException as error:
                        read_errors.append(error)
                        exceeded.set()
                    finally:
                        pipe.close()
                assert child.stdout is not None and child.stderr is not None
                readers = [threading.Thread(target=spool, args=(child.stdout, destination, limit), daemon=True),
                    threading.Thread(target=spool, args=(child.stderr, errors, 1024**2), daemon=True)]
                for worker in readers:
                    worker.start()
                try:
                    while child.poll() is None:
                        self.budget.check()
                        if exceeded.is_set():
                            raise failure("git_limit", 413)
                        time.sleep(.02)
                    for worker in readers:
                        worker.join(timeout=max(0.01, self.budget.deadline - time.monotonic()))
                    self.budget.check()
                    if read_errors:
                        raise read_errors[0]
                    if exceeded.is_set() or any(worker.is_alive() for worker in readers):
                        raise failure("git_limit", 413)
                    if child.returncode not in allowed:
                        raise failure("git_incomplete")
                    if output is not None:
                        return b"", child.returncode
                    destination.seek(0)
                    return destination.read(limit + 1), child.returncode
                finally:
                    if child.poll() is None:
                        child.kill()
                    child.wait()
                    for worker in readers:
                        worker.join(timeout=1)


def safe_config(object_format: str) -> bytes:
    result = b"[core]\n\trepositoryformatversion = " + (b"1" if object_format == "sha256" else b"0")
    result += b"\n\tbare = false\n\tlogallrefupdates = true\n"
    if object_format == "sha256":
        result += b"[extensions]\n\tobjectformat = sha256\n"
    return result


def _configuration(reader: LocalGit) -> str:
    raw, _ = reader.run("config", "--local", "--no-includes", "--null", "--list")
    ordinary = {"core.repositoryformatversion", "core.bare", "core.filemode", "core.logallrefupdates",
        "core.ignorecase", "core.precomposeunicode", "core.symlinks", "core.protecthfs", "core.protectntfs",
        "user.name", "user.email", "init.defaultbranch", "extensions.objectformat", "lfs.repositoryformatversion"}
    for item in raw.split(b"\0"):
        if not item:
            continue
        key_raw, _, value_raw = item.partition(b"\n")
        key, value = key_raw.decode("utf-8").lower(), value_raw.decode("utf-8")
        if key in ordinary:
            continue
        if key == "lfs.storage":
            path = Path(value)
            if not path.is_absolute():
                path = reader.repo / path
            if path.absolute() != reader.repo / ".git/lfs":
                raise failure("external_lfs")
            continue
        if key.startswith("filter.lfs."):
            expected = {"filter.lfs.clean": "git-lfs clean -- %f", "filter.lfs.smudge": "git-lfs smudge -- %f",
                "filter.lfs.process": "git-lfs filter-process", "filter.lfs.required": "true"}
            if expected.get(key) != value:
                raise failure("unsafe_git_config")
            continue
        if re.fullmatch(r"remote\.[^.]+\.(url|pushurl|fetch|tagopt|prune)", key) or key == "lfs.url":
            if key.endswith((".url", ".pushurl")):
                parsed = urlsplit(value)
                if (parsed.password is not None or parsed.scheme in {"http", "https"} and parsed.username is not None
                        or parsed.query or parsed.fragment or re.search(r"(?i)(token|password|authorization)=", value)):
                    raise failure("secret_git_config")
            continue
        if re.fullmatch(r"branch\..+\.(remote|merge)", key):
            continue
        if "promisor" in key or "partialclone" in key:
            raise failure("partial_git")
        raise failure("unsafe_git_config")
    object_format, _ = reader.run("rev-parse", "--show-object-format", limit=32)
    value = object_format.strip().decode("ascii")
    if value not in {"sha1", "sha256"}:
        raise failure("git_format")
    return value


def _portable_git_file(name: str) -> bool:
    return (name in {"HEAD", "index", "packed-refs", "info/exclude", "info/attributes"}
        or name.startswith(("objects/", "refs/", "logs/", "lfs/objects/"))
        or re.fullmatch(r"sharedindex\.[a-f0-9]{40,64}", name) is not None)


def _check_layout(observed: dict[str, tuple[int, ...]]) -> None:
    forbidden = {"shallow", "commondir", "config.worktree", "objects/info/alternates", "objects/info/http-alternates", "info/grafts"}
    incomplete = {"MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD"}
    for path, info in observed.items():
        if (path in forbidden or path in incomplete or path.startswith(("modules/", "worktrees/", "rebase-apply/", "rebase-merge/"))
                or path.endswith(".lock")):
            raise failure("unsupported_git_state")
        if path.startswith("lfs/objects/") and stat.S_ISREG(info[2]):
            parts = path.split("/")
            if (len(parts) != 5 or not re.fullmatch(r"[a-f0-9]{64}", parts[4])
                    or parts[2] != parts[4][:2] or parts[3] != parts[4][2:4]):
                raise failure("lfs_incomplete")


def _refs(reader: LocalGit) -> list[ArchiveRef]:
    raw, _ = reader.run("for-each-ref", "--format=%(refname)%00%(objectname)")
    result = []
    for line in raw.splitlines():
        name, oid = line.split(b"\0")
        result.append(ArchiveRef(name=name.decode("utf-8"), oid=oid.decode("ascii")))
    return sorted(result, key=lambda item: item.name)


def _objects(reader: LocalGit, scratch: Path) -> tuple[dict[str, tuple[str, int]], dict[str, tuple[str, int]]]:
    raw, _ = reader.run("cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype) %(objectsize)")
    objects = {}
    for line in raw.splitlines():
        oid, kind, size = line.split()
        if not _OID.fullmatch(oid) or kind not in {b"blob", b"tree", b"commit", b"tag"}:
            raise failure("git_incomplete")
        objects[oid.decode()] = kind.decode(), int(size)
        if len(objects) > MAX_OBJECTS or int(size) > MAX_FILE_BYTES:
            raise failure("git_limit", 413)
    small = [oid for oid, (kind, size) in objects.items() if kind == "blob" and size <= 1024]
    pointers: dict[str, tuple[str, int]] = {}
    if small:
        output = scratch / "small-blobs"
        reader.run("cat-file", "--batch", data="".join(x + "\n" for x in small).encode(),
            output=output, limit=(1024 + 100) * len(small))
        with output.open("rb") as handle:
            for oid in small:
                reader.budget.check()
                header = handle.readline(200).split()
                if header != [oid.encode(), b"blob", str(objects[oid][1]).encode()]:
                    raise failure("git_incomplete")
                content = handle.read(objects[oid][1])
                if handle.read(1) != b"\n":
                    raise failure("git_incomplete")
                match = _POINTER.fullmatch(content)
                if match:
                    size = int(match[2])
                    if size > MAX_FILE_BYTES:
                        raise failure("lfs_limit", 413)
                    pointers[oid] = match[1].decode(), size
        output.unlink()
    return objects, pointers


def _lfs_closure(reader: LocalGit, objects: dict[str, tuple[str, int]], pointers: dict[str, tuple[str, int]], scratch: Path) -> None:
    _, head_status = reader.run("rev-parse", "--verify", "HEAD^{commit}", limit=256, allowed=(0, 128))
    args = ("log", "--format=%T", "--all", "HEAD") if head_status == 0 else ("log", "--format=%T", "--all")
    raw, _ = reader.run(*args, allowed=(0, 128))
    trees = set(raw.splitlines())
    if len(trees) > MAX_OBJECTS:
        raise failure("git_limit", 413)
    required: dict[str, int] = {}
    def attributes(candidates: dict[str, tuple[str, int]], index: Path | None = None) -> None:
        if not candidates:
            return
        attrs, _ = reader.run("check-attr", "--cached", "-z", "--stdin", "filter", index=index,
            data=b"".join(p.encode() + b"\0" for p in sorted(candidates)))
        parts = attrs.split(b"\0")
        if len(parts) != 3 * len(candidates) + 1:
            raise failure("git_incomplete")
        for i in range(0, len(parts) - 1, 3):
            if parts[i + 1] != b"filter":
                raise failure("git_incomplete")
            if parts[i + 2] == b"lfs":
                sha, size = candidates[parts[i].decode()]
                if sha in required and required[sha] != size:
                    raise failure("lfs_incomplete")
                required[sha] = size
    for tree in sorted(trees):
        if not _OID.fullmatch(tree):
            raise failure("git_incomplete")
        rows, _ = reader.run("ls-tree", "-rz", "--full-tree", tree.decode())
        candidates = {}
        for entry in rows.split(b"\0"):
            if not entry:
                continue
            metadata, path = entry.split(b"\t", 1)
            mode, kind, oid = metadata.split()
            if mode not in {b"100644", b"100755"} or kind != b"blob":
                raise failure("unsupported_git_tree")
            path_text = path.decode("utf-8")
            archive_path(path_text)
            if oid.decode() not in objects:
                raise failure("git_incomplete")
            if oid.decode() in pointers:
                candidates[path_text] = pointers[oid.decode()]
        if not candidates:
            continue
        index = scratch / "index"
        index.unlink(missing_ok=True)
        reader.run("read-tree", tree.decode(), index=index)
        if index.stat().st_size > 64 * 1024**2:
            raise failure("git_limit", 413)
        attributes(candidates, index)
    # Staged blobs can be unreachable from every commit and still be required
    # to restore the user's exact index. Inspect them without refreshing it.
    index_rows, _ = reader.run("ls-files", "--stage", "-z")
    staged = {}
    for entry in index_rows.split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, oid, stage = metadata.split()
        if mode not in {b"100644", b"100755"} or stage != b"0":
            raise failure("unsupported_git_state")
        path_text = path.decode("utf-8")
        archive_path(path_text)
        if oid.decode() in pointers:
            staged[path_text] = pointers[oid.decode()]
    attributes(staged)
    for sha, size in required.items():
        path = reader.repo / ".git/lfs/objects" / sha[:2] / sha[2:4] / sha
        if not path.exists() or hash_file(path, reader.budget) != (sha, size):
            raise failure("lfs_incomplete")


def verify_git(repo: Path, budget: BackupBudget) -> ArchiveGit:
    reader = LocalGit(repo, budget)
    object_format = _configuration(reader)
    observed = inventory(repo / ".git", budget)
    _check_layout(observed)
    reader.run("fsck", "--full", "--strict", "--no-reflogs", "--no-dangling", limit=1024**2)
    with tempfile.TemporaryDirectory(prefix="git-proof-", dir=repo.parent) as folder:
        objects, pointers = _objects(reader, Path(folder))
        _lfs_closure(reader, objects, pointers, Path(folder))
    head = (repo / ".git/HEAD").read_bytes()
    if len(head) > 4096:
        raise failure("git_incomplete")
    lfs = []
    for name, info in observed.items():
        if name.startswith("lfs/objects/") and stat.S_ISREG(info[2]):
            sha = name.rsplit("/", 1)[1]
            actual, size = hash_file(repo / ".git" / name, budget)
            if actual != sha:
                raise failure("lfs_incomplete")
            lfs.append(ArchiveLFS(oid=sha, size_bytes=size))
    index = repo / ".git/index"
    index_digest, index_size = hash_file(index, budget) if index.exists() else (None, None)
    result = ArchiveGit(object_format=object_format, head=head.decode("utf-8").strip(), refs=_refs(reader),
        object_count=len(objects), lfs_objects=sorted(lfs, key=lambda x: x.oid),
        index_sha256=index_digest, index_size_bytes=index_size)
    if inventory(repo / ".git", budget) != observed:
        raise failure("source_changed")
    return result


def capture_git(repo: Path, destination: Path, *, budget: BackupBudget) -> GitCapture:
    initial = inventory(repo / ".git", budget)
    _check_layout(initial)
    object_format = _configuration(LocalGit(repo, budget))
    destination.mkdir(mode=0o700)
    for name in ("objects/info", "objects/pack", "refs/heads", "refs/tags"):
        make_private(destination / name)
    for name, info in initial.items():
        if name and stat.S_ISREG(info[2]) and _portable_git_file(name):
            copy_file(repo / ".git" / name, destination / name, budget, phase="git")
            os.chmod(destination / name, 0o600)
    config = safe_config(object_format)
    budget.write_account(len(config))
    (destination / "config").write_bytes(config)
    os.chmod(destination / "config", 0o600)
    # The verifier only needs originals for attribute paths; git objects supply
    # historical attributes and an independent temporary index supplies context.
    with tempfile.TemporaryDirectory(prefix="git-check-", dir=destination.parent) as folder:
        verifier_repo = Path(folder)
        shutil.move(str(destination), verifier_repo / ".git")
        try:
            manifest = verify_git(verifier_repo, budget)
        finally:
            shutil.move(str(verifier_repo / ".git"), destination)
    result = GitCapture(manifest, initial)
    final_check_git(repo, result, budget=budget)
    return result


def final_check_git(repo: Path, capture: GitCapture, *, budget: BackupBudget) -> None:
    if inventory(repo / ".git", budget) != capture.source_inventory:
        raise failure("source_changed")
