"""Fixed-reference contracts and current locations over isolated originals."""

from __future__ import annotations

from typing import Any

import pytest
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.reference_resolver import canonical_href, resolve_reference
from gdp.search_contracts import SearchHit, SearchInput, SearchReference
from pydantic import ValidationError

from test_mutation import changes
from test_mutation import engine as engine
from test_mutation import operation

pytestmark = pytest.mark.integration


def target(engine: MutationEngine, kind: str) -> SearchReference:
    resource_id = {"doc": "doc_example", "block": "doc_example", "sheet": "sheet_monsters",
                   "row": "sheet_monsters", "cell": "sheet_monsters", "asset": "asset_reference", "view": "view_monsters"}[kind]
    extra: dict[str, Any] = {}
    scope = {"doc": "resource", "block": "block", "sheet": "schema", "row": "row", "cell": "row",
             "asset": "resource", "view": "resource"}[kind]
    digest = engine.resource(resource_id)["digest"]
    if kind == "block":
        extra["block_id"] = "blk_overview"
        digest = engine.resource("blk_overview")["digest"]
    if kind in {"row", "cell"}:
        row = engine.rows(resource_id)["rows"][0]
        extra["row_id"] = row["row"]["row_id"]
        digest = row["digest"]
    if kind == "cell":
        extra["column_id"] = "col_name"
    return SearchReference.model_validate({"target_kind": kind, "resource_id": resource_id,
                                           "digest_scope": scope, "observed_digest": digest, **extra})


@pytest.mark.parametrize("kind", ["doc", "block", "sheet", "row", "cell", "asset", "view"])
def test_existing_targets_resolve_to_canonical_current_project_storage_links(engine: MutationEngine, kind: str) -> None:
    reference = target(engine, kind)
    result = resolve_reference(engine, "proj_fixture", reference)
    assert result.status == "current" and not result.stale and not result.moved
    assert result.current_digest == reference.observed_digest and result.target == reference
    assert result.href == canonical_href("proj_fixture", reference)
    assert result.href.startswith("/p/proj_fixture/")
    assert result.observed_digest == reference.observed_digest and result.digest_scope == reference.digest_scope


def test_block_moves_keep_id_and_observation_while_resolving_current_owner(engine: MutationEngine) -> None:
    reference = target(engine, "block")
    payload = changes({"op": "move_blocks", "source_id": "doc_example", "target_id": "doc_secondary",
                       "block_ids": ["blk_overview"], "after_block_id": "blk_secondary"}, read_set=[
        {"resource_id": resource_id, "kind": "resource", "digest": engine.resource(resource_id)["digest"]}
        for resource_id in ("doc_example", "doc_secondary")
    ])
    engine.apply(payload, idempotency_key="resolver-move")
    moved = resolve_reference(engine, "proj_fixture", reference)
    assert moved.status == "moved" and moved.moved and not moved.stale
    assert moved.target.resource_id == "doc_secondary" and moved.target.block_id == reference.block_id
    assert moved.current_digest == reference.observed_digest
    assert moved.href == "/p/proj_fixture/docs/doc_secondary?block=blk_overview"
    block = engine.resource("blk_overview")
    engine.apply(changes({"op": "replace_block", "resource_id": "doc_secondary", "block_id": "blk_overview",
                          "expected_digest": block["digest"], "body": "이동 뒤 새 기획 원문\n"}), idempotency_key="resolver-move-edit")
    changed = resolve_reference(engine, "proj_fixture", reference)
    assert changed.moved and changed.stale and changed.status == "moved"
    assert changed.observed_digest == reference.observed_digest and changed.target.observed_digest == changed.current_digest


def test_block_digest_does_not_claim_document_metadata_digest(engine: MutationEngine) -> None:
    reference = target(engine, "block")
    engine.apply(changes({"op": "patch_metadata", "resource_id": "doc_example",
                          "expected_digest": engine.resource("doc_example")["digest"], "patch": {"title": "제목만 변경"}}),
                 idempotency_key="resolver-title")
    result = resolve_reference(engine, "proj_fixture", reference)
    assert result.status == "current" and result.current_digest == reference.observed_digest
    assert "제목만 변경" in result.label
    engine.apply(changes({"op": "replace_block", "resource_id": "doc_example", "block_id": "blk_overview",
                          "expected_digest": reference.observed_digest, "body": "실제 본문 변경\n"}), idempotency_key="resolver-body")
    stale = resolve_reference(engine, "proj_fixture", reference)
    assert stale.status == "stale" and stale.stale and not stale.moved


