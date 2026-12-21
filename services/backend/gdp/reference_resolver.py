"""Resolve fixed logical references against one project snapshot."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from urllib.parse import urlencode

from gdp.contracts import View
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.search_contracts import DocumentRedirectHop, ResolveResult, SearchReference


def document_path(value: str) -> bool:
    """Accept actual docs locations, including root, renamed and Unicode files.

    Merge redirects written before ADR 0111 removed document merges still resolve through it."""
    path = PurePosixPath(value)
    parts = value.split("/")
    return (
        1 <= len(value) <= 256 and not path.is_absolute() and len(parts) >= 2
        and parts[0] == "docs" and path.suffix == ".md"
        and all(part and not part.startswith(".") for part in parts)
        and "\\" not in value and not any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value)
    )


def canonical_href(project_id: str, target: SearchReference) -> str:
    """Use only validated fixed IDs and literal application route names."""
    if re.fullmatch(r"[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*", project_id) is None:
        raise ProjectError("reference_context", "링크의 프로젝트를 확인해 주세요.")
    section = {"doc": "docs", "block": "docs", "sheet": "sheets", "row": "sheets",
               "cell": "sheets", "asset": "assets", "view": "views"}[target.target_kind]
    parameters: dict[str, str] = {}
    if target.block_id is not None:
        parameters["block"] = target.block_id
    if target.row_id is not None:
        parameters["row"] = target.row_id
    if target.column_id is not None:
        parameters["col"] = target.column_id
    href = f"/p/{project_id}/{section}/{target.resource_id}"
    return f"{href}?{urlencode(parameters)}" if parameters else href


def _resolve_index(
    index: ResourceIndex, project_id: str,
    reference: SearchReference, generation: int,
) -> ResolveResult:
    target_id = reference.resource_id
    kind = reference.target_kind
    moved = False
    document_redirects: list[DocumentRedirectHop] = []
    if kind == "block":
        assert reference.block_id is not None
        entry = index.blocks.get(reference.block_id)
        if entry is None:
            raise ProjectError("resource_missing", "현재 프로젝트에서 참조 블록을 찾을 수 없습니다.", 404)
        target_id, block = entry
        resource = index.get(target_id, "doc")
        current_digest = block.digest
        moved = target_id != reference.resource_id
        label = f"{resource.raw.get('title', target_id)} · {reference.block_id}"
        archived = resource.raw.get("status") == "archived"
    elif kind in {"sheet", "row", "cell"}:
        resource = index.get(target_id, "sheet")
        schema = index.schemas[target_id]
        label = schema.schema.title
        archived = schema.schema.status == "archived"
        current_digest = schema.digest
        if kind in {"row", "cell"}:
            assert reference.row_id is not None
            record = index.rows[target_id].get(reference.row_id)
            if record is None:
                raise ProjectError("resource_missing", "현재 시트에서 참조 행을 찾을 수 없습니다.", 404)
            current_digest = record.digest
            archived = archived or record.row.status == "archived"
            label += f" · {reference.row_id}"
            if kind == "cell":
                assert reference.column_id is not None
                column = next((column for column in schema.schema.columns if column.id == reference.column_id), None)
                if column is None:
                    raise ProjectError("reference_column", "참조 열이 현재 시트에 속하지 않습니다.", 422)
                label += f" · {column.label}"
    elif kind == "view":
        resource = index.get(target_id, "view")
        view = View.model_validate(resource.raw)
        index.get(view.sheet_id, "sheet")
        from gdp.view_query import validated_view_query

        validated_view_query(view, index.schemas[view.sheet_id].schema)
        current_digest = resource.digest
        label = view.title
        archived = index.schemas[view.sheet_id].schema.status == "archived"
    elif kind == "doc":
        visited: set[str] = set()
        while target_id in index.redirects:
            if target_id in visited:
                raise ProjectError("redirect_cycle", "이전 문서 연결에 순환이 있습니다.", 409)
            if len(document_redirects) >= 32:
                raise ProjectError("redirect_depth", "이전 문서 연결이 32단계를 넘습니다.", 409)
            visited.add(target_id)
            source = index.get(target_id, "doc")
            if source.raw.get("status") != "archived":
                raise ProjectError("redirect_source_active", "현재 문서는 이전 문서 연결로 넘길 수 없습니다.", 409)
            if not document_path(source.path):
                raise ProjectError("invalid_redirect", "이전 문서 원본 위치가 올바르지 않습니다.", 409)
            redirect = index.redirects[target_id]
            destination = str(redirect.raw["redirect_id"])
            if destination in visited:
                raise ProjectError("redirect_cycle", "이전 문서 연결에 순환이 있습니다.", 409)
            index.get(destination, "doc")
            document_redirects.append(DocumentRedirectHop(
                source_id=target_id, target_id=destination, source_digest=source.digest,
                redirect_digest=redirect.digest, source_status="archived",
            ))
            target_id = destination
        if target_id in visited:
            raise ProjectError("redirect_cycle", "이전 문서 연결에 순환이 있습니다.", 409)
        resource = index.get(target_id, "doc")
        if document_redirects and (not document_path(resource.path) or resource.raw.get("status") == "archived"):
            raise ProjectError("redirect_target_archived", "이전 문서 연결의 현재 목적 문서를 확인해 주세요.", 409)
        current_digest = resource.digest
        label = str(resource.raw.get("title", target_id))
        archived = resource.raw.get("status") == "archived"
        moved = bool(document_redirects)
    else:
        resource = index.get(target_id, kind)
        current_digest = resource.digest
        label = str(resource.raw.get("title", target_id))
        archived = resource.raw.get("status") == "archived"
    stale = reference.observed_digest is not None and reference.observed_digest != current_digest
    target = SearchReference.model_validate({
        **reference.model_dump(mode="json"), "resource_id": target_id, "observed_digest": current_digest,
    })
    return ResolveResult(
        target=target, href=canonical_href(project_id, target), label=label,
        current_digest=current_digest, observed_digest=reference.observed_digest, digest_scope=reference.digest_scope,
        status="moved" if moved else "stale" if stale else "current", stale=stale, moved=moved,
        archived=archived, generation=generation,
        document_redirects=document_redirects,
    )


def resolve_reference(
    engine: MutationEngine, project_id: str, reference: SearchReference,
) -> ResolveResult:
    with engine.storage.read_batch():
        index = engine._index()
        result = _resolve_index(index, project_id, reference, engine._generation())
        if not index.is_current():
            raise ProjectError("stale_reference", "링크를 확인하는 동안 원본이 변경되었습니다. 다시 확인해 주세요.", 412)
        return result
