"""Real temporary Git imports, raw stale guards and exact request recovery.

Applying saves the import as an ordinary uncommitted change (ADR 0111); tests
commit it the way the user does, through ``commit_pending``.
"""
from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from unittest.mock import patch

import pytest

from git_commit_helpers import commit_pending
from gdp.contracts import new_id, row_shard
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.sheet_codec import parse_schema
from gdp.sheet_export_bundle import build_bundle
from gdp.sheet_export_snapshot import SheetExportSnapshot
from gdp.sheet_import_contracts import SheetImportDecisionInput, SheetImportPrepareInput
from gdp.sheet_import_service import SheetImportService
from gdp.storage import WorkspaceStorage
from test_mutation import engine as engine, git

pytestmark = pytest.mark.integration


def service(engine):
    return SheetImportService(engine, "proj_import")


def upload(reviews, raw=b"name,count\nfirst,12\nsecond,13\n", kind="csv", request="req_source"):
    return reviews.source_store.save(raw, key="source-key-" + request, request_id=request, kind=kind)


def prepare(reviews, source=None, **overrides):
    source = source or upload(reviews)
    payload = SheetImportPrepareInput.model_validate({"request_id": "req_prepare", "source_id": source.id,
        "expected_source_sha256": source.sha256, "mode": "new", "title": "가져온 시트", "columns": [
            {"position": 0, "kind": "text", "label": ""}, {"position": 1, "kind": "integer"}], **overrides})
    return reviews.prepare(payload, key="prepare-key" if payload.request_id == "req_prepare" else "prepare-" + payload.request_id), payload


def decision(view, request="req_apply"):
    return SheetImportDecisionInput(request_id=request, expected_preview_digest=view.preview_digest)


def originals(repo):
    return {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts}


def private(state):
    return {p.relative_to(state).as_posix(): p.read_bytes() for p in state.rglob("*") if p.is_file()}


def test_new_prepare_discard_get_are_original_readonly_and_source_remains(engine):
    reviews = service(engine)
    source = upload(reviews)
    before = originals(engine.storage.repo)
    head, index = git(engine.storage.repo, "rev-parse", "HEAD"), (engine.storage.repo / ".git/index").read_bytes()
    with patch.object(engine.storage, "recover", side_effect=AssertionError("recover")), patch.object(engine.storage, "commit_selected", side_effect=AssertionError("commit")):
        view, payload = prepare(reviews, source)
        assert view.status == "ready" and view.preview.counts.inserted_rows == 2
        assert reviews.get(view.id) == view and reviews.by_request(payload.request_id) == view
        assert reviews.prepare(payload, key="prepare-key") == view
        result = reviews.discard(view.id, decision(view, "req_discard"), key="discard-key")
        assert result.status == "discarded"
        assert reviews.source_store.read(source.id)[0].startswith(b"name,count")
    assert originals(engine.storage.repo) == before
    assert git(engine.storage.repo, "rev-parse", "HEAD") == head and (engine.storage.repo / ".git/index").read_bytes() == index


def test_new_import_gets_real_ids_is_saved_uncommitted_and_replays_after_ack_loss(engine):
    reviews = service(engine)
    view, _ = prepare(reviews)
    before = originals(engine.storage.repo)
    head = git(engine.storage.repo, "rev-parse", "HEAD")
    with patch.object(engine.storage, "commit_selected", side_effect=AssertionError("apply cannot commit")):
        result = reviews.apply(view.id, decision(view), key="apply-key")
    assert result.status == "applied" and result.receipt.saved and not result.receipt.committed
    assert result.receipt.commit_oid is None and result.checkpoint is None and result.checkpoint_status == "not_started"
    assert git(engine.storage.repo, "rev-parse", "HEAD") == head
    changed = [item["path"] for item in engine.storage.working_changes()["files"]]
    assert changed and all(path.startswith(f"sheets/{view.sheet_id}/") for path in changed)
    assert originals(engine.storage.repo).items() >= before.items()
    info = engine.rows(view.sheet_id)
    assert len(info["rows"]) == 2
    schema = engine.sheet_schema(view.sheet_id)
    assert schema["schema"]["columns"][0]["label"] == ""
    pending_before = private(engine.storage.state)
    assert reviews.get(view.id).receipt == result.receipt
    assert private(engine.storage.state) == pending_before
    assert reviews.apply(view.id, decision(view), key="apply-key").receipt == result.receipt
    commit = commit_pending(engine.storage, per_operation=False)["operations"][0]["commit_oid"]
    assert sorted(git(engine.storage.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit).splitlines()) == sorted(changed)
    committed = reviews.apply(view.id, decision(view), key="apply-key")
    assert committed.receipt.committed and committed.receipt.commit_oid == commit
    assert committed.receipt.operation_id == result.receipt.operation_id


