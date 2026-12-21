"""Authorized Git history publication without reading or flushing current originals."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import ValidationError

from gdp.history_contracts import DocumentHistoryDetail, DocumentHistoryList
from gdp.history_git import HistoryGitReader
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError

HistoryView = TypeVar("HistoryView", DocumentHistoryList, DocumentHistoryDetail)


class DocumentHistoryService:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine = engine
        self.project_id = project_id

    def _publish(
        self, model: type[HistoryView], read: Callable[[], dict[str, Any]],
        authorize: Callable[[], None] | None, publication: Callable[[str | None], None],
    ) -> HistoryView:
        if authorize is not None:
            authorize()
        try:
            payload = read()
            view = model.model_validate({**payload, "project_id": self.project_id})
            # Validation can also take time. Reconfirm the same HEAD and the
            # shared read/projection budget after building the closed view.
            publication(view.head_oid)
        except ValidationError as error:
            # A projection is an internal boundary. Never publish malformed or
            # unrelated raw Git contents in a validation error response.
            raise ProjectError(
                "history_invalid_projection", "Git 이력의 읽기 계약을 검증하지 못했습니다.", 503,
            ) from error
        finally:
            # Changes to the local session or project location
            # take priority over both a successful view and a private error.
            if authorize is not None:
                authorize()
        return view

    def list_document(
        self, document_id: str, *, head_oid: str | None = None, limit: int = 20,
        offset: int = 0, authorize: Callable[[], None] | None = None,
    ) -> DocumentHistoryList:
        if offset and head_oid is None:
            raise ProjectError("history_pin_required", "다음 이력 페이지에는 처음 확인한 Git HEAD가 필요합니다.", 422)
        reader = HistoryGitReader(self.engine.storage)
        return self._publish(
            DocumentHistoryList,
            lambda: reader.list_document(document_id, head_oid, limit=limit, offset=offset),
            authorize, reader.check_publication,
        )

    def detail_document(
        self, document_id: str, *, head_oid: str, commit_oid: str,
        parent_oid: str | None = None, authorize: Callable[[], None] | None = None,
    ) -> DocumentHistoryDetail:
        reader = HistoryGitReader(self.engine.storage)
        return self._publish(
            DocumentHistoryDetail,
            lambda: reader.detail_document(document_id, head_oid, commit_oid, parent_oid=parent_oid),
            authorize, reader.check_publication,
        )
