"""Pure signed-review values and actual temporary original-file/Git cases."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from git_commit_helpers import commit_pending

from gdp.block_history_revert_checkpoint import readonly_batch
from gdp.block_history_revert_contracts import (
    BlockHistoryRevertEnvelope, BlockHistoryRevertPrepareInput, BlockHistoryRevertView,
)
from gdp.block_history_revert_logic import changes_for, materialized, prepare_fingerprint, preview_for
from gdp.block_history_revert_service import BlockHistoryRevertService
from gdp.codec import parse_document
from gdp.contracts import json_digest, new_id
from gdp.history_contracts import DocumentHistoryDetail
from gdp.history_projection import document_change, document_version, snapshot_from_versions
from gdp.mutation import MutationEngine
from gdp.storage import WorkspaceStorage
from test_mutation import changes, git


def revert_source(body: str = "체력 100, 야간에는 제외.\n", *, document_id: str = "doc_history", block_id: str = "blk_history") -> bytes:
    return (
        f"---\nformat_version: 1\nid: {document_id}\ntitle: 기획 원문\nmodule: combat\n"
        "status: draft\nsummary: 원문 보존\ntags: []\naliases: []\nrelated_ids: []\n---\n\n"
        f":::gd-block{{#{block_id}}}\n{body}:::\n\n"
        f":::gd-block{{#{block_id}_other}}\n다른 블록 777, 예외를 그대로 보존.\n:::\n"
    ).encode()


def blob_oid(source: bytes) -> str:
    return hashlib.sha1(b"blob " + str(len(source)).encode() + b"\0" + source).hexdigest()


def contract_record() -> dict[str, Any]:
    before, after = revert_source(), revert_source("체력 110, 야간에는 제외.\n")
    path = "docs/combat/doc_history.md"
    previous = document_version(path, blob_oid(before), before)
    current = document_version(path, blob_oid(after), after)
    comparison = document_change("doc_history", snapshot_from_versions([previous]), snapshot_from_versions([current]))
    history = DocumentHistoryDetail(project_id="proj_revert", document_id="doc_history", head_oid="3" * 40,
        commit={"commit_oid": "2" * 40, "parent_oids": ["1" * 40], "author_name": "기획자", "author_email": "planner@example.test",
            "authored_at": "2026-10-15T02:00:00Z", "committer_name": "ParkD", "committed_at": "2026-10-15T02:00:01Z",
            "message": "체력 조정\n", "subject": "체력 조정"}, parent_oid="1" * 40,
        **comparison, raw_diff="actual fixture body diff\n", shallow=False)
    payload = BlockHistoryRevertPrepareInput(request_id="req_prepare", head_oid=history.head_oid, commit_oid=history.commit.commit_oid,
        block_id="blk_history", expected_document_digest=current["digest"])
    envelope = BlockHistoryRevertEnvelope(project_id="proj_revert", document_id="doc_history", input=payload, history=history,
        current_path=path, current_source=after.decode(), source_digest=current["digest"], current_block=current["blocks"][0])
    change_set = changes_for(envelope).model_dump(mode="json", exclude_unset=True)
    diff = "".join(__import__("difflib").unified_diff(after.decode().splitlines(keepends=True), before.decode().splitlines(keepends=True),
                                                   fromfile=path, tofile=path))
    actual = {"change_set": change_set, "id_map": {}, "changed_paths": [path], "resource_ids": ["doc_history"],
              "diffs": [{"path": path, "diff": diff}], "warnings": [], "generation": 1}
    preview = preview_for(envelope, actual)
    view = BlockHistoryRevertView(id=BlockHistoryRevertService.job_id("proj_revert", payload.request_id), project_id="proj_revert",
        document_id="doc_history", block_id="blk_history", request_id=payload.request_id, preview_digest=preview.digest,
        revision=1, status="ready", freshness="current", created_at="2026-10-15T02:03:00Z", preview=preview)
    return {"format_version": 1, "project_id": "proj_revert", "view": view.model_dump(mode="json"),
        "envelope": envelope.model_dump(mode="json"), "change_set": change_set, "engine_preview": actual,
        "prepared_document": materialized(envelope).decode(), "fingerprint": prepare_fingerprint("proj_revert", "doc_history", payload),
        "key_hash": hashlib.sha256(b"prepare-history-revert-key").hexdigest(), "actions": {}, "apply_intent": None}


@dataclass
class RevertCase:
    engine: MutationEngine
    project_id: str
    document_id: str
    block_id: str
    original_source: bytes
    applied_source: bytes
    commit_oid: str
    head_oid: str

    @property
    def service(self) -> BlockHistoryRevertService:
        return BlockHistoryRevertService(self.engine, self.project_id)

    def payload(self, *, request_id: str | None = None) -> BlockHistoryRevertPrepareInput:
        return BlockHistoryRevertPrepareInput(request_id=request_id or new_id("req"), head_oid=self.head_oid,
            commit_oid=self.commit_oid, block_id=self.block_id, expected_document_digest=hashlib.sha256(self.applied_source).hexdigest())

    def prepare(self, *, key: str = "prepare-history-revert-key") -> BlockHistoryRevertView:
        value = self.service.prepare(self.document_id, self.payload(), key=key)
        assert isinstance(value, BlockHistoryRevertView), value
        return value


@pytest.fixture
def revert_case(tmp_path: Path) -> RevertCase:
    repo = tmp_path / "originals"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture planner")
    git(repo, "config", "user.email", "fixture@example.test")
    path = repo / "docs/combat/doc_history.md"
    path.parent.mkdir(parents=True)
    before = revert_source()
    path.write_bytes(before)
    other = path.parent / "doc_other.md"
    other.write_bytes(revert_source("다른 문서의 원문 999.\n", document_id="doc_other", block_id="blk_other"))
    git(repo, "add", "--", "docs/combat/doc_history.md", "docs/combat/doc_other.md")
    git(repo, "commit", "-qm", "원문 기록")
    engine = MutationEngine(WorkspaceStorage(repo, tmp_path / "private-state"))
    block = next(block for block in parse_document(before).blocks if block.id == "blk_history")
    applied = engine.apply(changes({"op": "replace_block", "resource_id": "doc_history", "block_id": "blk_history",
        "expected_digest": block.digest, "body": "체력 110, 야간에는 제외.\n"}), idempotency_key="historic-body-edit-key")
    assert applied["saved"]
    commit_pending(engine.storage)
    head = git(repo, "rev-parse", "HEAD")
    # Seed the current index before boundary tests. Subsequent views still use
    # readonly_batch and fresh raw-byte comparisons at the actual publication.
    with readonly_batch(engine.storage):
        engine._index()
    return RevertCase(engine, "proj_revert", "doc_history", "blk_history", before, path.read_bytes(), head, head)


def snapshot(case: RevertCase) -> dict[str, Any]:
    repo, state = case.engine.storage.repo, case.engine.storage.state
    return {"head": git(repo, "rev-parse", "HEAD"), "index": (repo / ".git/index").read_bytes(),
        "originals": {path.relative_to(repo).as_posix(): path.read_bytes() for path in repo.rglob("*")
                      if path.is_file() and ".git" not in path.relative_to(repo).parts},
        "journal": (state / "storage.json").read_bytes() if (state / "storage.json").exists() else None}
