"""Selected-file commits, working changes and multi-operation receipts (ADR 0111) on real temporary Git."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys

import pytest
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage, digest, trailer_groups
from test_storage import git
from test_storage import workspace as workspace

pytestmark = pytest.mark.integration


def save(storage: WorkspaceStorage, files: dict[str, bytes | None], label: str) -> dict[str, object]:
    return storage.save(
        files, {path: digest(storage.read_file(path)) for path in files},
        operation_id=f"op_{label}", request_id=f"req_{label}", idempotency_key=f"key_{label}",
        fingerprint=hashlib.sha256(json.dumps(sorted(files), ensure_ascii=False).encode() + label.encode()).hexdigest(),
        message=f"Storage {label}",
    )


def fingerprint(files: dict[str, bytes | None], label: str) -> str:
    return hashlib.sha256(json.dumps(sorted(files), ensure_ascii=False).encode() + label.encode()).hexdigest()


def head(workspace: WorkspaceStorage) -> str:
    return git(workspace.repo, "rev-parse", "HEAD").strip().decode()


def test_saves_stay_uncommitted_and_changes_list_files_with_links(workspace: WorkspaceStorage) -> None:
    before = head(workspace)
    save(workspace, {"docs/a.md": b"a1\n", "docs/c.md": b"new c\n"}, "one")
    save(workspace, {"docs/b.md": None}, "two")
    assert head(workspace) == before
    changes = workspace.working_changes()
    assert changes["head"] == before and changes["generation"] == 2
    files = {item["path"]: item for item in changes["files"]}
    assert files["docs/a.md"]["change"] == "modified" and files["docs/a.md"]["linked_paths"] == ["docs/c.md"]
    assert files["docs/c.md"]["change"] == "added" and files["docs/c.md"]["size_bytes"] == 6
    assert files["docs/b.md"]["change"] == "deleted" and files["docs/b.md"]["size_bytes"] is None
    assert files["docs/b.md"]["operation_ids"] == ["op_two"] and files["docs/b.md"]["linked_paths"] == []
    assert head(workspace) == before


def test_commit_selected_records_one_commit_with_repeated_receipts_and_keeps_the_rest(
    workspace: WorkspaceStorage,
) -> None:
    before = head(workspace)
    index = (workspace.repo / ".git/index").read_bytes()
    save(workspace, {"docs/a.md": b"a1\n"}, "one")
    save(workspace, {"docs/b.md": b"b1\n"}, "two")
    save(workspace, {"docs/a.md": b"a2\n"}, "three")
    generation = workspace.working_changes()["generation"]
    result = workspace.commit_selected(["docs/a.md"], "  전투 규칙 수정\n\n체력 조정  ", expected_generation=generation)
    oid = result["commit_oid"]
    assert [item["operation_id"] for item in result["operations"]] == ["op_one", "op_three"]
    assert git(workspace.repo, "rev-parse", f"{oid}^").strip().decode() == before
    assert git(workspace.repo, "show", f"{oid}:docs/a.md") == b"a2\n"
    assert git(workspace.repo, "show", f"{oid}:docs/b.md") == b"initial b\n"
    message = git(workspace.repo, "log", "-1", "--format=%B", oid).decode()
    assert message.startswith("전투 규칙 수정\n\n체력 조정\n\n")
    groups = trailer_groups(message)
    assert [group["Operation-ID"] for group in groups] == ["op_one", "op_three"]
    assert [group["ParkD-Generation"] for group in groups] == ["1", "3"]
    assert (workspace.repo / ".git/index").read_bytes() == index
    status = result["status"]
    assert status["pending_count"] == 1 and not status["committed"]
    assert [entry["operation_id"] for entry in json.loads((workspace.state / "storage.json").read_bytes())["pending"]] == ["op_two"]
    # The remaining operation still commits on its own.
    rest = workspace.commit_selected(["docs/b.md"], "삭제 아님", expected_generation=generation)
    single = git(workspace.repo, "log", "-1", "--format=%B", rest["commit_oid"]).decode()
    receipt, saved_line = single.rstrip("\n").rsplit("\n", 1)
    assert receipt == (
        "삭제 아님\n\nOperation-ID: op_two\nRequest-ID: req_two\n"
        f"ParkD-Idempotency-Key: {hashlib.sha256(b'key_two').hexdigest()}\n"
        f"ParkD-Fingerprint: {fingerprint({'docs/b.md': b''}, 'two')}\nParkD-Generation: 2\nParkD-Contributor: unknown")
    # The save time the queue recorded stays in the receipt (ADR 0130).
    assert re.fullmatch(r"ParkD-Saved-At: [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}\.[0-9]{6}Z", saved_line)
    assert workspace.status()["committed"]


def test_lookup_finds_operation_inside_multi_operation_commit_after_state_loss(workspace: WorkspaceStorage) -> None:
    save(workspace, {"docs/a.md": b"a1\n"}, "one")
    save(workspace, {"docs/a.md": b"a2\n"}, "two")
    result = workspace.commit_selected(["docs/a.md"], "두 번 수정", expected_generation=2)
    (workspace.state / "storage.json").unlink()
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    found = restarted.lookup("key_one", "req_one", fingerprint({"docs/a.md": b""}, "one"))
    assert found is not None and found["operation_id"] == "op_one" and found["generation"] == 1
    assert found["commit_oid"] == result["commit_oid"] and found["committed"]
    second = restarted.lookup("key_two", "req_two", fingerprint({"docs/a.md": b""}, "two"))
    assert second is not None and second["operation_id"] == "op_two"
    with pytest.raises(ProjectError) as conflict:
        restarted.lookup("key_two", "req_two", "other")
    assert conflict.value.code == "idempotency_conflict"
    assert restarted.status()["generation"] == 2


def test_selection_must_include_linked_files_and_reviewed_generation(workspace: WorkspaceStorage) -> None:
    before = head(workspace)
    save(workspace, {"docs/a.md": b"a1\n", "docs/b.md": b"b1\n"}, "pair")
    save(workspace, {"docs/b.md": b"b2\n", "docs/c.md": b"c1\n"}, "chain")
    with pytest.raises(ProjectError) as linked:
        workspace.commit_selected(["docs/a.md"], "일부만", expected_generation=2)
    assert linked.value.code == "linked_files_required" and linked.value.status == 409
    assert linked.value.details == {"paths": ["docs/b.md", "docs/c.md"]}
    with pytest.raises(ProjectError) as stale:
        workspace.commit_selected(["docs/a.md", "docs/b.md", "docs/c.md"], "옛 목록", expected_generation=1)
    assert stale.value.code == "changes_changed" and stale.value.status == 412
    with pytest.raises(ProjectError) as unknown:
        workspace.commit_selected(["docs/d.md"], "없는 파일", expected_generation=2)
    assert unknown.value.code == "changes_changed"
    for message in ("   ", "Operation-ID: op_fake", "x" * 2001):
        with pytest.raises(ProjectError) as invalid:
            workspace.commit_selected(["docs/a.md", "docs/b.md", "docs/c.md"], message, expected_generation=2)
        assert invalid.value.code == "invalid_commit_message" and invalid.value.status == 422
    with pytest.raises(ProjectError) as empty:
        workspace.commit_selected([], "빈 선택", expected_generation=2)
    assert empty.value.status == 422
    assert head(workspace) == before and workspace.status()["pending_count"] == 2


def test_commit_key_replays_the_same_receipt_and_rejects_other_content(workspace: WorkspaceStorage) -> None:
    save(workspace, {"docs/a.md": b"a1\n"}, "one")
    first = workspace.commit_selected(["docs/a.md"], "한 번", expected_generation=1, idempotency_key="commit-key-0001")
    count = git(workspace.repo, "rev-list", "--count", "HEAD")
    replay = WorkspaceStorage(workspace.repo, workspace.state).commit_selected(
        ["docs/a.md"], "한 번", expected_generation=1, idempotency_key="commit-key-0001")
    assert replay["commit_oid"] == first["commit_oid"] and replay["operations"] == first["operations"]
    assert git(workspace.repo, "rev-list", "--count", "HEAD") == count
    with pytest.raises(ProjectError) as conflict:
        workspace.commit_selected(["docs/a.md"], "다른 메시지", expected_generation=1, idempotency_key="commit-key-0001")
    assert conflict.value.code == "idempotency_conflict"


_CRASH_AFTER_REF = """
import os, sys
from pathlib import Path
from gdp.storage import WorkspaceStorage
from gdp.git_snapshot import SnapshotGit
class CrashGit(SnapshotGit):
    def _git(self, options, environment, args, data):
        result = super()._git(options, environment, args, data)
        if args[0] == 'update-ref':
            os._exit(73)
        return result
