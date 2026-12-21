"""Whole-project recovery over real originals, Git/LFS, private proof and cache."""
from __future__ import annotations

import hashlib
import hmac
import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from gdp.assets import StartAssetUpload, UploadStore
from gdp.question_store import QuestionStore
from gdp.contracts import canonical_json
from gdp.document_import_contracts import DocumentImportPrepareInput
from gdp.document_import_service import DocumentImportService
from gdp.document_import_source import DocumentImportSourceStore
from gdp.document_import_store import DocumentImportStore
from gdp.mutation import MutationEngine
from gdp.project_backup_bundle import create_bundle, inspect_bundle
from gdp.project_config import ProjectError, ProjectSettings
from gdp.project_contracts import CreateProject
from gdp.projects import ProjectStore
from gdp.search_contracts import SearchInput
from gdp.search_query import query_search, rebuild_search
from gdp.storage import WorkspaceStorage, digest
from gdp.workspace_api import WorkspaceHub
from test_project_backup_git import git, snapshot

pytestmark = pytest.mark.integration
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def recovery_project(tmp_path):
    parent = tmp_path / "sources"
    parent.mkdir()
    registry = ProjectStore(ProjectSettings(state_dir=tmp_path / "registry-source", default_parent=parent))
    view = registry.create(CreateProject(name="Recovery fixture", parent_path=str(parent), folder_name="source"), "create")
    repo, state = registry.workspace_paths(view.id)
    for directory in ("sheets", "assets", "summaries"):
        shutil.copytree(EXAMPLES / directory, repo / directory, dirs_exist_ok=True)
    # Planning records written before ADR 0111 stay in the repository unread and travel with backups.
    for relative, raw in (
        ("captures/2026-10/capture_record.json", {"format_version": 1, "id": "capture_record", "project_id": view.id,
                                                  "text": "  보존할 원문 100\n", "attachment_ids": [],
                                                  "created_at": "2026-10-01T00:00:00Z", "selection": {}, "status": "saved"}),
        ("conversations/conv_record/msg_record.json", {"id": "msg_record", "conversation_id": "conv_record",
                                                       "capture_id": "capture_record", "project_id": view.id,
                                                       "role": "user", "created_at": "2026-10-01T00:00:00Z"}),
    ):
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_bytes(canonical_json(raw))
    (repo / "docs/exploration").mkdir(parents=True)
    doc = (EXAMPLES / "documents/reference.md").read_bytes()
    (repo / "docs/exploration/doc_example.md").write_bytes(doc)
    secondary = doc.split(b":::gd-block", 1)[0].replace(b"doc_example", b"doc_secondary")
    secondary += b":::gd-block{#blk_secondary}\nSecond preserved document\n:::\n"
    (repo / "docs/exploration/doc_secondary.md").write_bytes(secondary)
    (repo / "views/view_monsters.json").write_bytes(canonical_json({"id": "view_monsters", "sheet_id": "sheet_monsters",
        "title": "Current monsters", "filter": None, "sort": [], "visible_columns": ["col_name", "col_hp"]}))
    (repo / "settings").mkdir(exist_ok=True)
    (repo / "settings/settings_combat.json").write_bytes(canonical_json({"format_version": 1, "id": "settings_combat", "max_level": 10}))
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "-m", "representative originals")
    historical = b"historical removed movie\0\xff" * 100
    sha = hashlib.sha256(historical).hexdigest()
    historical_path = f"assets/blobs/{sha[:2]}/{sha}.bin"
    obj = repo / ".git/lfs/objects" / sha[:2] / sha[2:4] / sha
    obj.parent.mkdir(parents=True)
    obj.write_bytes(historical)
    (repo / ".gitattributes").write_text("* text=auto eol=lf\n*.bin filter=lfs\n")
    (repo / historical_path).parent.mkdir(parents=True, exist_ok=True)
    (repo / historical_path).write_bytes(f"version https://git-lfs.github.com/spec/v1\noid sha256:{sha}\nsize {len(historical)}\n".encode())
    git(repo, "add", "--all")
    git(repo, "commit", "--quiet", "-m", "past media")
    old_oid = git(repo, "rev-parse", "HEAD").decode()
    git(repo, "tag", "past-media", old_oid)
    git(repo, "branch", "preserved-history", old_oid)
    git(repo, "rm", "--quiet", "--", historical_path)
    git(repo, "commit", "--quiet", "-m", "remove current media")
    (repo / "user-staged.txt").write_bytes(b"user staging survives")
    git(repo, "add", "--", "user-staged.txt")
    storage = WorkspaceStorage(repo, state)
    storage.status()
    engine = MutationEngine(storage)
    ids = engine.issue_ids(["doc", "blk", "row", "asset"], idempotency_key="reserved-ids")
    # A signed context record left by the removed capture flow (ADR 0111) travels with the state.
    legacy = QuestionStore(storage, view.id)
    legacy.root = state / "contexts"
    legacy._key_path = lambda: state / "context.key"  # type: ignore[method-assign]
    context = "ctx_" + "c" * 32
    legacy._write(legacy.root / f"{context}.json", {"context_id": context, "capture_id": "capture_record"}, 1 << 20)
    imports = DocumentImportService(engine, view.id)
    source = imports.source_store.save(b"\xef\xbb\xbf# original candidate\r\n<custom>raw retained</custom>\nlast", key="source-key", request_id="req_source")
    review = imports.prepare(DocumentImportPrepareInput(request_id="req_review", source_id=source.id,
        expected_source_sha256=source.sha256, mode="new", title="Imported candidate"), key="review-key")
    upload_payload = StartAssetUpload(request_id="req_upload", asset_id=ids[-1], original_filename="pending.dat",
        size_bytes=100, title="Partial upload", storage_mode="plain_git")
    uploads = UploadStore(storage)
    upload = uploads.start(upload_payload, "upload-key")
    for filename, data in (("content.part", b"partial upload bytes"), ("content.blob", b"abandoned completed bytes")):
        path = uploads.folder(upload.upload_id) / filename
        path.write_bytes(data)
        path.chmod(0o600)
    assert rebuild_search(engine).cache.state == "rebuilt"
    return {"registry": registry, "project_id": view.id, "storage": storage, "engine": engine, "ids": ids,
        "historical_path": historical_path, "historical_bytes": historical, "historical_oid": old_oid,
        "context": context, "source": source, "review": review, "imports": imports,
        "upload": upload, "upload_payload": upload_payload}