def test_rows_and_columns_must_belong_to_declared_sheet(engine: MutationEngine) -> None:
    reference = target(engine, "cell")
    created = engine.apply(operation(engine, "create_sheet"), idempotency_key="resolver-other-sheet")
    other_sheet = created["id_map"]["tmp:sheet"]
    wrong_row = SearchReference.model_validate({**reference.model_dump(mode="json"), "resource_id": other_sheet})
    with pytest.raises(ProjectError) as missing:
        resolve_reference(engine, "proj_fixture", wrong_row)
    assert missing.value.status == 404
    wrong_column = SearchReference.model_validate({**reference.model_dump(mode="json"), "column_id": created["id_map"]["tmp:column"]})
    with pytest.raises(ProjectError) as mismatched:
        resolve_reference(engine, "proj_fixture", wrong_column)
    assert mismatched.value.status == 422


def test_archived_sheet_keeps_fixed_row_and_view_references_with_explicit_state(engine: MutationEngine) -> None:
    row_reference = target(engine, "row")
    view_reference = target(engine, "view")
    engine.apply(changes({"op": "archive_resource", "resource_id": "sheet_monsters", "redirect_id": None,
                          "expected_digest": engine.resource("sheet_monsters")["digest"]}), idempotency_key="resolver-archive")
    assert resolve_reference(engine, "proj_fixture", row_reference).archived
    assert resolve_reference(engine, "proj_fixture", view_reference).archived


@pytest.mark.parametrize("damage", [
    {"target_kind": "row", "resource_id": "sheet_monsters", "digest_scope": "row"},
    {"target_kind": "cell", "resource_id": "sheet_monsters", "digest_scope": "row", "column_id": "col_hp"},
    {"target_kind": "block", "resource_id": "doc_example", "digest_scope": "resource", "block_id": "blk_overview"},
    {"target_kind": "doc", "resource_id": "sheet_monsters", "digest_scope": "resource"},
    {"target_kind": "doc", "resource_id": "doc_example", "digest_scope": "resource", "href": "https://attacker.test"},
    {"target_kind": "asset", "resource_id": "asset_../../outside", "digest_scope": "resource"},
])
def test_reference_contract_rejects_mixed_scope_path_and_caller_url(damage: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SearchReference.model_validate(damage)


def test_unknown_targets_return_404_and_external_race_never_returns_stale_current_link(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.reference_resolver as module

    missing = SearchReference(target_kind="doc", resource_id="doc_not_in_this_project", digest_scope="resource")
    with pytest.raises(ProjectError) as absent:
        resolve_reference(engine, "proj_fixture", missing)
    assert absent.value.status == 404
    reference = target(engine, "doc")
    original = module.canonical_href

    def changed(project_id: str, reference: SearchReference) -> str:
        href = original(project_id, reference)
        path = engine.storage.repo / "docs/exploration/doc_example.md"
        path.write_bytes(path.read_bytes() + b"\n")
        return href

    monkeypatch.setattr(module, "canonical_href", changed)
    with pytest.raises(ProjectError) as race:
        resolve_reference(engine, "proj_fixture", reference)
    assert race.value.status == 412


def test_search_hit_derives_fixed_location_and_rejects_contradicting_fields(engine: MutationEngine) -> None:
    reference = target(engine, "cell")
    value = {"kind": "cell", "resource_id": reference.resource_id, "title": "셀 근거", "module": "combat",
             "status": "draft", "group": "current", "matched_field": "value", "snippet": "001",
             "observed_digest": reference.observed_digest, "digest_scope": reference.digest_scope, "reference": reference}
    hit = SearchHit.model_validate(value)
    assert hit.sheet_id == reference.resource_id and hit.row_id == reference.row_id and hit.column_id == reference.column_id
    assert hit.block_id is None
    for field, changed in [("sheet_id", "sheet_other"), ("row_id", None), ("column_id", "col_other"), ("block_id", "blk_other")]:
        with pytest.raises(ValidationError):
            SearchHit.model_validate({**value, field: changed})


@pytest.mark.parametrize("payload", [{"query": " "}, {"query": "x" * 257}, {"query": "\x00"},
                                      {"query": "강화", "limit": 0}, {"query": "강화", "limit": 101},
                                      {"query": "강화", "limit": True}, {"query": "강화", "kinds": ["doc", "doc"]},
                                      {"query": "강화", "sql": "SELECT * FROM secret"}])
def test_search_input_is_bounded_text_without_executable_fields(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SearchInput.model_validate(payload)


def test_search_input_normalizes_hangul_case_and_whitespace() -> None:
    assert SearchInput(query="  강화\tENCHANT  ").query == "강화 enchant"
