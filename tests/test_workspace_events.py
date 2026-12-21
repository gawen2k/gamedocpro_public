"""Bounded replay, epoch recovery and per-frame authorization without a live stream."""
from __future__ import annotations

import copy
import json
from typing import Any, cast

import pytest
from fastapi import APIRouter, Request
from starlette.datastructures import Headers, QueryParams

from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.storage import WorkspaceStorage
from gdp.workspace_events import WorkspaceEventBroker, job_event
from gdp.workspace_status_api import workspace_status_routes

from test_history_git import history_workspace as history_workspace


def data() -> dict[str, Any]:
    return {"storage": {"status": "limited", "coverage": {"complete": False, "scope": "journal_and_pending_paths", "codes": ["uninitialized"]},
        "journal": "uninitialized", "generation": None, "pending_count": None, "saved": None, "committed": None,
        "recovery_required": None, "reconciliation_required": None, "pending_conflict_count": None, "conflict_scope": "pending_paths"},
        "git": {"status": "ready", "coverage": {"complete": True, "scope": "local_tracked_git", "codes": []},
            "head_oid": "a" * 40, "branch": "refs/heads/work", "detached": False, "remote_configured": False,
            "remote_sync": "unverified", "tracked_changed_count": 0, "staged_count": 0, "unstaged_count": 0},
        "jobs": [], "source_manifest": "b" * 64, "external_change": False, "issues": [], "synced": False}


def test_snapshot_reset_and_replay_are_project_and_epoch_bound(history_workspace: WorkspaceStorage) -> None:
    storage = history_workspace
    broker = WorkspaceEventBroker()
    snapshot = broker.observe(storage, "proj_one", data())
    batch, cursor = broker.batch(storage, "proj_one", None, snapshot)
    assert len(batch) == 1 and batch[0].type == "workspace.snapshot" and batch[0].snapshot is not None
    assert batch[0].snapshot.cursor == batch[0].cursor == cursor
    assert broker.batch(storage, "proj_one", cursor, snapshot)[0] == []
    broker.publish(storage, "resource.saved", generation=3, request_id="req_one", resource_ids=["doc_one"])
    snapshot = broker.observe(storage, "proj_one", data())
    events, following = broker.batch(storage, "proj_one", cursor, snapshot)
    assert [event.type for event in events] == ["resource.saved"] and following != cursor
    assert events[0].generation == 3 and events[0].resource_ids == ["doc_one"] and events[-1].snapshot is not None
    current = broker.observe(storage, "proj_other", data())
    reset, _ = broker.batch(storage, "proj_other", cursor, current)
    assert reset[0].type == "workspace.reset" and reset[0].project_id == "proj_other"
    assert reset[0].epoch != batch[0].epoch
    restarted = WorkspaceEventBroker()
    current = restarted.observe(storage, "proj_one", data())
    reset, _ = restarted.batch(storage, "proj_one", following, current)
    assert reset[0].type == "workspace.reset" and reset[0].snapshot is not None