def interrupted_save(fixture):
    storage = fixture["storage"]
    doc_path = "docs/exploration/doc_example.md"
    before_doc = (storage.repo / doc_path).read_bytes()
    after_doc = before_doc.replace("체력이 120".encode(), "체력이 121".encode())
    assert after_doc != before_doc
    payload = b"immutable pending media\0\xff" * 5000
    sha = hashlib.sha256(payload).hexdigest()
    spool = storage.state / "uploads/capture-fixture"
    spool.mkdir(mode=0o700)
    (spool / "content.blob").write_bytes(payload)
    (spool / "content.blob").chmod(0o600)
    frozen = storage.capture_file(spool / "content.blob", sha256=sha, size=len(payload), storage_mode="plain_git")
    blob_path = f"assets/blobs/{sha[:2]}/{sha}.dat"
    replace_file = storage._replace_file
    def stop(relative, content):
        replace_file(relative, content)
        if relative == doc_path:
            raise OSError("fixture process termination after first original")
    with patch.object(storage, "_replace_file", stop), pytest.raises(OSError):
        storage.save({doc_path: after_doc, blob_path: frozen}, {doc_path: digest(before_doc), blob_path: None},
            operation_id="op_pending", request_id="req_pending", idempotency_key="pending-key",
            fingerprint="pending-fingerprint", message="partially saved representative originals")
    journal = json.loads((storage.state / "storage.json").read_bytes())
    assert journal["pending"][0]["saved"] is False and frozen.path.exists()
    assert (storage.repo / doc_path).read_bytes() == after_doc and not (storage.repo / blob_path).exists()
    return frozen, blob_path, payload, after_doc


