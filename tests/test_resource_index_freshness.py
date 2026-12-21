"""Metadata-only freshness keeps the complete original inventory and late stamps."""
from __future__ import annotations

import os
import socket
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex


def view(repo: Path, paths: tuple[str, ...] = ()) -> ResourceIndex:
    """Unit metadata view; no parser, storage initialization or Git is involved."""
    repo.mkdir(exist_ok=True)
    index = ResourceIndex.__new__(ResourceIndex)
    index.storage = SimpleNamespace(repo=repo)  # type: ignore[assignment]
    index.files = {}
    index.stamps = {}
    for path in paths:
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"original")
        index.files[path] = b"original"
        index.stamps[path] = index._stamp(path)
    return index


def test_inventory_keeps_nested_sorted_suffixes_and_ignores_directories_with_matching_names(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    index = view(repo, ("sheets/sheet_a/schema.json", "sheets/sheet_a/rows/ab.jsonl",
                        "sheets/sheet_z/nested/schema.json", "sheets/sheet_z/rows/00.jsonl"))
    (repo / "sheets/sheet_a/ignored.txt").write_bytes(b"ignored")
    (repo / "sheets/folder.jsonl").mkdir()
    combined = index._paths("sheets", ("schema.json", ".jsonl"))
    assert combined == sorted(index.files)
    assert combined == sorted(index._paths("sheets", "schema.json") + index._paths("sheets", ".jsonl"))


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="A real FIFO requires POSIX")
def test_inventory_does_not_hide_fifo_originals_from_existing_read_guards(tmp_path: Path) -> None:
    index = view(tmp_path / "repo")
    folder = index.storage.repo / "docs"
    folder.mkdir()
    os.mkfifo(folder / "pipe.md", 0o600)
    assert index._paths("docs", ".md") == ["docs/pipe.md"]
    assert not index.is_current()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="A real local socket requires AF_UNIX")
def test_inventory_does_not_hide_socket_originals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = view(tmp_path / "repo")
    folder = index.storage.repo / "docs"
    folder.mkdir()
    with socket.socket(socket.AF_UNIX) as channel:
        # A relative name: the full temporary path can exceed the short AF_UNIX limit.
        monkeypatch.chdir(folder)
        channel.bind("socket.md")
        assert index._paths("docs", ".md") == ["docs/socket.md"]
        assert not index.is_current()


@pytest.mark.parametrize("alias", ["base", "ancestor", "directory", "matching", "ignored", "dangling"])
def test_every_alias_is_rejected_before_traversal_even_for_ignored_suffixes(tmp_path: Path, alias: str) -> None:
    index = view(tmp_path / "repo")
    repo = index.storage.repo
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "original.md").write_bytes(b"foreign original")
    directory = "assets/meta" if alias == "ancestor" else "docs"
    if alias == "base":
        (repo / "docs").symlink_to(outside, target_is_directory=True)
    elif alias == "ancestor":
        (outside / "meta").mkdir()
        (repo / "assets").symlink_to(outside, target_is_directory=True)
    else:
        (repo / "docs").mkdir()
        name = "nested" if alias == "directory" else "linked.md" if alias == "matching" else "ignored.txt"
        destination = outside if alias == "directory" else outside / "original.md"
        if alias == "dangling":
            destination = outside / "absent"
        (repo / "docs" / name).symlink_to(destination, target_is_directory=alias == "directory")
    with pytest.raises(ProjectError) as rejected:
        index._paths(directory, ".md")
    assert rejected.value.code == "linked_path"
    assert (outside / "original.md").read_bytes() == b"foreign original"


def test_windows_reparse_attribute_is_rejected_even_without_symlink_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.resource_index as module
    index = view(tmp_path / "repo")
    (index.storage.repo / "docs").mkdir()
    class Entries:
        def __enter__(self) -> Any:
            return iter([SimpleNamespace(name="ignored.txt", is_symlink=lambda: False,
                                         stat=lambda **kwargs: SimpleNamespace(st_file_attributes=0x400))])
        def __exit__(self, *args: Any) -> None:
            pass
    monkeypatch.setattr(module, "os", SimpleNamespace(name="nt", fspath=os.fspath,
                        path=os.path, lstat=os.lstat, scandir=lambda path: Entries()))
    with pytest.raises(ProjectError) as rejected:
        index._paths("docs", ".md")
    assert rejected.value.code == "linked_path"


