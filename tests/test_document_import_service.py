"""Real raw document creation/replacement as ordinary saved changes and exact receipt recovery.

ADR 0111: applying never commits; ``commit_pending`` stands in for the user's commit.
"""
from __future__ import annotations

import copy
import hashlib
from unittest.mock import patch

import pytest

from document_files import document_relative
from gdp.document_import_contracts import DocumentImportDecisionInput,DocumentImportPrepareInput
from gdp.document_import_service import DocumentImportService
from gdp.project_config import ProjectError
from gdp.question_store import QuestionStore
from git_commit_helpers import commit_pending
from test_mutation import changes,engine as engine,git

pytestmark=pytest.mark.integration


def service(engine):
    return DocumentImportService(engine,"proj_import")


def upload(reviews,raw=b"# ordinary\r\n\n<script>raw preserved</script>\nlast",request="req_source"):
    return reviews.source_store.save(raw,key="source-"+request,request_id=request)


def prepare(reviews,source=None,**fields):
    source=source or upload(reviews)
    payload=DocumentImportPrepareInput.model_validate({"request_id":"req_prepare","source_id":source.id,
        "expected_source_sha256":source.sha256,"mode":"new","title":"MD 가져오기","module":"imported","status":"draft",**fields})
    return reviews.prepare(payload,key="prepare-"+payload.request_id),payload


def decision(view,request="req_apply"):
    return DocumentImportDecisionInput(request_id=request,expected_preview_digest=view.preview_digest)


def originals(repo):
    return {p.relative_to(repo).as_posix():p.read_bytes() for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts}


def test_prepare_get_discard_are_readonly_and_source_survives(engine):
    reviews=service(engine)
    source=upload(reviews)
    before=originals(engine.storage.repo)
    head,index=git(engine.storage.repo,"rev-parse","HEAD"),(engine.storage.repo/".git/index").read_bytes()
    with patch.object(engine.storage,"recover",side_effect=AssertionError("recover")),patch.object(engine.storage,"commit_selected",side_effect=AssertionError("commit")):
        view,payload=prepare(reviews,source)
        assert view.status=="ready" and view.preview.after.excerpt.endswith("last")
        assert reviews.get(view.id)==view and reviews.by_request(payload.request_id)==view
        assert reviews.prepare(payload,key="prepare-req_prepare")==view
        assert reviews.discard(view.id,decision(view,"req_discard"),key="discard").status=="discarded"
        assert reviews.source_store.read(source.id)[0].endswith(b"last")
    assert originals(engine.storage.repo)==before and git(engine.storage.repo,"rev-parse","HEAD")==head
    assert (engine.storage.repo/".git/index").read_bytes()==index


def test_actual_new_raw_document_is_saved_uncommitted_preserves_body_and_replays(engine):
    reviews=service(engine)
    source=upload(reviews,b"\xef\xbb\xbf# BOM\r\n<custom>opaque</custom>\r\nlast")
    view,_=prepare(reviews,source)
    before=originals(engine.storage.repo)
    head=git(engine.storage.repo,"rev-parse","HEAD")
    with patch.object(engine.storage,"commit_selected",side_effect=AssertionError("apply cannot commit")):
        applied=reviews.apply(view.id,decision(view),key="apply")
    assert applied.status=="applied" and applied.receipt.saved and not applied.receipt.committed and applied.receipt.commit_oid is None
    assert applied.checkpoint is None and applied.checkpoint_status=="not_started"
    assert git(engine.storage.repo,"rev-parse","HEAD")==head
    path=document_relative(engine.storage.repo,applied.document_id)
    assert path==f"docs/imported/MD 가져오기--{applied.document_id[4:12]}.md"
    assert [item["path"] for item in engine.storage.working_changes()["files"]]==[path]
    raw=(engine.storage.repo/path).read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and raw.endswith(b"# BOM\r\n<custom>opaque</custom>\r\nlast")
    assert applied.preview.after.sha256==hashlib.sha256(raw).hexdigest()
    assert originals(engine.storage.repo).items()>=before.items()
    assert reviews.get(view.id).receipt==applied.receipt
    assert reviews.apply(view.id,decision(view),key="apply").receipt==applied.receipt
    commit=commit_pending(engine.storage)["operations"][0]["commit_oid"]
    assert engine.storage.read_at_commit(commit,path)==raw
    committed=reviews.apply(view.id,decision(view),key="apply")
    assert committed.receipt.committed and committed.receipt.commit_oid==commit
    assert committed.receipt.operation_id==applied.receipt.operation_id and reviews.get(view.id).receipt==committed.receipt