def test_last_invalid_cell_prohibits_entire_mutation_and_keeps_download(engine):
    reviews = service(engine)
    source = upload(reviews, b"name,count\ngood,12\nlast,001\n")
    before = originals(engine.storage.repo)
    view, _ = prepare(reviews, source)
    assert view.status == "invalid" and view.preview.counts.error_count == 1
    assert view.preview.errors[0].row_number == 3
    with pytest.raises(ProjectError):
        reviews.apply(view.id, decision(view), key="blocked-apply")
    assert originals(engine.storage.repo) == before and reviews.source_store.read(source.id)[0].endswith(b"001\n")


@pytest.mark.parametrize("change", ["schema", "row", "new_shard", "head"])
def test_prepared_append_rejects_changed_raw_readset(engine, change):
    reviews = service(engine)
    base, _ = prepare(reviews)
    reviews.apply(base.id, decision(base), key="initial-apply")
    columns = engine.sheet_schema(base.sheet_id)["schema"]["columns"]
    source = upload(reviews, request="req_source_append")
    payload = SheetImportPrepareInput(request_id="req_append", source_id=source.id, expected_source_sha256=source.sha256,
        mode="append", target_sheet_id=base.sheet_id, columns=[{"position": i, "column_id": c["id"]} for i,c in enumerate(columns)])
    view = reviews.prepare(payload, key="append-prepare")
    folder = engine.storage.repo / "sheets" / base.sheet_id
    if change == "head":
        git(engine.storage.repo, "commit", "--allow-empty", "-qm", "external")
    elif change == "schema":
        path = folder / "schema.json"
        path.write_bytes(path.read_bytes()+b" ")
    elif change == "row":
        path = next((folder / "rows").glob("*.jsonl"))
        path.write_bytes(path.read_bytes()+b" ")
    else:
        existing = {p.stem for p in (folder / "rows").glob("*.jsonl")}
        shard = next(f"{i:02x}" for i in range(256) if f"{i:02x}" not in existing)
        (folder / "rows" / (shard+".jsonl")).write_bytes(b"")
    before = originals(engine.storage.repo)
    assert reviews.get(view.id).status == "conflicted"
    with pytest.raises(ProjectError):
        reviews.apply(view.id, decision(view), key="append-apply")
    assert originals(engine.storage.repo) == before


def test_plain_patch_uses_only_explicit_row_ids_and_preserves_other_rows_and_schema(engine):
    reviews = service(engine)
    first, _ = prepare(reviews)
    reviews.apply(first.id, decision(first), key="first-apply")
    rows = [item["row"] for item in engine.rows(first.sheet_id)["rows"]]
    column = engine.sheet_schema(first.sheet_id)["schema"]["columns"][0]["id"]
    selected = rows[0]["row_id"]
    source = upload(reviews, f"id,new\n{selected},changed\n".encode(), request="req_patch_source")
    view, _ = prepare(reviews, source, request_id="req_patch_prepare", mode="patch", target_sheet_id=first.sheet_id,
                      row_id_position=0, columns=[{"position": 1, "column_id": column}])
    schema_bytes = (engine.storage.repo / f"sheets/{first.sheet_id}/schema.json").read_bytes()
    result = reviews.apply(view.id, decision(view, "req_patch_apply"), key="patch-apply")
    after = [item["row"] for item in engine.rows(first.sheet_id)["rows"]]
    assert result.receipt.saved and not result.receipt.committed and result.preview.counts.changed_cells == 1
    assert next(row for row in after if row["row_id"] == selected)["values"][column] == "changed"
    assert next(row for row in after if row["row_id"] != selected) == rows[1]
    assert (engine.storage.repo / f"sheets/{first.sheet_id}/schema.json").read_bytes() == schema_bytes


def test_own_zip_same_project_original_id_roundtrip_is_no_changes(engine):
    reviews = service(engine)
    snapshot = SheetExportSnapshot(engine.storage, "sheet_monsters").read()
    bundle = build_bundle(snapshot, "proj_import", "csv")
    source = upload(reviews, bundle.body, "parkd_zip")
    view, _ = prepare(reviews, source, mode="own_zip", target_sheet_id="sheet_monsters", columns=[])
    assert view.status == "no_changes" and view.preview.counts.error_count == 0
    assert view.preview.counts.unchanged_rows == len(snapshot.rows)


