"""Current raw redirect proofs and explicit invalid-chain failures."""

from __future__ import annotations

import hashlib

import pytest
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.reference_resolver import resolve_reference
from gdp.search_contracts import DocumentRedirectHop, ResolveResult, SearchReference
from gdp.sheet_codec import pretty_json
from pydantic import ValidationError

from test_mutation import changes
from test_mutation import engine as engine

pytestmark = pytest.mark.integration


def document_reference(engine: MutationEngine) -> SearchReference:
    return SearchReference(target_kind="doc", resource_id="doc_example", digest_scope="resource", observed_digest=engine.resource("doc_example")["digest"])


def redirect(engine: MutationEngine, source_id: str, target_id: str, *, archive: bool = True) -> bytes:
    resource = engine.resource(source_id)
    if archive:
        path = engine.storage.repo / resource["path"]
        path.write_bytes(path.read_bytes().replace(b"status: draft", b"status: archived"))
    path = engine.storage.repo / f"redirects/{source_id}.json"
    path.parent.mkdir(exist_ok=True)
    raw = pretty_json({"format_version": 1, "id": source_id, "redirect_id": target_id})
    path.write_bytes(raw)
    return raw


def header_end(source: bytes) -> int:
    """The byte offset after the original front-matter closing line."""
    lines = source.splitlines(keepends=True)
    position = len(lines[0])
    for line in lines[1:]:
        position += len(line)
        if line.strip() == b"---":
            return position
    raise AssertionError("front matter end")


def third_document(engine: MutationEngine, resource_id: str = "doc_third") -> None:
    source = engine.document("doc_secondary")["source"].encode()
    raw = source[:header_end(source)].replace(b"doc_secondary", resource_id.encode())
    (engine.storage.repo / f"docs/{resource_id}.md").write_bytes(raw + "현재 도착 문서\n".encode())


def test_two_hop_redirect_preserves_original_observation_and_proves_each_current_raw_file(engine: MutationEngine) -> None:
    observed = document_reference(engine)
    third_document(engine)
    first = redirect(engine, "doc_example", "doc_secondary")
    second = redirect(engine, "doc_secondary", "doc_third")
    resolved = resolve_reference(engine, "proj_fixture", observed)
    assert resolved.href == "/p/proj_fixture/docs/doc_third"
    assert resolved.target.resource_id == "doc_third" and resolved.observed_digest == observed.observed_digest
    assert resolved.moved and resolved.stale and not resolved.archived
    assert [hop.redirect_digest for hop in resolved.document_redirects] == [hashlib.sha256(first).hexdigest(), hashlib.sha256(second).hexdigest()]
    for hop in resolved.document_redirects:
        assert hop.source_digest == engine.resource(hop.source_id)["digest"] and hop.source_status == "archived"


def test_redirect_only_external_edit_invalidates_current_index_and_never_reuses_old_target(engine: MutationEngine) -> None:
    reference = document_reference(engine)
    third_document(engine)
    redirect(engine, "doc_example", "doc_secondary")
    first = resolve_reference(engine, "proj_fixture", reference)
    cached = engine._cached_index
    assert cached is not None and cached.is_current()
    raw = redirect(engine, "doc_example", "doc_third", archive=False)
    assert not cached.is_current()
    current = resolve_reference(engine, "proj_fixture", reference)
    assert first.target.resource_id == "doc_secondary" and current.target.resource_id == "doc_third"
    assert current.document_redirects[0].redirect_digest == hashlib.sha256(raw).hexdigest()
    (engine.storage.repo / "redirects/doc_example.json").unlink()
    assert resolve_reference(engine, "proj_fixture", reference).target.resource_id == "doc_example"


@pytest.mark.parametrize("target_id,archive,expected", [("doc_secondary", False, "redirect_source_active"), ("doc_missing", True, "resource_missing"), ("sheet_monsters", True, "target_type"), ("doc_example", True, "redirect_cycle")])
def test_invalid_redirects_never_return_a_guessed_current_link(engine: MutationEngine, target_id: str, archive: bool, expected: str) -> None:
    reference = document_reference(engine)
    redirect(engine, "doc_example", target_id, archive=archive)
    with pytest.raises(ProjectError) as rejected:
        resolve_reference(engine, "proj_fixture", reference)
    assert rejected.value.code == expected


