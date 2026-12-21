"""Private raw authority shares real common planning, references and Git storage."""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from gdp.contracts import ChangeSet, canonical_json, new_id
from gdp.document_import_codec import materialize_new
from gdp.document_import_mutation import MAX_BASE64_CHARACTERS, doc_import_payload
from gdp.mutation import MutationEngine, _Plan
from gdp.project_config import ProjectError

from git_commit_helpers import commit_pending
from test_mutation import engine
from test_history_git import git

pytestmark = pytest.mark.integration


def envelope(raw: bytes, *, document_id="doc_example", path="docs/exploration/doc_example.md", expected=None, mode="replace", request_id=None):
    return {"format_version": 1, "request_id": request_id or new_id("req"), "mode": mode, "document_id": document_id,
        "path": path, "expected_digest": expected, "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw),
        "source_base64": base64.b64encode(raw).decode("ascii")}


def original(engine: MutationEngine):
    path = engine.storage.repo / "docs/exploration/doc_example.md"
    raw = path.read_bytes()
    return path, raw, hashlib.sha256(raw).hexdigest()


def files(path: Path):
    return {item.relative_to(path).as_posix(): item.read_bytes() for item in path.rglob("*") if item.is_file()}


def test_raw_replace_keeps_bom_mixed_newlines_html_and_eof_and_uses_common_final_validation(engine) -> None:
    path, before, digest = original(engine)
    raw = b"\xef\xbb\xbf" + before.rstrip(b"\n") + b'\r\n<div data-test="raw">preserve</div>\nEOF'
    payload = envelope(raw, expected=digest)
    final = _Plan._validate_final
    with patch.object(_Plan, "_validate_final", autospec=True, side_effect=final) as validated:
        preview = engine.preview_document_import(payload)
        assert preview["files"] == {path.relative_to(engine.storage.repo).as_posix(): raw}
        assert path.read_bytes() == before
        receipt = engine.apply_document_import(payload, idempotency_key="raw-replace")
        assert validated.call_count == 2
    assert path.read_bytes() == raw and receipt["saved"] and not receipt["committed"]
    commit_pending(engine.storage)
    assert git(engine.storage.repo, "show", "HEAD:" + payload["path"]) == raw
    # The cache is kept as the predecessor; the next read rebuilds incrementally.
    rebuilt = engine._index()
    assert rebuilt.build_mode != "full" and rebuilt.files[payload["path"]] == raw


def test_new_raw_document_uses_server_issued_id_and_preserves_body_without_public_raw_operation(engine) -> None:
    document_id = engine.issue_ids(["doc"])[0]
    body = b"\xef\xbb\xbf# plain\r\n<script>opaque</script>\nno final newline"
    raw = materialize_new(body, document_id=document_id, title="새 원문", module="imported", status="draft")
    path = f"docs/imported/{document_id}.md"
    payload = envelope(raw, document_id=document_id, path=path, mode="new")
    preview = engine.preview_document_import(payload)
    assert preview["files"] == {path: raw} and not (engine.storage.repo / path).exists()
    result = engine.apply_document_import(payload, idempotency_key="new-raw")
    assert result["resource_ids"] == [document_id] and (engine.storage.repo / path).read_bytes() == raw
    assert raw.endswith(body[3:])
    with pytest.raises(ValidationError):
        ChangeSet.model_validate({"format_version": 1, "change_set_id": new_id("changeset"), "request_id": new_id("req"), "summary": "raw forbidden",
            "read_set": [], "warnings": [], "operations": [{"op": "import_document_raw", **payload}]})


@pytest.mark.parametrize("fault", ["unknown", "length", "sha", "padding", "alphabet", "bits", "size_bool", "version_bool", "utf8"])
def test_closed_raw_envelope_rejects_noncanonical_or_tampered_bytes_before_storage(engine, fault) -> None:
    _, raw, digest = original(engine)
    payload = envelope(raw, expected=digest)
    if fault == "unknown": payload["caller_path"] = "/private"
    elif fault == "length": payload["size_bytes"] += 1
    elif fault == "sha": payload["sha256"] = "0" * 64
    elif fault == "padding": payload["source_base64"] += "="
    elif fault == "alphabet": payload["source_base64"] = " " + payload["source_base64"][1:]
    elif fault == "bits": payload.update(source_base64="Zh==", size_bytes=1, sha256=hashlib.sha256(b"f").hexdigest())
    elif fault == "size_bool": payload["size_bytes"] = True
    elif fault == "version_bool": payload["format_version"] = True
    else: payload = envelope(b"\xff", expected=digest)
    before = files(engine.storage.repo)
    with pytest.raises(ProjectError):
        engine.apply_document_import(payload, idempotency_key="invalid-" + fault)
    assert files(engine.storage.repo) == before


