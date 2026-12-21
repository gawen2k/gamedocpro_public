"""Closed document-open projections within one recovered storage observation."""

from __future__ import annotations

import copy
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from gdp.contracts import json_digest
from gdp.project_config import ProjectError

if TYPE_CHECKING:
    from gdp.resource_index import ResourceIndex
    from gdp.storage import ReadObservation, WorkspaceStorage

_WHOLE_ERRORS = frozenset({
    "recovery_required", "reconciliation_required", "revision_conflict", "invalid_original",
    "invalid_file", "linked_path", "state_permissions", "storage_uninitialized",
    "restored_project_stopped", "readonly_operation",
})


def catalog_from_index(index: ResourceIndex, generation: int) -> dict[str, Any]:
    """The unchanged doc catalog projection, with fixed first-page filters."""
    selected = sorted((item for item in index.resources.values() if item.kind == "doc"),
                      key=lambda item: item.id)
    manifest = json_digest({
        "kind": "doc", "module": None, "status": None,
        "resources": [{"id": item.id, "path": item.path, "digest": item.digest}
                      for item in selected],
    })
    items = [{
        "id": item.id, "kind": item.kind, "path": item.path, "digest": item.digest,
        "title": item.raw["title"], "module": item.raw["module"], "status": item.raw["status"],
        "summary": item.raw.get("summary", item.raw.get("description", "")),
        "tags": item.raw.get("tags", []), "aliases": item.raw.get("aliases", []),
        "related_ids": item.raw.get("related_ids", []),
    } for item in selected[:100]]
    return copy.deepcopy({
        "items": items, "digest": manifest, "generation": generation, "total": len(selected),
        "offset": 0, "limit": 100, "diagnostics": list(index.diagnostics),
    })


def document_from_index(index: ResourceIndex, resource_id: str, generation: int) -> dict[str, Any]:
    index.get(resource_id, "doc")
    document = index.documents[resource_id]
    return {
        "metadata": copy.deepcopy(document.metadata), "source": document.source.decode("utf-8"),
        "blocks": [asdict(block) for block in document.blocks], "digest": document.digest,
        "diagnostics": list(document.diagnostics), "generation": generation,
    }


def _error(error: ProjectError) -> dict[str, Any]:
    return {"status": "error", "problem": {
        "code": error.code, "message": error.message, "status": error.status,
    }}


def build_document_open(storage: WorkspaceStorage, index: ResourceIndex,
                        observation: ReadObservation, resource_id: str) -> dict[str, Any]:
    generation = observation.generation
    try:
        catalog = {"status": "ok", "value": catalog_from_index(index, generation)}
    except ProjectError as error:
        if error.status in {401, 403} or error.code in _WHOLE_ERRORS:
            raise
        catalog = _error(error)
        document: dict[str, Any] = {"status": "not_requested", "reason": "catalog_failed"}
    else:
        try:
            document = {"status": "ok", "value": document_from_index(index, resource_id, generation)}
        except ProjectError as error:
            if error.code != "resource_missing" or error.status != 404:
                raise
            document = _error(error)
    try:
        git_status = {"status": "ok", "value": storage.observation_status(observation)}
    except ProjectError as error:
        if error.code not in {"git_failed", "git_unavailable"} or error.status != 503:
            raise
        git_status = _error(error)
    return {
        "format_version": 1, "document_id": resource_id, "generation": generation,
        "sections": {"catalog": catalog, "document": document, "git_status": git_status},
    }