def test_same_document_export_roundtrip_and_actual_changed_replace(engine):
    reviews=service(engine)
    before=(engine.storage.repo/"docs/exploration/doc_example.md").read_bytes()
    source=upload(reviews,before)
    unchanged,_=prepare(reviews,source,mode="replace",target_document_id="doc_example")
    assert unchanged.status=="no_changes" and unchanged.preview.before.sha256==unchanged.preview.after.sha256
    changed=before.replace(b"120",b"140")
    source=upload(reviews,changed,request="req_changed_source")
    view,_=prepare(reviews,source,request_id="req_replace",mode="replace",target_document_id="doc_example")
    assert view.status=="ready"
    applied=reviews.apply(view.id,decision(view,"req_replace_apply"),key="replace-apply")
    path="docs/exploration/doc_example.md"
    assert not applied.receipt.committed and (engine.storage.repo/path).read_bytes()==changed
    assert engine.storage.read_at_commit(git(engine.storage.repo,"rev-parse","HEAD"),path)==before
    commit=commit_pending(engine.storage)["operations"][0]["commit_oid"]
    assert engine.storage.read_at_commit(commit,path)==changed
    assert engine.storage.read_at_commit(git(engine.storage.repo,"rev-parse",commit+"^"),path)==before


def test_apply_keeps_unrelated_pending_saves_uncommitted_and_user_can_commit_together(engine):
    reviews=service(engine)
    path="docs/exploration/doc_example.md"
    before=(engine.storage.repo/path).read_bytes()
    view,_=prepare(reviews,upload(reviews))
    document=engine.document("doc_example")
    block=next(item for item in document["blocks"] if item["id"]=="blk_overview")
    engine.apply(changes({"op":"replace_block","resource_id":"doc_example",
        "block_id":block["id"],"expected_digest":block["digest"],"body":"사용자 미커밋 본문\n"}),idempotency_key="unrelated-user-save")
    user=(engine.storage.repo/path).read_bytes()
    assert user!=before
    head=git(engine.storage.repo,"rev-parse","HEAD")
    applied=reviews.apply(view.id,decision(view),key="apply")
    assert applied.status=="applied" and not applied.receipt.committed
    assert git(engine.storage.repo,"rev-parse","HEAD")==head
    paths=[item["path"] for item in engine.storage.working_changes()["files"]]
    assert path in paths and document_relative(engine.storage.repo,applied.document_id) in paths
    assert engine.storage.read_at_commit(head,path)==before
    commit_pending(engine.storage,"함께 커밋",per_operation=False)
    final=reviews.apply(view.id,decision(view),key="apply")
    assert final.receipt.committed and final.receipt.operation_id==applied.receipt.operation_id
    assert engine.storage.read_at_commit(final.receipt.commit_oid,path)==user


def test_replace_over_uncommitted_saved_original_is_allowed(engine):
    reviews=service(engine)
    path="docs/exploration/doc_example.md"
    document=engine.document("doc_example")
    block=next(item for item in document["blocks"] if item["id"]=="blk_overview")
    engine.apply(changes({"op":"replace_block","resource_id":"doc_example",
        "block_id":block["id"],"expected_digest":block["digest"],"body":"저장했지만 커밋 전 본문\n"}),idempotency_key="first-user-save")
    saved=(engine.storage.repo/path).read_bytes()
    changed=saved.replace("저장했지만 커밋 전 본문".encode(),"가져온 본문".encode())
    view,_=prepare(reviews,upload(reviews,changed,request="req_saved_source"),mode="replace",target_document_id="doc_example")
    assert view.status=="ready" and view.preview.before.sha256==hashlib.sha256(saved).hexdigest()
    applied=reviews.apply(view.id,decision(view),key="apply")
    assert not applied.receipt.committed and (engine.storage.repo/path).read_bytes()==changed


