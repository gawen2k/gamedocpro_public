"""Bounded commit-only reads of every locally reachable pinned HEAD ancestor."""
from __future__ import annotations

from typing import Any

from gdp.contracts import json_digest
from gdp.history_git import HistoryGitReader
from gdp.project_config import ProjectError

MAX_COMMITS = 20000


class GitMessageReader(HistoryGitReader):
    def inventory(self, head_oid: str | None = None) -> tuple[str | None, bool, list[str], str]:
        head = self.pin_head(head_oid)
        shallow = self._shallow()
        ids: list[str] = []
        if head is not None:
            raw, _ = self._git("rev-list", "--topo-order", f"--max-count={MAX_COMMITS + 1}", head, "--",
                               limit=(MAX_COMMITS + 1) * 65)
            try:
                ids = [self._oid(line.decode("ascii")) for line in raw.splitlines()]
            except UnicodeError as error:
                raise ProjectError("git_message_invalid_source", "Git 커밋 목록을 확인하지 못했습니다.", 422) from error
            if len(ids) > MAX_COMMITS:
                raise ProjectError("git_message_budget", "검색할 Git 커밋 수의 한도를 넘었습니다.", 413)
            if not ids or ids[0] != head or len(ids) != len(set(ids)):
                raise ProjectError("git_message_invalid_source", "Git 도달 커밋 목록을 확인하지 못했습니다.", 422)
        manifest = json_digest({"scope": "reachable_head", "head": head, "shallow": shallow, "commits": ids})
        self.check_publication(head)
        return head, shallow, ids, manifest

    def commit_message(self, oid: str) -> dict[str, Any]:
        return self._public_commit(oid)

    def publish_inventory(self, head: str | None, manifest: str) -> None:
        if self.inventory(head)[3] != manifest:
            raise ProjectError("git_message_scope_changed", "Git 이력 범위가 바뀌었습니다. 다시 검색해 주세요.", 412)