@pytest.mark.parametrize("kind", ["unknown", "duplicate"])
def test_unknown_or_duplicate_patch_ids_are_errors_not_new_rows(engine, kind):
    reviews = service(engine)
    row_id = "row_missing" if kind == "unknown" else next(iter(engine._index().rows["sheet_monsters"]))
    raw = f"id,value\n{row_id},a\n" + (f"{row_id},b\n" if kind == "duplicate" else "")
    source = upload(reviews, raw.encode())
    view, _ = prepare(reviews, source, mode="patch", target_sheet_id="sheet_monsters", row_id_position=0,
                       columns=[{"position": 1, "column_id": "col_name"}])
    assert view.status == "invalid" and any(issue.code == ("unknown_row" if kind == "unknown" else "duplicate_row") for issue in view.preview.errors)


def test_apply_never_commits_an_unrelated_pending_user_save_and_resolves_after_the_user_commits(engine):
    reviews = service(engine)
    view, _ = prepare(reviews)
    note = "docs/exploration/doc_secondary.md"
    edited = (engine.storage.repo / note).read_bytes().replace(b"Secondary original", b"Secondary user edit")
    engine.storage.save({note: edited}, {note: engine.storage.file_digest(note)},
        operation_id="op_usernote", request_id="req_usernote", idempotency_key="user-note-key",
        fingerprint=hashlib.sha256(b"user-note").hexdigest(), message="user note")
    head = git(engine.storage.repo, "rev-parse", "HEAD")
    saved = reviews.apply(view.id, decision(view), key="apply-key")
    assert saved.status == "applied" and saved.receipt.saved and not saved.receipt.committed and saved.error is None
    assert git(engine.storage.repo, "rev-parse", "HEAD") == head
    pending = {item["path"]: item for item in engine.storage.working_changes()["files"]}
    assert note in pending and any(path.startswith(f"sheets/{view.sheet_id}/") for path in pending)
    assert engine.storage.lookup("user-note-key", "req_usernote", hashlib.sha256(b"user-note").hexdigest())["committed"] is False
    # The user commits everything in one commit; the original request still resolves.
    commit = commit_pending(engine.storage, "가져오기와 메모", per_operation=False)["operations"][0]["commit_oid"]
    assert note in git(engine.storage.repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit).splitlines()
    with patch.object(engine.storage, "commit_selected", side_effect=AssertionError("GET cannot commit")):
        assert reviews.get(view.id).receipt.commit_oid == commit
    replay = reviews.apply(view.id, decision(view), key="apply-key")
    assert replay.receipt.committed and replay.receipt.commit_oid == commit and replay.receipt.operation_id == saved.receipt.operation_id


def test_intent_ack_loss_resumes_only_original_decision(engine):
    reviews = service(engine)
    view, _ = prepare(reviews)
    write = reviews.store.write
    interrupted = False
    def fail(raw):
        nonlocal interrupted
        if raw["apply_intent"] is not None and not interrupted:
            interrupted = True
            write(raw)
            raise OSError("intent ACK")
        write(raw)
    with patch.object(reviews.store, "write", fail), pytest.raises(OSError):
        reviews.apply(view.id, decision(view), key="apply-key")
    current = reviews.get(view.id)
    assert current.status == "ready" and current.checkpoint_status == "not_started" and current.receipt is None
    with pytest.raises(ProjectError):
        reviews.apply(view.id, decision(view, "req_different"), key="other-key")
    applied = reviews.apply(view.id, decision(view), key="apply-key")
    assert applied.status == "applied" and applied.receipt.saved and not applied.receipt.committed


def test_signature_and_scope_are_verified_before_any_publication(engine):
    reviews = service(engine)
    view, _ = prepare(reviews)
    path = reviews.store.path(view.id)
    raw = path.read_bytes()
    path.write_bytes(raw.replace(b'"title": "', b'"title": "tampered', 1))
    with pytest.raises(ProjectError), patch.object(engine.storage, "commit_selected", side_effect=AssertionError("bad review")):
        reviews.apply(view.id, decision(view), key="apply-key")


def test_cold_missing_get_and_target_catalog_create_no_state_files(engine):
    from gdp.sheet_import_targets import targets
    state = engine.storage.state
    before = private(state)
    with patch.object(engine.storage, "_load", side_effect=AssertionError("cold init")):
        with pytest.raises(ProjectError) as missing:
            service(engine).get("simport_"+"a"*32)
        assert missing.value.status == 404
        result = targets(engine.storage, "proj_import")
        assert result.targets[0].sheet_id == "sheet_monsters"
    assert private(state) == before