@pytest.mark.parametrize("raw",[b"\xff",b"---\nid: doc_missing\n---\nraw",b":::gd-block{#blk_unissued}\nhello\n:::\n"])
def test_invalid_source_has_review_but_no_original_application(engine,raw):
    reviews=service(engine)
    source=upload(reviews,raw)
    before=originals(engine.storage.repo)
    view,_=prepare(reviews,source)
    assert view.status=="invalid" and view.preview.counts.error_count
    with pytest.raises(ProjectError):
        reviews.apply(view.id,decision(view),key="blocked")
    assert originals(engine.storage.repo)==before and reviews.source_store.read(source.id)[0]==raw


@pytest.mark.parametrize("change",["raw","head","duplicate"])
def test_stale_raw_head_or_catalog_owner_blocks_replace(engine,change):
    reviews=service(engine)
    path=engine.storage.repo/"docs/exploration/doc_example.md"
    raw=path.read_bytes()
    source=upload(reviews,raw.replace(b"120",b"140"))
    view,_=prepare(reviews,source,mode="replace",target_document_id="doc_example")
    if change=="raw":
        path.write_bytes(raw+b" ")
    elif change=="head":
        git(engine.storage.repo,"commit","--allow-empty","-qm","external")
    else:
        (path.parent/"duplicate.md").write_bytes(raw)
    before=originals(engine.storage.repo)
    assert reviews.get(view.id).status=="conflicted"
    with pytest.raises(ProjectError):
        reviews.apply(view.id,decision(view),key="stale")
    assert originals(engine.storage.repo)==before


def test_intent_ack_loss_resumes_only_exact_original_decision(engine):
    reviews=service(engine)
    view,_=prepare(reviews)
    def lost(*args,**kwargs):
        raise OSError("interrupted after the recorded intent")
    with patch.object(engine,"apply_document_import",lost),pytest.raises(OSError):
        reviews.apply(view.id,decision(view),key="apply")
    with patch.object(engine.storage,"commit_selected",side_effect=AssertionError("GET commit")):
        current=reviews.get(view.id)
        assert current.status=="ready" and current.receipt is None
    with pytest.raises(ProjectError):
        reviews.apply(view.id,decision(view,"req_other"),key="other")
    applied=reviews.apply(view.id,decision(view),key="apply")
    assert applied.status=="applied" and applied.receipt.saved and not applied.receipt.committed


def test_actual_save_ack_loss_is_reconciled_without_get_publication(engine):
    reviews=service(engine)
    view,_=prepare(reviews)
    actual=engine.apply_document_import
    def lost(*args,**kwargs):
        actual(*args,**kwargs)
        raise OSError("save ACK")
    with patch.object(engine,"apply_document_import",lost),pytest.raises(OSError):
        reviews.apply(view.id,decision(view),key="apply")
    with patch.object(engine.storage,"commit_selected",side_effect=AssertionError("GET commit")):
        saved=reviews.get(view.id)
    assert saved.status=="applied" and saved.receipt.saved and not saved.receipt.committed
    final=reviews.apply(view.id,decision(view),key="apply")
    assert final.receipt==saved.receipt


