"""Typed sheet views and direct changes through the shared workspace engine."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from gdp.contracts import Digest, Id, SheetRow, SheetSchema, Status
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_query import SheetQueryInput, SheetQueryResult, SheetQueryRow, query_sheet, rows_by_id
from gdp.workspace_api import ApplyChangesInput, EditCellsInput, changes


class SheetInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class CreateSheetInput(SheetInput):
    request_id: Id
    schema_: SheetSchema = Field(alias="schema")


class RowVersion(SheetInput):
    row_id: Id
    expected_row_digest: Digest


class InsertSheetRowsInput(SheetInput):
    request_id: Id
    expected_schema_digest: Digest
    rows: list[SheetRow] = Field(min_length=1, max_length=10000)
    source_rows: list[RowVersion] | None = Field(default=None, min_length=1, max_length=10000)


class SheetMetadataPatch(SheetInput):
    title: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    aliases: list[str] | None = None
    status: Status | None = None
    related_ids: list[Id] | None = None


class EditSheetMetadataInput(SheetInput):
    request_id: Id
    expected_digest: Digest
    patch: SheetMetadataPatch


class ArchiveSheetRowsInput(SheetInput):
    request_id: Id
    expected_schema_digest: Digest
    rows: list[RowVersion] = Field(min_length=1, max_length=10000)


class SheetSchemaView(SheetInput):
    schema_: SheetSchema = Field(alias="schema")
    digest: Digest
    generation: int


class SheetRowRecord(SheetInput):
    row: SheetRow
    digest: Digest


class SheetRowsPage(SheetInput):
    rows: list[SheetRowRecord]
    schema_digest: Digest
    generation: int
    total: int
    offset: int
    limit: int


class SheetRowView(SheetRowRecord):
    sheet_id: Id
    schema_digest: Digest
    generation: int
    display: SheetQueryRow


class SheetMutationResult(SheetInput):
    operation_id: Id
    request_id: Id
    generation: int
    saved: bool
    committed: bool
    commit_oid: str | None
    changed_paths: list[str]
    id_map: dict[str, str]
    resource_ids: list[Id]


def sheet_result(result: dict[str, Any], sheet_id: str) -> SheetMutationResult:
    # Committed replay is recovered from Git trailers and may omit affected IDs.
    # This direct surface always targets the single declared sheet.
    return SheetMutationResult(
        operation_id=result["operation_id"], request_id=result["request_id"],
        generation=result["generation"], saved=result["saved"], committed=result["committed"],
        commit_oid=result.get("commit_oid"), changed_paths=result["changed_paths"],
        id_map=result.get("id_map", {}), resource_ids=result.get("resource_ids", [sheet_id]),
    )


def sheet_routes(
    router: APIRouter,
    *,
    engine_for: Callable[..., MutationEngine],
    apply: Callable[..., dict[str, Any]],
) -> None:
    prefix = "/projects/{project_id}/sheets"

    def mutate(
        request: Request, project_id: str, sheet_id: str,
        request_id: str, summary: str, operations: list[dict[str, Any]],
        read_set: list[dict[str, Any]] | None = None,
    ) -> SheetMutationResult:
        change = changes(request_id, summary, operations)
        if read_set is not None:
            change["read_set"] = read_set
        result = apply(request, project_id, ApplyChangesInput(change_set=change))
        return sheet_result(result, sheet_id)

    @router.post(prefix, response_model=SheetMutationResult)
    def create_sheet(
        project_id: str, payload: CreateSheetInput, request: Request,
    ) -> SheetMutationResult:
        return mutate(
            request, project_id, payload.schema_.id, payload.request_id, "새 시트 생성",  # i18n-ignore: change summary stored with the save
            [{"op": "create_sheet", "schema": payload.schema_.model_dump(mode="json", exclude_unset=True)}],
        )

    @router.get(prefix + "/{sheet_id}/schema", response_model=SheetSchemaView)
    def schema(
        project_id: str, sheet_id: str, request: Request, response: Response,
    ) -> SheetSchemaView:
        result = engine_for(request, project_id).sheet_schema(sheet_id)
        response.headers["ETag"] = '"' + result["digest"] + '"'
        return SheetSchemaView.model_validate(result)

    @router.patch(prefix + "/{sheet_id}/metadata", response_model=SheetMutationResult)
    def edit_metadata(
        project_id: str, sheet_id: str, payload: EditSheetMetadataInput, request: Request,
    ) -> SheetMutationResult:
        engine_for(request, project_id, write=True).sheet_schema(sheet_id)
        patch = payload.patch.model_dump(mode="json", exclude_unset=True)
        if "description" in patch:
            patch["summary"] = patch.pop("description")
        return mutate(
            request, project_id, sheet_id, payload.request_id, "직접 시트 정보 편집",  # i18n-ignore: change summary stored with the save
            [{"op": "patch_metadata", "resource_id": sheet_id,
              "expected_digest": payload.expected_digest, "patch": patch}],
        )

    @router.get(prefix + "/{sheet_id}/rows", response_model=SheetRowsPage)
    def rows(
        project_id: str, sheet_id: str, request: Request,
        limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
    ) -> SheetRowsPage:
        return SheetRowsPage.model_validate(
            engine_for(request, project_id).rows(sheet_id, limit=limit, offset=offset)
        )

    @router.post(prefix + "/{sheet_id}/rows", response_model=SheetMutationResult)
    def insert_rows(
        project_id: str, sheet_id: str, payload: InsertSheetRowsInput, request: Request,
    ) -> SheetMutationResult:
        return mutate(
            request, project_id, sheet_id, payload.request_id, "시트 행 추가",  # i18n-ignore: change summary stored with the save
            [{"op": "insert_rows", "sheet_id": sheet_id,
              "expected_schema_digest": payload.expected_schema_digest,
              "rows": [row.model_dump(mode="json") for row in payload.rows]}],
            [
                {"resource_id": sheet_id, "kind": "row", "row_id": row.row_id,
                 "digest": row.expected_row_digest}
                for row in payload.source_rows
            ] if payload.source_rows is not None else None,
        )

    @router.get(prefix + "/{sheet_id}/rows/{row_id}", response_model=SheetRowView)
    def row(
        project_id: str, sheet_id: str, row_id: str, request: Request,
    ) -> SheetRowView:
        engine = engine_for(request, project_id)
        with engine.storage.locked():
            result = engine.row(sheet_id, row_id)
            displayed = rows_by_id(engine, sheet_id, [row_id])[0]
            if (
                displayed.digest != result["digest"]
                or engine.sheet_schema(sheet_id)["digest"] != result["schema_digest"]
            ):
                raise ProjectError("stale_digest", "행을 읽는 중 원본이 변경되었습니다. 다시 열어 주세요.", 412)
            result["display"] = displayed
            return SheetRowView.model_validate(result)

    @router.post(prefix + "/{sheet_id}/rows/archive", response_model=SheetMutationResult)
    def archive_rows(
        project_id: str, sheet_id: str, payload: ArchiveSheetRowsInput, request: Request,
    ) -> SheetMutationResult:
        read_set: list[dict[str, Any]] = [
            {"resource_id": sheet_id, "kind": "schema", "digest": payload.expected_schema_digest},
            *[
                {"resource_id": sheet_id, "kind": "row", "row_id": row.row_id,
                 "digest": row.expected_row_digest}
                for row in payload.rows
            ],
        ]
        return mutate(
            request, project_id, sheet_id, payload.request_id, "선택한 시트 행 보관",  # i18n-ignore: change summary stored with the save
            [{"op": "archive_rows", "sheet_id": sheet_id,
              "row_ids": [row.row_id for row in payload.rows]}], read_set,
        )

    @router.patch(prefix + "/{sheet_id}/cells", response_model=SheetMutationResult)
    def edit_cells(
        project_id: str, sheet_id: str, payload: EditCellsInput, request: Request,
    ) -> SheetMutationResult:
        return mutate(
            request, project_id, sheet_id, payload.request_id, "직접 시트 셀 편집",  # i18n-ignore: change summary stored with the save
            [{"op": "patch_cells", "sheet_id": sheet_id,
              "expected_schema_digest": payload.expected_schema_digest,
              "cells": [cell.model_dump(mode="json") for cell in payload.cells]}],
        )

    @router.post(prefix + "/{sheet_id}/query", response_model=SheetQueryResult)
    def query(
        project_id: str, sheet_id: str, payload: SheetQueryInput, request: Request,
    ) -> SheetQueryResult:
        return query_sheet(engine_for(request, project_id), sheet_id, payload)
