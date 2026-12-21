"""Restore documents and media whose deletion is saved but not committed (ADR 0120 되살리기).

A deletion is an ordinary uncommitted save. Undoing it outside the app (``git checkout``)
looks like an external change and stops the project for recovery, so the app restores
instead: it reads the recorded HEAD's exact bytes for the document file, the asset metadata
and, when it is gone, the media content file (LFS resolved and verified), and saves them
through the common Mutation Engine plan as one new uncommitted save. The restored files
equal HEAD, so the changes screen shows them as unchanged and committing them records nothing.

Only a resource whose source file the pending queue deletes and HEAD still has can come
back; a committed deletion, a resource that exists again, a document whose blocks now live
elsewhere, or a restore that would leave a reference to something still deleted is refused
with nothing saved. The web (``POST /restorations``) and MCP (``edit_documents``
``restore_deleted``) share this module.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from gdp.codec import parse_document
from gdp.contracts import Asset, canonical_json, new_id
from gdp.document_edit_mutation import _change_set
from gdp.document_names import is_document_path, source_document_id
from gdp.project_config import ProjectError
from gdp.reference_graph import link_destinations, parse_link

if TYPE_CHECKING:
    from gdp.blob_files import FileSnapshot
    from gdp.mutation import MutationEngine, _Plan
    from gdp.resource_index import ResourceIndex

RestoreKind = Literal["document", "media"]
MAX_RESTORED_DOCUMENTS = 20
MAX_RESTORED_MEDIA = 100
_DOMAIN = b"parkd-restore-deleted-v1\0"
_ID = r"[a-z]+_[A-Za-z0-9][A-Za-z0-9_-]*"
_ASSET_PATH = re.compile(rf"assets/meta/(asset_[A-Za-z0-9][A-Za-z0-9_-]*)\.json\Z")
_REDIRECT_PATH = re.compile(rf"redirects/({_ID})\.json\Z")
_MAX_LISTED = 50


def _fail(code: str, message: str, status: int = 409, details: dict[str, object] | None = None) -> None:
    raise ProjectError(code, message, status, details=details)


def deleted_resource(path: str, source: bytes | None) -> tuple[RestoreKind, str] | None:
    """The document or asset a deleted source path belongs to, else ``None`` (content files, redirects).

    A document is identified by the ID inside HEAD's original (``source``), never by its file
    name, which may carry the title (ADR 0126)."""
    if is_document_path(path):
        document_id = source_document_id(source)
        return ("document", document_id) if document_id is not None else None
    if match := _ASSET_PATH.fullmatch(path):
        return "media", match[1]
    return None


def head_title(kind: RestoreKind, source: bytes | None) -> str:
    """The title recorded in HEAD's document front matter or asset metadata, best effort."""
    if source is None:
        return ""
    try:
        if kind == "document":
            return str(parse_document(source, allow_tables=True).metadata.get("title", ""))
        raw = json.loads(source)
        return str(raw.get("title", "")) if isinstance(raw, dict) else ""
    except (ValueError, TypeError, UnicodeDecodeError):
        return ""


class _Candidates:
    """Pending deletions of the recorded HEAD, read lazily under the caller's project lock."""

    def __init__(self, engine: MutationEngine) -> None:
        self.storage = engine.storage
        self.head, deleted = self.storage.pending_deletions()
        self.paths: dict[str, str] = {}
        self.kinds: dict[str, RestoreKind] = {}
        self.redirects: dict[str, str] = {}
        self._sources: dict[str, bytes] = dict(self.storage.document_sources(
            self.head, sorted(path for path in deleted if is_document_path(path))))
        for path in sorted(deleted):
            if target := deleted_resource(path, self._sources.get(path)):
                self.kinds[target[1]], self.paths[target[1]] = target[0], path
            elif match := _REDIRECT_PATH.fullmatch(path):
                self.redirects[match[1]] = path
        self._blocks: dict[str, str] | None = None

    def source(self, path: str) -> bytes:
        if path not in self._sources:
            content = self.storage.read_at_commit(self.head, path)
            if content is None:
                _fail("restore_not_pending", "HEAD에서 원본을 읽지 못했습니다. 변경 목록을 새로 고쳐 주세요.", 409,
                      {"path": path})
            assert content is not None
            self._sources[path] = content
        return self._sources[path]

    def block_owner(self, block_id: str) -> str | None:
        """The pending-deleted document that held ``block_id`` in HEAD, if any."""
        if self._blocks is None:
            self._blocks = {}
            for resource_id, kind in self.kinds.items():
                if kind != "document":
                    continue
                try:
                    document = parse_document(self.source(self.paths[resource_id]), allow_tables=True)
                except (ProjectError, ValueError, UnicodeDecodeError):
                    continue
                for block in document.blocks:
                    if block.id:
                        self._blocks[block.id] = resource_id
        return self._blocks.get(block_id)


