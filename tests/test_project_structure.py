"""Project structure facts over real temporary Git projects (ADR 0108, T1~T8)."""

from __future__ import annotations

from typing import Any

import pytest

from gdp.contracts import json_digest, new_id
from gdp.project_structure import (
    ProjectStructure,
    StructureCoverage,
    StructureRelation,
    StructureResource,
    bounded_structure,
)
from test_asset_api import media_api as media_api
from test_asset_api import upload
from test_project_api import project_api as project_api
from test_reference_api import create_doc, originals, text_block, write_doc
from test_sheet_api import create_sheet
from test_view_api import create_view
from test_workspace_api import WorkspaceAPI, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration


def structure(api: WorkspaceAPI, query: str = "") -> dict[str, Any]:
    response = api.client.get(api.path("structure" + query), headers=api.headers())
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    assert response.headers["etag"] == '"' + json_digest(result) + '"'
    ProjectStructure.model_validate(result)
    return result


def relations(result: dict[str, Any]) -> set[tuple[str, str, str]]:
    return {(item["kind"], item["source_id"], item["target_id"]) for item in result["relations"]}


def test_t1_resources_and_folded_relations_keep_fixed_ids_and_skip_self_references(media_api: WorkspaceAPI) -> None:
    api = media_api
    shared_asset = upload(api)
    loose_asset = upload(api)
    sheet_id, columns, _ = create_sheet(api)  # its ref column points at its own rows (a self reference)
    view_id = create_view(api, sheet_id, columns)["view"]["id"]
    blocks = [text_block(api, "## 개요\n본문"),
              {"id": api.ids("blk")[0], "kind": "gd-sheet", "attrs": {"sheet": sheet_id}, "body": ""},
              {"id": api.ids("blk")[0], "kind": "gd-media", "attrs": {"asset": shared_asset}, "body": "첫 사용\n"}]
    first = create_doc(api, blocks, title="전투 시스템")
    second = create_doc(api, [
        {"id": api.ids("blk")[0], "kind": "gd-media", "attrs": {"asset": shared_asset}, "body": "다시 사용\n"},
        text_block(api, f"[전투](gd://doc/{first})"),
    ], title="보스 패턴")
    api.commit_all()
    before, head = originals(api), git(api.repo, "rev-parse", "HEAD")

    result = structure(api)

    kinds = {item["id"]: item["kind"] for item in result["resources"]}
    assert kinds == {first: "doc", second: "doc", sheet_id: "sheet", view_id: "view",
                     shared_asset: "asset", loose_asset: "asset"}
    view = next(item for item in result["resources"] if item["id"] == view_id)
    sheet = next(item for item in result["resources"] if item["id"] == sheet_id)
    assert view["sheet_id"] == sheet_id and view["status"] is None and view["module"] == sheet["module"]
    assert {("embed_sheet", first, sheet_id), ("embed_media", first, shared_asset), ("embed_media", second, shared_asset),
            ("link", second, first), ("view_of", view_id, sheet_id)} <= relations(result)
    assert all(item["source_id"] != item["target_id"] for item in result["relations"])
    assert loose_asset not in {item["target_id"] for item in result["relations"]}
    positions = {(item["kind"], item["source_id"]): item["position"] for item in result["relations"]}
    assert positions[("embed_sheet", first)] == 1 and positions[("embed_media", first)] == 2
    assert {item["target_state"] for item in result["relations"]} == {"current"}
    assert result["relations_state"] == "complete" and result["relations_issue"] is None
    assert result["coverage"] == {"partial": False, "total_resources": 6, "returned_resources": 6,
                                  "total_relations": len(result["relations"]),
                                  "returned_relations": len(result["relations"]), "omitted_reason": None}
    combat = next(item for item in result["modules"] if item["module"] == "combat")
    assert combat["counts"]["doc"] == 2
    assert str(api.repo) not in str(result)
    assert originals(api) == before and git(api.repo, "rev-parse", "HEAD") == head