def test_replay_overflow_future_cursor_and_channel_eviction_reset_instead_of_faking_continuity(
    history_workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = history_workspace
    monkeypatch.setattr("gdp.workspace_events.MAX_REPLAY", 2)
    monkeypatch.setattr("gdp.workspace_events.MAX_CHANNELS", 2)
    broker = WorkspaceEventBroker()
    snapshot = broker.observe(storage, "proj_one", data())
    first, cursor = broker.batch(storage, "proj_one", None, snapshot)
    for _ in range(3):
        broker.publish(storage, "resource.saved", generation=1)
    snapshot = broker.observe(storage, "proj_one", data())
    reset, _ = broker.batch(storage, "proj_one", cursor, snapshot)
    assert reset[0].type == "workspace.reset" and len(broker.channel(storage, "proj_one").events) == 2
    future = f"{first[0].epoch}:99999"
    snapshot = broker.observe(storage, "proj_one", data())
    assert broker.batch(storage, "proj_one", future, snapshot)[0][0].type == "workspace.reset"
    old_epoch = broker.channel(storage, "proj_one").epoch
    broker.observe(storage, "proj_two", data())
    broker.observe(storage, "proj_three", data())
    assert len(broker.channels) == 2
    assert broker.channel(storage, "proj_one").epoch != old_epoch


def test_hint_arriving_after_observation_waits_for_new_snapshot_before_replay(history_workspace: WorkspaceStorage) -> None:
    broker = WorkspaceEventBroker()
    snapshot = broker.observe(history_workspace, "proj_one", data())
    broker.publish(history_workspace, "resource.saved", generation=1)
    events, cursor = broker.batch(history_workspace, "proj_one", snapshot.cursor, snapshot)
    assert events == [] and cursor == snapshot.cursor
    current = broker.observe(history_workspace, "proj_one", data())
    events, cursor = broker.batch(history_workspace, "proj_one", cursor, current)
    assert len(events) == 1 and events[0].type == "resource.saved"
    assert events[0].snapshot is not None and events[0].snapshot.sequence == current.sequence


def test_snapshot_changes_publish_generation_source_jobs_and_recovery_without_mutating_input(history_workspace: WorkspaceStorage) -> None:
    broker = WorkspaceEventBroker()
    original = data()
    first = broker.observe(history_workspace, "proj_one", original)
    current = copy.deepcopy(original)
    current["source_manifest"] = "c" * 64
    current["external_change"] = True
    current["jobs"] = [{"id": "sreview_one", "request_id": "req_one", "kind": "sheet-schema-reviews", "revision": 2,
                        "status": "running", "operation_id": None}]
    current["storage"] = {"status": "limited", "coverage": {"complete": False, "scope": "journal_and_pending_paths", "codes": ["reconciliation_required"]},
        "journal": "initialized", "generation": 7, "pending_count": 1, "saved": True, "committed": False,
        "recovery_required": False, "reconciliation_required": True, "pending_conflict_count": 0, "conflict_scope": "pending_paths"}
    before = copy.deepcopy(current)
    snapshot = broker.observe(history_workspace, "proj_one", current)
    events, _ = broker.batch(history_workspace, "proj_one", first.cursor, snapshot)
    assert {event.type for event in events} == {"workspace.recovery_required", "workspace.external_change", "summary.stale", "job.progress", "workspace.snapshot"}
    assert all(event.generation == 7 for event in events)
    assert next(event for event in events if event.job).job.revision == 2
    assert current == before and original == data()
    assert broker.observe(history_workspace, "proj_one", current).sequence == snapshot.sequence
    current["jobs"][0]["status"] = "completed"
    following = broker.observe(history_workspace, "proj_one", current)
    assert following.jobs[0].status == "completed"
    assert snapshot.jobs[0].status == "running"


@pytest.mark.parametrize(("status", "expected"), [("queued", "job.started"), ("reading", "job.progress"),
    ("awaiting_review", "job.awaiting_review"), ("conflicted", "job.failed"), ("cancelled", "job.cancelled"), ("applied", "job.completed")])
def test_job_state_hints_have_no_invented_progress(status: str, expected: str) -> None:
    assert job_event(status) == expected


class StreamRequest:
    def __init__(self) -> None:
        self.query_params = QueryParams()
        self.headers = Headers()

    async def is_disconnected(self) -> bool:
        return False


@pytest.mark.asyncio
async def test_sse_rechecks_authority_before_each_frame_and_sends_only_a_private_free_terminal_control(
    history_workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = history_workspace
    broker = WorkspaceEventBroker()
    snapshot = broker.observe(storage, "proj_one", data())
    cursor = snapshot.cursor
    broker.publish(storage, "resource.saved", resource_ids=["doc_one"])
    broker.publish(storage, "job.answer_delta", preview_text="private second frame must not escape")
    monkeypatch.setattr("gdp.workspace_status_api.BROKER", broker)
    denied = False

    def authorize() -> None:
        if denied:
            raise ProjectError("denied", "private authority detail", 403)

    def read(_self: Any, **_options: Any):
        authorize()
        return broker.observe(storage, "proj_one", data())

    monkeypatch.setattr("gdp.workspace_status_api.WorkspaceStatusObserver.read", read)
    router = APIRouter()
    workspace_status_routes(router, engine_for=lambda *args, **kwargs: MutationEngine(storage),
                            read_authorizer=lambda *args: authorize)
    endpoint = next(route.endpoint for route in router.routes if route.path.endswith("/events"))
    response = await endpoint(project_id="proj_one", request=cast(Request, StreamRequest()), cursor=cursor)
    stream = response.body_iterator
    first = await anext(stream)
    assert b"event: resource.saved" in first
    denied = True
    terminal = await anext(stream)
    assert b"event: workspace.error" in terminal and json.loads(terminal.decode().split("data: ", 1)[1]) == {"status": 403}
    assert b"private" not in terminal and b"answer_delta" not in terminal
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


@pytest.mark.asyncio
async def test_sse_authorizes_heartbeat_after_poll_check(history_workspace: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch) -> None:
    storage = history_workspace
    broker = WorkspaceEventBroker()
    snapshot = broker.observe(storage, "proj_one", data())
    monkeypatch.setattr("gdp.workspace_status_api.BROKER", broker)
    monkeypatch.setattr("gdp.workspace_status_api.HEARTBEAT_SECONDS", -1)
    checks = 0

    def authorize() -> None:
        nonlocal checks
        checks += 1
        if checks == 3:
            raise ProjectError("expired", "not for publication", 401)

    def read(_self: Any, **_options: Any):
        authorize()
        return snapshot

    monkeypatch.setattr("gdp.workspace_status_api.WorkspaceStatusObserver.read", read)
    router = APIRouter()
    workspace_status_routes(router, engine_for=lambda *args, **kwargs: MutationEngine(storage), read_authorizer=lambda *args: authorize)
    endpoint = next(route.endpoint for route in router.routes if route.path.endswith("/events"))
    response = await endpoint(project_id="proj_one", request=cast(Request, StreamRequest()), cursor=snapshot.cursor)
    frame = await anext(response.body_iterator)
    assert checks == 3 and b"workspace.error" in frame and b"401" in frame and b"keep-alive" not in frame
    await response.body_iterator.aclose()