@pytest.mark.parametrize("published",[False,True])
def test_unsaved_interruption_is_not_get_recovered_but_original_apply_resumes(engine,published):
    reviews=service(engine)
    view,_=prepare(reviews)
    replace=engine.storage._replace_file
    def stop(path,content):
        if published:
            replace(path,content)
        raise OSError("publication interrupted")
    with patch.object(engine.storage,"_replace_file",stop),pytest.raises(OSError):
        reviews.apply(view.id,decision(view),key="apply")
    with patch.object(engine.storage,"recover",side_effect=AssertionError("GET recover")),patch.object(engine.storage,"commit_selected",side_effect=AssertionError("GET commit")):
        current=reviews.get(view.id)
    assert current.status=="ready" and current.receipt is None and current.error.code=="document_import_recovery_required"
    applied=reviews.apply(view.id,decision(view),key="apply")
    assert applied.receipt.saved and not applied.receipt.committed


def test_signed_consistent_projection_cannot_replace_source_content_authority(engine):
    from gdp.contracts import json_digest
    from gdp.document_import_store import binding
    import base64
    reviews=service(engine)
    view,_=prepare(reviews)
    raw=reviews.store.read(view.id)
    path=next(iter(raw["projected"]))
    content=base64.b64decode(raw["projected"][path]).replace(b"last",b"fake")
    encoded=base64.b64encode(content).decode()
    raw["projected"][path]=raw["mutation"]["source_base64"]=encoded
    raw["mutation"]["sha256"]=hashlib.sha256(content).hexdigest()
    raw["view"]["preview"]["after"].update(sha256=hashlib.sha256(content).hexdigest(),excerpt=content.decode())
    review=copy.deepcopy(raw["view"]["preview"])
    review.pop("digest")
    digest=json_digest({"binding":binding(raw),"review":review})
    raw["view"]["preview_digest"]=raw["view"]["preview"]["digest"]=digest
    reviews.store.write(raw)
    with pytest.raises(ProjectError):
        reviews.get(view.id)


def test_published_review_ledger_error_is_uncertain_and_by_request_recovers(engine):
    reviews=service(engine)
    source=upload(reviews)
    with patch.object(QuestionStore,"remember",side_effect=ProjectError("question_size","limit",413)),pytest.raises(ProjectError) as error:
        prepare(reviews,source)
    assert error.value.status==503
    assert reviews.by_request("req_prepare").status=="ready"


@pytest.mark.parametrize("fault",["checkpoint","intent","request"])
def test_signed_intent_and_request_crosslinks_are_verified(engine,fault):
    reviews=service(engine)
    view,_=prepare(reviews)
    reviews.apply(view.id,decision(view),key="apply")
    raw=reviews.store.read(view.id)
    if fault=="checkpoint":
        # A new apply has no plan, so an injected legacy checkpoint has no authority.
        raw["view"].update(checkpoint_status="recorded",checkpoint={"initial_head_oid":raw["view"]["preview"]["head_oid"],
            "commit_oid":raw["view"]["preview"]["head_oid"],"document_id":raw["view"]["document_id"],"path":next(iter(raw["originals"])),
            "digest":None,"committed":True,"verified_at":"2026-11-27T00:00:00Z"})
    elif fault=="intent": raw["apply_intent"]["extra"]=True
    else: raw["input"]["request_id"]=raw["view"]["request_id"]="req_other"
    reviews.store.write(raw)
    with pytest.raises(ProjectError):
        reviews.get(view.id)


@pytest.mark.parametrize("private_error",[False,True])
def test_late_authority_wins_over_success_and_private_failure(engine,private_error):
    reviews=service(engine)
    source=upload(reviews)
    write=reviews.store.write
    denied=False
    def observed(raw):
        nonlocal denied
        write(raw)
        denied=True
        if private_error:
            raise ProjectError("private",str(engine.storage.repo),422)
    def authorize():
        if denied:
            raise ProjectError("project_missing","missing",404)
    with patch.object(reviews.store,"write",observed),pytest.raises(ProjectError) as error:
        value=DocumentImportPrepareInput(request_id="req_prepare",source_id=source.id,expected_source_sha256=source.sha256,mode="new",title="title")
        reviews.prepare(value,key="prepare",authorize=authorize)
    assert error.value.code=="project_missing"
