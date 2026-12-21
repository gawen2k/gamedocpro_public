"""Bounded nonrecovering original scope; summary bytes never feed generation."""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, cast

from gdp.contracts import ReadSetEntry, canonical_json, json_digest
from gdp.project_config import ProjectError, safe_path
from gdp.project_diagnostics_observation import ReadBudget, _read, _stamp, readonly_scope
from gdp.resource_index import ResourceIndex
from gdp.saved_export import SavedExportJournal
from gdp.sheet_codec import file_digest, load_json
from gdp.storage import WorkspaceStorage
from gdp.summary_contracts import SummaryMetadata, SummaryScope, SummarySource, SummaryView

MAX_SOURCE_BYTES = 1024 * 1024
MAX_DEPENDENCIES = 512
ROOTS = ("docs", "sheets", "assets/meta", "views")


def summary_paths(scope: SummaryScope) -> tuple[str, str]:
    stem = "project" if scope.scope == "project" else "modules/" + str(scope.module)
    return f"summaries/{stem}.md", f"summaries/{stem}.meta.json"


def scoped_paths(index: ResourceIndex, scope: str, module: str | None) -> list[str]:
    if scope == "project":
        return sorted(path for path in index.files if path.startswith(("docs/", "sheets/", "assets/meta/", "views/")))
    paths: set[str] = set()
    for resource in index.resources.values():
        if resource.kind not in {"doc", "sheet", "asset", "view"}:
            continue
        raw = resource.raw
        owner = index.resources.get(raw.get("sheet_id", "")) if resource.kind == "view" else resource
        if owner is None or owner.raw.get("module") != module:
            continue
        paths.add(resource.path)
        if resource.kind == "sheet":
            paths.update(path for path in index.files if path.startswith(f"sheets/{resource.id}/rows/"))
    return sorted(paths)


def inventory_digest(index: ResourceIndex, scope: str, module: str | None) -> str:
    return json_digest({"scope": scope, "module": module,
                        "files": [{"path": path, "digest": file_digest(index.files[path])}
                                  for path in scoped_paths(index, scope, module)]})


class _ReadStorage:
    """Only the ResourceIndex's constructor/read interface, inside readonly_scope."""
    def __init__(self, storage: WorkspaceStorage, budget: ReadBudget) -> None:
        self.repo, self.storage, self.budget = storage.repo, storage, budget

    @contextmanager
    def read_batch(self) -> Iterator[None]:
        yield

    def read_file(self, path: str) -> bytes | None:
        return _read(safe_path(self.repo / path), self.budget, limit=8 * 1024 * 1024)


class SummaryIndex(ResourceIndex):
    def __init__(self, storage: WorkspaceStorage, budget: ReadBudget) -> None:
        self.budget = budget
        super().__init__(cast(WorkspaceStorage, _ReadStorage(storage, budget)))

    def _paths(self, directory: str, suffix: str | tuple[str, ...]) -> list[str]:
        if not any(directory == root or directory.startswith(root + "/") for root in ROOTS):
            return []
        base = safe_path(self.storage.repo / directory)
        if not base.exists():
            return []
        pending, result = [base], []
        while pending:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    self.budget.path()
                    path = safe_path(Path(entry.path))
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(path)
                    elif entry.name.endswith(suffix):
                        result.append(path.relative_to(self.storage.repo).as_posix())
        return sorted(result)


