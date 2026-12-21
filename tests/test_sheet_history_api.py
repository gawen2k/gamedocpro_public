"""Real temporary Git/SQLite HTTP reads preserve current sheet work and authority."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from gdp.api import create_app
from gdp.project_config import ProjectError
from gdp.projects import ProjectStore
from gdp.sheet_history_contracts import SheetHistoryDetail, SheetHistoryList
from gdp.sheet_history_git import SheetHistoryGitReader

from test_history_api import original_files, private_files
from test_project_api import project_api as project_api
from test_sheet_api import create_sheet, patch_cell
from test_workspace_api import WorkspaceAPI, git
from test_workspace_api import workspace_api as workspace_api

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]



def get_history(api: WorkspaceAPI, sheet_id: str, suffix: str = "", **params: Any) -> Response:
    # An empty httpx params mapping replaces a query embedded in suffix.
    options: dict[str, Any] = {"params": params} if params else {}
    return api.client.get(api.path(f"sheets/{sheet_id}/history{suffix}"), headers=api.headers(), **options)


def test_sheet_history_get_keeps_pending_originals_staging_queue_and_old_values(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, columns, rows = create_sheet(api)
    api.commit_all()
    head = git(api.repo, "rev-parse", "HEAD")
    changed = patch_cell(api, sheet_id, rows[0], columns["hp"], 101)
    assert changed.status_code == 200, changed.text
    staged = api.repo / "user-staging.txt"
    staged.write_bytes(b"user index stays unchanged\n")
    git(api.repo, "add", "--", staged.name)
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    originals, queue = original_files(api.repo), private_files(state)
    index = (api.repo / ".git/index").read_bytes()
    with patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule, patch("gdp.storage.WorkspaceStorage.commit_selected") as flush:
        listing = get_history(api, sheet_id)
        assert listing.status_code == 200, listing.text
        assert listing.json()["head_oid"] == head and listing.json()["items"]
        detail = get_history(api, sheet_id, "/" + head, head_oid=head)
        assert detail.status_code == 200, detail.text
        view = SheetHistoryDetail.model_validate(detail.json())
        assert view.after is not None
        historical_row = next(row for row in view.after.rows if row.row_id == rows[0])
        assert historical_row.values[columns["hp"]] == 60
        assert schedule.call_count == flush.call_count == 0
    assert original_files(api.repo) == originals and private_files(state) == queue
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index
    assert listing.headers["cache-control"] == detail.headers["cache-control"] == "no-store"
    assert detail.headers["etag"].startswith('"') and "X-GDP-Session" in detail.headers["vary"]


@pytest.mark.parametrize("corrupt_journal", [False, True])
def test_sheet_history_cold_shutdown_never_initializes_recovers_or_flushes(
    workspace_api: WorkspaceAPI, corrupt_journal: bool,
) -> None:
    api = workspace_api
    sheet_id, columns, rows = create_sheet(api)
    api.commit_all()
    assert patch_cell(api, sheet_id, rows[0], columns["hp"], 101).status_code == 200
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    if corrupt_journal:
        (state / "storage.json").write_bytes(b"invalid-private-recovery-state")
    originals, queue = original_files(api.repo), private_files(state)
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    with patch("gdp.storage.WorkspaceStorage.commit_selected") as flush, patch("gdp.storage.WorkspaceStorage._recover") as recover, patch("gdp.workspace_api.WorkspaceHub.schedule") as schedule:
        with TestClient(create_app(project_settings=api.settings), base_url="http://127.0.0.1:8765") as cold:
            token = cold.get("/api/v1/local-session").json()["token"]
            for suffix, params in (("", {}), ("/" + head, {"head_oid": head})):
                response = cold.get(api.path(f"sheets/{sheet_id}/history{suffix}"),
                                    headers={"X-GDP-Session": token}, params=params)
                assert response.status_code == 200, response.text
        assert flush.call_count == recover.call_count == schedule.call_count == 0
    assert original_files(api.repo) == originals and private_files(state) == queue
    assert git(api.repo, "rev-parse", "HEAD") == head and (api.repo / ".git/index").read_bytes() == index


def test_sheet_history_does_not_read_current_deleted_or_untracked_sheet(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    api.commit_all()
    head = git(api.repo, "rev-parse", "HEAD")
    schema = api.repo / f"sheets/{sheet_id}/schema.json"
    committed = schema.read_bytes()
    schema.unlink()
    schema.with_name("private-untracked.json").write_bytes(b"private untracked sheet input")
    response = get_history(api, sheet_id, "/" + head, head_oid=head)
    assert response.status_code == 200, response.text
    assert json.loads(committed)["title"] in response.text and "private untracked" not in response.text
    assert not schema.exists()


@pytest.mark.parametrize("query", ["unknown=1", "limit=1&limit=2", "offset=1", "limit=1.0", "offset=-1", "storage=other", "head_oid=HEAD"])
def test_sheet_history_closed_queries(workspace_api: WorkspaceAPI, query: str) -> None:
    response = get_history(workspace_api, "sheet_unknown", "?" + query)
    assert response.status_code == 422, response.text


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
@pytest.mark.parametrize("suffix", ["", "/" + "1" * 40])
def test_sheet_history_has_no_mutation_method(workspace_api: WorkspaceAPI, method: str, suffix: str) -> None:
    api = workspace_api
    response = api.client.request(method, api.path("sheets/sheet_unknown/history" + suffix), headers=api.headers())
    assert response.status_code == 405, response.text


def test_sheet_history_local_session_and_origin_precede_private_git_lookup(workspace_api: WorkspaceAPI) -> None:
    api = workspace_api
    path = api.path("sheets/sheet_unknown/history")
    with patch.object(SheetHistoryGitReader, "list_sheet") as reader:
        assert api.client.get(path).status_code == 401
        assert api.client.get(path, headers={"X-GDP-Session": api.token, "Origin": "https://other.example.test"}).status_code == 403
        assert reader.call_count == 0


@pytest.mark.parametrize("kind", ["list", "detail"])
def test_sheet_history_rechecks_head_after_projection_validation(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    api.commit_all()
    head = git(api.repo, "rev-parse", "HEAD")
    model = SheetHistoryList if kind == "list" else SheetHistoryDetail
    original = model.model_validate

    def raced(cls: Any, value: Any, *args: Any, **kwargs: Any) -> Any:
        view = original(value, *args, **kwargs)
        git(api.repo, "-c", "user.name=External", "-c", "user.email=external@example.test",
            "commit", "--allow-empty", "-m", "projection-time external HEAD")
        return view

    monkeypatch.setattr(model, "model_validate", classmethod(raced))
    response = get_history(api, sheet_id, "/" + head if kind == "detail" else "", head_oid=head)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "history_head_changed"
    assert "실제 몬스터 시트" not in response.text


def test_sheet_history_public_budget_rejects_without_private_projection(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    api.commit_all()
    monkeypatch.setattr("gdp.sheet_history_service.MAX_PUBLIC_BYTES", 1)
    response = get_history(api, sheet_id)
    assert response.status_code == 413 and "실제 몬스터 시트" not in response.text


def test_sheet_history_head_is_rechecked_after_response_etag_work(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from gdp.sheet_history_api import _response

    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    api.commit_all()

    def changed(response: Any, value: Any) -> None:
        _response(response, value)
        git(api.repo, "-c", "user.name=External", "-c", "user.email=external@example.test",
            "commit", "--allow-empty", "-m", "response-time HEAD change")

    monkeypatch.setattr("gdp.sheet_history_api._response", changed)
    response = get_history(api, sheet_id)
    assert response.status_code == 409 and "실제 몬스터 시트" not in response.text


def test_sheet_history_invalid_closed_projection_does_not_disclose_payload(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    api.commit_all()
    original = SheetHistoryGitReader.list_sheet

    def invalid(self: SheetHistoryGitReader, *args: Any, **kwargs: Any) -> dict[str, Any]:
        value = original(self, *args, **kwargs)
        return {**value, "private_raw_value": "private unpublished payload"}

    monkeypatch.setattr(SheetHistoryGitReader, "list_sheet", invalid)
    response = get_history(api, sheet_id)
    assert response.status_code == 503 and "private unpublished" not in response.text


def test_sheet_history_valid_large_formula_integer_is_explicitly_unsupported_without_rounding(
    workspace_api: WorkspaceAPI,
) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    api.commit_all()
    schema = api.repo / f"sheets/{sheet_id}/schema.json"
    value = json.loads(schema.read_bytes())
    value["columns"].append({
        "id": api.ids("col")[0], "label": "원본의 큰 정수", "kind": "formula",
        "description": "지원 밖 표시값을 반올림하지 않는다", "nullable": False, "editable": False,
        "formula": {"op": "literal", "value": 9007199254740992},
    })
    source = json.dumps(value, ensure_ascii=False).encode()
    from gdp.sheet_codec import parse_schema

    assert parse_schema(source).schema.columns[-1].formula is not None
    schema.write_bytes(source)
    git(api.repo, "add", "--", f"sheets/{sheet_id}/schema.json")
    git(api.repo, "-c", "user.name=External", "-c", "user.email=external@example.test", "commit", "-m", "exact large AST integer")
    head, index = git(api.repo, "rev-parse", "HEAD"), (api.repo / ".git/index").read_bytes()
    _, state = ProjectStore(api.settings).workspace_paths(api.project_id)
    queue = private_files(state)
    response = get_history(api, sheet_id, "/" + head, head_oid=head)
    assert response.status_code == 422 and response.json()["detail"]["code"] == "sheet_history_unsupported_number"
    assert schema.read_bytes() == source and (api.repo / ".git/index").read_bytes() == index
    assert git(api.repo, "rev-parse", "HEAD") == head and private_files(state) == queue


@pytest.mark.parametrize("kind", ["list", "detail", "private_error"])
@pytest.mark.parametrize("change", ["registration", "location"])
def test_sheet_history_rechecks_the_project_after_the_git_read(
    workspace_api: WorkspaceAPI, monkeypatch: pytest.MonkeyPatch, kind: str, change: str,
) -> None:
    api = workspace_api
    sheet_id, _, _ = create_sheet(api)
    api.commit_all()
    head = git(api.repo, "rev-parse", "HEAD")
    name = "detail_sheet" if kind == "detail" else "list_sheet"
    original = getattr(SheetHistoryGitReader, name)
    observed = []

    def wrapped(self: SheetHistoryGitReader, *args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = original(self, *args, **kwargs)
        observed.append(copy.deepcopy(payload))
        if change == "registration":
            with ProjectStore(api.settings)._db() as database:
                database.execute("DELETE FROM projects WHERE id=?", (api.project_id,))
        else:
            path = api.repo / "project.yaml"
            path.write_bytes(path.read_bytes().replace(api.project_id.encode(), b"proj_changed_history"))
        if kind == "private_error":
            raise ProjectError("private_failure", "private sheet information must not escape", 409)
        return payload

    monkeypatch.setattr(SheetHistoryGitReader, name, wrapped)
    if kind == "detail":
        response = get_history(api, sheet_id, "/" + head, head_oid=head)
    else:
        response = get_history(api, sheet_id)
    assert observed
    assert response.status_code == {"registration": 404, "location": 409}[change], response.text
    assert "head_oid" not in response.text and "private sheet" not in response.text