s = WorkspaceStorage(Path(sys.argv[1]), Path(sys.argv[2]))
s.snapshots = CrashGit(s.repo)
s.commit_selected(['docs/b.md'], '중단된 커밋', expected_generation=3)
"""


def test_interrupted_selected_commit_is_finished_without_recommit(workspace: WorkspaceStorage) -> None:
    save(workspace, {"docs/a.md": b"a1\n"}, "one")
    save(workspace, {"docs/b.md": b"b1\n"}, "two")
    save(workspace, {"docs/b.md": b"b2\n"}, "three")
    completed = subprocess.run([sys.executable, "-c", _CRASH_AFTER_REF, str(workspace.repo), str(workspace.state)],
                               capture_output=True, check=False, timeout=30)
    assert completed.returncode == 73, completed.stderr.decode()
    crashed_head = head(workspace)
    restarted = WorkspaceStorage(workspace.repo, workspace.state)
    status = restarted.status()
    assert status["pending_count"] == 1 and not status["reconciliation_required"]
    assert head(workspace) == crashed_head
    pending = json.loads((workspace.state / "storage.json").read_bytes())["pending"]
    assert [entry["operation_id"] for entry in pending] == ["op_one"]
    found = restarted.lookup("key_three", "req_three", fingerprint({"docs/b.md": b""}, "three"))
    assert found is not None and found["commit_oid"] == crashed_head
    assert restarted.commit_selected(["docs/a.md"], "나머지", expected_generation=3)["operations"][0]["operation_id"] == "op_one"


def test_no_internal_commit_path_remains(workspace: WorkspaceStorage) -> None:
    """ADR 0111: nothing commits on a caller's behalf; only the user's selected-file commit."""
    assert not hasattr(workspace, "flush")
    save(workspace, {"docs/a.md": b"a1\n"}, "one")
    before = head(workspace)
    workspace.status()
    workspace.working_changes()
    assert head(workspace) == before and workspace.status()["pending_count"] == 1


def test_working_source_and_unknown_path(workspace: WorkspaceStorage) -> None:
    save(workspace, {"docs/a.md": b"a1\n"}, "one")
    with workspace.working_source("docs/a.md") as (base, content, existed):
        assert base == head(workspace) and content == b"a1\n" and existed
    with pytest.raises(ProjectError) as missing, workspace.working_source("docs/b.md"):
        pass
    assert missing.value.code == "change_missing"


def test_trailer_groups_keep_legacy_single_and_split_repeated_groups() -> None:
    legacy = ("요약\n\nOperation-ID: op_a\nRequest-ID: req_a\nActor: user\n\n"
              "Operation-ID: op_a\nRequest-ID: req_a\nParkD-Idempotency-Key: k\nParkD-Fingerprint: f\nParkD-Generation: 1\n")
    assert trailer_groups(legacy) == [{"Operation-ID": "op_a", "Request-ID": "req_a", "ParkD-Idempotency-Key": "k",
                                       "ParkD-Fingerprint": "f", "ParkD-Generation": "1"}]
    multi = ("메시지\n\nOperation-ID: op_a\nRequest-ID: req_a\nParkD-Idempotency-Key: k\nParkD-Fingerprint: f\n"
             "ParkD-Generation: 1\nOperation-ID: op_b\nRequest-ID: req_b\nParkD-Idempotency-Key: k2\n"
             "ParkD-Fingerprint: f2\nParkD-Generation: 2\n")
    assert [group["Operation-ID"] for group in trailer_groups(multi)] == ["op_a", "op_b"]
    with pytest.raises(ProjectError):
        trailer_groups("x\n\nOperation-ID: a\nOperation-ID: b\n")
    assert trailer_groups("평범한 커밋\n") == []
