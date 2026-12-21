"""Explicit Markdown projection, ordinary saved application and resumable receipt.

ADR 0111: applying an import saves through the Mutation Engine like a manual
edit and never commits; the user commits on the 변경 사항 screen.
"""
from __future__ import annotations

import base64
import hashlib
from collections.abc import Callable
from typing import Any

from gdp.cell_history_revert_service import current_authority
from gdp.contracts import json_digest
from gdp.document_import_checkpoint import _same_source, readonly_batch, require_current_source
from gdp.document_import_contracts import MAX_PUBLIC_BYTES, DocumentImportDecisionInput, DocumentImportPrepareInput, DocumentImportView
from gdp.document_import_logic import project_source
from gdp.document_import_mutation import doc_import_payload
from gdp.document_import_source import DocumentImportSourceStore
from gdp.document_import_store import DocumentImportStore, action_fingerprint, binding, sources
from gdp.history_git import HistoryGitReader
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.projects import utc_now
from gdp.decision_contracts import ProposalReceipt


def failure(code: str = "changed") -> ProjectError:
    return ProjectError("document_import_"+code,"문서 가져오기 검토 후 원문·설정·저장 상태가 바뀌었습니다. 보존 원본으로 다시 검토해 주세요.",409)


class DocumentImportService:
    def __init__(self,engine:MutationEngine,project_id:str)->None:
        self.engine, self.project_id = engine, project_id
        self.store=DocumentImportStore(engine.storage,project_id)
        self.source_store=DocumentImportSourceStore(engine.storage,project_id)

    @staticmethod
    def job_id(project_id:str,request_id:str)->str:
        return "dimport_"+json_digest({"project_id":project_id,"request_id":request_id})[:32]

    @staticmethod
    def _view(raw:dict[str,Any])->DocumentImportView:
        view=DocumentImportView.model_validate(raw["view"])
        if len(view.model_dump_json().encode())>MAX_PUBLIC_BYTES:
            raise ProjectError("document_import_response_limit","문서 가져오기 검토 표시 한도를 넘었습니다. 원본은 보존됩니다.",413)
        return view

    @staticmethod
    def _original(raw:dict[str,Any])->tuple[str,bytes|None]:
        return next(iter(sources(raw).items()))

    def _index(self)->Any:
        try:
            return self.engine._index()
        except ProjectError:
            raise
        except (ValueError,TypeError,UnicodeError,RecursionError) as error:
            raise ProjectError("document_import_invalid_original","현재 프로젝트 원문의 형식을 확인해 주세요.",422) from error

    def _reserve(self,raw:dict[str,Any])->None:
        base=raw["view"]
        maximum={**base,"revision":9007199254740991,"finished_at":"9999-12-31T23:59:59.999999Z","status":"conflicted",
            "error":{"code":"e"*128,"message":"😀"*512}}
        self._view({"view":maximum})
        if base["status"]=="ready":
            path,old=self._original(raw)
            # Legacy jobs may also hold an old checkpoint; new applies record none.
            maximum.update(status="applied",checkpoint_status="recorded",checkpoint={"initial_head_oid":"f"*64,
                "commit_oid":"f"*64,"document_id":base["document_id"],"path":path,
                "digest":hashlib.sha256(old).hexdigest() if old is not None else None,"committed":True,"verified_at":"9999-12-31T23:59:59.999999Z"},
                receipt={"operation_id":"op_"+"f"*36,"generation":9007199254740991,"saved":True,"committed":True,"synced":False,"commit_oid":"f"*64})
            self._view({"view":maximum})

    def _source(self,raw:dict[str,Any],check:Callable[[],None])->bytes:
        content,source=self.source_store.read(raw["input"]["source_id"],authorize=check)
        if source.sha256!=raw["input"]["expected_source_sha256"]:
            raise failure("source_changed")
        return content

    def _actual(self,raw:dict[str,Any],check:Callable[[],None])->None:
        content=self._source(raw,check)
        path,old=self._original(raw)
        if not _same_source(self.engine.storage,raw["view"]["document_id"],path,old):
            raise failure()
        payload=DocumentImportPrepareInput.model_validate(raw["input"])
        result=project_source(payload,content,issued_id=raw["issued_id"],current_path=path,current_raw=old)
        if (result.mutation!=raw["mutation"] or result.document_id!=raw["view"]["document_id"] or result.path!=path
                or result.preview(binding(raw),raw["view"]["preview"]["read_digest"],raw["view"]["preview"]["head_oid"])!=self._view(raw).preview):
            raise failure("projection")
        plan=self.engine.preview_document_import(result.mutation,originals=self._index())
        if plan["files"]!=self._changed(raw):
            raise failure("scope")

    @current_authority
    def prepare(self,payload:DocumentImportPrepareInput,*,key:str,authorize:Callable[[],None]|None=None)->DocumentImportView:
        check=authorize or (lambda:None)
        fingerprint=self.store.prepare_fingerprint(payload)
        with self.engine.storage._lock.mutex:
            replay=self.store.replay(key,payload.request_id,fingerprint)
            if replay is not None:
                return self.get(replay,authorize=check)
        content,source=self.source_store.read(payload.source_id,authorize=check)
        if source.sha256!=payload.expected_source_sha256:
            raise failure("source_changed")
        with self.engine.storage.locked():
            self.engine.storage._load() # Explicit prepare establishes the original M1 baseline only.
            with readonly_batch(self.engine.storage):
                replay=self.store.replay(key,payload.request_id,fingerprint)
                if replay is not None:
                    return self.get(replay,authorize=check)
                self.store.capacity_for_ticket(key)
                issued_id=self.engine.issue_ids(["doc"],idempotency_key="document-import-"+fingerprint)[0] if payload.mode=="new" else None
                index=self._index()
                current=index.documents.get(payload.target_document_id)
                current_path=index.resources[payload.target_document_id].path if current is not None else None
                old=current.source if current is not None else None
                result=project_source(payload,content,issued_id=issued_id,current_path=current_path,current_raw=old,paths=index.files)
                head=HistoryGitReader(self.engine.storage).pin_head()
                if head is None:
                    raise ProjectError("document_import_unborn","초기 Git 커밋이 있는 프로젝트에서 문서 가져오기를 사용해 주세요.",409)
                original,projected={},{}
                if not result.error_count and result.path is not None:
                    try:
                        plan=self.engine.preview_document_import(result.mutation,originals=index)
                        expected={} if result.projected==old else {result.path:result.projected}
                        if plan["files"]!=expected:
                            raise failure("scope")
                        require_current_source(self.engine.storage,document_id=result.document_id,path=result.path,source=old)
                        original={result.path:old}
                        projected={result.path:result.projected}
                    except ProjectError as error:
                        result.issue("operation_size" if error.status==413 else "reference_missing" if any(x in error.code for x in ("reference","attachment")) else "invalid_original")
                        result.mutation=None
                raw:dict[str,Any]={"scope":self.store.scope,"input":payload.model_dump(mode="json"),"fingerprint":fingerprint,
                    "key_hash":hashlib.sha256(key.encode()).hexdigest(),"issued_id":issued_id,
                    "originals":{path:base64.b64encode(value).decode() if value is not None else None for path,value in original.items()},
                    "projected":{path:base64.b64encode(value).decode() if value is not None else None for path,value in projected.items()},
                    "mutation":result.mutation,"actions":{},"apply_intent":None}
                proof=json_digest({path:hashlib.sha256(value).hexdigest() if value is not None else None for path,value in original.items()})
                preview=result.preview(binding(raw),proof,head)
                view=DocumentImportView(id=self.job_id(self.project_id,payload.request_id),project_id=self.project_id,request_id=payload.request_id,
                    source_id=source.id,source_sha256=source.sha256,mode=payload.mode,document_id=result.document_id,target_title=result.title,
                    status="invalid" if result.error_count else "no_changes" if result.projected==old else "ready",
                    preview_digest=preview.digest,preview=preview,created_at=utc_now())
                raw["view"]=view.model_dump(mode="json")
                self._reserve(raw)
                self._source(raw,check)
                if original and not _same_source(self.engine.storage,result.document_id,result.path,old):
                    raise failure()
                HistoryGitReader(self.engine.storage).pin_head(head)
                check()
                self.store.write(raw)
                self.store.remember(key,payload.request_id,fingerprint,view.id)
                return view

    @staticmethod
    def _receipt(result:dict[str,Any])->dict[str,Any]:
        if result.get("saved") is not True:
            raise failure("recovery_required")
        return ProposalReceipt(operation_id=result["operation_id"],generation=result["generation"],committed=bool(result.get("committed")),commit_oid=result.get("commit_oid")).model_dump(mode="json")

    def _changed(self,raw:dict[str,Any])->dict[str,bytes|None]:
        before=sources(raw)
        return {path:value for path,value in sources(raw,"projected").items() if value!=before[path]}

    def _reconcile(self,raw:dict[str,Any],*,persist:bool=False)->dict[str,Any]:
        intent=raw["apply_intent"]
        if intent is None:
            return raw
        mutation,fingerprint=doc_import_payload(raw["mutation"])
        actual=self.engine.storage.lookup(intent["key"],mutation["request_id"],fingerprint)
        if actual is None:
            if raw["view"]["status"]=="applied":
                raise failure("receipt_missing")
            return raw
        if not actual.get("saved"):
            raw["view"]["error"]={"code":"document_import_recovery_required","message":"저장이 중단됐습니다. 원래 적용 요청으로 확인해 주세요."}
            return raw
        path,old=self._original(raw)
        changed=self._changed(raw)
        if actual.get("committed"):
            # The user may commit the import together with other saved files.
            if not set(changed).issubset(actual.get("changed_paths") or []):
                raise failure("receipt_invalid")
        else:
            entry=next((item for item in self.engine.storage._load()["pending"] if item["operation_id"]==actual["operation_id"]),None)
            if (actual.get("changed_paths")!=sorted(changed) or entry is None or self.engine.storage._decode(entry)!=changed
                    or entry["expected"].get(path)!=(hashlib.sha256(old).hexdigest() if old is not None else None)):
                raise failure("receipt_invalid")
        raw["view"].update(status="applied",receipt=self._receipt(actual),finished_at=raw["view"]["finished_at"] or utc_now(),error=None)
        if persist:
            self.store.write(raw)
        return raw

    @current_authority
    def get(self,job_id:str,*,authorize:Callable[[],None]|None=None)->DocumentImportView:
        check=authorize or (lambda:None)
        with self.engine.storage._lock.mutex:
            raw=self.store.read(job_id)
            with readonly_batch(self.engine.storage,allow_recovery=True):
                self._source(raw,check)
                raw=self._reconcile(raw)
                if raw["view"]["status"] in {"ready","no_changes"} and raw["apply_intent"] is None:
                    try:
                        with readonly_batch(self.engine.storage):
                            self._actual(raw,check)
                    except ProjectError as error:
                        if error.status not in {404,409,412,422}:
                            raise
                        raw["view"].update(status="conflicted",error={"code":"document_import_changed","message":"검토 후 원문이 바뀌었습니다. 보존 원본으로 다시 검토해 주세요."})
                return self._view(raw)

    @current_authority
    def by_request(self,request_id:str,*,authorize:Callable[[],None]|None=None)->DocumentImportView:
        return self.get(self.job_id(self.project_id,request_id),authorize=authorize)

    def _decision(self,job_id:str,payload:DocumentImportDecisionInput,key:str,action:str)->tuple[dict[str,Any],str,bool]:
        fingerprint=action_fingerprint(action,job_id,payload)
        replay=self.store.replay(key,payload.request_id,fingerprint)
        raw=self.store.read(job_id)
        if replay is not None and replay!=job_id:
            raise failure("decision")
        linked=raw["actions"].get(payload.request_id)=={"fingerprint":fingerprint,"key_hash":hashlib.sha256(key.encode()).hexdigest()}
        if replay is not None or linked:
            return raw,fingerprint,True
        if payload.expected_preview_digest!=raw["view"]["preview_digest"]:
            raise ProjectError("document_import_preview_conflict","검토한 문서 가져오기 버전이 다릅니다.",412)
        allowed={"ready"} if action=="apply" else {"ready","invalid","no_changes","conflicted"}
        if raw["view"]["status"] not in allowed or raw["apply_intent"] is not None:
            raise failure("decided")
        self.store.capacity_for_ticket(key)
        if len(raw["actions"])>=32:
            raise failure("request_limit")
        raw["actions"][payload.request_id]={"fingerprint":fingerprint,"key_hash":hashlib.sha256(key.encode()).hexdigest()}
        return raw,fingerprint,False

    def _recover(self,raw:dict[str,Any],check:Callable[[],None])->None:
        intent=raw["apply_intent"]
        if intent is None:
            return
        with readonly_batch(self.engine.storage,allow_recovery=True):
            mutation,fingerprint=doc_import_payload(raw["mutation"])
            actual=self.engine.storage.lookup(intent["key"],mutation["request_id"],fingerprint)
            if actual is None or actual.get("saved"):
                return
            state=self.engine.storage._load()
            entry=next((item for item in state["pending"] if item["operation_id"]==actual["operation_id"]),None)
            path,old=self._original(raw)
            after=sources(raw,"projected")[path]
            if (state["problem"] or entry is None
                    or entry["request_id"]!=mutation["request_id"] or entry["fingerprint"]!=fingerprint
                    or entry["key"]!=hashlib.sha256(intent["key"].encode()).hexdigest()
                    or self.engine.storage._decode(entry)!=self._changed(raw)
                    or entry["expected"].get(path)!=(hashlib.sha256(old).hexdigest() if old is not None else None)
                    or self.engine.storage._git_state()!=state["baseline"]
                    or self.engine.storage.read_file(path) not in {old,after}):
                raise failure("recovery_guard")
        check()
        self.engine.storage.recover(authorize=check)

    @current_authority
    def apply(self,job_id:str,payload:DocumentImportDecisionInput,*,key:str,authorize:Callable[[],None]|None=None)->DocumentImportView:
        check=authorize or (lambda:None)
        self.store.read(job_id)
        with self.engine.storage.locked():
            raw,fingerprint,replay=self._decision(job_id,payload,key,"apply")
            self._source(raw,check)
            self._recover(raw,check)
            with readonly_batch(self.engine.storage,allow_recovery=True):
                raw=self._reconcile(raw,persist=True)
            if raw["view"]["status"]!="applied":
                path,old=self._original(raw)
                if raw["apply_intent"] is None:
                    with readonly_batch(self.engine.storage):
                        self._actual(raw,check)
                        require_current_source(self.engine.storage,document_id=raw["view"]["document_id"],path=path,source=old)
                    raw["apply_intent"]={"request_id":payload.request_id,"key":key,"fingerprint":fingerprint}
                    check()
                    self.store.write(raw)
                intent=raw["apply_intent"]
                if (intent["request_id"],intent["key"],intent["fingerprint"])!=(payload.request_id,key,fingerprint):
                    raise failure("decision_pending")
                with readonly_batch(self.engine.storage):
                    self._actual(raw,check)
                    require_current_source(self.engine.storage,document_id=raw["view"]["document_id"],path=path,source=old)
                def publication()->None:
                    check()
                    with readonly_batch(self.engine.storage):
                        self._actual(raw,check)
                result=self.engine.apply_document_import(raw["mutation"],idempotency_key=key,authorize=publication,publish_authorize=check)
                raw["view"].update(status="applied",receipt=self._receipt(result),finished_at=utc_now(),error=None)
                self.store.write(raw)
            # Saved, not committed: the user commits on the 변경 사항 screen.
            self.store.remember(key,payload.request_id,fingerprint,job_id)
            return self._view(raw)

    @current_authority
    def discard(self,job_id:str,payload:DocumentImportDecisionInput,*,key:str,authorize:Callable[[],None]|None=None)->DocumentImportView:
        check=authorize or (lambda:None)
        with self.engine.storage._lock.mutex:
            raw,fingerprint,replay=self._decision(job_id,payload,key,"discard")
            if replay:
                return self.get(job_id,authorize=check)
            raw["view"].update(status="discarded",finished_at=utc_now())
            check()
            self.store.write(raw)
            self.store.remember(key,payload.request_id,fingerprint,job_id)
            return self._view(raw)