@pytest.mark.parametrize("fault", ["id", "module", "path", "delete_block", "new_block", "other_owner", "status"])
def test_replace_protects_current_identity_path_module_block_set_ownership_and_status(engine, fault) -> None:
    _, raw, digest = original(engine)
    if fault == "id": raw = raw.replace(b"doc_example", b"doc_stolen", 1)
    elif fault == "module": raw = raw.replace(b"module: exploration", b"module: imported", 1)
    elif fault == "path": pass
    elif fault == "delete_block": raw = raw.replace(b"#blk_overview", b"#blk_removed", 1)
    elif fault == "new_block": raw += b"\n:::gd-block{#blk_unissued}\nnew\n:::\n"
    elif fault == "other_owner": raw = raw.replace(b"#blk_overview", b"#blk_secondary", 1)
    else:
        # ADR 0114: a draft may be approved directly, but an approved document returns only through review.
        approved = raw.replace(b"status: draft", b"status: approved", 1)
        engine.apply_document_import(envelope(approved, expected=digest), idempotency_key="approve-first")
        digest = hashlib.sha256(approved).hexdigest()
    payload = envelope(raw, expected=digest, path="docs/elsewhere.md" if fault == "path" else "docs/exploration/doc_example.md")
    before = files(engine.storage.repo)
    with pytest.raises(ProjectError) as error:
        engine.apply_document_import(payload, idempotency_key="identity-" + fault)
    if fault == "status": assert error.value.code == "status_transition"
    assert files(engine.storage.repo) == before


def test_new_document_requires_issued_id_and_path_absence(engine) -> None:
    raw = materialize_new(b"body", document_id="doc_unissued", title="새 원문", module="imported", status="draft")
    with pytest.raises(ProjectError) as failure:
        engine.apply_document_import(envelope(raw, document_id="doc_unissued", path="docs/imported/doc_unissued.md", mode="new"), idempotency_key="unissued")
    assert failure.value.code == "unissued_id"
    document_id = engine.issue_ids(["doc"])[0]
    raw = raw.replace(b"doc_unissued", document_id.encode())
    path = engine.storage.repo / "docs/imported" / (document_id + ".md")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"invalid raw file still owns its path")
    with pytest.raises(ProjectError):
        engine.apply_document_import(envelope(raw, document_id=document_id, path=path.relative_to(engine.storage.repo).as_posix(), mode="new"), idempotency_key="existing-path")
    assert path.read_bytes() == b"invalid raw file still owns its path"


def test_changed_recognized_reference_uses_common_validator_and_required_originals(engine) -> None:
    _, raw, digest = original(engine)
    changed = raw.replace(b"asset_reference", b"asset_alternate")
    preview = engine.preview_document_import(envelope(changed, expected=digest))
    assert "assets/meta/asset_alternate.json" in preview["required_files"]
    assert any(path.startswith("assets/blobs/") for path in preview["required_files"])
    invalid = raw.replace(b"asset_reference", b"asset_missing")
    with pytest.raises(ProjectError):
        engine.apply_document_import(envelope(invalid, expected=digest), idempotency_key="unknown-ref")


def test_apply_final_authority_does_not_recheck_its_own_old_source_after_publication(engine) -> None:
    path, raw, digest = original(engine)
    changed = raw + b"\nopaque addition"
    old_checks = []
    current_checks = []
    def publication():
        old_checks.append(1)
        assert path.read_bytes() == raw
    result = engine.apply_document_import(envelope(changed, expected=digest), idempotency_key="publication",
        authorize=publication, publish_authorize=lambda: current_checks.append(1))
    assert result["saved"] and path.read_bytes() == changed and old_checks and current_checks


def test_same_raw_request_replays_and_public_apply_cannot_share_private_replay_authority(engine) -> None:
    _, raw, digest = original(engine)
    payload = envelope(raw + b"\nnew raw bytes", expected=digest)
    normalized, fingerprint = doc_import_payload(payload)
    assert fingerprint != hashlib.sha256(canonical_json(normalized)).hexdigest()
    result = engine.apply_document_import(payload, idempotency_key="same-private")
    before = files(engine.storage.repo)
    assert engine.apply_document_import(payload, idempotency_key="same-private") == result
    with pytest.raises(ProjectError):
        engine.apply(payload, idempotency_key="same-private")
    assert files(engine.storage.repo) == before


def test_exact_eight_mib_canonical_base64_is_accepted_and_larger_source_is_not(engine) -> None:
    path, raw, digest = original(engine)
    raw = raw + b"x" * (8388608 - len(raw))
    payload = envelope(raw, expected=digest)
    assert len(payload["source_base64"]) == MAX_BASE64_CHARACTERS == 11184812
    assert engine.preview_document_import(payload)["files"] == {path.relative_to(engine.storage.repo).as_posix(): raw}
    result = engine.apply_document_import(payload, idempotency_key="exact-eight-mib")
    assert result["saved"] and path.read_bytes() == raw
    with pytest.raises(ProjectError):
        doc_import_payload(envelope(raw + b"x", expected=digest))


def test_same_long_legacy_module_can_be_replaced_at_its_current_path(engine) -> None:
    path, raw, _ = original(engine)
    raw = raw.replace(b"module: exploration", b"module: " + b"legacy-module-" * 20)
    path.write_bytes(raw)
    payload = envelope(raw + b"\nnew body", expected=hashlib.sha256(raw).hexdigest())
    assert engine.preview_document_import(payload)["files"][payload["path"]] == raw + b"\nnew body"


def test_raw_preview_rejects_foreign_repo_or_state_originals(engine, tmp_path) -> None:
    from gdp.resource_index import ResourceIndex
    from gdp.storage import WorkspaceStorage
    _, raw, digest = original(engine)
    import shutil
    shutil.copytree(engine.storage.repo, tmp_path / "foreign")
    for storage in [WorkspaceStorage(tmp_path / "foreign", tmp_path / "foreign-state"),
                    WorkspaceStorage(engine.storage.repo, tmp_path / "different-state")]:
        index = ResourceIndex(storage)
        with pytest.raises(ProjectError) as failure:
            engine.preview_document_import(envelope(raw, expected=digest), originals=index)
        assert failure.value.code == "document_import_foreign_context"
