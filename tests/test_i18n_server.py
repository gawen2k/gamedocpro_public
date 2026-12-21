"""English answers for API requests that send ``Accept-Language: en`` (see gdp/i18n.py)."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from gdp import i18n, i18n_en
from gdp.project_config import ProjectError

_SPEC = importlib.util.spec_from_file_location("i18n_server_keys", Path(__file__).resolve().parents[1] / "scripts" / "i18n_server_keys.py")
assert _SPEC and _SPEC.loader
keys_tool = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(keys_tool)

HANGUL = re.compile("[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
PLACEHOLDER = re.compile(r"\{[^{}|]*\}|%[sd]")
PLURAL = re.compile(r"\{([^{}|]+)\|[^{}|]*\|[^{}|]*\}")


def test_negotiate_picks_the_best_supported_language() -> None:
    assert i18n.negotiate(None) == "ko"
    assert i18n.negotiate("") == "ko"
    assert i18n.negotiate("en") == "en"
    assert i18n.negotiate("en-US,en;q=0.9") == "en"
    assert i18n.negotiate("ko-KR,ko;q=0.9,en;q=0.8") == "ko"
    assert i18n.negotiate("fr;q=0.9, en;q=0.5") == "en"
    assert i18n.negotiate("en;q=0, ko") == "ko"
    assert i18n.negotiate("fr, de") == "ko"
    assert i18n.negotiate("en;q=abc") == "ko"


def test_translate_exact_template_nested_and_plural(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = {
        "저장했습니다.": "Saved.",
        "{count}개를 찾았습니다.": "{count} {count|match|matches} found.",
        "{name} 문서를 {action}했습니다.": "{action} the {name} document.",
        "{len(rows)}행 · {state}": "{len(rows)} {len(rows)|row|rows} · {state}",
        "상태: {status}": "Status: {status}",
        "저장": "Save",
        "완료": "Done",
    }
    monkeypatch.setattr(i18n_en, "load", lambda: catalog)
    i18n._catalog.cache_clear()
    try:
        assert i18n.translate("저장했습니다.") == "Saved."
        assert i18n.translate("1개를 찾았습니다.") == "1 match found."
        assert i18n.translate("5개를 찾았습니다.") == "5 matches found."
        assert i18n.translate("A 문서를 저장했습니다.") == "Save the A document."  # captured Korean words are translated too
        assert i18n.translate("1행 · 완료") == "1 row · Done"
        assert i18n.translate("3행 · 완료") == "3 rows · Done"
        assert i18n.translate("상태: 완료") == "Status: Done"
        assert i18n.translate("카탈로그에 없는 문장") == "카탈로그에 없는 문장"
        assert i18n.translate("English already") == "English already"
    finally:
        i18n._catalog.cache_clear()


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/v1/boom")
    def boom() -> None:
        raise ProjectError("invalid_path", "상위 이동이 없는 전체 폴더 경로를 입력해 주세요.")

    @app.get("/api/v1/http")
    def http() -> None:
        raise HTTPException(503, "화면 버전을 확인할 수 없습니다.")

    @app.get("/api/v1/view")
    def view() -> JSONResponse:
        return JSONResponse({"title": "잠시 후 다시 시도해 주세요.", "error": {"code": "x", "message": "잠시 후 다시 시도해 주세요."}})

    @app.get("/other")
    def other() -> JSONResponse:
        return JSONResponse({"detail": {"code": "x", "message": "잠시 후 다시 시도해 주세요."}})

    @app.exception_handler(ProjectError)
    async def handler(request, error: ProjectError) -> JSONResponse:  # type: ignore[no-untyped-def]
        return JSONResponse({"detail": {"code": error.code, "message": error.message}}, status_code=error.status)

    app.add_middleware(i18n.LanguageMiddleware)
    return app


def test_middleware_translates_only_for_english_requests() -> None:
    client = TestClient(_app())
    korean = client.get("/api/v1/boom")
    assert korean.json()["detail"]["message"] == "상위 이동이 없는 전체 폴더 경로를 입력해 주세요."
    assert "content-language" not in korean.headers
    english = client.get("/api/v1/boom", headers={"Accept-Language": "en"})
    assert english.status_code == 422
    assert not HANGUL.search(english.json()["detail"]["message"])
    assert english.headers["content-language"] == "en"
    assert english.headers["vary"] == "Accept-Language"
    assert int(english.headers["content-length"]) == len(english.content)
    assert english.json()["detail"]["code"] == "invalid_path"


def test_middleware_handles_plain_detail_error_shaped_objects_and_other_paths() -> None:
    client = TestClient(_app())
    plain = client.get("/api/v1/http", headers={"Accept-Language": "en"}).json()
    assert not HANGUL.search(plain["detail"])
    view = client.get("/api/v1/view", headers={"Accept-Language": "en"}).json()
    assert view["title"] == "잠시 후 다시 시도해 주세요."  # only error-shaped objects are translated, never arbitrary fields
    assert not HANGUL.search(view["error"]["message"])
    other = client.get("/other", headers={"Accept-Language": "en"}).json()
    assert HANGUL.search(other["detail"]["message"])  # not an API path


def test_catalog_covers_every_user_facing_message() -> None:
    catalog = i18n_en.load()
    missing = [f"{places[0]}  {key}" for key, places in keys_tool.collect_all().items() if key not in catalog]
    assert not missing, f"{len(missing)} messages without an English entry (see scripts/i18n_server_keys.py):\n" + "\n".join(missing[:60])


def test_catalog_has_no_stale_or_malformed_entries() -> None:
    catalog = i18n_en.load()
    known = set(keys_tool.collect_all())
    problems: list[str] = []
    for key, value in catalog.items():
        if key not in known:
            problems.append(f"no such message in the source: {key}")
        if not value.strip() or HANGUL.search(value):
            problems.append(f"empty value or Hangul in the English text: {key}")
        wanted = sorted(PLACEHOLDER.findall(key))
        used = sorted(PLACEHOLDER.findall(PLURAL.sub(lambda match: "{" + match.group(1) + "}", value)))
        if sorted(set(wanted)) != sorted(set(used)) or (all(not item.startswith("{") for item in wanted) and len(wanted) != len(used)):
            problems.append(f"placeholders differ: {key} -> {value}")
    assert not problems, "\n".join(problems[:60])


def test_duplicate_keys_across_catalog_modules_agree() -> None:
    import importlib
    import pkgutil

    seen: dict[str, tuple[str, str]] = {}
    clashes: list[str] = []
    for info in sorted(pkgutil.iter_modules(i18n_en.__path__), key=lambda item: item.name):
        for key, value in importlib.import_module(f"gdp.i18n_en.{info.name}").MESSAGES.items():
            if key in seen and seen[key][1] != value:
                clashes.append(f"{key}: {seen[key][0]}={seen[key][1]!r} vs {info.name}={value!r}")
            seen.setdefault(key, (info.name, value))
    assert not clashes, "\n".join(clashes[:40])


def test_json_is_valid_after_translation() -> None:
    payload = {"detail": {"code": "a", "message": "잠시 후 다시 시도해 주세요."}, "items": [{"code": "b", "phase": "q", "message": "x"}]}
    assert json.dumps(i18n.translate_payload(payload), ensure_ascii=False)
