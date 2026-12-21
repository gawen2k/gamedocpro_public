"""Exact immutable-byte memo semantics and independent original SHA oracles.

Unit views do not parse or touch disk. Integration cases use their own real
Git originals and SQLite cache; no duration assertion is a performance claim.
"""
from __future__ import annotations

import copy
import hashlib
import os
import sqlite3
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any

import pytest

import gdp.resource_index as module
from gdp import search_query as query
from gdp.contracts import json_digest
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.resource_index import Resource, ResourceIndex
from gdp.search_contracts import SearchInput
from gdp.search_index import INDEX_VERSION, SearchIndex
from gdp.search_projection import owners, source_manifest
from test_search_index import add_document, ask, engine  # noqa: F401


PREFIXES = ("docs/", "sheets/", "assets/meta/", "views/")


def sha(source: Any) -> str | None:
    return None if source is None else hashlib.sha256(source).hexdigest()


def view(files: dict[str, Any]) -> ResourceIndex:
    """A public-files unit view, including pre-existing __new__ test callers."""
    index = ResourceIndex.__new__(ResourceIndex)
    index.files = files
    index.resources = {
        f"doc_unit_{number}": Resource(f"doc_unit_{number}", "doc", path, sha(raw) or "", {})
        for number, (path, raw) in enumerate(files.items()) if path.startswith("docs/")
    }
    index.shards = {}
    index.schemas = {}
    index.diagnostics = []
    index.blob_digests = {}
    index.stamps = {}
    return index


def digests(index: ResourceIndex, *, use_cache: bool = True) -> dict[str, str | None]:
    # Retain digest strings only, so a reference-count check does not itself pin
    # the returned source tuple or its bytes.
    return {path: digest for path, _source, digest in index.source_digests(
        sorted(index.files.items()), use_cache=use_cache)}


def manifest_oracle(index: ResourceIndex) -> str:
    return json_digest({"index_version": INDEX_VERSION, "sources": [
        {"path": path, "digest": sha(raw)} for path, raw in sorted(index.files.items())
        if path.startswith(PREFIXES)]})


@pytest.fixture
def hashes(monkeypatch: pytest.MonkeyPatch) -> Counter[int]:
    original = module.file_digest
    called: Counter[int] = Counter()
    def observed(source: Any) -> Any:
        called[id(source)] += 1
        return original(source)
    monkeypatch.setattr(module, "file_digest", observed)
    return called


def test_exact_bytes_only_reuse_the_current_path_identity_and_independent_sha(hashes: Counter[int]) -> None:
    raw = bytes(bytearray(b"\xef\xbb\xbfexact\r\nraw\x00\xff"))
    equal = bytes(bytearray(raw))
    assert equal == raw and equal is not raw
    index = view({"docs/b.md": raw, "docs/a.md": raw, "settings/ignored.json": b"ignored"})
    expected = {path: sha(value) for path, value in index.files.items()}
    assert digests(index) == digests(index) == expected
    assert hashes[id(raw)] == 2  # one owner/path each, never a value-keyed cache
    assert source_manifest(index) == manifest_oracle(index)
    assert hashes[id(raw)] == 2
    index.files["docs/a.md"] = equal
    assert digests(index) == expected and hashes[id(equal)] == 1
    assert source_manifest(index) == manifest_oracle(index)
    before = hashes.copy()
    assert digests(index, use_cache=False) == expected
    assert hashes[id(raw)] == before[id(raw)] + 1
    assert hashes[id(equal)] == before[id(equal)] + 1
    unrelated = b"caller supplied noncurrent original"
    before = hashes[id(unrelated)]
    for _ in range(2):
        assert [(path, digest) for path, _raw, digest in index.source_digests([
            ("docs/a.md", unrelated)])] == [("docs/a.md", sha(unrelated))]
    assert hashes[id(unrelated)] == before + 2
    assert digests(index) == expected  # a stale caller tuple cannot poison a hit


