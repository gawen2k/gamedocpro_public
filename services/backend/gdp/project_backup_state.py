"""Portable private project state, without recovery or host execution authority.

Archive hashes prove captured bytes. Existing project HMACs and queue references
are checked independently; no store recovery, upload reclaimer or AI is started.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Protocol

from gdp.blob_files import FileSnapshot, regular_file
from gdp.contracts import canonical_json
from gdp.project_config import ProjectError, make_private, safe_path
from gdp.storage import MAX_COMMIT_RECEIPTS, WorkspaceStorage, valid_saved_at

_HASH = re.compile(r"[a-f0-9]{64}\Z")
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})\Z")
_EXCLUDED_ROOTS = {"search-cache", "ai-execution"}
_HOST_FILES = {"storage.lock", "restore-binding.json", "restore-stopped.json"}
_SIGNED = {
    "question-jobs": "question.key", "summary-jobs": "summary.key", "proposals": "proposal.key",
    "row-proposals": "row-proposal.key", "codex-tag-proposals": "codex-tag-proposal.key",
    "simple-command-proposals": "simple-command-proposal.key",
    "sheet-schema-reviews": "sheet-schema-review.key",
    "codex-row-proposals": "codex-row-proposal.key", "document-proposals": "document-proposal.key",
    "block-proposals": "block-proposal.key", "document-merges": "document-merge.key",
    "document-splits": "document-split.key", "block-transfers": "block-transfer.key",
    "block-history-reverts": "block-history-revert.key", "cell-history-reverts": "cell-history-revert.key",
    "media-history-reverts": "media-history-revert.key", "sheet-imports": "sheet-import.key",
    "document-imports": "document-import.key", "contexts": "context.key",
    "ai-settings": "ai-settings.key", "ai-application-policy": "ai-application-policy.key",
}


class StateBudget(Protocol):
    def check(self) -> None: ...
    def account(self, size: int, *, phase: str = "state", total: int = 0) -> None: ...


def _fail(code: str = "state_invalid") -> ProjectError:
    return ProjectError("project_backup_" + code, "프로젝트 복구 상태와 원래 증거의 연결을 확인할 수 없습니다. 원본은 보존됩니다.", 409)


def _excluded(relative: str) -> bool:
    parts = relative.split("/")
    return (parts[0] in _EXCLUDED_ROOTS or relative in _HOST_FILES
            or parts[-1] == "lease.lock" and (parts[0] == "uploads" or parts[0] in _SIGNED)
            or parts[-1].endswith(".lease") and parts[0] in _SIGNED)


def _catalog(root: Path, budget: StateBudget) -> dict[str, tuple[int, ...]]:
    from gdp.project_backup_archive import archive_path, stamp, MAX_FILES, MAX_FILE_BYTES
    result: dict[str, tuple[int, ...]] = {}
    if not root.exists():
        return result
    stamp(root)
    folded: set[str] = set()
    def walk(folder: Path, prefix: str = "") -> None:
        budget.check()
        with os.scandir(folder) as entries:
            items = sorted(entries, key=lambda item: item.name)
        for item in items:
            relative = prefix + item.name
            if _excluded(relative):
                continue
            if item.name.casefold() in {"auth.json", "credentials.json", "credentials", "project-restore-seal.key"}:
                raise _fail("unexpected_credentials")
            archive_path(relative)
            if relative.casefold() in folded:
                raise _fail("path_collision")
            folded.add(relative.casefold())
            info = stamp(folder / item.name)
            if os.name != "nt" and info[2] & 0o077:
                raise _fail("state_permissions")
            if stat.S_ISDIR(info[2]):
                walk(folder / item.name, relative + "/")
            else:
                if info[4] > MAX_FILE_BYTES or len(result) >= MAX_FILES:
                    raise _fail("state_limit")
                result[relative] = info
    walk(root)
    return result


_JOURNAL_FIELDS = {"version", "repo", "generation", "baseline", "managed", "initial_dirty", "pending", "problem"}
_JOURNAL_OPTIONAL = {"local_contributor", "commit_receipts", "initial_dirty_rule"}
_ENTRY_FIELDS = {"operation_id", "request_id", "key", "fingerprint", "message", "generation", "files", "expected", "saved"}
_ENTRY_OPTIONAL = {"contributor", "saved_at"}


def _contributor(value: object) -> None:
    if value is not None:
        WorkspaceStorage._contributor_name(value)


def _commit_receipts(values: object) -> None:
    """Recent commit results kept for idempotent retries (``WorkspaceStorage.commit_selected``)."""
    if not isinstance(values, list) or len(values) > MAX_COMMIT_RECEIPTS:
        raise ValueError("commit receipt shape")
    keys: set[str] = set()
    for receipt in values:
        result = receipt["result"]
        if (set(receipt) != {"key", "fingerprint", "result"} or set(result) != {"commit_oid", "paths", "operations"}
                or any(not isinstance(receipt[name], str) or not _HASH.fullmatch(receipt[name]) for name in ("key", "fingerprint"))
                or not isinstance(result["commit_oid"], str) or not _OID.fullmatch(result["commit_oid"])
                or not isinstance(result["paths"], list) or any(not isinstance(path, str) for path in result["paths"])
                or not isinstance(result["operations"], list) or receipt["key"] in keys):
            raise ValueError("commit receipt shape")
        keys.add(receipt["key"])
        for operation in result["operations"]:
            if (set(operation) != {"operation_id", "request_id", "generation"}
                    or type(operation["generation"]) is not int or operation["generation"] < 0):
                raise ValueError("commit receipt operation")
            WorkspaceStorage._text(operation["operation_id"])
            WorkspaceStorage._text(operation["request_id"])


def _summary(state: Path, repo: Path, captured_repo: str, budget: StateBudget) -> dict[str, Any]:
    path = state / "storage.json"
    if not path.exists():
        return {"journal_sha256": None, "pending_count": 0, "saved": True, "problem": None}
    with regular_file(path, private=True) as handle:
        raw = handle.read(64 * 1024**2 + 1)
    if len(raw) > 64 * 1024**2:
        raise _fail()
    try:
        journal = json.loads(raw)
        if (set(journal) - _JOURNAL_OPTIONAL != _JOURNAL_FIELDS
                or journal["version"] != 1 or journal["repo"] != captured_repo
                or type(journal["generation"]) is not int or journal["generation"] < 0
                or not isinstance(journal["baseline"], dict) or not _OID.fullmatch(journal["baseline"]["head"])
                or not isinstance(journal["pending"], list) or not isinstance(journal["managed"], dict)
                or not isinstance(journal["initial_dirty"], list)
                or journal["problem"] is not None and not isinstance(journal["problem"], str)):
            raise ValueError("journal shape")
        _contributor(journal.get("local_contributor"))
        _commit_receipts(journal.get("commit_receipts", []))
        if journal.get("initial_dirty_rule", 1) not in {1, 2}:
            raise ValueError("initial dirty rule")
        storage = WorkspaceStorage(repo, state)
        for relative in journal["initial_dirty"]:
            from gdp.project_backup_archive import archive_path
            # User staging may include .gitignore and arbitrary untracked files;
            # it is evidence, never a Mutation Engine write target.
            archive_path(relative)
            if ".git" in relative.split("/"):
                raise ValueError("git private path")
        for relative, digest in journal["managed"].items():
            storage._path(relative)
            if digest is not None and (not isinstance(digest, str) or not _HASH.fullmatch(digest)):
                raise ValueError("managed digest")
        requests: set[str] = set()
        keys: set[str] = set()
        generations: list[int] = []
        for entry in journal["pending"]:
            budget.check()
            if (set(entry) - _ENTRY_OPTIONAL != _ENTRY_FIELDS
                    or type(entry["saved"]) is not bool or type(entry["generation"]) is not int
                    or entry["generation"] < 0 or not isinstance(entry["files"], dict)
                    or not isinstance(entry["expected"], dict) or set(entry["files"]) != set(entry["expected"])
                    or not isinstance(entry["message"], str) or not entry["message"].strip() or "\0" in entry["message"]):
                raise ValueError("pending shape")
            _contributor(entry.get("contributor"))
            if "saved_at" in entry:
                valid_saved_at(entry["saved_at"])
            for key in ("operation_id", "request_id", "key", "fingerprint"):
                storage._text(entry[key])
            if entry["key"] in keys or entry["request_id"] in requests:
                raise ValueError("duplicate pending receipt")
            keys.add(entry["key"])
            requests.add(entry["request_id"])
            generations.append(entry["generation"])
            for relative, value in entry["files"].items():
                storage._path(relative)
                expected = entry["expected"][relative]
                if expected is not None and (not isinstance(expected, str) or not _HASH.fullmatch(expected)):
                    raise ValueError("expected digest")
                if isinstance(value, dict):
                    if set(value) != {"type", "ref", "sha256", "size", "storage_mode"} or value["type"] != "file":
                        raise ValueError("snapshot shape")
                    snapshot = FileSnapshot(state / "snapshots", value["ref"], value["sha256"], value["size"], value["storage_mode"])
                    from gdp.project_backup_archive import hash_file
                    if hash_file(snapshot.path, budget, phase="state") != (snapshot.sha256, snapshot.size):
                        raise ValueError("snapshot digest")
                    storage.snapshots._validate_media(relative, snapshot)
                elif value is not None:
                    if not isinstance(value, str):
                        raise ValueError("pending original encoding")
                    decoded = base64.b64decode(value, validate=True)
                    if base64.b64encode(decoded).decode("ascii") != value:
                        raise ValueError("pending original encoding")
        if generations != sorted(generations) or len(set(generations)) != len(generations):
            raise ValueError("generation order")
        return {"journal_sha256": hashlib.sha256(raw).hexdigest(), "pending_count": len(journal["pending"]),
                "saved": not any(not entry["saved"] for entry in journal["pending"]), "problem": journal["problem"]}
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise _fail() from error


def _noop(values: Any) -> list[dict[str, Any]]:
    """Portable no-op receipts. They never reach a commit, so the editor name stays out of the manifest."""
    if not isinstance(values, list) or len(values) > 1024 or len(canonical_json(values)) > 4 * 1024**2:
        raise _fail("receipt_limit")
    keys: set[str] = set()
    requests: set[str] = set()
    for entry in values:
        if (not isinstance(entry, dict)
                or set(entry) - _ENTRY_OPTIONAL != _ENTRY_FIELDS
                or entry["files"] != {} or entry["expected"] != {} or entry["saved"] is not True
                or type(entry["generation"]) is not int or entry["generation"] < 0):
            raise _fail()
        for field in ("operation_id", "request_id", "key", "fingerprint", "message"):
            WorkspaceStorage._text(entry[field])
        try:
            _contributor(entry.get("contributor"))
            if "saved_at" in entry:
                valid_saved_at(entry["saved_at"])
        except ValueError as error:
            raise _fail() from error
        if entry["key"] in keys or entry["request_id"] in requests:
            raise _fail()
        keys.add(entry["key"])
        requests.add(entry["request_id"])
    return [{name: copy.deepcopy(value) for name, value in entry.items() if name in _ENTRY_FIELDS} for entry in values]


def _signatures(state: Path, repo: Path, project_id: str, metadata: Mapping[str, Any], budget: StateBudget) -> None:
    # Authenticate even immutable/discarded/interrupted records. Imported keys
    # establish evidence integrity only.
    for folder, key_name in _SIGNED.items():
        root = state / folder
        if not root.exists():
            continue
        paths = sorted(root.glob("*.json"))
        if not paths:
            continue
        with regular_file(state / key_name, private=True) as handle:
            key = handle.read(33)
        if len(key) != 32:
            raise _fail()
        for path in paths:
            budget.check()
            with regular_file(path, private=True) as handle:
                raw_bytes = handle.read(160 * 1024**2 + 1)
            if len(raw_bytes) > 160 * 1024**2:
                raise _fail("state_limit")
            try:
                raw = json.loads(raw_bytes)
                signature = raw.pop("signature")
                expected = hmac.new(key, canonical_json(raw), hashlib.sha256).hexdigest()
                if not isinstance(signature, str) or not hmac.compare_digest(signature, expected) or raw.get("project_id") != project_id:
                    raise ValueError("signed state identity")
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                raise _fail() from error
    # These import records also prove original upload/mapping/projected bytes,
    # ID claims, checkpoint/receipt and action cross-links independently.
    from gdp.project_restore_binding import VerifiedProofIdentity
    from gdp.document_import_source import DocumentImportSourceStore
    from gdp.document_import_store import DocumentImportStore
    from gdp.sheet_import_source import SheetImportSourceStore
    from gdp.sheet_import_store import SheetImportStore
    identity = VerifiedProofIdentity(project_id=project_id, logical_repo=metadata["logical_repo"],
        logical_state=metadata["logical_state"], physical_repo=str(repo), physical_state=str(state), restore_id="validation", stopped=True)
    storage = WorkspaceStorage(repo, state, proof_identity=identity)
    for source_class in (SheetImportSourceStore, DocumentImportSourceStore):
        source_store = source_class(storage, project_id)
        if source_store.root.exists():
            for folder in sorted(source_store.root.iterdir()):
                budget.check()
                if folder.is_dir() and not re.fullmatch(r"\.upload_[a-f0-9]{32}", folder.name):
                    source_store.read(folder.name)
    for store_class in (SheetImportStore, DocumentImportStore):
        store = store_class(storage, project_id)
        for job_id in store.job_ids():
            budget.check()
            store.read(job_id)


def capture_state(storage: WorkspaceStorage, destination: Path, *, budget: StateBudget) -> dict[str, Any]:
    from gdp.project_backup_archive import copy_file
    from gdp.projects import read_metadata
    project_id = read_metadata(storage.repo).id
    with storage.locked():
        before = _catalog(storage.state, budget)
        make_private(destination)
        files: list[dict[str, Any]] = []
        for relative in sorted(before):
            target = destination / relative
            sha, size = copy_file(storage.state / relative, target, budget, phase="state")
            target.chmod(0o600)
            files.append({"path": "state/" + relative, "size_bytes": size, "sha256": sha, "mode": 384})
        if before != _catalog(storage.state, budget):
            raise _fail("source_changed")
        summary = _summary(destination, storage.repo, str(storage.repo), budget)
        return {"format_version": 1, "project_id": project_id, "storage_mode": "local",
            "captured_repo": str(storage.repo), "captured_state": str(storage.state),
            "logical_repo": storage.proof_repo, "logical_state": storage.proof_state,
            "inventory_digest": hashlib.sha256(canonical_json(files)).hexdigest(),
            "file_count": len(files), "total_bytes": sum(item["size_bytes"] for item in files), **summary,
            "excluded": ["search-cache", "ai-execution", "host-bindings", "process-locks"],
            "noop_receipts": _noop(list(storage._noop.values())), "_files": files,
            "_source_inventory": before}


def validate_state(stage_state: Path, stage_repo: Path, project_id: str, metadata: dict[str, Any], *, budget: StateBudget) -> None:
    from gdp.project_backup_archive import hash_file
    required = {"format_version", "project_id", "storage_mode", "captured_repo", "captured_state", "logical_repo", "logical_state",
        "inventory_digest", "file_count", "total_bytes", "journal_sha256", "pending_count", "saved", "problem", "excluded", "noop_receipts"}
    if (set(metadata) != required or metadata["format_version"] != 1 or metadata["project_id"] != project_id
            or metadata["storage_mode"] != "local"):
        raise _fail()
    for name in ("captured_repo", "captured_state", "logical_repo", "logical_state"):
        value = metadata[name]
        # Origin identity is opaque evidence; never resolve or open an old host path.
        if (not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value)
                or not (PurePosixPath(value).is_absolute() or PureWindowsPath(value).is_absolute())
                or ".." in re.split(r"[\\/]", value)):
            raise _fail()
    if metadata["excluded"] != ["search-cache", "ai-execution", "host-bindings", "process-locks"]:
        raise _fail()
    files = []
    for relative in sorted(_catalog(stage_state, budget)):
        sha, size = hash_file(stage_state / relative, budget, phase="state")
        files.append({"path": "state/" + relative, "size_bytes": size, "sha256": sha, "mode": 384})
    if (len(files) != metadata["file_count"] or sum(item["size_bytes"] for item in files) != metadata["total_bytes"]
            or hashlib.sha256(canonical_json(files)).hexdigest() != metadata["inventory_digest"]
            or _summary(stage_state, stage_repo, metadata["captured_repo"], budget) != {key: metadata[key] for key in ("journal_sha256", "pending_count", "saved", "problem")}):
        raise _fail()
    _noop(metadata["noop_receipts"])
    _signatures(stage_state, stage_repo, project_id, metadata, budget)


def final_check_state(storage: WorkspaceStorage, metadata: dict[str, Any], *, budget: StateBudget) -> None:
    from gdp.project_backup_archive import hash_file
    with storage.locked():
        if metadata["_source_inventory"] != _catalog(storage.state, budget) or _noop(list(storage._noop.values())) != metadata["noop_receipts"]:
            raise _fail("source_changed")
        for item in metadata["_files"]:
            relative = item["path"][6:]
            sha, size = hash_file(storage.state / relative, budget, phase="state")
            if (sha, size) != (item["sha256"], item["size_bytes"]):
                raise _fail("source_changed")
        if metadata["_source_inventory"] != _catalog(storage.state, budget):
            raise _fail("source_changed")
