"""Authorize and publish Git-only media history without opening current files."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import ValidationError

from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.asset_history_contracts import AssetHistoryDetail, AssetHistoryList
from gdp.asset_history_git import AssetHistoryGitReader
from gdp.asset_history_contracts import MAX_PUBLIC_BYTES
from gdp.asset_history_content import VerifiedAssetContent, git_only, verified_content

HistoryView = TypeVar("HistoryView", AssetHistoryList, AssetHistoryDetail)


class AssetHistoryService:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine = engine
        self.project_id = project_id

    def content(self, asset_id: str, *, head_oid: str, commit_oid: str,
                authorize: Callable[[], None] | None = None) -> VerifiedAssetContent:
        return verified_content(AssetHistoryGitReader(self.engine.storage), asset_id, head_oid, commit_oid, authorize)

    def _publish(
        self, model: type[HistoryView], read: Callable[[], dict[str, Any]],
        authorize: Callable[[], None] | None, publication: Callable[[str | None], None],
        prepare_response: Callable[[HistoryView], None] | None,
    ) -> HistoryView:
        if authorize is not None:
            authorize()
        try:
            with git_only(self.engine.storage):
                payload = read()
            view = model.model_validate({**payload, "project_id": self.project_id})
            if len(view.model_dump_json().encode("utf-8")) > MAX_PUBLIC_BYTES:
                raise ProjectError("history_budget", "미디어 이력 응답이 조회 크기 한도를 넘었습니다.", 413)
            if prepare_response is not None:
                prepare_response(view)
            # Projection validation and serialization share the reader's total
            # deadline. Reconfirm HEAD only after both have finished.
            publication(view.head_oid)
        except ValidationError as error:
            raise ProjectError(
                "history_invalid_projection", "미디어 Git 이력의 읽기 계약을 검증하지 못했습니다.", 503,
            ) from error
        finally:
            # Revoked authority outranks a successful read and private errors.
            if authorize is not None:
                authorize()
        return view

    def list_asset(
        self, asset_id: str, *, head_oid: str | None = None, limit: int = 20,
        offset: int = 0, authorize: Callable[[], None] | None = None,
        prepare_response: Callable[[AssetHistoryList], None] | None = None,
    ) -> AssetHistoryList:
        if offset and head_oid is None:
            raise ProjectError("history_pin_required", "다음 이력 페이지에는 처음 확인한 Git HEAD가 필요합니다.", 422)
        reader = AssetHistoryGitReader(self.engine.storage)
        return self._publish(
            AssetHistoryList,
            lambda: reader.list_asset(asset_id, head_oid, limit=limit, offset=offset),
            authorize, reader.check_publication, prepare_response,
        )

    def detail_asset(
        self, asset_id: str, *, head_oid: str, commit_oid: str,
        parent_oid: str | None = None, authorize: Callable[[], None] | None = None,
        prepare_response: Callable[[AssetHistoryDetail], None] | None = None,
    ) -> AssetHistoryDetail:
        reader = AssetHistoryGitReader(self.engine.storage)
        return self._publish(
            AssetHistoryDetail,
            lambda: reader.detail_asset(asset_id, head_oid, commit_oid, parent_oid=parent_oid),
            authorize, reader.check_publication, prepare_response,
        )
