"""Media block layout attributes and the ``set_media_layout`` edit (ADR 0117)."""

from __future__ import annotations

from typing import Any

import pytest
from gdp.codec import parse_document
from gdp.contracts import new_id
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from test_asset_api import media_api as media_api
from test_asset_api import upload
from test_mutation import changes, git
from test_mutation import engine as engine
from test_workspace_api import WorkspaceAPI, document_input

FRONT = (b"---\nformat_version: 1\nid: doc_layout\ntitle: layout\nmodule: general\nstatus: draft\n"
         b"summary: s\ntags: []\naliases: []\nrelated_ids: []\n---\n\n")


def media(opening: bytes, newline: bytes = b"\n") -> bytes:
    return FRONT + opening + newline + b"context" + newline + b":::" + newline


@pytest.mark.parametrize("attrs", [
    b'align="left"', b'align="center"', b'align="right"', b'width="25%"', b'width="12.34%"', b'width="1%"', b'width="33%"',
    b'width="50%"', b'width="75%"', b'width="100%"', b'width="50%" align="right"',
])
def test_allowed_layout_values_parse_as_media(attrs: bytes) -> None:
    parsed = parse_document(media(b':::gd-media{#blk_m asset="asset_a" ' + attrs + b"}"))
    assert parsed.diagnostics == ()
    block = next(item for item in parsed.blocks if item.id == "blk_m")
    assert block.kind == "gd-media" and block.editable
    assert block.attrs["asset"] == "asset_a"


@pytest.mark.parametrize("attrs", [
    b'align="top"', b'width="101%"', b'width="0.99%"', b'width="43.125%"', b'width="320px"', b'width="50"', b'align=""', b'size="50%"',
])
def test_other_values_stay_raw_and_keep_their_bytes(attrs: bytes) -> None:
    source = media(b':::gd-media{#blk_m asset="asset_a" ' + attrs + b"}")
    parsed = parse_document(source)
    block = next(item for item in parsed.blocks if item.id == "blk_m")
    assert block.kind == "unsupported/raw" and not block.editable
    assert parsed.to_bytes() == source


def media_digest(engine: MutationEngine, block_id: str = "blk_reference") -> str:
    return str(next(item for item in engine.document("doc_example")["blocks"] if item["id"] == block_id)["digest"])


def layout(engine: MutationEngine, **values: Any) -> dict[str, Any]:
    return changes({"op": "set_media_layout", "resource_id": "doc_example", "block_id": "blk_reference",
                    "expected_digest": media_digest(engine), **values})


def opener(engine: MutationEngine) -> str:
    return next(line for line in engine.document("doc_example")["source"].splitlines() if line.startswith(":::gd-media"))


def test_layout_changes_only_the_opener_tokens(engine: MutationEngine) -> None:
    before = engine.document("doc_example")["source"]
    engine.apply(layout(engine, align="right", width="42.37%"), idempotency_key=new_id("req"))
    assert opener(engine) == ':::gd-media{#blk_reference asset="asset_reference" align="right" width="42.37%"}'
    after = engine.document("doc_example")["source"]
    assert after.replace(' align="right" width="42.37%"', "") == before
    block = next(item for item in engine.document("doc_example")["blocks"] if item["id"] == "blk_reference")
    assert block["attrs"] == {"asset": "asset_reference", "align": "right", "width": "42.37%"}

    engine.apply(layout(engine, width="50%"), idempotency_key=new_id("req"))
    assert opener(engine) == ':::gd-media{#blk_reference asset="asset_reference" align="right" width="50%"}'
    engine.apply(layout(engine, align=None), idempotency_key=new_id("req"))
    assert opener(engine) == ':::gd-media{#blk_reference asset="asset_reference" width="50%"}'
    engine.apply(layout(engine, width=None), idempotency_key=new_id("req"))
    assert engine.document("doc_example")["source"] == before


def test_crlf_documents_keep_their_newlines(engine: MutationEngine) -> None:
    path = engine.storage.repo / "docs/exploration/doc_example.md"
    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    git(engine.storage.repo, "-c", "core.autocrlf=false", "commit", "-qam", "CRLF original")
    engine = MutationEngine(engine.storage)
    before = path.read_bytes()
    engine.apply(layout(engine, align="left"), idempotency_key=new_id("req"))
    after = path.read_bytes()
    assert after == before.replace(b'asset="asset_reference"}', b'asset="asset_reference" align="left"}')
    assert b"\n" not in after.replace(b"\r\n", b"")


def test_same_layout_writes_no_bytes(engine: MutationEngine) -> None:
    engine.apply(layout(engine, align="right"), idempotency_key=new_id("req"))
    path = engine.storage.repo / "docs/exploration/doc_example.md"
    before = path.read_bytes()
    preview = engine.preview(layout(engine, align="right"))
    assert preview["changed_paths"] == []
    assert path.read_bytes() == before


