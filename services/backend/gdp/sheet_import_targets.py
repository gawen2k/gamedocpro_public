"""Bounded raw schema descriptors; cold reads have no storage initialization."""
from __future__ import annotations

import os
from typing import Any

from gdp.contracts import Id
from pydantic import TypeAdapter
from gdp.project_config import ProjectError, safe_path
from gdp.project_diagnostics_observation import ReadBudget, _read, _stamp, readonly_scope
from gdp.sheet_codec import parse_schema
from gdp.sheet_import_contracts import MAX_PUBLIC_BYTES, SheetImportTargets
from gdp.storage import WorkspaceStorage


def targets(storage: WorkspaceStorage, project_id: str) -> SheetImportTargets:
    budget = ReadBudget()
    base = safe_path(storage.repo / "sheets")
    def inventory() -> list[str]:
        found = []
        visited = 0
        if not base.exists():
            return found
        with os.scandir(base) as entries:
            for entry in entries:
                budget(0)
                visited += 1
                if visited > 20000:
                    raise ProjectError("sheet_import_targets_limit", "시트 목록 조회 한도를 넘었습니다.", 413)
                path = safe_path(base / entry.name)
                if not entry.is_dir(follow_symlinks=False):
                    continue
                TypeAdapter(Id).validate_python(entry.name)
                if not entry.name.startswith("sheet_"):
                    raise ValueError("sheet identity")
                found.append(f"sheets/{entry.name}/schema.json")
        return sorted(found)
    try:
        with readonly_scope(storage, budget):
            paths = inventory()
            stamps: dict[str, Any] = {}
            items = []
            truncated = len(paths) > 128
            for path in paths:
                stamps[path] = _stamp(storage.repo / path)
                raw = _read(storage.repo / path, budget, limit=8 * 1024 * 1024)
                if raw is None:
                    raise ValueError("missing schema")
                schema = parse_schema(raw).schema
                if path != f"sheets/{schema.id}/schema.json" or len(schema.columns) > 256:
                    raise ValueError("sheet scope")
                if len(items) < 128:
                    truncated |= len(schema.title) > 512 or any(len(c.label) > 512 for c in schema.columns)
                    items.append({"sheet_id": schema.id, "title": schema.title[:512], "columns": [{
                        "id": column.id, "label": column.label[:512], "kind": column.kind,
                        "nullable": column.nullable, "editable": column.editable,
                        "constraints": column.constraints.model_dump(mode="json")} for column in schema.columns]})
            if paths != inventory() or any(_stamp(storage.repo / path) != stamp for path, stamp in stamps.items()):
                raise ProjectError("sheet_import_targets_changed", "조회 중 시트 목록이 바뀌었습니다.", 409)
            value = SheetImportTargets.model_validate({"project_id": project_id, "storage_mode": "local",
                                                       "targets": items, "truncated": truncated})
            if len(value.model_dump_json().encode()) > MAX_PUBLIC_BYTES:
                raise ProjectError("sheet_import_targets_limit", "시트 선택 정보가 표시 한도를 넘었습니다.", 413)
            return value
    except ProjectError:
        raise
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise ProjectError("sheet_import_targets_invalid", "현재 시트 목록의 원문 형식을 확인해 주세요.", 422) from error