@pytest.mark.parametrize("change", ["replace", "add", "delete", "dict", "equal_distinct"])
def test_public_files_mutations_rebuild_the_current_manifest_and_owner_list(
    hashes: Counter[int], change: str,
) -> None:
    raw = bytes(bytearray(b"first original"))
    index = view({"docs/a.md": raw, "docs/b.md": b"second original"})
    before = source_manifest(index)
    assert before == manifest_oracle(index)
    if change == "replace":
        index.files["docs/a.md"] = b"changed original"
    elif change == "add":
        index.files["docs/c.md"] = b"added original"
        index.resources["doc_unit_c"] = Resource("doc_unit_c", "doc", "docs/c.md", sha(b"added original") or "", {})
    elif change == "delete":
        del index.files["docs/a.md"]
    elif change == "dict":
        index.files = {"docs/b.md": b"second original", "docs/c.md": b"new mapping original"}
        index.resources["doc_unit_c"] = Resource("doc_unit_c", "doc", "docs/c.md", sha(b"new mapping original") or "", {})
    else:
        equal = bytes(bytearray(raw))
        assert equal == raw and equal is not raw
        index.files["docs/a.md"] = equal
    current = source_manifest(index)
    assert current == source_manifest(index, use_cache=False) == manifest_oracle(index)
    assert (current == before) is (change == "equal_distinct")
    actual_owners = list(owners(index))
    assert [asdict(item) for item in actual_owners] == [asdict(item) for item in owners(index, use_cache=False)]
    assert {item.path: item.digest for item in actual_owners} == {
        path: sha(source) for path, source in index.files.items() if path.startswith("docs/")}


@pytest.mark.parametrize("transfer", ["clone", "memo", "copied_memo", "entries", "copied_entries"])
def test_clone_or_foreign_memo_copies_cannot_reuse_entries_or_mutate_the_original_owner(
    hashes: Counter[int], transfer: str,
) -> None:
    raw = bytes(bytearray(b"owned immutable original"))
    original = view({"docs/a.md": raw})
    expected = {"docs/a.md": sha(raw)}
    assert digests(original) == expected and hashes[id(raw)] == 1
    memo = original._source_digest_memo
    assert memo is not None
    original_entry = memo.entries["docs/a.md"]
    target = copy.copy(original) if transfer == "clone" else view(dict(original.files))
    if transfer == "memo":
        target._source_digest_memo = memo
    elif transfer == "copied_memo":
        target._source_digest_memo = copy.copy(memo)
    elif transfer in {"entries", "copied_entries"}:
        assert digests(target) == expected
        own_memo = target._source_digest_memo
        assert own_memo is not None and own_memo is not memo
        own_memo.entries = memo.entries if transfer == "entries" else dict(memo.entries)
    before = hashes[id(raw)]
    assert digests(target) == digests(target) == expected
    assert hashes[id(raw)] == before + 1
    assert memo.entries["docs/a.md"] is original_entry
    assert digests(original) == expected and hashes[id(raw)] == before + 1
    assert target.files["docs/a.md"] is original.files["docs/a.md"] is raw


class DerivedBytes(bytes):
    pass


@pytest.mark.parametrize("kind", ["bytearray", "memoryview", "subclass", "none"])
def test_nonexact_bytes_fallback_preserves_mutable_values_and_never_memoizes(
    hashes: Counter[int], kind: str,
) -> None:
    source: Any = bytearray(b"mutable source")
    if kind == "memoryview":
        source = memoryview(source)
    elif kind == "subclass":
        source = DerivedBytes(source)
    elif kind == "none":
        source = None
    index = view({"docs/a.md": source})
    assert digests(index) == digests(index) == {"docs/a.md": sha(source)}
    assert hashes[id(source)] == 2
    if kind in {"bytearray", "memoryview"}:
        source[0] = ord("M")
        assert digests(index) == {"docs/a.md": sha(source)}
        assert hashes[id(source)] == 3
    assert source_manifest(index) == source_manifest(index, use_cache=False) == manifest_oracle(index)


@pytest.mark.parametrize("change", ["replace", "delete", "dict"])
def test_next_cached_batch_releases_deleted_or_replaced_original_references(change: str) -> None:
    raw = bytes(bytearray(b"unique old bytes " * 4096))
    index = view({"docs/a.md": raw})
    before = sys.getrefcount(raw)
    assert digests(index) == {"docs/a.md": sha(raw)}
    assert sys.getrefcount(raw) == before + 1
    if change == "replace":
        index.files["docs/a.md"] = b"replacement"
    elif change == "delete":
        del index.files["docs/a.md"]
    else:
        index.files = {"docs/new.md": b"replacement mapping"}
    retained = sys.getrefcount(raw)
    assert digests(index) == {path: sha(value) for path, value in index.files.items()}
    assert sys.getrefcount(raw) == retained - 1
    assert digests(index) == {path: sha(value) for path, value in index.files.items()}
    assert sys.getrefcount(raw) == retained - 1


