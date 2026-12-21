"""Authorize a complete saved-sheet bundle before publishing any bytes."""
from __future__ import annotations

from collections.abc import Callable

from gdp.mutation import MutationEngine
from gdp.project_diagnostics_observation import readonly_scope
from gdp.sheet_export_bundle import SheetExportBundle, build_bundle
from gdp.sheet_export_contracts import ExportFormat
from gdp.sheet_export_snapshot import SheetExportSnapshot


class SheetExportService:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine, self.project_id = engine, project_id

    def export(self, sheet_id: str, *, format: ExportFormat,
               authorize: Callable[[], None]) -> SheetExportBundle:
        authorize()
        try:
            snapshot = SheetExportSnapshot(self.engine.storage, sheet_id)
            with readonly_scope(self.engine.storage, snapshot.budget):
                snapshot.read()
                bundle = build_bundle(snapshot, self.project_id, format)
                snapshot.final_check()
            return bundle
        finally:
            authorize()
