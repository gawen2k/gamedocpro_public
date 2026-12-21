"""Independent source-to-original projection; no editor/AST reconstruction."""
from __future__ import annotations

import base64
import hashlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import Any

from gdp.codec import parse_document
from gdp.contracts import json_digest
from gdp.document_import_codec import materialize_new, parse_source
from gdp.document_import_contracts import DocumentImportIssue, DocumentImportPrepareInput, DocumentImportPreview
from gdp.document_names import document_path, is_new_document_path
from gdp.project_config import ProjectError


def prepare_fingerprint(project_id: str, payload: DocumentImportPrepareInput) -> str:
    return json_digest({"action": "document_import", "project_id": project_id, "storage_mode": "local",
                        "input": payload.model_dump(mode="json")})


def raw_preview(raw: bytes | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    text = raw.decode("utf-8")
    return {"sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw), "excerpt": text[:8192], "excerpt_truncated": len(text) > 8192}


@dataclass
class DocumentProjection:
    document_id: str | None
    path: str | None = None
    title: str = ""
    original: bytes | None = None
    projected: bytes | None = None
    mutation: dict[str, Any] | None = None
    errors: list[DocumentImportIssue] = field(default_factory=list)
    error_count: int = 0
    counts: dict[str, int] = field(default_factory=lambda: {"source_bytes": 0, "projected_bytes": 0,
        "block_count": 0, "unsupported_count": 0, "changed_blocks": 0, "error_count": 0})

    def issue(self, code: Any) -> None:
        self.error_count += 1
        if len(self.errors) < 100:
            self.errors.append(DocumentImportIssue(code=code))

    def preview(self, binding: dict[str, Any], read_digest: str, head_oid: str | None) -> DocumentImportPreview:
        self.counts["error_count"] = self.error_count
        value = {"counts": self.counts, "before": raw_preview(self.original), "after": raw_preview(self.projected),
            "reference_coverage": "supported_only", "opaque_references_unverified": True,
            "errors": [e.model_dump(mode="json") for e in self.errors], "errors_truncated": self.error_count > len(self.errors),
            "read_digest": read_digest, "head_oid": head_oid}
        return DocumentImportPreview.model_validate({**value, "digest": json_digest({"binding": binding, "review": value})})


def project_source(payload: DocumentImportPrepareInput, raw: bytes, *, issued_id: str | None,
                   current_path: str | None = None, current_raw: bytes | None = None,
                   paths: Iterable[str] = ()) -> DocumentProjection:
    """Project the source. A new document takes its name from its title among ``paths``; a recorded
    review passes the path it was prepared with as ``current_path`` and keeps it."""
    parsed = parse_source(raw)
    result = DocumentProjection(payload.target_document_id, original=current_raw)
    result.counts["source_bytes"] = len(raw)
    result.errors = list(parsed.errors)
    result.error_count = parsed.error_count
    if result.error_count:
        return result
    if payload.mode == "new":
        result.document_id = issued_id
        if payload.target_document_id is not None or parsed.kind != "plain" or issued_id is None:
            result.issue("embedded_id" if parsed.kind == "parkd" else "unsupported_mode")
            return result
        try:
            projected = materialize_new(raw, document_id=issued_id, title=payload.title, module=payload.module, status=payload.status)
        except ProjectError as error:
            result.issue("operation_size" if error.status == 413 else "embedded_id" if error.code.endswith("_embedded_id")
                         else "invalid_metadata" if error.code.endswith("_invalid_metadata") else "invalid_original")
            return result
        module, title = str(payload.module), str(payload.title)
        if current_path is None:
            result.path = document_path(module, issued_id, title, paths)
        elif is_new_document_path(current_path, module, issued_id, title):
            result.path = current_path
        else:
            result.issue("identity_conflict")
            return result
    else:
        result.path = current_path
        if parsed.kind != "parkd":
            result.issue("invalid_metadata")
            return result
        if current_raw is None or current_path is None or payload.target_document_id is None:
            result.issue("target_missing")
            return result
        current = parse_document(current_raw, allow_tables=True)
        incoming = parsed.document
        if (incoming is None or incoming.metadata.get("id") != payload.target_document_id
                or current.metadata.get("id") != payload.target_document_id):
            result.issue("identity_conflict")
            return result
        if incoming.metadata.get("module") != current.metadata.get("module"):
            result.issue("module_mismatch")
            return result
        old_ids = [block.id for block in current.blocks if block.id]
        new_ids = [block.id for block in incoming.blocks if block.id]
        if len(new_ids) != len(set(new_ids)):
            result.issue("duplicate_block")
            return result
        if set(old_ids) != set(new_ids):
            result.issue("block_set")
            return result
        projected = raw
    document = parse_document(projected, allow_tables=True)
    if len(projected) > 8 * 1024 * 1024:
        result.issue("operation_size")
        return result
    result.projected = projected
    result.title = str(document.metadata.get("title", ""))[:512]
    result.counts.update(projected_bytes=len(projected), block_count=len(document.blocks),
                         unsupported_count=sum(block.kind == "unsupported/raw" for block in document.blocks))
    before = parse_document(current_raw, allow_tables=True).blocks if current_raw is not None else ()
    result.counts["changed_blocks"] = sum(old is None or new is None or (old.id, old.digest) != (new.id, new.digest)
        for old, new in zip_longest(before, document.blocks))
    result.mutation = {"format_version": 1, "request_id": payload.request_id, "mode": payload.mode,
        "document_id": result.document_id, "path": result.path,
        "expected_digest": hashlib.sha256(current_raw).hexdigest() if current_raw is not None else None,
        "sha256": hashlib.sha256(projected).hexdigest(), "size_bytes": len(projected), "source_base64": base64.b64encode(projected).decode("ascii")}
    return result
