"""Authorize and publish Git-only sheet history without opening current rows."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import ValidationError

from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_history_contracts import SheetHistoryDetail, SheetHistoryList
from gdp.sheet_history_git import SheetHistoryGitReader
from gdp.sheet_history_projection import MAX_PUBLIC_BYTES

HistoryView = TypeVar("HistoryView", SheetHistoryList, SheetHistoryDetail)


class SheetHistoryService:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine = engine
        self.project_id = project_id

    def _publish(
        self, model: type[HistoryView], read: Callable[[], dict[str, Any]],
        authorize: Callable[[], None] | None, publication: Callable[[str | None], None],
        prepare_response: Callable[[HistoryView], None] | None,
    ) -> HistoryView:
        if authorize is not None:
            authorize()
        try:
            payload = read()
            view = model.model_validate({**payload, "project_id": self.project_id})
            if len(view.model_dump_json().encode("utf-8")) > MAX_PUBLIC_BYTES:
                raise ProjectError("history_budget", "시트 이력 응답이 조회 크기 한도를 넘었습니다.", 413)
            if prepare_response is not None:
                prepare_response(view)
            # Projection validation and serialization share the reader's total
            # deadline. Reconfirm HEAD only after both have finished.
            publication(view.head_oid)
        except ValidationError as error:
            raise ProjectError(
                "history_invalid_projection", "시트 Git 이력의 읽기 계약을 검증하지 못했습니다.", 503,
            ) from error
        finally:
            # Revoked authority outranks a successful read and private errors.
            if authorize is not None:
                authorize()
        return view

    def list_sheet(
        self, sheet_id: str, *, head_oid: str | None = None, limit: int = 20,
        offset: int = 0, authorize: Callable[[], None] | None = None,
        prepare_response: Callable[[SheetHistoryList], None] | None = None,
    ) -> SheetHistoryList:
        if offset and head_oid is None:
            raise ProjectError("history_pin_required", "다음 이력 페이지에는 처음 확인한 Git HEAD가 필요합니다.", 422)
        reader = SheetHistoryGitReader(self.engine.storage)
        return self._publish(
            SheetHistoryList,
            lambda: reader.list_sheet(sheet_id, head_oid, limit=limit, offset=offset),
            authorize, reader.check_publication, prepare_response,
        )

    def detail_sheet(
        self, sheet_id: str, *, head_oid: str, commit_oid: str,
        parent_oid: str | None = None, authorize: Callable[[], None] | None = None,
        prepare_response: Callable[[SheetHistoryDetail], None] | None = None,
    ) -> SheetHistoryDetail:
        reader = SheetHistoryGitReader(self.engine.storage)
        return self._publish(
            SheetHistoryDetail,
            lambda: reader.detail_sheet(sheet_id, head_oid, commit_oid, parent_oid=parent_oid),
            authorize, reader.check_publication, prepare_response,
        )
