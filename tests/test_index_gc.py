"""ADR 0103: cyclic GC is paused while a ResourceIndex is built and the result is frozen.

These tests change process-wide GC state, so every test starts and ends from
the module's reset state with automatic collection enabled.
"""

from __future__ import annotations

import gc
import threading
import weakref
from collections.abc import Iterator
from typing import Any

import pytest
from gdp import index_gc
from gdp.mutation import MutationEngine
from gdp.resource_index import ResourceIndex
from gdp.storage import WorkspaceStorage

from tests.test_resource_index_retention import (
    DOCUMENT_ID,
    edit_asset_description,
)
from tests.test_resource_index_retention import (
    workspace as workspace,  # noqa: F401 - shared real Git fixture
)

pytestmark = pytest.mark.integration


class Node:
    """A weak-referenceable object that can sit in a reference cycle."""

    def __init__(self) -> None:
        self.other: Any = None


def cycle() -> weakref.ReferenceType[Node]:
    first, second = Node(), Node()
    first.other, second.other = second, first
    return weakref.ref(first)


@pytest.fixture(autouse=True)
def clean_gc() -> Iterator[None]:
    enabled = gc.isenabled()
    gc.enable()
    index_gc._reset_for_tests()
    gc.collect()
    try:
        yield
    finally:
        index_gc._reset_for_tests()
        gc.collect()
        if not enabled:
            gc.disable()