def full_roundtrip(fixture, tmp_path):
    storage, project_id = fixture["storage"], fixture["project_id"]
    source_before = snapshot(storage.repo), snapshot(storage.state)
    with patch.object(WorkspaceStorage, "recover", side_effect=AssertionError("implicit recovery")), \
            patch.object(WorkspaceStorage, "commit_selected", side_effect=AssertionError("implicit flush")):
        proof = create_bundle(storage, project_id, tmp_path / "recovery.zip")
        verified = inspect_bundle(proof.path, tmp_path / "verified")
        target = ProjectStore(ProjectSettings(state_dir=tmp_path / "registry-target", default_parent=tmp_path))
        options = dict(project_id=project_id, parent_path=str(tmp_path), folder_name="recovered",
            source_sha256=proof.sha256, manifest_digest=verified.manifest_digest,
            restore_id="prestore_" + "c" * 32, request_id="req_restore", idempotency_key="restore-key",
            expected_parent=(tmp_path.stat().st_dev, tmp_path.stat().st_ino))
        target.publish_restored(verified.stage_path, **options)
    assert (snapshot(storage.repo), snapshot(storage.state)) == source_before
    repo, state = target.workspace_paths(project_id)
    clone = WorkspaceStorage(repo, state, proof_identity=target.verified_state_binding(project_id))
    return target, clone, verified, options, source_before


def test_unsaved_snapshot_full_project_restores_stopped_then_same_receipt_and_offline_refs(recovery_project, tmp_path):
    f = recovery_project
    frozen, blob_path, media, after_doc = interrupted_save(f)
    source = f["storage"]
    original_index = (source.repo / ".git/index").read_bytes()
    target, clone, verified, options, source_before = full_roundtrip(f, tmp_path)
    assert clone.restore_stopped and verified.manifest.state.saved is False
    assert (clone.state / "snapshots" / frozen.ref).read_bytes() == media
    assert (clone.repo / ".git/index").read_bytes() == original_index
    assert not (clone.state / "search-cache").exists()
    before_stopped = snapshot(clone.repo), snapshot(clone.state)
    hub = WorkspaceHub()
    with patch.object(WorkspaceStorage, "recover", side_effect=AssertionError("GET recovery")), \
            patch.object(WorkspaceStorage, "commit_selected", side_effect=AssertionError("GET flush")):
        assert target.get(f["project_id"]).id == f["project_id"]
        with pytest.raises(ProjectError, match="중지"):
            hub.get(target, f["project_id"])
        hub.close()
        assert DocumentImportSourceStore(clone, f["project_id"]).read(f["source"].id) == f["imports"].source_store.read(f["source"].id)
        assert DocumentImportStore(clone, f["project_id"]).read(f["review"].id) == f["imports"].store.read(f["review"].id)
        UploadStore(clone)
    assert (snapshot(clone.repo), snapshot(clone.state)) == before_stopped
    with patch.object(WorkspaceStorage, "commit_selected", side_effect=AssertionError("activation commits")):
        target.activate_restored(f["project_id"], expected_restore_id=options["restore_id"])
        target.activate_restored(f["project_id"], expected_restore_id=options["restore_id"])
    active = WorkspaceStorage(clone.repo, clone.state, proof_identity=target.verified_state_binding(f["project_id"]))
    assert not active.restore_stopped
    receipt = active.lookup("pending-key", "req_pending", "pending-fingerprint")
    assert receipt["operation_id"] == "op_pending" and receipt["request_id"] == "req_pending"
    assert receipt["saved"] and not receipt["committed"] and set(receipt["changed_paths"]) == {"docs/exploration/doc_example.md", blob_path}
    assert (active.repo / blob_path).read_bytes() == media and (active.state / "snapshots" / frozen.ref).read_bytes() == media
    assert (active.repo / ".git/index").read_bytes() == original_index
    engine = MutationEngine(active)
    assert engine.issue_ids(["doc", "blk", "row", "asset"], idempotency_key="reserved-ids") == f["ids"]
    assert engine.document("doc_example")["source"].encode() == after_doc
    assert engine.sheet_schema("sheet_monsters")["schema"]["id"] == "sheet_monsters"
    assert {row["row"]["row_id"] for row in engine.rows("sheet_monsters")["rows"]}
    assert (active.state / "contexts" / (f["context"] + ".json")).read_bytes() == (source.state / "contexts" / (f["context"] + ".json")).read_bytes()
    for directory in ("captures", "conversations", "summaries", "catalog", "settings", "views", "sheets"):
        assert snapshot(active.repo / directory) == snapshot(source.repo / directory)
    with active.open_at_commit(f["historical_oid"], f["historical_path"]) as handle:
        assert handle.read() == f["historical_bytes"]
    assert git(active.repo, "show-ref") == git(source.repo, "show-ref")
    assert rebuild_search(engine).cache.state == "rebuilt"
    assert query_search(engine, SearchInput(query="안개숲")).total_count > 0
    assert f["review"].id in active.proof_identity.legacy_job_ids  # type: ignore[union-attr]
    uploads = UploadStore(active)
    assert uploads.start(f["upload_payload"], "upload-key").upload_id == f["upload"].upload_id
    assert (uploads.folder(f["upload"].upload_id) / "content.part").read_bytes() == b"partial upload bytes"
    assert (uploads.folder(f["upload"].upload_id) / "content.blob").read_bytes() == b"abandoned completed bytes"
    assert (snapshot(source.repo), snapshot(source.state)) == source_before


