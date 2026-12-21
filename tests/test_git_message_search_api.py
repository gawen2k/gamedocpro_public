"""Real project API authority and no-publication proofs for Git messages."""
from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from gdp.api import create_app
from gdp.contracts import new_id
from gdp.git_message_search_git import GitMessageReader
from gdp.projects import ProjectStore

from test_history_api import original_files, private_files
from test_project_api import project_api as project_api
from test_workspace_api import WorkspaceAPI, create_document, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration



def test_git_search_source_preserve_pending_originals_index_and_shutdown(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    document_id, block_id = create_document(api)
    api.commit_all()
    current = api.get(f"documents/{document_id}")
    block = next(item for item in current["blocks"] if item["id"] == block_id)
    changed = api.client.patch(api.path(f"documents/{document_id}/blocks/{block_id}"), headers=api.headers(),
        json={"request_id": new_id("req"), "expected_digest": block["digest"], "body": "저장 대기 원문"})
    assert changed.status_code == 200, changed.text
    (api.repo / "user-staged.txt").write_bytes(b"staging remains\n")
    git(api.repo, "add", "--", "user-staged.txt")
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    originals, private = original_files(api.repo), private_files(state)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    with patch("gdp.workspace_api.WorkspaceHub.schedule", side_effect=AssertionError("no schedule")), \
         patch("gdp.storage.WorkspaceStorage.commit_selected", side_effect=AssertionError("no flush")), \
         patch("gdp.storage.WorkspaceStorage._recover", side_effect=AssertionError("no recovery")):
        from fastapi.testclient import TestClient
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as cold:
            token = cold.get("/api/v1/local-session").json()["token"]
            headers = {**api.headers(), "X-GDP-Session": token}
            query = git(api.repo, "log", "-1", "--format=%B").strip().splitlines()[0][:80]
            response = cold.post(api.path("git/messages/search"), headers=headers, json={"query": query})
            assert response.status_code == 200, response.text
            page = response.json()
            assert page["head_oid"] == head and page["scope"] == "reachable_head"
            assert page["items"], "real source commit message must be searchable"
            hit = page["items"][0]
            source = cold.get(api.path("git/messages/" + hit["commit_oid"] + "/source"), headers=headers,
                              params={"head_oid": head, "manifest_digest": page["manifest_digest"]})
            assert source.status_code == 200, source.text
            assert source.json()["commit"]["commit_oid"] == hit["commit_oid"]
            assert "저장 대기 원문" not in source.text
            assert response.headers["cache-control"] == source.headers["cache-control"] == "no-store"
            assert response.headers["etag"].startswith('"') and "X-GDP-Session" in source.headers["vary"]
    assert original_files(api.repo) == originals and private_files(state) == private
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index


@pytest.mark.parametrize("query", ["?unknown=1", "?storage=local", "?head_oid=HEAD"])
def test_closed_search_queries_reject_ambiguous_scope(workspace_api: WorkspaceAPI, query: str) -> None:
    response = workspace_api.client.post(workspace_api.path("git/messages/search") + query,
        headers=workspace_api.headers(), json={"query": "강화"})
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("suffix", ["search", "a" * 40 + "/source?head_oid=" + "a" * 40 + "&manifest_digest=" + "b" * 64])
def test_current_local_session_precedes_private_git_lookup(workspace_api: WorkspaceAPI, suffix: str) -> None:
    api = workspace_api
    if suffix == "search":
        response = api.client.post(api.path("git/messages/search"), json={"query": "강화"})
    else:
        response = api.client.get(api.path("git/messages/" + suffix))
    assert response.status_code == 401


def test_full_sha_source_pin_and_unknown_commit_are_not_guessed(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    page = api.post("git/messages/search", {"query": "init"}).json()
    head = page["head_oid"]
    for oid, expected in (("HEAD", 422), (head[:7], 422), ("0" * len(head), 404)):
        response = api.client.get(api.path("git/messages/" + oid + "/source"), headers=api.headers(),
            params={"head_oid": head, "manifest_digest": page["manifest_digest"]})
        assert response.status_code == expected, response.text
    response = api.client.get(api.path("git/messages/" + head + "/source"), headers=api.headers())
    assert response.status_code == 422


@pytest.mark.parametrize("kind", ["search", "source"])
@pytest.mark.parametrize("change", ["registration", "location"])
def test_project_is_rechecked_after_actual_git_read(workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch,
                                                    kind: str, change: str) -> None:
    api = workspace_api
    create_document(api, "비공개 과거 원문\n")
    api.commit_all("비공개 과거 기록")
    page = api.post("git/messages/search", {"query": "비공개"}).json()
    head = page["head_oid"]
    original = GitMessageReader.publish_inventory

    def wrapped(self: GitMessageReader, *args: Any, **kwargs: Any) -> None:
        original(self, *args, **kwargs)
        if change == "registration":
            with ProjectStore(api.settings)._db() as db:
                db.execute("DELETE FROM projects WHERE id=?", (api.project_id,))
        else:
            source = api.repo / "project.yaml"
            source.write_bytes(source.read_bytes().replace(api.project_id.encode(), b"proj_changed_message"))

    monkeypatch.setattr(GitMessageReader, "publish_inventory", wrapped)
    if kind == "search":
        response = api.post("git/messages/search", {"query": "비공개"})
    else:
        response = api.client.get(api.path(f"git/messages/{head}/source"), headers=api.headers(),
                                  params={"head_oid": head, "manifest_digest": page["manifest_digest"]})
    assert response.status_code == {"registration": 404, "location": 409}[change], response.text
    assert "비공개 과거" not in response.text
