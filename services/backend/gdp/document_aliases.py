"""Resolve document aliases to fixed document IDs without replacing fixed-ID identity (ADR 0125)."""

from __future__ import annotations

from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex

MAX_ALIASES = 20


def _match_entry(index: ResourceIndex, document_id: str) -> dict[str, object]:
    raw = index.get(document_id, "doc").raw
    return {
        "document_id": document_id,
        "title": raw.get("title"),
        "module": raw.get("module"),
        "status": raw.get("status"),
        "aliases": list(raw.get("aliases", [])),
    }


def resolve_document_alias(index: ResourceIndex, alias: str) -> str:
    """Resolve one document alias to its fixed ``doc_...`` ID.

    Priority order:
    1. Exact match on a non-archived document.
    2. Case-insensitive match on a non-archived document.
    3. Exact match on an archived document.
    4. Case-insensitive match on an archived document.

    Raises 409 ``ambiguous_alias`` if multiple documents match at the highest matching tier,
    or 404 ``alias_missing`` if none match.
    """
    needle = alias.strip()
    if not needle:
        raise ProjectError("invalid_request", "별칭을 입력해 주세요.", 422)
    lowered = needle.casefold()
    tiers: list[list[str]] = [[], [], [], []]
    for document_id in sorted(index.documents):
        raw = index.get(document_id, "doc").raw
        aliases = [item for item in raw.get("aliases", []) if isinstance(item, str)]
        archived = raw.get("status") == "archived"
        offset = 2 if archived else 0
        if any(item.strip() == needle for item in aliases):
            tiers[offset].append(document_id)
        elif any(item.strip().casefold() == lowered for item in aliases):
            tiers[offset + 1].append(document_id)
    for matches in tiers:
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise ProjectError(
                "ambiguous_alias",
                f"별칭 '{needle}'을 쓰는 문서가 여러 개입니다. 고정 document_id로 지정해 주세요.",
                409,
                details={"alias": needle, "matches": [_match_entry(index, doc_id) for doc_id in matches[:20]]},
            )
    raise ProjectError(
        "alias_missing",
        f"별칭 '{needle}'에 해당하는 문서를 찾을 수 없습니다.",
        404,
        details={"alias": needle},
    )


def resolve_document_target(
    index: ResourceIndex,
    *,
    document_id: str | None,
    document_alias: str | None,
) -> str:
    """Resolve either an explicit fixed document ID or an alias against the current index."""
    if document_id is not None:
        if document_id not in index.documents:
            raise ProjectError(
                "source_missing",
                f"이 프로젝트에서 찾을 수 없는 문서 ID입니다: {document_id}",
                404,
                details={"document_id": document_id},
            )
        return document_id
    if document_alias is not None:
        return resolve_document_alias(index, document_alias)
    raise ProjectError("invalid_request", "document_id 또는 document_alias 중 하나를 입력해 주세요.", 422)