@pytest.mark.parametrize("private_error", [False, True])
def test_late_auth_overrides_ready_review_or_private_error(engine, private_error):
    reviews = service(engine)
    source = upload(reviews)
    denied = False
    write = reviews.store.write
    def observed(raw):
        nonlocal denied
        write(raw)
        denied = True
        if private_error:
            raise ProjectError("private", str(engine.storage.repo), 422)
    def auth():
        if denied:
            raise ProjectError("project_missing", "missing", 404)
    payload = SheetImportPrepareInput(request_id="req_prepare", source_id=source.id, expected_source_sha256=source.sha256,
        mode="new", columns=[{"position": 0}, {"position": 1}])
    with patch.object(reviews.store, "write", observed), pytest.raises(ProjectError) as error:
        reviews.prepare(payload, key="prepare-key", authorize=auth)
    assert error.value.code == "project_missing"


def test_actual_save_ack_loss_is_reconciled_without_get_commit(engine):
    reviews = service(engine)
    view, _ = prepare(reviews)
    apply = engine.apply
    def save_then_lose(*args, **kwargs):
        apply(*args, **kwargs)
        raise OSError("lost actual save ACK")
    with patch.object(engine, "apply", save_then_lose), pytest.raises(OSError):
        reviews.apply(view.id, decision(view), key="apply-key")
    with patch.object(engine.storage, "commit_selected", side_effect=AssertionError("GET commit forbidden")):
        recovered = reviews.get(view.id)
    assert recovered.status == "applied" and recovered.receipt.saved and not recovered.receipt.committed
    applied = reviews.apply(view.id, decision(view), key="apply-key")
    assert applied.receipt == recovered.receipt


def test_even_signed_consistent_projection_cannot_import_values_absent_from_source(engine):
    from gdp.contracts import json_digest
    from gdp.sheet_import_store import binding
    reviews = service(engine)
    view, _ = prepare(reviews)
    raw = reviews.store.read(view.id)
    col_id = raw["issued"]["column_ids"][0]
    raw["change_set"]["operations"][1]["rows"][0]["values"][col_id] = "forged value"
    for path, text in raw["projected"].items():
        if path.endswith(".jsonl") and '"first"' in text:
            raw["projected"][path] = text.replace('"first"', '"forged value"')
    raw["view"]["preview"]["cells"][0]["after"] = "forged value"
    review = copy.deepcopy(raw["view"]["preview"])
    review.pop("digest")
    forged = json_digest({"binding": binding(raw), "review": review})
    raw["view"]["preview"]["digest"] = raw["view"]["preview_digest"] = forged
    reviews.store.write(raw)  # Authenticated operational fault, not just bad HMAC.
    before = originals(engine.storage.repo)
    with pytest.raises(ProjectError):
        reviews.get(view.id)
    assert originals(engine.storage.repo) == before


def test_other_sheet_copy_of_signed_job_is_rejected(engine):
    reviews = service(engine)
    view, _ = prepare(reviews)
    raw = reviews.store.read(view.id)
    raw["view"]["sheet_id"] = "sheet_monsters"
    reviews.store.write(raw)
    with pytest.raises(ProjectError):
        reviews.get(view.id)


def test_initial_dirty_and_staging_are_preserved_and_target_dirty_is_refused(engine):
    reviews = service(engine)
    marker = engine.storage.repo / "user-kept.txt"
    marker.write_text("staged user change")
    git(engine.storage.repo, "add", "user-kept.txt")
    initial_index = (engine.storage.repo / ".git/index").read_bytes()
    view, _ = prepare(reviews)
    assert (engine.storage.repo / ".git/index").read_bytes() == initial_index
    result = reviews.apply(view.id, decision(view), key="apply-key")
    assert result.receipt.saved and not result.receipt.committed
    assert (engine.storage.repo / ".git/index").read_bytes() == initial_index
    assert marker.read_text() == "staged user change"


def test_append_changes_all_shards_in_one_receipt_and_preserves_existing_ids(engine):
    reviews = service(engine)
    initial, _ = prepare(reviews)
    reviews.apply(initial.id, decision(initial), key="initial-apply")
    old_ids = set(engine._index().rows[initial.sheet_id])
    columns = engine.sheet_schema(initial.sheet_id)["schema"]["columns"]
    source = upload(reviews, request="req_second_source")
    next_view, _ = prepare(reviews, source, request_id="req_append_prepare", mode="append", target_sheet_id=initial.sheet_id,
        columns=[{"position": position, "column_id": column["id"]} for position, column in enumerate(columns)])
    applied = reviews.apply(next_view.id, decision(next_view, "req_append_apply"), key="append-apply")
    assert applied.receipt.saved and not applied.receipt.committed and applied.preview.counts.inserted_rows == 2
    assert set(engine._index().rows[initial.sheet_id]) > old_ids
    assert applied.checkpoint is None
    entry = next(item for item in engine.storage._load()["pending"] if item["operation_id"] == applied.receipt.operation_id)
    assert len(entry["files"]) >= 2


