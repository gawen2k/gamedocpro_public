"""Process-wide cyclic-GC policy around large derived read-view builds (ADR 0103).

Rebuilding a ``ResourceIndex`` allocates one tracked object per row, column,
block and parsed document. CPython counts those allocations toward its full
(oldest generation) collection, so on a large project roughly every third save
triggered a full collection that traversed every live index object again.

The index is released by reference counting alone, so its objects never need
the cyclic collector. While any build runs, automatic collection is paused;
when the last concurrent build ends, every tracked object is moved to the
permanent generation with ``gc.freeze()``. Frozen objects that later lose
their last reference are still freed immediately; only frozen *cyclic*
garbage waits for the bounded maintenance below.

``gc.get_freeze_count()`` walks the whole permanent generation (about 125 ms
for 1.35 million objects), so frozen growth is sampled only once every
``MAINTENANCE_CHECK_INTERVAL`` builds, not on every build.
"""

from __future__ import annotations

import gc
import threading
from collections.abc import Iterator
from contextlib import contextmanager

# Same 25% rule CPython uses before a full collection of long-lived objects.
MAINTENANCE_GROWTH_RATIO = 0.25
# Ignore noise from small projects and the interpreter's own frozen objects.
MAINTENANCE_MIN_GROWTH = 50_000
# Builds between two samples of the frozen count. A sample costs one walk of
# the permanent generation; the reference point is sampled at once after the
# first policy freeze and after every maintenance.
MAINTENANCE_CHECK_INTERVAL = 32

_lock = threading.Lock()
_active = 0
_restore_enabled = False
_maintenance_due = False
_baseline: int | None = None
# CPython 3.12 itself parks a few hundred immortal objects in the permanent
# generation, so a reference point is taken only after this policy froze.
_frozen_by_policy = False
_builds_since_check = 0
_stats = {"builds": 0, "freezes": 0, "maintenance": 0, "checks": 0}


def _observe_frozen() -> bool:
    """Compare frozen survivors at a sampled build entry against the baseline.

    At entry the previous view is still alive, so the count is about one view
    plus other projects' views plus any frozen cyclic garbage. A minimum of the
    samples is kept so that closing a project never raises the reference point.
    Between samples nothing is counted; growth is detected at most
    ``MAINTENANCE_CHECK_INTERVAL`` builds late.
    """
    global _baseline, _builds_since_check
    if not _frozen_by_policy:
        return False
    _builds_since_check += 1
    if _baseline is not None and _builds_since_check < MAINTENANCE_CHECK_INTERVAL:
        return False
    _builds_since_check = 0
    _stats["checks"] += 1
    frozen = gc.get_freeze_count()
    if _baseline is None or frozen < _baseline:
        _baseline = frozen
        return False
    return frozen - _baseline > max(MAINTENANCE_MIN_GROWTH, int(_baseline * MAINTENANCE_GROWTH_RATIO))


def _settle() -> None:
    global _maintenance_due, _baseline, _frozen_by_policy, _builds_since_check
    if _maintenance_due:
        # Return every frozen object to the collector once, reclaim frozen
        # cyclic garbage with one full collection, then freeze the survivors.
        gc.unfreeze()
        gc.collect()
        _maintenance_due = False
        _baseline = None
        _builds_since_check = 0
        _stats["maintenance"] += 1
    gc.freeze()
    _frozen_by_policy = True
    _stats["freezes"] += 1


@contextmanager
def index_build() -> Iterator[None]:
    """Pause automatic cyclic GC for one build; freeze when the last build ends.

    A caller that already disabled GC keeps full control: nothing is collected,
    frozen or re-enabled on its behalf.
    """
    global _active, _restore_enabled, _maintenance_due
    with _lock:
        if _active == 0:
            _restore_enabled = gc.isenabled()
            if _restore_enabled:
                # Young cyclic garbage is cheap to reclaim now and would
                # otherwise be frozen together with the new view.
                gc.collect(1)
                _maintenance_due = _maintenance_due or _observe_frozen()
                gc.disable()
        _active += 1
        _stats["builds"] += 1
    try:
        yield
    finally:
        with _lock:
            _active -= 1
            if _active == 0 and _restore_enabled:
                try:
                    _settle()
                finally:
                    gc.enable()


def stats() -> dict[str, int | None]:
    """Counters for diagnostics and tests; not a stable public contract.

    Unlike builds, this counts the permanent generation on every call.
    """
    with _lock:
        return {**_stats, "active": _active, "baseline": _baseline,
                "frozen": gc.get_freeze_count()}


def _reset_for_tests() -> None:
    """Return to process-start state. Only for isolated tests."""
    global _active, _restore_enabled, _maintenance_due, _baseline, _frozen_by_policy, _builds_since_check
    with _lock:
        if _active:
            raise RuntimeError("index build in progress")
        gc.unfreeze()
        _restore_enabled = _maintenance_due = _frozen_by_policy = False
        _baseline = None
        _builds_since_check = 0
        for key in _stats:
            _stats[key] = 0
