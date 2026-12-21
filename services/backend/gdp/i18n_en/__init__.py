"""English catalog for user-facing server messages (Korean source text -> English).

Each module here exposes ``MESSAGES: dict[str, str]``. Keys are the exact Korean literal in the source, or for an
f-string the template with each ``{expression}`` kept verbatim, e.g. ``"{count}개를 찾았습니다."``. The English value
reuses the same ``{expression}`` placeholders and may use ``{expression|singular|plural}`` for a count.
"""

from __future__ import annotations

import importlib
import pkgutil


def load() -> dict[str, str]:
    merged: dict[str, str] = {}
    for module in sorted(info.name for info in pkgutil.iter_modules(__path__)):
        messages = importlib.import_module(f"{__name__}.{module}").MESSAGES
        merged.update(messages)
    return merged
