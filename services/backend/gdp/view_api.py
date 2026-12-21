"""Saved sheet definitions and document references through common mutations."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Query, Request, Response
from pydantic import model_validator

from gdp.contracts import Digest, Id, View, json_digest, require_prefix
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.view_query import ViewQueryInput, ViewQueryResult, query_view, validated_view_query
from gdp.workspace_api import ApplyChangesInput, EditCellsInput, WorkspaceInput, changes


class CreateViewInput(WorkspaceInput):
    request_id: Id
    expected_schema_digest: Digest
    view: View


class EditViewInput(CreateViewInput):
    expected_digest: Digest


class EditViewCellsInput(EditCellsInput):
    expected_view_digest: Digest


class InsertSheetEmbedInput(WorkspaceInput):
    request_id: Id
    expected_digest: Digest
    after_block_id: Id | None = None
    block_id: Id
    sheet_id: Id
    view_id: Id | None = None
    expected_schema_digest: Digest
    expected_view_digest: Digest | None = None

    @model_validator(mode="after")
    def target(self) -> InsertSheetEmbedInput:
        require_prefix(self.block_id, "blk")
        require_prefix(self.sheet_id, "sheet")
        if self.after_block_id is not None:
            require_prefix(self.after_block_id, "blk")
        if self.view_id is not None:
            require_prefix(self.view_id, "view")
        if (self.view_id is None) != (self.expected_view_digest is None):
            raise ValueError("view_id and expected_view_digest must be supplied together")
        return self


class SavedView(WorkspaceInput):
    view: View
    digest: Digest
    schema_digest: Digest
    generation: int


class ViewList(WorkspaceInput):
    items: list[SavedView]
    digest: Digest
    generation: int
    total: int
    offset: int
    limit: int


class ViewMutationResult(WorkspaceInput):
    operation_id: Id
    request_id: Id
    generation: int
    saved: bool
    committed: bool
    commit_oid: str | None
    changed_paths: list[str]
    id_map: dict[str, str]
    resource_ids: list[Id]


def _saved_view(index: ResourceIndex, view_id: str, generation: int) -> SavedView:
    resource = index.get(view_id, "view")
    view = View.model_validate(resource.raw)
    index.get(view.sheet_id, "sheet")
    schema = index.schemas[view.sheet_id]
    validated_view_query(view, schema.schema)
    return SavedView(view=view, digest=resource.digest, schema_digest=schema.digest, generation=generation)


def _current(index: ResourceIndex) -> None:
    if not index.is_current():
        raise ProjectError("stale_digest", "보기를 읽는 중 원본이 변경되었습니다. 다시 조회해 주세요.", 412)


def view_routes(
    router: APIRouter, *, engine_for: Callable[..., MutationEngine],
    apply: Callable[..., dict[str, Any]],
) -> None:
    prefix = "/projects/{project_id}/views"

    def mutate(
        request: Request, project_id: str, resource_id: str,
        request_id: str, operation: dict[str, Any], read_set: list[dict[str, Any]],
    ) -> ViewMutationResult:
        change = changes(request_id, "저장된 보기 또는 문서 내 시트 편집", [operation])  # i18n-ignore: stored change-set summary
        change["read_set"] = read_set
        result = apply(request, project_id, ApplyChangesInput(change_set=change))
        return ViewMutationResult(
            operation_id=result["operation_id"], request_id=result["request_id"],
            generation=result["generation"], saved=result["saved"], committed=result["committed"],
            commit_oid=result.get("commit_oid"), changed_paths=result["changed_paths"],
            id_map=result.get("id_map", {}), resource_ids=result.get("resource_ids", [resource_id]),
        )

    @router.post(prefix, response_model=ViewMutationResult)
    def create_view(
        project_id: str, payload: CreateViewInput, request: Request,
    ) -> ViewMutationResult:
        return mutate(
            request, project_id, payload.view.id, payload.request_id,
            {"op": "upsert_view", "view": payload.view.model_dump(mode="json"), "expected_digest": None},
            [{"resource_id": payload.view.sheet_id, "kind": "schema", "digest": payload.expected_schema_digest}],
        )

    @router.patch(prefix + "/{view_id}", response_model=ViewMutationResult)
    def edit_view(
        project_id: str, view_id: str, payload: EditViewInput, request: Request,
    ) -> ViewMutationResult:
        if payload.view.id != view_id:
            raise ProjectError("view_identity", "주소와 보기 ID가 서로 다릅니다.", 422)
        return mutate(
            request, project_id, view_id, payload.request_id,
            {"op": "upsert_view", "view": payload.view.model_dump(mode="json"),
             "expected_digest": payload.expected_digest},
            [{"resource_id": payload.view.sheet_id, "kind": "schema", "digest": payload.expected_schema_digest}],
        )

    @router.get(prefix, response_model=ViewList)
    def views(
        project_id: str, request: Request, response: Response,
        sheet_id: str | None = None, limit: int = Query(100, ge=1, le=1000),
        offset: int = Query(0, ge=0), expected_digest: Digest | None = None,
    ) -> ViewList:
        engine = engine_for(request, project_id)
        with engine.storage.read_batch():
            index = engine._index()
            if sheet_id is not None:
                index.get(sheet_id, "sheet")
            generation = engine._generation()
            selected = sorted(
                resource.id for resource in index.resources.values()
                if resource.kind == "view" and (sheet_id is None or resource.raw["sheet_id"] == sheet_id)
            )
            for view_id in selected:
                index.get(index.resources[view_id].raw["sheet_id"], "sheet")
            manifest = json_digest({
                "sheet_id": sheet_id,
                "views": [{"id": view_id, "digest": index.resources[view_id].digest,
                           "schema_digest": index.schemas[index.resources[view_id].raw["sheet_id"]].digest}
                          for view_id in selected],
            })
            if expected_digest is not None and expected_digest != manifest:
                raise ProjectError("stale_digest", "보기 목록의 원본이 변경되었습니다. 다시 조회해 주세요.", 412)
            result = ViewList(
                items=[_saved_view(index, view_id, generation) for view_id in selected[offset:offset + limit]],
                digest=manifest, generation=generation, total=len(selected), offset=offset, limit=limit,
            )
            _current(index)
            response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
            return result

    @router.get(prefix + "/{view_id}", response_model=SavedView)
    def view(
        project_id: str, view_id: str, request: Request, response: Response,
    ) -> SavedView:
        engine = engine_for(request, project_id)
        with engine.storage.read_batch():
            index = engine._index()
            result = _saved_view(index, view_id, engine._generation())
            _current(index)
            response.headers["ETag"] = '"' + json_digest(result.model_dump(mode="json")) + '"'
            return result

    @router.post(prefix + "/{view_id}/query", response_model=ViewQueryResult)
    def query(
        project_id: str, view_id: str, payload: ViewQueryInput, request: Request,
    ) -> ViewQueryResult:
        return query_view(engine_for(request, project_id), view_id, payload)

    @router.patch(prefix + "/{view_id}/cells", response_model=ViewMutationResult)
    def edit_cells(
        project_id: str, view_id: str, payload: EditViewCellsInput, request: Request,
    ) -> ViewMutationResult:
        # Resolve ownership, but leave version validation to apply so a proven
        # replay still succeeds after the original view/schema digests changed.
        engine = engine_for(request, project_id, write=True)
        with engine.storage.read_batch():
            resource = engine._index().get(view_id, "view")
            sheet_id = View.model_validate(resource.raw).sheet_id
            return mutate(
                request, project_id, sheet_id, payload.request_id,
                {"op": "patch_cells", "sheet_id": sheet_id,
                 "expected_schema_digest": payload.expected_schema_digest,
                 "cells": [cell.model_dump(mode="json") for cell in payload.cells]},
                [{"resource_id": view_id, "kind": "resource", "digest": payload.expected_view_digest}],
            )

    @router.post("/projects/{project_id}/documents/{document_id}/sheet-embeds", response_model=ViewMutationResult)
    def insert_embed(
        project_id: str, document_id: str, payload: InsertSheetEmbedInput, request: Request,
    ) -> ViewMutationResult:
        attrs = {"sheet": payload.sheet_id}
        reads: list[dict[str, Any]] = [{"resource_id": payload.sheet_id, "kind": "schema", "digest": payload.expected_schema_digest}]
        if payload.view_id is not None:
            assert payload.expected_view_digest is not None
            attrs["view"] = payload.view_id
            reads.append({"resource_id": payload.view_id, "kind": "resource", "digest": payload.expected_view_digest})
        return mutate(
            request, project_id, document_id, payload.request_id,
            {"op": "insert_block", "resource_id": document_id, "expected_digest": payload.expected_digest,
             "after_block_id": payload.after_block_id,
             "block": {"id": payload.block_id, "kind": "gd-sheet", "body": "", "attrs": attrs}}, reads,
        )
