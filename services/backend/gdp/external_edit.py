"""Marks saves made through a connected external AI so their contributor line says so."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_EXTERNAL_CONNECTION: ContextVar[bool] = ContextVar("gdp_external_edit_connection", default=False)


@contextmanager
def external_edit_connection() -> Iterator[None]:
    token = _EXTERNAL_CONNECTION.set(True)
    try:
        yield
    finally:
        _EXTERNAL_CONNECTION.reset(token)


def is_external_edit_connection() -> bool:
    return _EXTERNAL_CONNECTION.get()
