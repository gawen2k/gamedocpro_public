"""Independent manifest oracles, bounded ownership and concurrent publication.

These unit views never parse or touch project files. Existing real Git/SQLite
query and trusted-context tests cover the unchanged production read guards.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, Lock
from types import MethodType
from typing import Any

import pytest

import gdp.resource_index as resource
import gdp.search_projection as projection
from gdp.resource_index import ResourceIndex
from test_resource_index_digests import DerivedBytes, PREFIXES, digests, view


def oracle(index: ResourceIndex, *, version: str | None = None, digest: str | None = None) -> str:
    sources = [{"path": path, "digest": digest if digest is not None else None if raw is None else hashlib.sha256(raw).hexdigest()}
               for path, raw in sorted(index.files.items()) if path.startswith(PREFIXES)]
    encoded = json.dumps({"index_version": projection.INDEX_VERSION if version is None else version,
                          "sources": sources}, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode()
    return hashlib.sha256(encoded).hexdigest()


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> Counter[str]:
    calls: Counter[str] = Counter()
    digest, encoded, prune = resource.file_digest, projection.json_digest, resource._SourceDigestMemo.prune

    def hashed(*args: Any, **kwargs: Any) -> Any:
        calls["sha"] += 1
        return digest(*args, **kwargs)

    def serialized(*args: Any, **kwargs: Any) -> Any:
        calls["json"] += 1
        return encoded(*args, **kwargs)

    def pruned(*args: Any, **kwargs: Any) -> Any:
        calls["prune"] += 1
        return prune(*args, **kwargs)

    monkeypatch.setattr(resource, "file_digest", hashed)
    monkeypatch.setattr(projection, "json_digest", serialized)
    monkeypatch.setattr(resource._SourceDigestMemo, "prune", pruned)
    return calls


def memo_for(index: ResourceIndex) -> Any:
    memo = index._source_digest_memo
    assert isinstance(memo, resource._SourceDigestMemo)
    return memo


def test_hot_manifest_reuses_only_after_complete_identity_validation(work: Counter[str]) -> None:
    index = view({"views/z.json": b"view", "docs/b.md": b"\xef\xbb\xbfraw\r\n\x00\xff",
                  "sheets/a/schema.json": b"schema", "assets/meta/a.json": b"asset",
                  "docs/a.md": b"document", "settings/ignored.json": b"ignored"})
    expected = oracle(index)
    assert projection.source_manifest(index) == expected
    memo = memo_for(index)
    assert memo.manifest is not None and len(memo.entries) == 5
    before = work.copy()
    for _ in range(4):
        assert projection.source_manifest(index) == expected
    assert work == before  # No repeated SHA, JSON construction or prune sweep.
    assert projection.source_manifest(index, use_cache=False) == expected
    assert work["sha"] == before["sha"] + 5 and work["json"] == before["json"] + 1
    assert work["prune"] == before["prune"]


@pytest.mark.parametrize("change", ["add", "delete", "rename", "replace", "equal_bytes", "new_mapping", "ignored"])
def test_selected_path_and_bytes_changes_match_independent_manifest(
    work: Counter[str], change: str,
) -> None:
    raw = bytes(bytearray(b"same original bytes"))
    index = view({"docs/a.md": raw, "views/z.json": b"last selected original"})
    old = projection.source_manifest(index)
    before = work.copy()
    if change == "add":
        index.files["sheets/z/rows/ff.jsonl"] = b"new selected row"
    elif change == "delete":
        del index.files["views/z.json"]
    elif change == "rename":
        index.files["docs/renamed.md"] = index.files.pop("docs/a.md")
    elif change == "replace":
        index.files["views/z.json"] = b"changed final selected original"
    elif change == "equal_bytes":
        equal = bytes(bytearray(raw))
        assert equal == raw and equal is not raw
        index.files["docs/a.md"] = equal
    elif change == "new_mapping":
        index.files = {"views/z.json": index.files["views/z.json"], "docs/a.md": raw}
    else:
        index.files["settings/new.json"] = b"outside manifest selection"
    expected = oracle(index)
    assert projection.source_manifest(index) == expected
    assert (expected == old) is (change in {"equal_bytes", "new_mapping", "ignored"})
    if change == "equal_bytes":
        assert work["sha"] == before["sha"] + 1 and work["json"] == before["json"] + 1
    current = work.copy()
    assert projection.source_manifest(index) == expected and work == current


def test_index_version_invalidates_manifest_without_rehashing_bytes(
    work: Counter[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = view({"docs/a.md": b"version-bound original"})
    old = projection.source_manifest(index)
    before = work.copy()
    monkeypatch.setattr(projection, "INDEX_VERSION", projection.INDEX_VERSION + "-test")
    expected = oracle(index)
    assert expected != old and projection.source_manifest(index) == expected
    assert work["sha"] == before["sha"] and work["json"] == before["json"] + 1
    current = work.copy()
    assert projection.source_manifest(index) == expected and work == current


@pytest.mark.parametrize("transfer", ["clone", "memo", "copied_memo", "entries", "copied_entries", "record"])
def test_clone_and_foreign_copies_cannot_reuse_another_owner_record(
    work: Counter[str], transfer: str,
) -> None:
    raw = bytes(bytearray(b"one immutable source shared by distinct owners"))
    original = view({"docs/a.md": raw})
    expected = projection.source_manifest(original)
    original_memo = memo_for(original)
    original_record, original_entries = original_memo.manifest, original_memo.entries
    target = copy.copy(original) if transfer == "clone" else view(dict(original.files))
    if transfer in {"memo", "copied_memo"}:
        target._source_digest_memo = original_memo if transfer == "memo" else copy.copy(original_memo)
    elif transfer in {"entries", "copied_entries", "record"}:
        assert projection.source_manifest(target) == expected
        own = memo_for(target)
        if transfer != "record":
            own.entries = original_entries if transfer == "entries" else dict(original_entries)
        own.manifest = original_record
    before = work.copy()
    assert projection.source_manifest(target) == expected == oracle(target)
    assert work["json"] == before["json"] + 1
    assert memo_for(target) is not original_memo and memo_for(target).owner() is target
    assert original_memo.entries is original_entries and original_memo.manifest is original_record
    current = work.copy()
    assert projection.source_manifest(target) == projection.source_manifest(original) == expected
    assert work == current


@pytest.mark.parametrize("tamper", ["map_copy", "entry_copy", "raw_counter", "metadata_counter"])
def test_entry_and_counter_tampering_forces_revalidation(
    work: Counter[str], tamper: str,
) -> None:
    index = view({"docs/a.md": b"current exact bytes"})
    expected = projection.source_manifest(index)
    memo = memo_for(index)
    if tamper == "map_copy":
        memo.entries = dict(memo.entries)
    elif tamper == "entry_copy":
        memo.entries["docs/a.md"] = replace(memo.entries["docs/a.md"])
    elif tamper == "raw_counter":
        memo.raw_bytes += 1
    else:
        memo.metadata_bytes += 1
    before = work.copy()
    assert projection.source_manifest(index) == expected == oracle(index)
    assert work["json"] == before["json"] + 1
    assert memo.raw_bytes == sum(len(item.source) for item in memo.entries.values())
    current = work.copy()
    assert projection.source_manifest(index) == expected and work == current


@pytest.mark.parametrize("change", ["retire", "replace", "delete", "mapping"])
def test_manifest_adds_no_raw_pin_and_releases_before_entry_eviction(change: str) -> None:
    raw = bytes(bytearray(b"unique old source " * 2048))
    index = view({"docs/a.md": raw})
    baseline = sys.getrefcount(raw)
    assert projection.source_manifest(index) == oracle(index)
    memo = memo_for(index)
    assert memo.manifest is not None and sys.getrefcount(raw) == baseline + 1
    if change == "retire":
        index._retire_source_digests()
        assert memo.manifest is None and memo.entries == {} and memo.raw_bytes == 0
        assert sys.getrefcount(raw) == baseline
    else:
        if change == "replace":
            index.files["docs/a.md"] = b"replacement"
        elif change == "delete":
            del index.files["docs/a.md"]
        else:
            index.files = {"docs/new.md": b"new source mapping"}
        assert projection.source_manifest(index) == oracle(index)
        assert sys.getrefcount(raw) == baseline - 1
        assert all(item.source is not raw for item in memo.entries.values())
        assert memo.raw_bytes == sum(len(item.source) for item in memo.entries.values())


def test_manifest_metadata_is_charged_once_in_the_shared_digest_budget() -> None:
    raw = bytes(bytearray(b"metadata shares the existing raw entry"))
    index = view({"docs/a.md": raw})
    digests(index)
    memo = memo_for(index)
    entries_metadata, pinned, refs = memo.metadata_bytes, memo.raw_bytes, sys.getrefcount(raw)
    assert projection.source_manifest(index) == oracle(index)
    combined = memo.metadata_bytes
    assert combined > entries_metadata and memo.manifest.metadata_charge == combined - entries_metadata
    assert memo.raw_bytes == pinned and sys.getrefcount(raw) == refs
    for _ in range(3):
        assert projection.source_manifest(index) == oracle(index)
        assert memo.metadata_bytes == combined and memo.raw_bytes == pinned
    with memo.lock:
        memo._clear_manifest()
    assert memo.manifest is None and memo.metadata_bytes == entries_metadata
    assert projection.source_manifest(index) == oracle(index) and memo.metadata_bytes == combined
    memo.prune(index)
    assert memo.manifest is None and memo.metadata_bytes == entries_metadata
    assert memo.raw_bytes == pinned and sys.getrefcount(raw) == refs


@pytest.mark.parametrize("limit", ["entries", "raw", "metadata"])
def test_optional_manifest_caps_accept_exact_then_fall_back_at_plus_one(
    work: Counter[str], monkeypatch: pytest.MonkeyPatch, limit: str,
) -> None:
    assert resource.SOURCE_DIGEST_MAX_ENTRIES == 20_000
    assert resource.SOURCE_DIGEST_MAX_RAW_BYTES == 128 * 1024 * 1024
    assert resource.SOURCE_DIGEST_MAX_METADATA_BYTES == 8 * 1024 * 1024
    calibration = view({"docs/a.md": b"AAAA"})
    projection.source_manifest(calibration)
    metadata = memo_for(calibration).metadata_bytes
    names = {"entries": "SOURCE_DIGEST_MAX_ENTRIES", "raw": "SOURCE_DIGEST_MAX_RAW_BYTES",
             "metadata": "SOURCE_DIGEST_MAX_METADATA_BYTES"}
    exact = {"entries": 1, "raw": 4, "metadata": metadata}[limit]
    monkeypatch.setattr(resource, names[limit], exact)
    index = view({"docs/a.md": bytes(bytearray(b"AAAA"))})
    assert projection.source_manifest(index) == oracle(index)
    memo = memo_for(index)
    assert memo.manifest is not None
    current = work.copy()
    assert projection.source_manifest(index) == oracle(index) and work == current
    if limit == "entries":
        index.files["docs/b.md"] = b"B"  # two selected entries, cap one
    elif limit == "raw":
        index.files["docs/a.md"] = b"AAAAA"  # five pinned bytes, cap four
    else:
        monkeypatch.setattr(resource, names[limit], exact - 1)  # demand is cap + 1
    before = work["json"]
    assert projection.source_manifest(index) == projection.source_manifest(index) == oracle(index)
    assert work["json"] == before + 2 and memo.manifest is None
    assert len(memo.entries) <= resource.SOURCE_DIGEST_MAX_ENTRIES
    assert memo.raw_bytes <= resource.SOURCE_DIGEST_MAX_RAW_BYTES
    assert memo.metadata_bytes <= resource.SOURCE_DIGEST_MAX_METADATA_BYTES


def test_bypass_reads_or_writes_no_manifest_or_digest_memo_state(
    work: Counter[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    index = view({"docs/a.md": b"before bypass"})
    projection.source_manifest(index)
    memo = memo_for(index)
    before = (memo.entries, memo.manifest, memo.raw_bytes, memo.metadata_bytes, work["prune"])
    index.files["docs/a.md"] = b"changed bypass source"
    expected = oracle(index)
    original_getattribute = ResourceIndex.__getattribute__

    def guarded(self: ResourceIndex, name: str) -> Any:
        if self is index and name.startswith("_source_digest"):
            pytest.fail("use_cache=False must not even read memo attributes")
        return original_getattribute(self, name)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("use_cache=False touched optional memo state")

    with monkeypatch.context() as bypass:
        bypass.setattr(ResourceIndex, "__getattribute__", guarded)
        for name in ("prune", "digest", "manifest_get", "manifest_prepare", "manifest_store", "_clear_manifest"):
            bypass.setattr(resource._SourceDigestMemo, name, forbidden)
        assert projection.source_manifest(index, use_cache=False) == expected
    assert (memo.entries, memo.manifest, memo.raw_bytes, memo.metadata_bytes, work["prune"]) == before


@pytest.mark.parametrize("kind", ["bytearray", "memoryview", "subclass", "none"])
def test_nonexact_sources_preserve_uncached_mutable_original_semantics(
    work: Counter[str], kind: str,
) -> None:
    source: Any = bytearray(b"mutable raw original")
    if kind == "memoryview":
        source = memoryview(source)
    elif kind == "subclass":
        source = DerivedBytes(source)
    elif kind == "none":
        source = None
    index = view({"docs/a.md": source})
    expected = oracle(index)
    assert projection.source_manifest(index) == projection.source_manifest(index) == expected
    assert work["sha"] == 2 and work["json"] == 2
    assert memo_for(index).manifest is None
    if kind in {"bytearray", "memoryview"}:
        source[0] = ord("M")
        assert projection.source_manifest(index) == oracle(index) != expected
    assert projection.source_manifest(index, use_cache=False) == oracle(index)


@pytest.mark.parametrize("producer", ["class", "instance", "subclass"])
def test_source_digest_producer_override_keeps_its_original_meaning(
    work: Counter[str], monkeypatch: pytest.MonkeyPatch, producer: str,
) -> None:
    index = view({"docs/a.md": b"producer-bound original"})
    normal = projection.source_manifest(index)
    calls: list[bool] = []

    def custom(self: ResourceIndex, items: Any, *, use_cache: bool = True) -> Any:
        calls.append(use_cache)
        for path, source in items:
            yield path, source, "f" * 64

    if producer == "class":
        monkeypatch.setattr(ResourceIndex, "source_digests", custom)
    elif producer == "instance":
        index.source_digests = MethodType(custom, index)  # type: ignore[method-assign]
    else:
        class DerivedIndex(ResourceIndex):
            source_digests = custom

        derived = DerivedIndex.__new__(DerivedIndex)
        derived.__dict__.update(index.__dict__)
        index = derived
    expected = oracle(index, digest="f" * 64)
    before = work["json"]
    assert expected != normal and projection.source_manifest(index) == projection.source_manifest(index) == expected
    assert calls == [True, True] and work["json"] == before + 2
    assert projection.source_manifest(index, use_cache=False) == expected and calls[-1] is False


@pytest.mark.parametrize("change", ["retire", "replace_bytes", "add_path", "replace_memo", "replace_entry"])
def test_late_manifest_publication_cannot_restore_replaced_or_retired_state(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    raw = bytes(bytearray(b"captured before JSON computation"))
    index = view({"docs/a.md": raw})
    digests(index)
    old_memo = memo_for(index)
    expected = oracle(index)
    encoded = projection.json_digest
    entered, release = Event(), Event()

    def paused(value: Any) -> str:
        entered.set()
        assert release.wait(30), "test did not release its JSON worker"
        return encoded(value)

    with monkeypatch.context() as patch:
        patch.setattr(projection, "json_digest", paused)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(projection.source_manifest, index)
            try:
                assert entered.wait(10)
                assert old_memo.lock.acquire(blocking=False), "JSON computation retained the memo lock"
                old_memo.lock.release()
                if change == "retire":
                    index._retire_source_digests()
                elif change == "replace_bytes":
                    index.files["docs/a.md"] = b"replacement while JSON is running"
                elif change == "add_path":
                    index.files["views/new.json"] = b"new selected path"
                elif change == "replace_memo":
                    index._source_digest_memo = resource._SourceDigestMemo(index)
                else:
                    old_memo.entries["docs/a.md"] = replace(old_memo.entries["docs/a.md"])
            finally:
                release.set()
            # Existing manifest calls return the captured byte view; the query
            # layer's final freshness guard remains responsible for races.
            assert pending.result(timeout=10) == expected
    assert old_memo.manifest is None
    assert projection.source_manifest(index) == oracle(index)
    if change == "retire":
        assert index._source_digest_memo is None
    else:
        assert memo_for(index).manifest is not None


@pytest.mark.parametrize("stage", ["sha", "json"])
def test_original_sha_or_json_failure_does_not_publish_a_partial_manifest(
    monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    index = view({"docs/a.md": b"first", "docs/b.md": b"second"})
    sentinel = RuntimeError("owned original producer failure")

    def failed(*args: Any, **kwargs: Any) -> Any:
        raise sentinel

    with monkeypatch.context() as patch:
        patch.setattr(resource if stage == "sha" else projection, "file_digest" if stage == "sha" else "json_digest", failed)
        with pytest.raises(RuntimeError) as error:
            projection.source_manifest(index)
    assert error.value is sentinel and memo_for(index).manifest is None
    assert projection.source_manifest(index) == oracle(index)
    assert memo_for(index).manifest is not None


def test_retired_read_view_and_new_owner_keep_independent_manifest_lifetimes(work: Counter[str]) -> None:
    raw = bytes(bytearray(b"same bytes in two consecutive read views"))
    old = view({"docs/a.md": raw})
    expected = projection.source_manifest(old)
    old._retire_source_digests()
    new = view(dict(old.files))
    assert projection.source_manifest(new) == expected
    new_memo = memo_for(new)
    before = work.copy()
    assert projection.source_manifest(old) == projection.source_manifest(old) == expected
    assert old._source_digest_memo is None and work["sha"] == before["sha"] + 2
    assert work["json"] == before["json"] + 2
    current = work.copy()
    assert projection.source_manifest(new) == expected and work == current
    assert memo_for(new) is new_memo and new.files["docs/a.md"] is old.files["docs/a.md"] is raw


def test_concurrent_manifest_computations_do_not_double_charge_shared_metadata(
    monkeypatch: pytest.MonkeyPatch, work: Counter[str],
) -> None:
    files = {"docs/a.md": b"first concurrent original", "views/z.json": b"second concurrent original"}
    calibration = view(dict(files))
    projection.source_manifest(calibration)
    expected_metadata = memo_for(calibration).metadata_bytes
    index = view(dict(files))
    digests(index)
    memo = memo_for(index)
    encoded = projection.json_digest
    entered = 0
    guard, both, release = Lock(), Event(), Event()

    def paused(value: Any) -> str:
        nonlocal entered
        with guard:
            entered += 1
            if entered == 2:
                both.set()
        assert release.wait(30), "test did not release both JSON computations"
        return encoded(value)

    with monkeypatch.context() as patch:
        patch.setattr(projection, "json_digest", paused)
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [pool.submit(projection.source_manifest, index) for _ in range(2)]
            try:
                assert both.wait(10), "another JSON computation was blocked by a retained memo lock"
                assert memo.lock.acquire(blocking=False)
                memo.lock.release()
            finally:
                release.set()
            assert [item.result(timeout=10) for item in pending] == [oracle(index), oracle(index)]
    assert memo.manifest is not None and memo.metadata_bytes == expected_metadata
    assert memo.raw_bytes == sum(map(len, files.values())) and len(memo.entries) == 2
    current = work.copy()
    assert projection.source_manifest(index) == oracle(index) and work == current


def test_unselected_digest_entries_keep_original_fallback_and_shared_raw_budget(
    work: Counter[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    ignored = bytes(bytearray(b"ignored source already held by the digest memo"))
    index = view({"docs/a.md": b"selected original", "settings/ignored.json": ignored})
    digests(index)
    memo = memo_for(index)
    refs, raw_bytes, before = sys.getrefcount(ignored), memo.raw_bytes, work.copy()
    assert projection.source_manifest(index) == projection.source_manifest(index) == oracle(index)
    assert memo.manifest is None and len(memo.entries) == 2
    assert memo.raw_bytes == raw_bytes and sys.getrefcount(ignored) == refs
    assert work["sha"] == before["sha"] and work["json"] == before["json"] + 2
    # The existing digest policy may later evict the unselected entry. A
    # manifest must not keep that old entry pinned outside the shared cap.
    monkeypatch.setattr(resource, "SOURCE_DIGEST_MAX_ENTRIES", 1)
    assert projection.source_manifest(index) == oracle(index)
    assert set(memo.entries) == {"docs/a.md"} and memo.manifest is not None
    assert sys.getrefcount(ignored) == refs - 1
    assert memo.raw_bytes == len(index.files["docs/a.md"])