def test_cached_ignored_regular_entry_replaced_by_symlink_cannot_appear_current(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.resource_index as module
    index = view(tmp_path / "repo", ("docs/original.md",))
    ignored = index.storage.repo / "docs/ignored.txt"
    ignored.write_bytes(b"initial ignored file")
    foreign = tmp_path / "foreign.txt"
    foreign.write_bytes(b"foreign bytes preserved")
    original = os.scandir
    @contextmanager
    def changed_after_cached_type(path: str) -> Any:
        with original(path) as entries:
            cached = list(entries)
        if os.fspath(path) == str(ignored.parent):
            entry = next(item for item in cached if item.name == ignored.name)
            assert not entry.is_symlink() and not entry.is_dir(follow_symlinks=False)
            ignored.unlink()
            ignored.symlink_to(foreign)
        yield iter(cached)
    monkeypatch.setattr(module.os, "scandir", changed_after_cached_type)
    with pytest.raises(ProjectError) as rejected:
        index.is_current()
    assert rejected.value.code == "linked_path"
    assert foreign.read_bytes() == b"foreign bytes preserved" and ignored.is_symlink()


@pytest.mark.parametrize("change", ["add", "delete", "rename", "replace", "edit_restored_mtime"])
def test_complete_inventory_and_ctime_detect_external_changes_without_generation(tmp_path: Path, change: str) -> None:
    index = view(tmp_path / "repo", ("docs/nested/original.md",))
    target = index.storage.repo / "docs/nested/original.md"
    before = target.stat()
    assert index.is_current()
    if change == "add":
        target.with_name("added.md").write_bytes(b"new")
    elif change == "delete":
        target.unlink()
    elif change == "rename":
        target.parent.rename(target.parent.with_name("moved"))
    elif change == "replace":
        replacement = target.with_name("replacement.tmp")
        replacement.write_bytes(b"original")
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.replace(replacement, target)
    else:
        target.write_bytes(b"modified")
        os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = target.stat()
        assert after.st_size == before.st_size and after.st_mtime_ns == before.st_mtime_ns
        assert after.st_ctime_ns != before.st_ctime_ns
    assert not index.is_current()


@pytest.mark.parametrize("late_edit", [False, True])
def test_full_inventory_precedes_fresh_stamp_checks_and_reads_no_original_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_edit: bool) -> None:
    index = view(tmp_path / "repo", ("docs/original.md", "sheets/sheet_a/schema.json",
                                   "sheets/sheet_a/rows/00.jsonl", "assets/meta/asset_a.json"))
    paths = index._paths
    stamp = index._stamp
    visited = []
    observed = []
    def inventory(directory: str, suffix: Any) -> list[str]:
        result = paths(directory, suffix)
        visited.append((directory, suffix))
        if directory == "redirects" and late_edit:
            (index.storage.repo / "docs/original.md").write_bytes(b"modified")
        return result
    def fresh(relative: str) -> tuple[int, int, int, int]:
        assert len(visited) == 6  # every source directory; planning records are not read (ADR 0111)
        observed.append(relative)
        return stamp(relative)
    monkeypatch.setattr(index, "_paths", inventory)
    monkeypatch.setattr(index, "_stamp", fresh)
    monkeypatch.setattr(index, "read", lambda path: pytest.fail("Freshness must not read original bytes"))
    assert index.is_current() is not late_edit
    assert visited.count(("sheets", ("schema.json", ".jsonl"))) == 1
    assert observed
    if not late_edit:
        assert set(observed) == set(index.stamps)


def test_each_sheet_directory_is_enumerated_once_and_stamp_uses_one_nofollow_stat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.resource_index as module
    index = view(tmp_path / "repo", ("sheets/sheet_a/schema.json", "sheets/sheet_a/rows/00.jsonl"))
    original = os.scandir
    enumerated = []
    def counted(path: str) -> Any:
        enumerated.append(os.fspath(path))
        return original(path)
    monkeypatch.setattr(module.os, "scandir", counted)
    assert index.is_current()
    assert len(enumerated) == len(set(enumerated))
    assert set(enumerated) == {str(index.storage.repo / value) for value in ("sheets", "sheets/sheet_a", "sheets/sheet_a/rows")}
    real_stat = os.lstat
    calls = []
    def counted_stat(path: str) -> os.stat_result:
        calls.append(path)
        return real_stat(path)
    monkeypatch.setattr(module.os, "lstat", counted_stat)
    expected = index.stamps["sheets/sheet_a/schema.json"]
    assert index._stamp("sheets/sheet_a/schema.json") == expected
    assert calls == [str(index.storage.repo / "sheets/sheet_a/schema.json")]


def test_existing_suffix_scope_and_blob_exclusion_remain_metadata_only(tmp_path: Path) -> None:
    index = view(tmp_path / "repo", ("docs/original.md",))
    repo = index.storage.repo
    (repo / "docs/ignored.txt").write_bytes(b"ignored")
    (repo / "other").mkdir()
    (repo / "other/unindexed.md").write_bytes(b"unindexed")
    (repo / "assets/blobs/00").mkdir(parents=True)
    (repo / "assets/blobs/00/blob.bin").write_bytes(b"media")
    assert index.is_current()
    blob = "assets/blobs/00/blob.bin"
    index.stamps[blob] = index._stamp(blob)
    assert index.is_current()
    (repo / blob).write_bytes(b"edit!")
    assert not index.is_current()


@pytest.mark.parametrize("error", [PermissionError, FileNotFoundError, NotADirectoryError])
def test_enumeration_failure_never_becomes_a_current_incomplete_view(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[OSError]) -> None:
    import gdp.resource_index as module
    index = view(tmp_path / "repo", ("docs/original.md",))
    def failed(path: str) -> Any:
        raise error("owned fixture failure")
    monkeypatch.setattr(module.os, "scandir", failed)
    if error is FileNotFoundError:
        assert not index.is_current()
    else:
        with pytest.raises(error):
            index.is_current()


def test_disappeared_known_directory_and_missing_optional_roots_are_not_confused(tmp_path: Path) -> None:
    index = view(tmp_path / "repo", ("docs/original.md",))
    assert index._paths("absent", ".json") == []
    assert index.is_current()
    (index.storage.repo / "docs/original.md").unlink()
    (index.storage.repo / "docs").rmdir()
    assert not index.is_current()
