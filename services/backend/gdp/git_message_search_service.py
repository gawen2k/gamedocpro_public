"""Authorized, cache-free Git message search and fixed SHA message reads."""
from __future__ import annotations

import base64
import binascii
from collections.abc import Callable
from typing import Any, NoReturn

from pydantic import ValidationError

from gdp.contracts import canonical_json, json_digest
from gdp.git_message_search_contracts import (
    GitMessageSearchHit, GitMessageSearchInput, GitMessageSearchReference,
    GitMessageSearchResult, GitMessageSourceView,
)
from gdp.git_message_search_git import GitMessageReader
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.search_projection import normalize_text
from gdp.sheet_codec import load_json

MAX_NORMALIZED_BYTES = 64 * 1024 * 1024
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_WORK_UNITS = 5_000_000


def fail(code: str, message: str, status: int = 422) -> NoReturn:
    raise ProjectError("git_message_" + code, message, status)


def cursor_value(identity: str, query: str, manifest: str, offset: int) -> str:
    return base64.urlsafe_b64encode(canonical_json({"v": 1, "identity": identity, "query": query,
                                                   "manifest": manifest, "offset": offset})).decode().rstrip("=")


def cursor_offset(cursor: str | None, identity: str, query: str, manifest: str) -> int:
    if cursor is None:
        return 0
    try:
        value = load_json(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True))
    except (ValueError, UnicodeError, binascii.Error, RecursionError):
        fail("cursor", "Git 검색의 다음 페이지 정보를 확인해 주세요.")
    if (not isinstance(value, dict) or set(value) != {"v", "identity", "query", "manifest", "offset"}
            or type(value["v"]) is not int or value["v"] != 1
            or type(value["offset"]) is not int or not 1 <= value["offset"] <= 20000
            or any(not isinstance(value[key], str) for key in ("identity", "query", "manifest"))):
        fail("cursor", "Git 검색의 다음 페이지 정보를 확인해 주세요.")
    if value["identity"] != identity or value["query"] != query:
        fail("cursor", "다른 프로젝트·저장 위치 또는 검색 조건의 페이지입니다.")
    if value["manifest"] != manifest:
        fail("scope_changed", "검색한 뒤 Git 이력이 바뀌었습니다. 다시 검색해 주세요.", 412)
    return int(value["offset"])


class GitMessageSearchService:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine, self.project_id = engine, project_id

    def search(self, payload: GitMessageSearchInput, *,
               authorize: Callable[[], None]) -> GitMessageSearchResult:
        authorize()
        try:
            reader = GitMessageReader(self.engine.storage)
            head, shallow, ids, manifest = reader.inventory()
            normalized = normalize_text(payload.query)
            terms = list(dict.fromkeys(normalized.split()))
            if not terms or len(terms) > 32:
                fail("query", "문자·숫자를 포함하는 검색어를 32단어 이내로 입력해 주세요.")
            identity = json_digest({"repo": str(self.engine.storage.repo), "project": self.project_id,
                                    "scope": "reachable_head"})
            query_digest = json_digest({"query": normalized, "limit": payload.limit})
            offset = cursor_offset(payload.cursor, identity, query_digest, manifest)
            hits: list[GitMessageSearchHit] = []
            normalized_bytes = work = 0

            def normalize(text: str, checks: int = 1) -> str:
                nonlocal normalized_bytes, work
                compact = normalize_text(text).replace(" ", "")
                normalized_bytes += len(compact.encode("utf-8"))
                work += max(1, (len(text) + len(compact) * checks + 63) // 64)
                if normalized_bytes > MAX_NORMALIZED_BYTES or work > MAX_WORK_UNITS:
                    fail("budget", "Git 메시지 검색의 정규화·작업량 한도를 넘었습니다.", 413)
                reader._budget()
                return compact

            for oid in ids:
                commit = reader.commit_message(oid)
                message = commit["message"]
                compact = normalize(message, len(terms))
                if all(term in compact for term in terms):
                    if head is None:
                        fail("invalid_source", "Git HEAD가 없는 커밋을 검색할 수 없습니다.")
                    # Find an original-text window near the actual match while
                    # keeping NFC/casefold offsets out of the literal source.
                    location = min(compact.find(term) for term in terms)
                    low, high = 0, len(message)
                    while low < high:
                        middle = (low + high) // 2
                        if len(normalize(message[:middle])) < location:
                            low = middle + 1
                        else:
                            high = middle
                    start = max(0, low - 150)
                    hits.append(GitMessageSearchHit(commit_oid=oid, title=commit["subject"][:160] or "제목 없는 커밋",
                        snippet=message[start:start + 600], author_name=commit["author_name"], authored_at=commit["authored_at"],
                        reference=GitMessageSearchReference(commit_oid=oid, head_oid=head, manifest_digest=manifest)))
            if offset and offset >= len(hits):
                fail("cursor", "Git 검색 페이지의 결과 위치를 확인해 주세요.")
            items = hits[offset:offset + payload.limit]
            next_offset = offset + len(items)
            more = next_offset < len(hits)
            result = GitMessageSearchResult(project_id=self.project_id,
                head_oid=head, shallow=shallow, scanned_commits=len(ids), query=payload.query, limit=payload.limit,
                items=items, total_count=len(hits), returned_count=len(items), has_more=more,
                next_cursor=cursor_value(identity, query_digest, manifest, next_offset) if more else None,
                manifest_digest=manifest, query_digest=query_digest)
            self._bounded(result.model_dump(mode="json"))
            reader.publish_inventory(head, manifest)
            return result
        except ValidationError as error:
            raise ProjectError("git_message_invalid_projection", "Git 메시지의 읽기 계약을 확인하지 못했습니다.", 503) from error
        finally:
            authorize()

    def source(self, commit_oid: str, *, head_oid: str, manifest_digest: str,
               authorize: Callable[[], None]) -> GitMessageSourceView:
        authorize()
        try:
            reader = GitMessageReader(self.engine.storage)
            reader._oid(commit_oid)
            head, shallow, ids, manifest = reader.inventory(head_oid)
            if manifest != manifest_digest:
                fail("scope_changed", "검색 당시 Git 이력 범위가 바뀌었습니다. 다시 검색해 주세요.", 412)
            if commit_oid not in ids:
                fail("not_found", "현재 프로젝트의 검색 이력에 속한 커밋이 아닙니다.", 404)
            assert head is not None
            result = GitMessageSourceView.model_validate({"project_id": self.project_id,
                "head_oid": head, "shallow": shallow, "manifest_digest": manifest, "commit": reader.commit_message(commit_oid)})
            self._bounded(result.model_dump(mode="json"))
            reader.publish_inventory(head, manifest)
            return result
        except ValidationError as error:
            raise ProjectError("git_message_invalid_projection", "Git 메시지의 읽기 계약을 확인하지 못했습니다.", 503) from error
        finally:
            authorize()

    @staticmethod
    def _bounded(value: dict[str, Any]) -> None:
        if len(canonical_json(value)) > MAX_RESPONSE_BYTES:
            fail("budget", "Git 메시지 검색 응답의 크기 한도를 넘었습니다.", 413)
