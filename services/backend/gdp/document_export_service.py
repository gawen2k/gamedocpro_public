"""Complete authorized MD publication, without transforming original bytes."""
from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

from gdp.document_export_contracts import DocumentExportInfo
from gdp.document_export_snapshot import DocumentExportSnapshot
from gdp.mutation import MutationEngine
from gdp.project_diagnostics_observation import readonly_scope


@dataclass(frozen=True)
class DocumentExportDownload:
    body: bytes
    info: DocumentExportInfo


class DocumentExportService:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine, self.project_id = engine, project_id

    def export(self, document_id: str, *,
               authorize: Callable[[], None]) -> DocumentExportDownload:
        authorize()
        try:
            snapshot = DocumentExportSnapshot(self.engine.storage, document_id)
            with readonly_scope(self.engine.storage, snapshot.budget):
                snapshot.read()
                assert snapshot.body is not None and snapshot.state is not None
                info = DocumentExportInfo.model_validate({
                    "project_id": self.project_id, "document_id": document_id,
                    "sha256": hashlib.sha256(snapshot.body).hexdigest(), "size_bytes": len(snapshot.body),
                    "storage_state": snapshot.state.storage_state,
                })
                snapshot.final_check()
                return DocumentExportDownload(snapshot.body, info)
        finally:
            authorize()
