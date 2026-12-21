"""Resolve saved sheet views into queries over one locked original snapshot."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field, ValidationError

from gdp.contracts import Digest, Id, SheetSchema, StrictModel, View, require_prefix
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_query import SheetQueryInput, SheetQueryResult, _query_index, validate_query


class ViewQueryInput(StrictModel):
    """Pagination may vary; saved criteria and returned columns may not."""

    expected_view_digest: Digest | None = None
    expected_schema_digest: Digest | None = None
    limit: Annotated[int, Field(ge=1, le=1000)] = 100
    cursor: Annotated[str, Field(min_length=1, max_length=4096)] | None = None


class ViewQueryResult(StrictModel):
    view_id: Id
    view_digest: Digest
    view: View
    query: SheetQueryResult


def validated_view_query(view: View, schema: SheetSchema) -> SheetQueryInput:
    """Share query semantics with view mutation without accessing storage.

    Legacy ``and``/``or`` groups and required ``value`` predicates remain valid.
    An empty visible column list means all columns, in current schema order.
    The AST still receives the query's depth, node, type and ID validation.
    """
    if view.sheet_id != schema.id:
        raise ProjectError("view_sheet", "저장된 보기와 대상 시트가 다릅니다.")
    try:
        require_prefix(view.id, "view")
        query = SheetQueryInput.model_validate({
            "where": view.filter.model_dump(mode="json", exclude_unset=True) if view.filter is not None else None,
            "order_by": [item.model_dump(mode="json") for item in view.sort],
            "columns": view.visible_columns or None,
        })
    except (ValidationError, ValueError, RecursionError) as error:
        raise ProjectError("view_query", "저장된 보기의 조회 조건 또는 범위가 올바르지 않습니다.") from error
    validate_query(schema, query)
    return query


def query_view(engine: MutationEngine, view_id: str, payload: ViewQueryInput) -> ViewQueryResult:
    with engine.storage.read_batch():
        index = engine._index()
        resource = index.get(view_id, "view")
        if payload.expected_view_digest is not None and payload.expected_view_digest != resource.digest:
            raise ProjectError("stale_view", "읽은 저장된 보기가 변경되었습니다.", 412)
        view = View.model_validate(resource.raw)
        index.get(view.sheet_id, "sheet")
        schema = index.schemas[view.sheet_id]
        if payload.expected_schema_digest is not None and payload.expected_schema_digest != schema.digest:
            raise ProjectError("stale_digest", "읽은 시트 스키마가 변경되었습니다.", 412)
        saved = validated_view_query(view, schema.schema)
        query = SheetQueryInput.model_validate({
            **saved.model_dump(mode="json", exclude_unset=True),
            "expected_schema_digest": payload.expected_schema_digest,
            "limit": payload.limit,
            "cursor": payload.cursor,
        })
        result = _query_index(
            engine, index, view.sheet_id, query,
            cursor_context={"view_id": view_id, "view_digest": resource.digest},
            dependency_files={resource.path},
        )
        return ViewQueryResult(view_id=view_id, view_digest=resource.digest, view=view, query=result)