def _targets(document: Any, project_id: str) -> tuple[set[str], set[str]]:
    """(hard references the engine verifies, fixed-ID link targets) of one parsed document."""
    hard: set[str] = set()
    links: set[str] = set()
    related = document.metadata.get("related_ids")
    if isinstance(related, list):
        hard.update(value for value in related if isinstance(value, str))
    for block in document.blocks:
        if block.kind == "gd-media":
            hard.add(block.attrs["asset"])
        elif block.kind == "gd-sheet":
            hard.add(block.attrs["sheet"])
            if block.attrs.get("view"):
                hard.add(block.attrs["view"])
        for destination in link_destinations(block.body):
            target = parse_link(destination, project_id)
            if target is not None:
                links.add(target.target_id)
    return hard, links


def _restore_plan(engine: MutationEngine, project_id: str, candidates: _Candidates, outcome: dict[str, Any],
                  index: ResourceIndex, issued: set[str], payload: dict[str, Any]) -> _Plan:
    from gdp.mutation import _Plan

    items: list[dict[str, str]] = payload["items"]
    existing = [item["id"] for item in items if item["id"] in index.resources]
    if existing:
        _fail("resource_exists", "같은 ID의 자료가 지금 프로젝트에 있어 되살릴 수 없습니다.", 409,
              {"ids": existing})
    not_pending = [item["id"] for item in items if candidates.kinds.get(item["id"]) != item["kind"]]
    if not_pending:
        _fail("restore_not_pending", "커밋 전에 지운 문서·미디어만 되살릴 수 있습니다. 커밋한 삭제는 이력 화면에서 "
              "확인해 주세요.", 409, {"ids": not_pending})
    restoring = {item["id"] for item in items}
    documents: dict[str, tuple[str, bytes, Any]] = {}
    assets: dict[str, tuple[str, bytes, dict[str, Any]]] = {}
    for item in items:
        path = candidates.paths[item["id"]]
        source = candidates.source(path)
        if item["kind"] == "document":
            document = parse_document(source, allow_tables=True)
            if document.metadata.get("id") != item["id"]:
                _fail("restore_invalid", "HEAD 문서의 ID가 파일 이름과 달라 되살릴 수 없습니다.", 409, {"id": item["id"]})
            documents[item["id"]] = path, source, document
        else:
            raw = json.loads(source)
            Asset.model_validate(raw)
            if raw["id"] != item["id"]:
                _fail("restore_invalid", "HEAD 미디어 정보의 ID가 파일 이름과 달라 되살릴 수 없습니다.", 409, {"id": item["id"]})
            assets[item["id"]] = path, source, raw
    # Blocks of a restored document must not live elsewhere now (moved out before the delete).
    conflicts = {block.id: index.blocks[block.id][0] for _, _, document in documents.values()
                 for block in document.blocks if block.id and block.id in index.blocks}
    if conflicts:
        _fail("block_conflict", "되살릴 문서의 블록이 지금 다른 문서에 있습니다. 그 블록을 옮기거나 지운 뒤 다시 "
              "시도해 주세요.", 409, {"block_ids": sorted(conflicts), "documents": dict(sorted(conflicts.items())),
                                 "total": len(conflicts)})
    restored_blocks = {block.id for _, _, document in documents.values() for block in document.blocks if block.id}
    required: dict[str, RestoreKind] = {}
    missing: set[str] = set()
    redirects: dict[str, tuple[str, bytes]] = {}
    for document_id, (_, _, document) in documents.items():
        hard, links = _targets(document, project_id)
        if document_id in candidates.redirects:
            redirect_path = candidates.redirects[document_id]
            redirect_source = candidates.source(redirect_path)
            redirects[document_id] = redirect_path, redirect_source
            hard.add(str(json.loads(redirect_source)["redirect_id"]))
        for target in sorted(hard | links):
            if target in index.resources or target in restoring or target in restored_blocks:
                continue
            if target in index.blocks:
                continue
            owner = target if target in candidates.kinds else candidates.block_owner(target)
            if owner is not None and owner not in restoring:
                required[owner] = candidates.kinds[owner]
            elif owner is None and target in hard:
                missing.add(target)
    if required:
        listed = [{"kind": kind, "id": resource_id} for resource_id, kind in sorted(required.items())]
        _fail("restore_requires", "되살릴 문서가 커밋 전에 함께 지운 자료를 참조합니다. 그 자료도 함께 되살려 주세요.",
              409, {"ids": sorted(required), "items": listed[:_MAX_LISTED], "total": len(listed)})
    if missing:
        _fail("restore_blocked", "되살릴 문서가 프로젝트에 없는 자료를 참조해 되살릴 수 없습니다.", 409,
              {"missing_ids": sorted(missing)[:_MAX_LISTED], "total": len(missing)})
    change_set = _change_set(payload["request_id"], payload["summary"], [{
        "op": "patch_metadata", "resource_id": items[0]["id"], "expected_digest": "0" * 64, "patch": {}}], [],
        domain=_DOMAIN)
    plan = _Plan(index, change_set, issued)
    # No public operation runs: the restored originals are placed directly and the plan's final
    # validation (block uniqueness, embeds, related IDs, assets) judges them like any save.
    plan.change_set = change_set.model_copy(update={"operations": []})
    for document_id, (path, source, document) in documents.items():
        plan.docs[document_id] = source
        plan.paths[document_id] = path
        plan.kinds[document_id] = "doc"
        plan.ids.update({document_id, *(block.id for block in document.blocks if block.id)})
        plan.affected.add(document_id)
    for asset_id, (path, _, raw) in assets.items():
        plan.raw[asset_id] = raw
        plan.paths[asset_id] = path
        plan.kinds[asset_id] = "asset"
        plan.ids.add(asset_id)
        plan.affected.add(asset_id)
        plan.restored.add(asset_id)
    plan.run()
    for asset_id, (path, source, _) in assets.items():
        plan.files[path] = source  # HEAD's exact bytes, not a re-serialization
    for path, source in redirects.values():
        plan.files[path] = source
    blobs: dict[str, tuple[str, int]] = {}
    for asset_id, (_, _, raw) in assets.items():
        blob = raw["blob"]
        blob_path = f"assets/blobs/{blob['sha256'][:2]}/{blob['sha256']}.{blob['extension']}"
        current = engine.storage.file_digest(blob_path)
        if current is None:
            blobs[blob_path] = blob["sha256"], int(blob["size_bytes"])
        elif current != blob["sha256"]:
            _fail("asset_blob_missing", "미디어 내용 파일이 손상돼 되살릴 수 없습니다.", 409, {"asset_id": asset_id})
    missing_blobs = sorted(set(blobs) - engine.storage.head_paths(sorted(blobs)))
    if missing_blobs:
        _fail("asset_blob_missing", "HEAD에 미디어 내용 파일이 없어 되살릴 수 없습니다.", 409, {"paths": missing_blobs})
    allowed = {path for path, _, _ in documents.values()} | {path for path, _, _ in assets.values()}
    allowed |= {path for path, _ in redirects.values()}
    if set(plan.files) - allowed:
        _fail("restore_scope", "되살리기가 다른 원본을 바꾸려 해 저장하지 않았습니다.", 409)
    outcome.update(restored_document_ids=sorted(documents), restored_asset_ids=sorted(assets), blobs=blobs,
                   restored_paths=sorted({*plan.files, *blobs}))
    return plan


