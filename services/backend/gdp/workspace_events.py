"""Bounded process-local replay; durable originals/jobs remain authoritative."""
from __future__ import annotations

import copy
import threading
from collections import OrderedDict, deque
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from gdp.contracts import json_digest
from gdp.workspace_status_contracts import EventKind, WorkspaceEvent, WorkspaceJobStatus, WorkspaceStatusSnapshot

if TYPE_CHECKING:
    from gdp.storage import WorkspaceStorage

MAX_CHANNELS = 128
MAX_REPLAY = 256


def utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class _Channel:
    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        self.epoch = uuid4().hex
        self.sequence = 0
        self.events: deque[WorkspaceEvent] = deque(maxlen=MAX_REPLAY)
        self.last: dict[str, Any] | None = None
        self.fingerprint: str | None = None

    def append(self, kind: EventKind, **fields: Any) -> WorkspaceEvent:
        self.sequence += 1
        event = WorkspaceEvent.model_validate({
            "project_id": self.project_id,
            "epoch": self.epoch, "sequence": self.sequence, "cursor": f"{self.epoch}:{self.sequence}",
            "type": kind, "occurred_at": utc(), **fields,
        })
        self.events.append(event)
        return event


class WorkspaceEventBroker:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.channels: OrderedDict[tuple[str, str, str], _Channel] = OrderedDict()

    @staticmethod
    def key(storage: WorkspaceStorage, project_id: str) -> tuple[str, str, str]:
        return str(storage.repo), str(storage.state), project_id

    def channel(self, storage: WorkspaceStorage, project_id: str) -> _Channel:
        key = self.key(storage, project_id)
        channel = self.channels.get(key)
        if channel is None:
            channel = self.channels[key] = _Channel(project_id)
            while len(self.channels) > MAX_CHANNELS:
                self.channels.popitem(last=False)
        self.channels.move_to_end(key)
        return channel

    def publish(self, storage: WorkspaceStorage, kind: EventKind, **fields: Any) -> None:
        with self.lock:
            for key, channel in self.channels.items():
                if key[:2] == (str(storage.repo), str(storage.state)):
                    channel.append(kind, **fields)

    def has_pending(self, storage: WorkspaceStorage, project_id: str, cursor: str | None) -> bool:
        with self.lock:
            channel = self.channel(storage, project_id)
            return cursor != f"{channel.epoch}:{channel.sequence}"

    def observe(self, storage: WorkspaceStorage, project_id: str,
                data: dict[str, Any]) -> WorkspaceStatusSnapshot:
        with self.lock:
            channel = self.channel(storage, project_id)
            fingerprint = json_digest(data)
            if channel.last is not None and fingerprint != channel.fingerprint:
                old = channel.last
                generation = data["storage"]["generation"]
                if data["storage"]["recovery_required"] or data["storage"]["reconciliation_required"]:
                    channel.append("workspace.recovery_required", generation=generation)
                if data["external_change"] and not old["external_change"]:
                    channel.append("workspace.external_change", generation=generation)
                if data["source_manifest"] != old["source_manifest"]:
                    channel.append("summary.stale", generation=generation)
                previous = {(item["kind"], item["id"]): item for item in old["jobs"]}
                for job in data["jobs"]:
                    if previous.get((job["kind"], job["id"])) != job:
                        channel.append(job_event(job["status"]), job=WorkspaceJobStatus.model_validate(job),
                                       request_id=job["request_id"], generation=generation)
                channel.append("workspace.snapshot", generation=generation)
            channel.last, channel.fingerprint = copy.deepcopy(data), fingerprint
            return WorkspaceStatusSnapshot.model_validate({
                **data, "project_id": project_id, "epoch": channel.epoch,
                "sequence": channel.sequence, "cursor": f"{channel.epoch}:{channel.sequence}",
                "observed_at": utc(),
            })

    def batch(self, storage: WorkspaceStorage, project_id: str, cursor: str | None,
              snapshot: WorkspaceStatusSnapshot) -> tuple[list[WorkspaceEvent], str]:
        with self.lock:
            channel = self.channel(storage, project_id)
            # A notification after the read must not lend a newer cursor to
            # older state. The stream will observe again before publishing.
            if snapshot.epoch != channel.epoch or snapshot.sequence != channel.sequence:
                return [], cursor or snapshot.cursor
            reset = cursor is None
            offset = 0
            if cursor is not None:
                epoch, _, raw = cursor.partition(":")
                offset = int(raw) if raw.isascii() and raw.isdecimal() else -1
                oldest = channel.events[0].sequence if channel.events else channel.sequence + 1
                reset = epoch != channel.epoch or offset < oldest - 1 or offset > channel.sequence
            if reset:
                event = channel.append("workspace.snapshot" if cursor is None else "workspace.reset")
                current = snapshot.model_copy(update={"sequence": event.sequence, "cursor": event.cursor,
                                                      "epoch": event.epoch}, deep=True)
                event = event.model_copy(update={"snapshot": current}, deep=True)
                return [event], event.cursor
            events = [event.model_copy(deep=True) for event in channel.events if event.sequence > offset]
            if events:
                last = events[-1]
                events[-1] = last.model_copy(update={"snapshot": snapshot.model_copy(update={
                    "epoch": last.epoch, "sequence": last.sequence, "cursor": last.cursor}, deep=True)}, deep=True)
                return events, events[-1].cursor
            return [], cursor or snapshot.cursor


def job_event(status: str) -> EventKind:
    if status in {"queued", "preparing", "collecting_context", "running", "reading", "generating", "validating"}:
        return "job.started" if status == "queued" else "job.progress"
    if status in {"ready", "awaiting_review", "review", "clarification", "need_context", "needs_context"}:
        return "job.awaiting_review"
    if status in {"failed", "conflicted", "interrupted"}:
        return "job.failed"
    if status == "cancelled":
        return "job.cancelled"
    if status in {"completed", "applied", "discarded", "no_change"}:
        return "job.completed"
    return "job.progress"


BROKER = WorkspaceEventBroker()


def publish_storage(storage: WorkspaceStorage, kind: EventKind, **fields: Any) -> None:
    # Notifications never own a transaction. A dropped hint is repaired by the
    # next authoritative snapshot; publication cannot roll back a durable save.
    try:
        BROKER.publish(storage, kind, **fields)
    except (ValueError, TypeError, RuntimeError):
        pass


def publish_job(storage: WorkspaceStorage, directory: str, data: dict[str, Any]) -> None:
    raw = data.get("view")
    if not isinstance(raw, dict) or not all(key in raw for key in ("id", "request_id", "revision", "status")):
        return
    try:
        job = WorkspaceJobStatus.model_validate({
            "id": raw["id"], "request_id": raw["request_id"], "kind": directory,
            "revision": raw["revision"], "status": raw["status"],
            "operation_id": raw.get("operation_id"),
        })
        publish_storage(storage, job_event(job.status), request_id=job.request_id,
                        operation_id=job.operation_id, job=job)
    except (ValueError, TypeError):
        pass
