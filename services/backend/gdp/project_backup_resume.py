"""Current local project binding to its original restore request; no execution."""
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from gdp.project_backup_contracts import ProjectRestoreResumeView, ProjectRestoreView
from gdp.project_config import ProjectError
from gdp.project_restore_registration import read_registration

if TYPE_CHECKING:
    from gdp.project_backup_service import ProjectBackupService
    from gdp.projects import ProjectStore


def restore_for_project(jobs: ProjectBackupService, store: ProjectStore, project_id: str,
                        *, authorize: Callable[[], None]) -> ProjectRestoreResumeView:
    authorize()
    try:
        identity = store.verified_state_binding(project_id)
        registration = read_registration(store, project_id)
        if identity is None or registration is None:
            raise ProjectError("project_restore_missing", "이 프로젝트의 복원 요청이 없습니다.", 404)
        raw = jobs.store.read(identity.restore_id)
        view = jobs.get(identity.restore_id, authorize=authorize)
        if (not isinstance(view, ProjectRestoreView) or view.project_id != project_id
                or registration["source_sha256"] != view.expected_sha256
                or registration["manifest_digest"] != raw["manifest_digest"]):
            raise ProjectError("restore_binding_invalid", "현재 프로젝트와 원래 복원 요청의 연결을 확인할 수 없습니다.", 409)
        continuation = None
        intent = raw["intent"]
        if intent is not None and (
            intent["action"] == "apply" and view.status != "restored"
            or intent["action"] == "activate" and view.status == "restored" and view.activation is None
        ):
            continuation = {"action": intent["action"], "key": intent["key"], "body": intent["payload"]}
        return ProjectRestoreResumeView(view=view, continuation=continuation)
    finally:
        authorize()