def test_cycle_and_archived_terminal_target_are_explicit_failures(engine: MutationEngine) -> None:
    reference = document_reference(engine)
    redirect(engine, "doc_example", "doc_secondary")
    secondary = engine.storage.repo / "docs/exploration/doc_secondary.md"
    secondary.write_bytes(secondary.read_bytes().replace(b"status: draft", b"status: archived"))
    with pytest.raises(ProjectError) as archived:
        resolve_reference(engine, "proj_fixture", reference)
    assert archived.value.code == "redirect_target_archived"
    redirect(engine, "doc_secondary", "doc_example", archive=False)
    with pytest.raises(ProjectError) as cyclic:
        resolve_reference(engine, "proj_fixture", reference)
    assert cyclic.value.code == "redirect_cycle"


@pytest.mark.parametrize("raw,path", [(b'{"format_version":1,"id":"doc_example","redirect_id":"doc_secondary","extra":"no"}', "doc_example.json"), (b'{"format_version":1,"id":"doc_example","id":"doc_example","redirect_id":"doc_secondary"}', "doc_example.json"), (b'{"format_version":1,"id":"doc_example","redirect_id":"doc_secondary"}', "other.json")])
def test_redirect_record_is_closed_and_bound_to_its_actual_filename(engine: MutationEngine, raw: bytes, path: str) -> None:
    reference = document_reference(engine)
    directory = engine.storage.repo / "redirects"
    directory.mkdir()
    (directory / path).write_bytes(raw)
    with pytest.raises(ProjectError) as invalid:
        resolve_reference(engine, "proj_fixture", reference)
    assert invalid.value.code == "invalid_redirect"


def test_redirect_hop_and_result_contract_reject_disconnected_cyclic_or_non_doc_proof(engine: MutationEngine) -> None:
    reference = document_reference(engine)
    redirect(engine, "doc_example", "doc_secondary")
    raw = resolve_reference(engine, "proj_fixture", reference).model_dump(mode="json")
    for changed in (
        {**raw, "moved": False},
        {**raw, "archived": True},
        {**raw, "document_redirects": [{**raw["document_redirects"][0], "target_id": "doc_elsewhere"}]},
        {**raw, "document_redirects": [raw["document_redirects"][0], raw["document_redirects"][0]]},
    ):
        with pytest.raises(ValidationError):
            ResolveResult.model_validate(changed)
    with pytest.raises(ValidationError):
        DocumentRedirectHop.model_validate({**raw["document_redirects"][0], "target_id": "doc_example"})


def test_archive_with_explicit_redirect_uses_the_same_verified_document_resolver(engine: MutationEngine) -> None:
    reference = document_reference(engine)
    engine.apply(changes({"op": "archive_resource", "resource_id": "doc_example", "redirect_id": "doc_secondary", "expected_digest": reference.observed_digest}), idempotency_key="explicit-archive-redirect-0001")
    resolved = resolve_reference(engine, "proj_fixture", reference)
    assert resolved.moved and resolved.target.resource_id == "doc_secondary" and len(resolved.document_redirects) == 1


def test_redirect_depth_is_bounded_without_guessing_an_intermediate_destination(engine: MutationEngine) -> None:
    reference = document_reference(engine)
    template = engine.document("doc_secondary")["source"].encode()
    template = template[:header_end(template)]
    source = engine.storage.repo / "docs/exploration/doc_example.md"
    source.write_bytes(source.read_bytes().replace(b"status: draft", b"status: archived"))
    directory = engine.storage.repo / "redirects"
    directory.mkdir()
    names = ["doc_example", *[f"doc_chain_{index}" for index in range(1, 34)]]
    for index, resource_id in enumerate(names[1:], 1):
        raw = template.replace(b"doc_secondary", resource_id.encode())
        if index != 33:
            raw = raw.replace(b"status: draft", b"status: archived")
        (engine.storage.repo / f"docs/{resource_id}.md").write_bytes(raw)
    for first, second in zip(names, names[1:], strict=False):
        (directory / f"{first}.json").write_bytes(pretty_json({"format_version": 1, "id": first, "redirect_id": second}))
    with pytest.raises(ProjectError) as too_long:
        resolve_reference(engine, "proj_fixture", reference)
    assert too_long.value.code == "redirect_depth"
    # Exactly 32 independently verified links are allowed, ending in a current doc.
    terminal = engine.storage.repo / "docs/doc_chain_32.md"
    terminal.write_bytes(terminal.read_bytes().replace(b"status: archived", b"status: draft"))
    (directory / "doc_chain_32.json").unlink()
    resolved = resolve_reference(engine, "proj_fixture", reference)
    assert len(resolved.document_redirects) == 32 and resolved.target.resource_id == "doc_chain_32"