def test_build_pauses_collection_then_freezes_the_view(
    workspace: tuple[WorkspaceStorage, str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, _blob, _raw = workspace
    observed: list[bool] = []
    original = ResourceIndex._scan

    def scan(self: ResourceIndex) -> None:
        observed.append(gc.isenabled())
        original(self)

    monkeypatch.setattr(ResourceIndex, "_scan", scan)
    before = gc.get_freeze_count()
    index = ResourceIndex(storage)
    assert observed == [False]
    assert gc.isenabled()
    # The view's tracked containers moved to the permanent generation.
    assert gc.get_freeze_count() > before
    tracked = {id(item) for item in gc.get_objects()}
    assert id(index.resources) not in tracked
    assert id(index.documents[DOCUMENT_ID]) not in tracked
    assert index_gc.stats()["freezes"] == 1


def test_frozen_predecessor_is_still_released_by_reference_counting(
    workspace: tuple[WorkspaceStorage, str, dict[str, Any]],
) -> None:
    storage, _blob, raw = workspace
    engine = MutationEngine(storage)
    first = engine._index()
    replaced = weakref.ref(first)
    del first
    frozen = gc.get_freeze_count()
    edit_asset_description(storage, raw, 0)
    current = engine._index()
    # No collection is needed: freezing does not delay acyclic release.
    assert replaced() is None
    assert current.previous is None
    # Survivors are about one view, not two views accumulating per save.
    for number in range(1, 4):
        edit_asset_description(storage, raw, number)
        engine._index()
    assert gc.get_freeze_count() < frozen * 2


def test_young_cyclic_garbage_is_collected_before_the_freeze(
    workspace: tuple[WorkspaceStorage, str, dict[str, Any]],
) -> None:
    storage, _blob, _raw = workspace
    garbage = cycle()
    assert garbage() is not None
    ResourceIndex(storage)
    assert garbage() is None


def test_frozen_cyclic_garbage_waits_for_bounded_maintenance(
    workspace: tuple[WorkspaceStorage, str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, _blob, raw = workspace
    engine = MutationEngine(storage)
    engine._index()
    # Old cyclic garbage that a young collection does not reach.
    holder = [Node() for _ in range(2)]
    holder[0].other, holder[1].other = holder[1], holder[0]
    gc.collect()  # promote the still-referenced pair to the oldest generation
    edit_asset_description(storage, raw, 0)
    engine._index()  # freezes the pair together with the view
    leaked = weakref.ref(holder[0])
    del holder
    gc.collect()
    assert leaked() is not None  # a full collection does not scan frozen objects
    assert index_gc.stats()["maintenance"] == 0

    # Establish the reference point, then exceed the growth bound.
    edit_asset_description(storage, raw, 1)
    engine._index()
    baseline = index_gc.stats()["baseline"]
    assert isinstance(baseline, int) and baseline > 0
    monkeypatch.setattr(index_gc, "MAINTENANCE_MIN_GROWTH", 0)
    monkeypatch.setattr(index_gc, "MAINTENANCE_GROWTH_RATIO", 0.0)
    monkeypatch.setattr(index_gc, "MAINTENANCE_CHECK_INTERVAL", 1)
    keep = [Node() for _ in range(5_000)]
    gc.collect()
    edit_asset_description(storage, raw, 2)
    engine._index()  # freezes keep[] as long-lived growth
    edit_asset_description(storage, raw, 3)
    engine._index()  # observes the growth: unfreeze, one full collection, refreeze
    assert leaked() is None
    assert index_gc.stats()["maintenance"] >= 1
    assert gc.isenabled()
    del keep


def test_growth_below_the_bound_does_not_trigger_maintenance(
    workspace: tuple[WorkspaceStorage, str, dict[str, Any]],
) -> None:
    storage, _blob, raw = workspace
    engine = MutationEngine(storage)
    for number in range(6):
        edit_asset_description(storage, raw, number)
        engine._index()
    assert index_gc.stats()["maintenance"] == 0
    assert index_gc.stats()["freezes"] == 6


def test_caller_disabled_gc_is_left_untouched(
    workspace: tuple[WorkspaceStorage, str, dict[str, Any]],
) -> None:
    storage, _blob, _raw = workspace
    gc.disable()
    try:
        before = gc.get_freeze_count()
        ResourceIndex(storage)
        assert not gc.isenabled()
        assert gc.get_freeze_count() == before
        assert index_gc.stats()["freezes"] == 0
    finally:
        gc.enable()


def test_failed_build_restores_collection(
    workspace: tuple[WorkspaceStorage, str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage, _blob, _raw = workspace

    def fail(self: ResourceIndex) -> None:
        raise RuntimeError("scan failed")

    monkeypatch.setattr(ResourceIndex, "_scan", fail)
    with pytest.raises(RuntimeError, match="scan failed"):
        ResourceIndex(storage)
    assert gc.isenabled()
    assert index_gc.stats()["active"] == 0


def test_overlapping_builds_enable_collection_only_after_the_last() -> None:
    inner_started = threading.Event()
    release_inner = threading.Event()
    states: list[bool] = []

    def inner() -> None:
        with index_gc.index_build():
            inner_started.set()
            release_inner.wait(10)

    with index_gc.index_build():
        worker = threading.Thread(target=inner)
        worker.start()
        assert inner_started.wait(10)
    # The outer build ended while the other thread's build is still running.
    states.append(gc.isenabled())
    assert index_gc.stats()["freezes"] == 0
    release_inner.set()
    worker.join(10)
    states.append(gc.isenabled())
    assert states == [False, True]
    assert index_gc.stats()["freezes"] == 1



def empty_builds(count: int) -> None:
    for _ in range(count):
        with index_gc.index_build():
            pass


def test_frozen_count_is_sampled_once_per_interval_not_per_build(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(index_gc, "MAINTENANCE_CHECK_INTERVAL", 4)
    calls: list[int] = []
    original = gc.get_freeze_count

    def counted() -> int:
        calls.append(1)
        return original()

    monkeypatch.setattr(gc, "get_freeze_count", counted)
    empty_builds(1)  # nothing frozen by the policy yet: no sample
    assert calls == [] and index_gc._baseline is None
    empty_builds(1)  # first build after the policy froze takes the reference point
    assert len(calls) == 1 and index_gc._baseline is not None
    empty_builds(3)
    assert len(calls) == 1
    empty_builds(1)  # fourth build since the last sample
    assert len(calls) == 2
    empty_builds(8)
    assert len(calls) == 4 == index_gc._stats["checks"]
    assert index_gc._stats["builds"] == 14 and index_gc._stats["freezes"] == 14


def test_growth_between_samples_is_maintained_at_the_next_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(index_gc, "MAINTENANCE_CHECK_INTERVAL", 3)
    empty_builds(2)  # freeze, then the reference point
    baseline = index_gc._baseline
    assert isinstance(baseline, int)
    monkeypatch.setattr(index_gc, "MAINTENANCE_MIN_GROWTH", 0)
    monkeypatch.setattr(index_gc, "MAINTENANCE_GROWTH_RATIO", 0.0)
    holder = [Node() for _ in range(2)]
    holder[0].other, holder[1].other = holder[1], holder[0]
    keep = [Node() for _ in range(1_000)]
    empty_builds(1)  # freezes the cycle and keep[] as growth; not a sample build
    leaked = weakref.ref(holder[0])
    del holder
    gc.collect()
    assert leaked() is not None
    empty_builds(1)
    assert index_gc._stats["maintenance"] == 0 and leaked() is not None
    empty_builds(1)  # third build since the reference point: sample, then maintenance
    assert index_gc._stats["maintenance"] == 1
    assert leaked() is None
    # Maintenance resets the reference point; the next build samples again.
    assert index_gc._baseline is None
    checks = index_gc._stats["checks"]
    empty_builds(1)
    assert index_gc._stats["checks"] == checks + 1 and index_gc._baseline is not None
    del keep