@pytest.mark.parametrize("event", ["before_retire", "during_retire", "during_replace"])
def test_retire_or_replace_during_hash_does_not_reinsert_stale_bytes(
    monkeypatch: pytest.MonkeyPatch, hashes: Counter[int], event: str,
) -> None:
    raw = bytes(bytearray(b"one previous view original"))
    old = view({"docs/a.md": raw})
    monkeypatch.setattr(ResourceIndex, "_scan", lambda self: None)
    storage = SimpleNamespace(read_batch=nullcontext)
    entered, release = Event(), Event()
    original = module.file_digest
    def paused(source: Any) -> Any:
        entered.set()
        assert release.wait(5), "test did not release its owned SHA calculation"
        return original(source)
    if event != "before_retire":
        with monkeypatch.context() as pause:
            pause.setattr(module, "file_digest", paused)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(digests, old)
                assert entered.wait(5)
                try:
                    if event == "during_retire":
                        new = ResourceIndex(storage, previous=old)
                    else:
                        old.files["docs/a.md"] = b"replacement while SHA runs"
                finally:
                    release.set()
                assert pending.result(timeout=5) == {"docs/a.md": sha(raw)}
    else:
        assert digests(old) == {"docs/a.md": sha(raw)}
        pinned = sys.getrefcount(raw)
        new = ResourceIndex(storage, previous=old)
        assert sys.getrefcount(raw) == pinned - 1
    if event == "during_replace":
        before = hashes[id(raw)]
        count = sys.getrefcount(raw)
        expected = {"docs/a.md": sha(old.files["docs/a.md"])}
        assert digests(old) == digests(old) == expected
        assert hashes[id(raw)] == before and sys.getrefcount(raw) == count
        return
    count = hashes[id(raw)]
    assert digests(old) == digests(old) == {"docs/a.md": sha(raw)}
    assert hashes[id(raw)] == count + 2  # retirement never repopulates the old memo
    new.files["docs/a.md"] = raw
    count = hashes[id(raw)]
    assert digests(new) == digests(new) == {"docs/a.md": sha(raw)}
    assert hashes[id(raw)] == count + 1
    # The predecessor seeds only the build; the new view must not retain it.
    assert new.previous is None and old.files["docs/a.md"] is raw


@pytest.mark.parametrize("limit", ["entries", "raw", "metadata"])
@pytest.mark.parametrize("warm", [False, True])
def test_optional_memo_caps_fall_back_to_real_sha_at_boundary_and_plus_one(
    monkeypatch: pytest.MonkeyPatch, hashes: Counter[int], limit: str, warm: bool,
) -> None:
    assert module.SOURCE_DIGEST_MAX_ENTRIES == 20_000
    assert module.SOURCE_DIGEST_MAX_RAW_BYTES == 128 * 1024 * 1024
    assert module.SOURCE_DIGEST_MAX_METADATA_BYTES == 8 * 1024 * 1024
    first, second = bytes(bytearray(b"AAAA")), bytes(bytearray(b"BBBB"))
    index = view({"docs/a.md": first, "docs/b.md": second})
    expected = {"docs/a.md": sha(first), "docs/b.md": sha(second)}
    if warm:
        assert digests(index) == expected
    names = {"entries": "SOURCE_DIGEST_MAX_ENTRIES", "raw": "SOURCE_DIGEST_MAX_RAW_BYTES",
             "metadata": "SOURCE_DIGEST_MAX_METADATA_BYTES"}
    bound = 1 if limit == "entries" else len(first)
    if limit == "metadata":
        calibration = view({"docs/a.md": b"calibration"})
        assert digests(calibration) == {"docs/a.md": sha(b"calibration")}
        # Observe the conservative metadata charge rather than duplicate its
        # implementation formula. Equal-length keys have the same cost.
        bound = calibration._source_digest_memo.metadata_bytes
    monkeypatch.setattr(module, names[limit], bound)
    before = hashes.copy()
    assert digests(index) == digests(index) == expected
    assert hashes[id(first)] - before[id(first)] == (0 if warm else 1)
    assert hashes[id(second)] - before[id(second)] == 2
    memo = index._source_digest_memo
    assert memo is not None and len(memo.entries) == 1
    assert memo.raw_bytes <= module.SOURCE_DIGEST_MAX_RAW_BYTES
    assert memo.metadata_bytes <= module.SOURCE_DIGEST_MAX_METADATA_BYTES
    assert source_manifest(index) == source_manifest(index, use_cache=False) == manifest_oracle(index)


