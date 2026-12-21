"""Current and late authorized publication of project diagnostic observations."""
from __future__ import annotations

from collections.abc import Callable

from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.project_diagnostics_contracts import (
    DiagnosticsExportGit, DiagnosticsExportSource, ProjectDiagnosticsExport, ProjectDiagnosticsView,
)
from gdp.project_diagnostics_observation import ProjectDiagnosticsObserver, coverage, readonly_scope
from gdp.projects import utc_now


class ProjectDiagnosticsService:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine, self.project_id = engine, project_id

    def observe(self, *, authorize: Callable[[], None] | None = None) -> ProjectDiagnosticsView:
        if authorize is not None:
            authorize()
        try:
            observer = ProjectDiagnosticsObserver(self.engine.storage)
            with readonly_scope(self.engine.storage, observer.budget):
                git = observer.git()
                storage = observer.journal()
                source = observer.source()
                cache = observer.cache(storage.generation)
                runtime = observer.runtime()
                observer.final_check(git, source, storage, cache)
                if not source.coverage.complete and cache.state == "current":
                    cache = cache.model_copy(update={"state": "unknown", "status": "limited",
                        "coverage": coverage("cache_metadata", ["freshness_unknown"])})
                view = ProjectDiagnosticsView.model_validate({
                    "project_id": self.project_id, "observed_at": utc_now(),
                    "project_path": str(self.engine.storage.repo),
                    "storage": storage.model_dump(mode="json"), "git": git.model_dump(mode="json"),
                    "source": source.model_dump(mode="json"), "cache": cache.model_dump(mode="json"),
                    "runtime": runtime.model_dump(mode="json"),
                })
                if len(view.model_dump_json().encode("utf-8")) > view.limits.max_response_bytes:
                    raise ProjectError("diagnostics_response_limit", "진단 응답 크기 한도를 넘었습니다.", 413)
            return view
        finally:
            if authorize is not None:
                authorize()

    @staticmethod
    def export(view: ProjectDiagnosticsView) -> ProjectDiagnosticsExport:
        # Construct each allowlisted field explicitly. Never recursively redact
        # an arbitrary observation or serialize a caught exception.
        git = view.git
        source = view.source
        return ProjectDiagnosticsExport(
            project_id=view.project_id, observed_at=view.observed_at,
            storage=view.storage,
            git=DiagnosticsExportGit(status=git.status, coverage=git.coverage, head_oid=git.head_oid,
                detached=git.detached, remote_configured=git.remote_configured,
                tracked_changed_count=git.tracked_changed_count, staged_count=git.staged_count,
                unstaged_count=git.unstaged_count),
            source=DiagnosticsExportSource(status=source.status, coverage=source.coverage,
                validated_files=source.validated_files, document_count=source.document_count,
                sheet_count=source.sheet_count, asset_count=source.asset_count,
                diagnostic_count=source.diagnostic_count, bytes_read=source.bytes_read),
            cache=view.cache, runtime=view.runtime, limits=view.limits,
        )