def test_layout_and_asset_replacement_apply_together(engine: MutationEngine) -> None:
    digest = media_digest(engine)
    engine.apply(changes(
        {"op": "set_media_layout", "resource_id": "doc_example", "block_id": "blk_reference",
         "expected_digest": digest, "width": "25%"},
        {"op": "replace_media_reference", "asset_id": "asset_alternate",
         "target": {"resource_id": "doc_example", "block_id": "blk_reference", "kind": "block", "digest": digest}},
    ), idempotency_key=new_id("req"))
    assert opener(engine) == ':::gd-media{#blk_reference asset="asset_alternate" width="25%"}'


def test_stale_digest_and_wrong_targets_are_rejected(engine: MutationEngine) -> None:
    source = engine.document("doc_example")["source"]
    stale = layout(engine, align="left")
    stale["operations"][0]["expected_digest"] = "0" * 64
    with pytest.raises(ProjectError) as caught:
        engine.apply(stale, idempotency_key=new_id("req"))
    assert caught.value.status == 412
    text_block = next(item for item in engine.document("doc_example")["blocks"] if item["kind"] == "gd-block")
    with pytest.raises(ProjectError) as caught:
        engine.apply(changes({"op": "set_media_layout", "resource_id": "doc_example", "block_id": text_block["id"],
                              "expected_digest": text_block["digest"], "align": "left"}), idempotency_key=new_id("req"))
    assert caught.value.code == "target_type"
    with pytest.raises(ProjectError) as caught:
        engine.apply(layout(engine, align="top"), idempotency_key=new_id("req"))
    assert caught.value.status == 422
    with pytest.raises(ProjectError) as caught:
        engine.apply(layout(engine), idempotency_key=new_id("req"))
    assert caught.value.status == 422
    assert engine.document("doc_example")["source"] == source


def test_raw_media_block_is_read_only(engine: MutationEngine) -> None:
    path = engine.storage.repo / "docs/exploration/doc_example.md"
    path.write_bytes(path.read_bytes().replace(b'asset="asset_reference"}', b'asset="asset_reference" align="top"}'))
    engine = MutationEngine(engine.storage)
    block = next(item for item in engine.document("doc_example")["blocks"] if item["id"] == "blk_reference")
    assert block["kind"] == "unsupported/raw"
    with pytest.raises(ProjectError) as caught:
        engine.apply(changes({"op": "set_media_layout", "resource_id": "doc_example", "block_id": "blk_reference",
                              "expected_digest": block["digest"], "align": "left"}), idempotency_key=new_id("req"))
    assert caught.value.code == "readonly_block"


def test_new_media_blocks_accept_only_allowed_layout_values(media_api: WorkspaceAPI) -> None:
    api = media_api
    asset = upload(api)
    good = document_input(api)
    good["blocks"] = [{"id": api.ids("blk")[0], "kind": "gd-media",
                       "attrs": {"asset": asset, "align": "left", "width": "50%"}, "body": "맥락\n"}]
    response = api.post("documents", good)
    assert response.status_code == 200, response.text
    bad = document_input(api)
    bad["blocks"] = [{"id": api.ids("blk")[0], "kind": "gd-media",
                      "attrs": {"asset": asset, "width": "101%"}, "body": "맥락\n"}]
    response = api.post("documents", bad)
    assert response.status_code == 422 and response.json()["detail"]["code"] == "block_attributes"


def test_media_layout_endpoint_saves_without_committing(media_api: WorkspaceAPI) -> None:
    api = media_api
    asset = upload(api)
    created = document_input(api)
    block_id = api.ids("blk")[0]
    created["blocks"] = [{"id": block_id, "kind": "gd-media", "attrs": {"asset": asset}, "body": "맥락\n"}]
    document_id = created["metadata"]["id"]
    assert api.post("documents", created).status_code == 200
    api.commit_all()
    document = api.get(f"documents/{document_id}")
    block = next(item for item in document["blocks"] if item["id"] == block_id)
    path = api.path(f"documents/{document_id}/blocks/{block_id}/media-layout")
    response = api.client.patch(path, headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": block["digest"], "align": "right", "width": "42.37%"})
    assert response.status_code == 200, response.text
    saved = api.get(f"documents/{document_id}")
    assert saved["source"] == document["source"].replace(
        f'asset="{asset}"}}', f'asset="{asset}" align="right" width="42.37%"}}')
    assert api.get("git/status")["committed"] is False
    for payload in ({"width": "101%"}, {}):
        response = api.client.patch(path, headers=api.headers(), json={
            "request_id": new_id("req"), "expected_digest": block["digest"], **payload})
        assert response.status_code == 422, response.text
    stale = api.client.patch(path, headers=api.headers(), json={
        "request_id": new_id("req"), "expected_digest": block["digest"], "align": "left"})
    assert stale.status_code == 412, stale.text
    assert api.get(f"documents/{document_id}")["source"] == saved["source"]