def test_problem_state_is_preserved_and_explicit_activation_cannot_clear_it(recovery_project, tmp_path):
    f = recovery_project
    interrupted_save(f)
    state = f["storage"]._load()
    state["problem"] = "recovery_required"
    f["storage"]._write_state(state)
    target, clone, verified, options, source_before = full_roundtrip(f, tmp_path)
    assert verified.manifest.state.problem == "recovery_required"
    before = snapshot(clone.repo), snapshot(clone.state)
    with pytest.raises(ProjectError) as error:
        target.activate_restored(f["project_id"], expected_restore_id=options["restore_id"])
    assert error.value.code == "recovery_required"
    assert target.verified_state_binding(f["project_id"]).stopped
    after_state = snapshot(clone.state)
    after_state.pop("storage.lock", None)
    assert (snapshot(clone.repo), after_state) == before
    assert (snapshot(f["storage"].repo), snapshot(f["storage"].state)) == source_before


@pytest.mark.parametrize("fault", ["missing", "corrupt"])
def test_broken_pending_immutable_snapshot_never_yields_a_complete_backup(recovery_project, tmp_path, fault):
    f = recovery_project
    frozen, _, _, _ = interrupted_save(f)
    if fault == "missing":
        frozen.path.unlink()
    else:
        frozen.path.write_bytes(b"corrupt immutable pending snapshot")
    before = snapshot(f["storage"].repo), snapshot(f["storage"].state)
    with pytest.raises(ProjectError):
        create_bundle(f["storage"], f["project_id"], tmp_path / "must-not-complete.zip")
    assert not (tmp_path / "must-not-complete.zip").exists()
    assert (snapshot(f["storage"].repo), snapshot(f["storage"].state)) == before


@pytest.mark.parametrize("fault", ["source-bytes", "hmac", "resigned-review"])
def test_source_and_signed_review_crosslinks_are_checked_independently(recovery_project, tmp_path, fault):
    f = recovery_project
    state = f["storage"].state
    if fault == "source-bytes":
        (f["imports"].source_store.root / f["source"].id / "source").write_bytes(b"forged upload bytes")
    elif fault == "hmac":
        path = f["imports"].source_store.root / f["source"].id / "metadata.json"
        value = json.loads(path.read_bytes())
        value["view"]["sha256"] = "0" * 64
        path.write_bytes(canonical_json(value))
    else:
        path = f["imports"].store.path(f["review"].id)
        value = json.loads(path.read_bytes())
        value.pop("signature")
        value["input"]["title"] = "forged but signed mapping"
        value["signature"] = hmac.new((state / "document-import.key").read_bytes(), canonical_json(value), hashlib.sha256).hexdigest()
        path.write_bytes(canonical_json(value))
    before = snapshot(f["storage"].repo), snapshot(state)
    with pytest.raises(ProjectError):
        create_bundle(f["storage"], f["project_id"], tmp_path / "must-not-complete.zip")
    assert not (tmp_path / "must-not-complete.zip").exists()
    assert (snapshot(f["storage"].repo), snapshot(state)) == before