class SummarySnapshot:
    def __init__(self, storage: WorkspaceStorage, project_id: str, scope: SummaryScope) -> None:
        self.storage, self.project_id = storage, project_id
        self.scope = SummaryScope(scope=scope.scope, module=scope.module)
        self.budget = ReadBudget()
        self.journal = SavedExportJournal(storage, self.budget, error_prefix="summary")
        self.sources: list[SummarySource] = []
        self.expected: dict[str, str | None] = {}

    def read(self) -> SummaryView:
        try:
            with readonly_scope(self.storage, self.budget):
                self.journal.read()
                index = SummaryIndex(self.storage, self.budget)
                selected = scoped_paths(index, self.scope.scope, self.scope.module)
                inventory = inventory_digest(index, self.scope.scope, self.scope.module)
                self.expected = {path: file_digest(index.files[path]) for path in selected}
                resources = [resource for resource in index.resources.values()
                             if resource.kind in {"doc", "sheet", "asset", "view"} and resource.path in selected]
                candidates: list[SummarySource] = []
                for resource in sorted(resources, key=lambda item: item.id):
                    if resource.kind == "doc":
                        text = index.documents[resource.id].source.decode("utf-8")
                    else:
                        text = canonical_json(resource.raw).decode("utf-8")
                    entry = ReadSetEntry(resource_id=resource.id, digest=resource.digest,
                                         kind="schema" if resource.kind == "sheet" else "resource")
                    candidates.append(SummarySource(dependency=entry, title=resource.raw["title"], text=text))
                    if resource.kind == "sheet":
                        for row_id, row in sorted(index.rows[resource.id].items()):
                            candidates.append(SummarySource(dependency=ReadSetEntry(resource_id=resource.id,
                                row_id=row_id, digest=row.digest, kind="row"), title=resource.raw["title"],
                                text=canonical_json(row.raw).decode("utf-8")))
                self.sources = []
                size = 0
                for item in candidates:
                    charge = len(item.model_dump_json().encode("utf-8"))
                    if len(self.sources) < MAX_DEPENDENCIES and size + charge <= MAX_SOURCE_BYTES:
                        self.sources.append(item)
                        size += charge
                omitted = len(candidates) - len(self.sources) + len(index.diagnostics)
                coverage = "partial" if omitted else "complete" if candidates else "empty"
                dependencies = [item.dependency for item in self.sources]
                md_path, meta_path = summary_paths(self.scope)
                summary_stamps = {path: _stamp(self.storage.repo / path) for path in (md_path, meta_path)}
                md = _read(self.storage.repo / md_path, self.budget, limit=524288)
                meta = _read(self.storage.repo / meta_path, self.budget, limit=524288)
                self.expected.update({md_path: file_digest(md), meta_path: file_digest(meta)})
                markdown = md.decode("utf-8") if md is not None else ""
                state = "missing" if md is None else "unverified"
                if md is not None and meta is not None:
                    try:
                        metadata = SummaryMetadata.model_validate(load_json(meta))
                        if metadata.scope != self.scope.scope or metadata.module != self.scope.module:
                            raise ValueError("summary ownership")
                        if (metadata.inventory_digest is not None and metadata.markdown_digest is not None):
                            state = ("stale" if metadata.inventory_digest != inventory or metadata.markdown_digest != file_digest(md)
                                     else "partial" if metadata.coverage == "partial" else "empty" if not candidates else "fresh")
                    except (ValueError, UnicodeError):
                        pass
                self.journal.verify_sources(index.files, owns=lambda path: path in selected)
                if not index.is_current():
                    raise ProjectError("summary_changed", "요약 범위를 읽는 동안 원문이 바뀌었습니다.", 412)
                if any(_stamp(self.storage.repo / path) != stamp for path, stamp in summary_stamps.items()):
                    raise ProjectError("summary_changed", "요약을 읽는 동안 본문이나 검증 정보가 바뀌었습니다.", 412)
                self.journal.final_check()
                self.budget(0)
                self.view = SummaryView(**self.scope.model_dump(), project_id=self.project_id,
                    state=state, markdown=markdown, summary_digest=file_digest(md), metadata_digest=file_digest(meta),
                    manifest_digest=json_digest({"inventory": inventory, "expected": self.expected,
                        "dependencies": [entry.model_dump(mode="json") for entry in dependencies], "coverage": coverage}),
                    inventory_digest=inventory, coverage=coverage, source_count=len(self.sources), omitted_count=omitted,
                    dependencies=dependencies,
                    modules=sorted({str(item.raw["module"]) for item in index.resources.values()
                                    if item.kind in {"doc", "sheet", "asset"}
                                    and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", str(item.raw.get("module", "")))})[:512])
                return self.view
        except ProjectError:
            raise
        except (OSError, ValueError, TypeError, KeyError, UnicodeError, RecursionError) as error:
            raise ProjectError("summary_source_invalid", "요약 범위의 원문과 저장 상태를 확인해 주세요.", 409) from error
