"""Answer in the language the browser asks for (``Accept-Language: en`` or ``ko``).

Server code keeps writing its messages in Korean. For a request that asks for English, JSON answers are translated at
the response boundary: ``message`` fields of ``{"code"|"phase", "message"}`` objects and a plain-string ``detail`` are
looked up in the English catalog (``gdp.i18n_en``), by exact text first and then by f-string template. A message with
no catalog entry is sent unchanged, and requests with no language header keep getting Korean, so API clients and
tests that read the Korean text are unaffected.

MCP and agent-facing text (``planning*``, agent skills, agent guidance) is intentionally not translated.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

LANGUAGES = ("ko", "en")
DEFAULT_LANGUAGE = "ko"
_HANGUL = re.compile("[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
_PLACEHOLDER = re.compile(r"\{[^{}]*\}|%[sd]")
_PLURAL = re.compile(r"\{([^{}|]+)\|([^{}|]*)\|([^{}|]*)\}")
_MAX_BODY = 2 * 1024 * 1024
_API_PREFIXES = ("/api/v1", "/api/m0")


def negotiate(header: str | None) -> str:
    """Return ``"en"`` or ``"ko"`` from an Accept-Language value; Korean when nothing usable is asked for."""
    if not header:
        return DEFAULT_LANGUAGE
    ranges: list[tuple[float, int, str]] = []
    for position, part in enumerate(header.split(",")):
        tag, _, params = part.strip().partition(";")
        quality = 1.0
        if re.search(r"(^|;)\s*q\s*=", params):
            match = re.search(r"q\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*(;|$)", params)
            quality = float(match.group(1)) if match else 0.0  # a malformed weight ignores that range
        primary = tag.strip().lower().split("-", 1)[0]
        if quality > 0 and primary in LANGUAGES:
            ranges.append((-quality, position, primary))
    return min(ranges)[2] if ranges else DEFAULT_LANGUAGE


@lru_cache(maxsize=1)
def _catalog() -> tuple[dict[str, str], tuple[tuple[re.Pattern[str], list[str], str], ...]]:
    from gdp import i18n_en

    messages = i18n_en.load()
    exact = {key: value for key, value in messages.items() if not _PLACEHOLDER.search(key)}
    templates: list[tuple[re.Pattern[str], list[str], str]] = []
    for key, value in messages.items():
        found = list(_PLACEHOLDER.finditer(key))
        if not found:
            continue
        pattern, last, names = "", 0, []
        for item in found:
            pattern += re.escape(key[last:item.start()]) + "(.+?)"
            names.append(item.group(0))
            last = item.end()
        pattern += re.escape(key[last:])
        templates.append((re.compile(pattern, re.DOTALL), names, value))
    # The template with the most fixed text wins when two could match.
    templates.sort(key=lambda entry: -len(_PLACEHOLDER.sub("", entry[0].pattern)))
    return exact, tuple(templates)


def _fill(value: str, names: list[str], captured: list[str]) -> str:
    by_name: dict[str, str] = {}
    for name, text in zip(names, captured, strict=True):
        by_name.setdefault(name, text)
    sequence = iter(captured)

    def plural(match: re.Match[str]) -> str:
        text = by_name.get("{" + match.group(1) + "}", "")
        return match.group(2) if text.strip() == "1" else match.group(3)

    value = _PLURAL.sub(plural, value)

    def put(match: re.Match[str]) -> str:
        token = match.group(0)
        if token in ("{}", "%s", "%d"):
            return next(sequence, token)
        return by_name.get(token, token)

    return _PLACEHOLDER.sub(put, value)


def translate(message: str) -> str:
    """English text for a Korean server message, or the message itself when the catalog has no entry."""
    if not _HANGUL.search(message):
        return message
    exact, templates = _catalog()
    found = exact.get(message)
    if found is not None:
        return found
    for pattern, names, value in templates:
        match = pattern.fullmatch(message)
        if match:
            # Substituted values can themselves be Korean words (e.g. a status name); translate those too.
            return _fill(value, names, [translate(part) for part in match.groups()])
    return message


def _walk(value: Any) -> Any:
    if isinstance(value, list):
        return [_walk(item) for item in value]
    if not isinstance(value, dict):
        return value
    shaped = isinstance(value.get("message"), str) and ("code" in value or "phase" in value)
    out = {}
    for key, item in value.items():
        if (key == "message" and shaped) or (key == "detail" and isinstance(item, str)):
            out[key] = translate(item)
        else:
            out[key] = _walk(item)
    return out


def translate_payload(payload: Any) -> Any:
    """Translate the message fields inside a decoded JSON answer."""
    return _walk(payload)


class LanguageMiddleware:
    """ASGI middleware: English JSON answers for API requests that send ``Accept-Language: en``."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(_API_PREFIXES):
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        language = negotiate(headers.get(b"accept-language", b"").decode("latin-1"))
        if language != "en":
            await self.app(scope, receive, send)
            return
        start: Message | None = None
        chunks: list[bytes] = []
        passthrough = False

        async def wrapper(message: Message) -> None:
            nonlocal start, passthrough
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(raw=list(message["headers"]))
                length = response_headers.get("content-length")
                json_body = response_headers.get("content-type", "").split(";", 1)[0].strip() == "application/json"
                if not json_body or "content-encoding" in response_headers or not length or int(length) > _MAX_BODY:
                    passthrough = True
                    await send(message)
                else:
                    start = message
                return
            if passthrough:
                await send(message)
                return
            chunks.append(message.get("body", b""))
            if message.get("more_body"):
                return
            assert start is not None
            body = b"".join(chunks)
            try:
                if b'"message"' in body or b'"detail"' in body:
                    body = json.dumps(translate_payload(json.loads(body)), ensure_ascii=False,
                                      separators=(",", ":")).encode("utf-8")
            except (ValueError, UnicodeDecodeError):
                pass
            out_headers = MutableHeaders(raw=list(start["headers"]))
            out_headers["content-length"] = str(len(body))
            out_headers["content-language"] = "en"
            out_headers.append("vary", "Accept-Language")
            await send({**start, "headers": out_headers.raw})
            await send({"type": "http.response.body", "body": body})

        await self.app(scope, receive, wrapper)