@pytest.mark.parametrize("published", [False, True])
def test_unsaved_interruption_get_never_recovers_and_same_request_resumes(engine, published):
    reviews = service(engine)
    view, _ = prepare(reviews)
    save = engine.storage._replace_file
    def interrupted(path, content):
        if published:
            save(path, content)
        raise OSError("publication ACK lost")
    with patch.object(engine.storage, "_replace_file", interrupted), pytest.raises(OSError):
        reviews.apply(view.id, decision(view), key="apply-key")
    with patch.object(engine.storage, "recover", side_effect=AssertionError("GET recover")), patch.object(engine.storage, "commit_selected", side_effect=AssertionError("GET commit")):
        current = reviews.get(view.id)
    assert current.status == "ready" and current.receipt is None and current.error.code == "sheet_import_recovery_required"
    applied = reviews.apply(view.id, decision(view), key="apply-key")
    assert applied.status == "applied" and applied.receipt.saved and not applied.receipt.committed


def test_common_item_limit_is_explicit_invalid_review_without_reducing_source_retention(engine):
    reviews = service(engine)
    raw = b"text\n" + b"value\n" * 10000
    source = upload(reviews, raw)
    view, _ = prepare(reviews, source, columns=[{"position": 0}])
    assert view.status == "invalid" and view.preview.counts.source_rows == 10000
    assert [issue.code for issue in view.preview.errors] == ["operation_size"]
    assert reviews.source_store.read(source.id)[0] == raw
    assert not any(path.startswith("sheets/" + view.sheet_id + "/") for path in originals(engine.storage.repo))


@pytest.mark.parametrize("fault", ["checkpoint", "request"])
def test_signed_intent_and_public_receipt_crosslinks_cannot_diverge(engine, fault):
    reviews = service(engine)
    view, _ = prepare(reviews)
    saved = reviews.apply(view.id, decision(view), key="apply-key")
    assert saved.receipt.saved and not saved.receipt.committed
    raw = reviews.store.read(view.id)
    if fault == "checkpoint":
        # A legacy checkpoint claim without its durable plan.
        raw["view"].update(checkpoint_status="recorded", checkpoint={"initial_head_oid": raw["view"]["preview"]["head_oid"],
            "commit_oid": "0" * 40, "sheet_id": raw["view"]["sheet_id"], "files": [], "committed": True,
            "verified_at": "2026-11-27T00:00:00Z"})
    else:
        raw["input"]["request_id"] = raw["view"]["request_id"] = "req_substituted"
    reviews.store.write(raw)
    before = originals(engine.storage.repo)
    with patch.object(engine.storage, "commit_selected", side_effect=AssertionError("forged review must not commit")), pytest.raises(ProjectError):
        reviews.get(view.id)
    assert originals(engine.storage.repo) == before


def test_published_prepare_ledger_size_error_is_uncertain_and_get_reconciles(engine):
    from gdp.question_store import QuestionStore
    reviews = service(engine)
    source = upload(reviews)
    with patch.object(QuestionStore, "remember", side_effect=ProjectError("question_size", "limit", 413)), pytest.raises(ProjectError) as error:
        prepare(reviews, source)
    assert error.value.status == 503 and error.value.code == "sheet_import_ack_pending"
    view = reviews.by_request("req_prepare")
    assert view.status == "ready"
    assert prepare(reviews, source)[0].id == view.id


def test_future_public_receipt_capacity_is_rejected_before_signed_review_publication(engine):
    import gdp.sheet_import_service as module
    reviews = service(engine)
    source = upload(reviews)
    first, _ = prepare(reviews, source)
    actual_size = len(first.model_dump_json().encode())
    with patch.object(module, "MAX_PUBLIC_BYTES", actual_size + 100), patch.object(reviews.store, "write", side_effect=AssertionError("capacity must be reserved first")), pytest.raises(ProjectError) as error:
        prepare(reviews, source, request_id="req_secondp")
    assert error.value.status == 413 and error.value.code == "sheet_import_response_limit"
    assert reviews.source_store.read(source.id)[0].startswith(b"name,count")