def tree_hashes(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*") if path.is_file()}


@pytest.mark.integration
@pytest.mark.parametrize("text,options", [
    ("강화 합성", {"kinds": ["doc", "block"], "limit": 1}),
    ("001 고블린", {"kinds": ["row"]}), ("0.10", {"kinds": ["cell"]}),
    ("숲 입구", {"kinds": ["asset"]}), ("일반 몬스터", {"kinds": ["view"]}),
])
def test_real_git_sqlite_search_and_owner_dependencies_match_uncached_original_oracle(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, text: str, options: dict[str, Any],
) -> None:
    add_document(engine, "doc_digests", "강화 합성", "강화 합성 원본")
    ask(engine, text, **options)
    index = engine._index()
    assert source_manifest(index) == source_manifest(index, use_cache=False) == manifest_oracle(index)
    actual = list(owners(index))
    assert [asdict(item) for item in actual] == [asdict(item) for item in owners(index, use_cache=False)]
    assert {item.path: item.digest for item in actual} == {item.path: sha(index.files[item.path]) for item in actual}
    for item in actual:
        if item.kind == "shard":
            assert item.dependency == index.schemas[item.resource_id].digest
        elif item.kind == "view":
            assert item.dependency == index.schemas[str(index.resources[item.resource_id].raw["sheet_id"])].digest
    before_repo, before_state = tree_hashes(engine.storage.repo), tree_hashes(engine.storage.state)
    normal = ask(engine, text, **options)
    source_digests = ResourceIndex.source_digests
    def bypass(self: ResourceIndex, items: Any, *, use_cache: bool = True) -> Any:
        return source_digests(self, items, use_cache=False)
    with monkeypatch.context() as disabled:
        disabled.setattr(ResourceIndex, "source_digests", bypass)
        uncached = ask(engine, text, **options)
    assert normal.total_count > 0
    assert normal.model_dump(mode="json") == uncached.model_dump(mode="json")
    assert tree_hashes(engine.storage.repo) == before_repo
    assert tree_hashes(engine.storage.state) == before_state


@pytest.mark.integration
@pytest.mark.parametrize("change", ["mtime_restored", "source_final", "generation_final", "trusted_postings"])
def test_warm_digest_memo_keeps_external_final_and_independent_trusted_guards(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    path = add_document(engine, "doc_digest_guard", "uniquealpha uniquebeta", "원본 그대로")
    assert ask(engine, "uniquealpha uniquebeta", kinds=["doc"]).total_count == 1
    index = engine._index()
    assert source_manifest(index) == source_manifest(index) == manifest_oracle(index)
    if change == "mtime_restored":
        stamp = path.stat()
        original = path.read_bytes()
        replacement = original.replace(b"uniquealpha", b"changedword")
        assert len(replacement) == len(original) and replacement != original
        path.write_bytes(replacement)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert not index.is_current()
        result = ask(engine, "changedword uniquebeta", kinds=["doc"])
        assert result.total_count == 1 and result.items[0].title == "changedword uniquebeta"
        assert ask(engine, "uniquealpha uniquebeta", kinds=["doc"]).total_count == 0
        return
    if change == "trusted_postings":
        cache = SearchIndex(engine.storage)
        with sqlite3.connect(cache.path) as connection:
            row = connection.execute("SELECT entry_id,norm FROM entries WHERE key='doc:doc_digest_guard'").fetchone()
            assert row is not None
            connection.execute("DELETE FROM postings WHERE entry_id=?", (row[0],))
            connection.execute("INSERT INTO entries_fts(entries_fts,rowid,norm) VALUES('delete',?,?)", row)
            connection.execute("INSERT INTO entries_fts(rowid,norm) VALUES(?,?)", (row[0], "unrelated"))
        with pytest.raises(ProjectError) as failure:
            query.query_search_index(engine, index, SearchInput(query="uniquealpha uniquebeta", kinds=["doc"]))
        assert failure.value.code == "search_cache_corrupt" and failure.value.status == 503
        return
    original_candidates = query._candidates
    generation = engine._generation()
    def changed(*args: Any, **kwargs: Any) -> set[str]:
        candidates = original_candidates(*args, **kwargs)
        assert not candidates
        if change == "source_final":
            path.write_bytes(path.read_bytes() + b"\n")
        else:
            monkeypatch.setattr(engine, "_generation", lambda: generation + 1)
        return candidates
    monkeypatch.setattr(query, "_candidates", changed)
    with pytest.raises(ProjectError) as failure:
        ask(engine, "absent nowhere")
    assert failure.value.code == "stale_digest" and failure.value.status == 412
