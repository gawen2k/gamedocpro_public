"""Test helper: commit saved changes the way a user does on the 변경 사항 screen.

ADR 0111 removed every internal ``flush``; the app never commits on its own.
Tests that need committed history call ``commit_pending`` which goes through
the public ``WorkspaceStorage.commit_selected`` (closed file selection, receipt
trailers, guards) exactly like ``POST /git/commit``.
"""
from __future__ import annotations

from typing import Any

from gdp.storage import WorkspaceStorage, is_receipt_line


def _subject(entry: dict[str, Any]) -> str:
    lines = [line for line in str(entry.get("message", "")).replace("\r\n", "\n").split("\n")
             if not is_receipt_line(line) and not line.startswith(("Actor:", "Resource-IDs:"))]
    text = "\n".join(lines).strip()
    return text or "테스트 커밋"


def commit_pending(storage: WorkspaceStorage, message: str | None = None, *,
                   per_operation: bool = True, authorize: Any = None) -> dict[str, Any]:
    """Commit every pending save; return a ``flush``-compatible summary.

    With ``per_operation`` the queue is committed front to back, one commit per
    operation where the closed selection allows it (operations sharing a file
    are committed together). Otherwise everything becomes one commit.
    """
    committed: list[dict[str, Any]] = []
    while True:
        changes = storage.working_changes()
        if not changes["files"]:
            break
        state = storage._load()
        if per_operation:
            linked = storage._linked(state["pending"])
            first = state["pending"][0]
            paths = sorted(set().union(*(linked[path] for path in first["files"])))
        else:
            first = state["pending"][0]
            paths = [item["path"] for item in changes["files"]]
        result = storage.commit_selected(paths, message or _subject(first),
                                         expected_generation=changes["generation"], authorize=authorize)
        included = {item["operation_id"] for item in result["operations"]}
        for entry in state["pending"]:
            if entry["operation_id"] in included:
                committed.append({"operation_id": entry["operation_id"], "request_id": entry["request_id"],
                                  "generation": entry["generation"], "saved": True, "committed": True,
                                  "commit_oid": result["commit_oid"], "changed_paths": sorted(entry["files"])})
        if not per_operation:
            break
    return {**storage.status(), "operations": committed}
