"""A bounded, uninitialized-safe raw document catalog for explicit selection."""
from __future__ import annotations

import hashlib
from typing import Any

from gdp.codec import parse_document
from gdp.document_export_snapshot import DocumentExportSnapshot
from gdp.document_import_contracts import MAX_PUBLIC_BYTES, DocumentImportTargets
from gdp.project_config import ProjectError
from gdp.project_diagnostics_observation import _read, _stamp, readonly_scope
from gdp.storage import WorkspaceStorage


def targets(storage:WorkspaceStorage,project_id:str)->DocumentImportTargets:
    observer=DocumentExportSnapshot(storage,"doc_catalog")
    try:
        with readonly_scope(storage,observer.budget):
            paths=observer._inventory()
            stamps:dict[str,Any]={}
            items=[]
            ids=set()
            truncated=False
            for path in paths:
                stamps[path]=_stamp(storage.repo/path)
                raw=_read(storage.repo/path,observer.budget,limit=8*1024*1024)
                if raw is None:
                    raise ProjectError("document_import_targets_changed","조회 중 문서 목록이 바뀌었습니다.",409)
                try:
                    document=parse_document(raw,allow_tables=True)
                except (ValueError,UnicodeError):
                    raise ProjectError("document_import_targets_invalid","문서 목록에 읽을 수 없는 원문이 있습니다.",422) from None
                if not document.metadata:
                    continue
                document_id=str(document.metadata["id"])
                if document_id in ids:
                    raise ProjectError("document_import_targets_invalid","유효한 문서 ID가 여러 원본에 중복되어 있습니다.",409)
                ids.add(document_id)
                if len(document_id)>256:
                    raise ProjectError("document_import_targets_limit","문서 선택 정보가 표시 한도를 넘었습니다.",413)
                if len(items)>=128:
                    truncated=True
                    continue
                title,module=str(document.metadata["title"]),str(document.metadata["module"])
                truncated|=len(title)>512 or len(module)>64
                items.append({"document_id":document_id,"title":title[:512],"module":module[:64],"status":document.metadata["status"],
                    "sha256":hashlib.sha256(raw).hexdigest(),"size_bytes":len(raw),"block_count":len(document.blocks)})
            if paths!=observer._inventory() or any(_stamp(storage.repo/path)!=stamp for path,stamp in stamps.items()):
                raise ProjectError("document_import_targets_changed","조회 중 문서 목록이 바뀌었습니다.",409)
            value=DocumentImportTargets.model_validate({"project_id":project_id,"storage_mode": "local","targets":items,"truncated":truncated})
            if len(value.model_dump_json().encode())>MAX_PUBLIC_BYTES:
                raise ProjectError("document_import_targets_limit","문서 선택 정보가 표시 한도를 넘었습니다.",413)
            return value
    except ProjectError:
        raise
    except (OSError,ValueError,TypeError,UnicodeError,RecursionError) as error:
        raise ProjectError("document_import_targets_invalid","문서 목록의 원문 형식을 확인해 주세요.",422) from error