def restore_deleted(engine: MutationEngine, project_id: str, payload: dict[str, Any], *, idempotency_key: str,
                    authorize: Callable[[], None], dry_run: bool) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Restore the listed resources from HEAD as one uncommitted save, or only check (``dry_run``).

    ``payload`` is ``{"request_id", "summary", "items": [{"kind", "id"}]}``. Returns the storage
    receipt (``None`` for a dry run) and the outcome (restored IDs and paths; empty when a
    request is replayed). A dry run reads HEAD and checks everything a save does, without
    capturing media or writing anything."""
    from gdp.blob_files import FileSnapshot

    items = payload["items"]
    if not items or len({item["id"] for item in items}) != len(items):
        _fail("invalid_request", "되살릴 자료를 중복 없이 하나 이상 지정해 주세요.", 422)
    if (sum(item["kind"] == "document" for item in items) > MAX_RESTORED_DOCUMENTS
            or sum(item["kind"] == "media" for item in items) > MAX_RESTORED_MEDIA):
        _fail("invalid_request", "한 번에 되살릴 수 있는 문서는 20개, 미디어는 100개까지입니다.", 422)
    fingerprint = hashlib.sha256(_DOMAIN + canonical_json(payload)).hexdigest()
    outcome: dict[str, Any] = {}
    with engine.storage.locked():
        authorize()
        if not dry_run:
            previous = engine.storage.lookup(idempotency_key, payload["request_id"], fingerprint)
            if previous is not None:
                return previous, outcome
        index = engine._index()
        candidates = _Candidates(engine)
        try:
            plan = _restore_plan(engine, project_id, candidates, outcome, index, set(engine._registry()["issued"]), payload)
        except ProjectError:
            raise
        except (ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError) as error:
            raise ProjectError("restore_invalid", "HEAD 원본이 계약에 맞지 않아 되살릴 수 없습니다.", 409) from error
        blobs: dict[str, tuple[str, int]] = outcome.pop("blobs")
        for path in plan.files:
            if engine.storage.file_digest(path) is not None:
                _fail("path_exists", "되살릴 원본 경로에 이미 파일이 있습니다.", 409, {"path": path})
        if dry_run:
            for blob_path in sorted(blobs):
                with engine.storage.open_at_commit(candidates.head, blob_path) as handle:
                    if handle is None:
                        _fail("asset_blob_missing", "HEAD에 미디어 내용 파일이 없어 되살릴 수 없습니다.", 409,
                              {"paths": [blob_path]})
            return None, outcome
        files: dict[str, bytes | FileSnapshot | None] = dict(plan.files)
        # Files the plan read (current assets a restored document embeds) are re-checked at save.
        expected: dict[str, str | None] = {path: plan.index.file_digest(path) for path in plan.required_files}
        expected.update({path: None for path in plan.files})
        captures: list[FileSnapshot] = []
        try:
            for blob_path, (sha256, size) in sorted(blobs.items()):
                mode = engine.storage.blob_storage_mode(blob_path)
                snapshot = engine.storage.capture_from_commit(candidates.head, blob_path, sha256=sha256, size=size,
                                                              storage_mode=mode)
                captures.append(snapshot)
                files[blob_path] = snapshot
                expected[blob_path] = None
                attribute_files, attribute_expected = engine.storage.media_attributes(blob_path, mode)
                files.update(attribute_files)
                expected.update(attribute_expected)
            operation_id = new_id("op")
            message = (str(payload["summary"]) + "\n\nOperation-ID: " + operation_id + "\nRequest-ID: "
                       + payload["request_id"] + "\nActor: user\nResource-IDs: " + ",".join(sorted(plan.affected)))
            result = engine.storage.save(files, expected, operation_id=operation_id, request_id=payload["request_id"],
                                         idempotency_key=idempotency_key, fingerprint=fingerprint, message=message,
                                         authorize=authorize)
        finally:
            for snapshot in captures:
                engine.storage.release_capture(snapshot)
        return result, outcome


def restore_summary(items: list[dict[str, str]]) -> str:
    """Commit-message summary naming what came back, so the changes screen shows it."""
    documents = sum(item["kind"] == "document" for item in items)
    media = len(items) - documents
    # i18n-ignore: commit summary stored in Git history
    parts = [f"문서 {documents}개" if documents else "", f"미디어 {media}개" if media else ""]  # i18n-ignore: commit summary stored in Git history
    return " · ".join(part for part in parts if part) + " 되살리기"
