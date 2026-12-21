"""Read-only undo scopes, with a separate budget for current media bytes."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager

from gdp.block_history_revert_checkpoint import (
    readonly_batch as document_readonly_batch,
    require_current_source as require_current_source,
    validate_checkpoint_plan as validate_checkpoint_plan,
)
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage


class _MediaReadBudget:
    def __init__(self, original_budget: Callable[[int], None]) -> None:
        self.original_budget = original_budget
        self.bytes = 0

    def __call__(self, size: int) -> None:
        # The original context owns the shared 20 second deadline. Binary
        # reads cannot increase the original/queue allowance of 32 MiB.
        self.original_budget(0)
        self.bytes += size
        if size > 128 * 1024 * 1024 or self.bytes > 2 * 128 * 1024 * 1024:
            raise ProjectError('media_history_revert_read_budget', '현재 선택 미디어가 파일 검증 크기 한도를 넘었습니다.', 413)


@contextmanager
def readonly_batch(storage: WorkspaceStorage, *, allow_recovery: bool = False) -> Iterator[None]:
    previous = getattr(storage._read_context, 'media_read_budget', None)
    with document_readonly_batch(storage, allow_recovery=allow_recovery):
        storage._read_context.media_read_budget = previous or _MediaReadBudget(storage._read_context.read_budget)
        try:
            yield
        finally:
            if previous is None:
                delattr(storage._read_context, 'media_read_budget')
            else:
                storage._read_context.media_read_budget = previous


@contextmanager
def media_bytes(storage: WorkspaceStorage) -> Iterator[None]:
    previous = getattr(storage._read_context, 'read_budget', None)
    budget = getattr(storage._read_context, 'media_read_budget', None)
    if budget is None:
        # Production callers always enter the read scope above. A standalone
        # pure helper invocation retains the existing storage behavior.
        yield
        return
    storage._read_context.read_budget = budget
    try:
        yield
    finally:
        storage._read_context.read_budget = previous
