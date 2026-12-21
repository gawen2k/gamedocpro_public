"""Private whole-MD authority using the existing common planner and coordinator.

No raw operation is added to ChangeSet or any provider capability. Only this
entry can place independently validated whole bytes into a common _Plan.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field, model_validator

from gdp.contracts import ChangeSet, Digest, Id, StrictModel, canonical_json, new_id, require_prefix
from gdp.document_import_codec import parse_source
from gdp.document_import_source import MAX_DOCUMENT_BYTES
from gdp.document_names import is_new_document_path
from gdp.project_config import ProjectError

if TYPE_CHECKING:
    from gdp.mutation import MutationEngine, _Plan
    from gdp.resource_index import ResourceIndex

MAX_BASE64_CHARACTERS = 4 * ((MAX_DOCUMENT_BYTES + 2) // 3)
MAX_ENVELOPE_BYTES = 16 * 1024 * 1024


def _fail(code: str = "invalid_envelope", status: int = 422) -> None:
    raise ProjectError("document_import_" + code, "가져오기 원본·고정 ID·현재 버전을 확인해 주세요.", status)


class _Envelope(StrictModel):
    format_version: Literal[1]
    request_id: Id
    mode: Literal["new", "replace"]
    document_id: Id
    path: str = Field(min_length=1, max_length=4096)
    expected_digest: Digest | None
    sha256: Digest
    size_bytes: int = Field(ge=0, le=MAX_DOCUMENT_BYTES)
    source_base64: str = Field(max_length=MAX_BASE64_CHARACTERS)

    @model_validator(mode="after")
    def identity(self) -> _Envelope:
        require_prefix(self.request_id, "req")
        require_prefix(self.document_id, "doc")
        if (self.mode == "new") != (self.expected_digest is None):
            raise ValueError("raw document version differs")
        return self


def doc_import_payload(envelope: dict[str, Any]) -> tuple[dict[str, Any], str]:
    try:
        value = _Envelope.model_validate(envelope)
        raw = value.model_dump(mode="json")
        encoded = canonical_json(raw)
        if len(encoded) > MAX_ENVELOPE_BYTES:
            _fail("operation_size", 413)
        # A public ChangeSet's early replay lookup must never share this private
        # entry's authority, even if a caller supplies an identical JSON object.
        fingerprint = hashlib.sha256(b"parkd-document-import-v1\0" + encoded).hexdigest()
        _decode(raw)
        return raw, fingerprint
    except ProjectError:
        raise
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError) as error:
        raise ProjectError("document_import_invalid_envelope", "가져오기 원본 전달 형식을 확인해 주세요.", 422) from error


def _decode(raw: dict[str, Any]) -> bytes:
    text = raw["source_base64"]
    if len(text) != 4 * ((raw["size_bytes"] + 2) // 3):
        _fail()
    try:
        source = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ProjectError("document_import_invalid_envelope", "정규 base64 원본이 필요합니다.", 422) from error
    if (len(source) != raw["size_bytes"] or base64.b64encode(source).decode("ascii") != text
            or hashlib.sha256(source).hexdigest() != raw["sha256"]):
        _fail()
    parsed = parse_source(source)
    if parsed.kind != "parkd" or parsed.errors or parsed.document is None:
        _fail("invalid_original")
    if parsed.document.metadata.get("id") != raw["document_id"]:
        _fail("identity_conflict")
    return source


def _plan(engine: MutationEngine, raw: dict[str, Any], originals: ResourceIndex | None = None) -> _Plan:
    from gdp.mutation import _Plan, _module, _status

    source = _decode(raw)
    parsed = parse_source(source).document
    assert parsed is not None
    if originals is not None and (originals.storage.repo != engine.storage.repo or originals.storage.state != engine.storage.state):
        _fail("foreign_context", 409)
    index = originals if originals is not None else engine._index()
    document_id, path = raw["document_id"], raw["path"]
    original = index.documents.get(document_id)
    if raw["mode"] == "new":
        module = _module(str(parsed.metadata["module"]))
        if not is_new_document_path(path, module, document_id, str(parsed.metadata["title"])) or original is not None:
            _fail("identity_conflict", 409)
        if any(block.id for block in parsed.blocks):
            _fail("embedded_id")
        if path in index.files or engine.storage.read_file(path) is not None:
            _fail("path_exists", 409)
    else:
        if original is None:
            _fail("target_missing", 404)
        resource = index.get(document_id, "doc")
        if resource.path != path or original.diagnostics or original.metadata.get("id") != document_id:
            _fail("identity_conflict", 409)
        if original.digest != raw["expected_digest"]:
            _fail("source_changed", 412)
        if parsed.metadata.get("module") != original.metadata.get("module"):
            _fail("module_mismatch", 409)
        old_ids = [block.id for block in original.blocks if block.id]
        new_ids = [block.id for block in parsed.blocks if block.id]
        if len(new_ids) != len(set(new_ids)) or set(new_ids) != set(old_ids):
            _fail("block_set", 409)
        _status(str(original.metadata["status"]), str(parsed.metadata["status"]))
    # The neutral metadata operation performs ordinary target/read/final
    # validation without rendering a header or replacing any source byte.
    changes = ChangeSet.model_validate({"format_version": 1, "change_set_id": "changeset_" + hashlib.sha256(canonical_json(raw)).hexdigest()[:32],
        # i18n-ignore: change summary stored in history
        "request_id": raw["request_id"], "summary": "검토한 MD 원문 가져오기", "reason": None,
        "read_set": [] if original is None else [{"resource_id": document_id, "digest": original.digest}],
        "operations": [{"op": "patch_metadata", "resource_id": document_id,
            "expected_digest": original.digest if original is not None else raw["sha256"], "patch": {}}], "warnings": []})
    plan = _Plan(index, changes, set(engine._registry()["issued"]))
    if raw["mode"] == "new":
        plan._new(document_id, "doc")
        plan.paths[document_id] = path
    plan.docs[document_id] = source
    plan.affected.add(document_id)
    plan.run()
    if plan.files != ({} if original is not None and original.source == source else {path: source}):
        _fail("scope", 409)
    return plan


def preview_document_import(engine: MutationEngine, envelope: dict[str, Any], *, originals: ResourceIndex | None = None) -> dict[str, Any]:
    raw, _ = doc_import_payload(envelope)
    with engine.storage.locked():
        plan = _plan(engine, raw, originals)
        return {"files": dict(plan.files), "required_files": sorted(plan.required_files)}


def apply_document_import(engine: MutationEngine, envelope: dict[str, Any], *, idempotency_key: str,
    authorize: Callable[[], None] | None = None, publish_authorize: Callable[[], None] | None = None) -> dict[str, Any]:
    check = authorize or (lambda: None)
    current_authority = publish_authorize or authorize or (lambda: None)
    check()
    try:
        raw, fingerprint = doc_import_payload(envelope)
        if not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 200:
            _fail("idempotency_key")
        with engine.storage.locked():
            check()
            previous = engine.storage.lookup(idempotency_key, raw["request_id"], fingerprint)
            if previous is not None:
                return {**previous, "id_map": {}, "resource_ids": [raw["document_id"]]}
            plan = _plan(engine, raw)
            expected = {path: plan.index.file_digest(path) for path in plan.required_files}
            for path in plan.files:
                if path not in expected:
                    expected[path] = engine.storage.file_digest(path)
                    if expected[path] is not None and path not in plan.index.files:
                        _fail("path_exists", 409)
            result = engine.storage.save(plan.files, expected, operation_id=new_id("op"), request_id=raw["request_id"],
                idempotency_key=idempotency_key, fingerprint=fingerprint,
                # i18n-ignore: Git commit message stored in history
                message=f"검토한 MD 원문 가져오기\n\nActor: user\nResource-IDs: {raw['document_id']}",
                authorize=authorize, publish_authorize=publish_authorize)
            # Keep the cached view as the predecessor of an incremental rebuild.
            return {**result, "id_map": {}, "resource_ids": sorted(plan.affected)}
    finally:
        current_authority()