def test_t2_module_filter_keeps_relations_that_touch_the_module(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    document_id = api.ids("doc")[0]
    response = api.post("documents", {"request_id": new_id("req"), "metadata": {
        "format_version": 1, "id": document_id, "title": "다른 모듈 문서", "module": "boss", "status": "draft",
        "summary": "", "tags": [], "aliases": [], "related_ids": [],
    }, "blocks": [{"id": api.ids("blk")[0], "kind": "gd-sheet", "attrs": {"sheet": sheet_id}, "body": ""}]})
    assert response.status_code == 200, response.text
    sheet_module = next(item["module"] for item in structure(api)["resources"] if item["id"] == sheet_id)
    assert sheet_module != "boss"

    filtered = structure(api, f"?module={sheet_module}")

    assert filtered["module"] == sheet_module
    assert {item["id"] for item in filtered["resources"]} == {sheet_id}
    assert ("embed_sheet", document_id, sheet_id) in relations(filtered)
    assert {item["module"] for item in filtered["modules"]} >= {"boss", sheet_module}
    only_embeds = structure(api, "?kind=embed_sheet&kind=embed_media")
    assert {item["kind"] for item in only_embeds["relations"]} == {"embed_sheet"}


def test_t3_missing_written_targets_keep_their_written_id(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id = api.ids("doc")[0]
    write_doc(api, document_id, "본문\n", related=["doc_gone_forever"])
    result = structure(api)
    [missing] = [item for item in result["relations"] if item["source_id"] == document_id]
    assert (missing["kind"], missing["target_id"], missing["target_state"]) == ("related", "doc_gone_forever", "missing")


def test_t4_unparsed_document_keeps_resources_and_reports_relations_unavailable(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    api.commit_all()
    bad = api.repo / "docs/combat/doc_broken.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"---\nformat_version: [\n---\n\xff")
    result = structure(api)
    assert sheet_id in {item["id"] for item in result["resources"]}
    assert result["relations_state"] == "unavailable" and result["relations"] == []
    assert result["relations_issue"]["code"] == "reference_source_invalid"
    assert result["coverage"]["total_relations"] == 0


@pytest.mark.parametrize("query", ["?module=", "?kind=link&kind=link&kind=link&kind=link&kind=link&kind=link&kind=link&kind=link",
                                   "?kind=unknown"])
def test_t5_invalid_queries_are_422(workspace_api: WorkspaceAPI, query: str) -> None:
    response = workspace_api.client.get(workspace_api.path("structure" + query), headers=workspace_api.headers())
    assert response.status_code == 422


def test_t6_local_reads_require_the_session_token_and_origin(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    create_doc(api, [text_block(api, "원문")])
    assert api.client.get(api.path("structure")).status_code == 401
    foreign = api.client.get(api.path("structure"), headers={**api.headers(), "Origin": "https://attacker.test"})
    assert foreign.status_code == 403


def _resource(number: int) -> StructureResource:
    return StructureResource(id=f"doc_{number:03d}", kind="doc", title="문서" * 40, module="combat", status="draft",
                             tags=[], digest="0" * 64)


def test_t8_bounded_structure_cuts_resources_in_order_and_keeps_only_visible_relations() -> None:
    resources = [_resource(number) for number in range(30)]
    links = [StructureRelation(kind="link", source_id=f"doc_{number:03d}", target_id=f"doc_{number + 1:03d}",
                               target_state="current", position=0, count=1) for number in range(29)]
    full = ProjectStructure(
        generation=1, manifest_digest="1" * 64, module=None, modules=[], resources=resources, relations=links,
        relations_state="complete", relations_issue=None,
        coverage=StructureCoverage(partial=False, total_resources=30, returned_resources=30,
                                   total_relations=29, returned_relations=29))
    assert bounded_structure(full, lambda value: True) is full

    limited = bounded_structure(full, lambda value: True if len(value.resources) <= 10 else "char_budget")
    checked = ProjectStructure.model_validate(limited.model_dump())
    assert [item.id for item in checked.resources] == [item.id for item in resources[:len(checked.resources)]]
    assert len(checked.resources) <= 10
    visible = {item.id for item in checked.resources}
    assert all(item.source_id in visible and item.target_id in visible for item in checked.relations)
    assert checked.coverage.partial and checked.coverage.omitted_reason == "char_budget"
    assert (checked.coverage.total_resources, checked.coverage.total_relations) == (30, 29)
