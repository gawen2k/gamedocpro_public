"""Bounded reads of current originals and stored summaries for the planning read tools.

``get_context`` (question mode), ``read_source``, ``open_project`` and the answer check of
``submit_result`` read fresh original bytes through this module. It never writes; the
signed observation lives in the caller's context ID. The capture-based context
preparation it was split from was removed by ADR 0111.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal, cast

from pydantic import Field, ValidationError

from gdp.blob_files import regular_file
from gdp.contracts import ReadSetEntry, StrictModel, canonical_json
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError, safe_path
from gdp.resource_index import ResourceIndex
from gdp.search_contracts import SearchReference
from gdp.sheet_codec import file_digest, load_json
from gdp.summary_contracts import SummaryMetadata

SourceReason = Literal["selected", "search"]

_MAX_FILES = 4096
_MAX_FILE_BYTES = 16 * 1024 * 1024
_MAX_SCAN_BYTES = 64 * 1024 * 1024
_MAX_SUMMARY_BYTES = 524_288
_SOURCE_RULES = (
    ("docs", (".md",)),
    ("sheets", ("schema.json", ".jsonl")),
    ("assets/meta", (".json",)),
    ("views", (".json",)),
    ("settings", (".json",)),
)


class ContextBudgets(StrictModel):
    max_bytes: Annotated[int, Field(ge=8192, le=2_097_152)] = 524_288
    max_resources: Annotated[int, Field(ge=1, le=256)] = 64
    max_rows: Annotated[int, Field(ge=0, le=1000)] = 200


@dataclass(frozen=True, slots=True)
class SourceSummary:
    state: Literal["fresh", "stale", "unverified", "missing"]
    text: str


@dataclass(frozen=True, slots=True)
class Source:
    kind: Literal["doc", "block", "schema", "row", "asset", "view"]
    title: str
    text: str


def read_digest(index: ResourceIndex, entry: ReadSetEntry) -> str | None:
    """The current digest of an observed location, or None if it is gone or not a source."""
    resource = index.resources.get(entry.resource_id)
    if resource is None or resource.kind not in {"doc", "sheet", "asset", "view"}:
        return None
    if entry.kind == "block":
        block = index.blocks.get(entry.block_id or "")
        return block[1].digest if block and block[0] == entry.resource_id else None
    if entry.kind == "row":
        row = index.rows.get(entry.resource_id, {}).get(entry.row_id or "")
        if entry.column_id is not None:
            column = index.resources.get(entry.column_id)
            if (
                column is None
                or column.kind != "col"
                or column.raw["sheet_id"] != entry.resource_id
            ):
                return None
        return row.digest if row else None
    if entry.kind == "schema":
        schema = index.schemas.get(entry.resource_id)
        return schema.digest if schema else None
    return resource.digest if entry.kind == "resource" else None


def search_read(reference: SearchReference) -> ReadSetEntry:
    assert reference.observed_digest is not None
    return ReadSetEntry(
        resource_id=reference.resource_id,
        digest=reference.observed_digest,
        kind=reference.digest_scope,
        block_id=reference.block_id,
        row_id=reference.row_id,
        column_id=reference.column_id,
    )


class _BoundedResourceIndex(ResourceIndex):
    def __init__(self, reader: SourceReader) -> None:
        self.reader = reader
        super().__init__(reader.engine.storage)

    def read(self, path: str) -> bytes:
        if path not in self.files:
            stamp = self._stamp(path)
            source = self.reader._bounded_read(path)
            if source is None:
                raise ProjectError("resource_missing", "문맥 원본 파일이 없습니다.", 404)
            if self._stamp(path) != stamp:
                raise ProjectError(
                    "revision_conflict", "문맥 원본이 읽는 동안 변경되었습니다.", 412
                )
            self.reader._scan_bytes += len(source)
            if self.reader._scan_bytes > _MAX_SCAN_BYTES:
                raise ProjectError(
                    "context_scan_limit", "문맥 원본 크기가 안전한 조회 한도를 넘었습니다.", 413
                )
            self.files[path] = source
            self.stamps[path] = stamp
        return self.files[path]


class SourceReader:
    def __init__(self, engine: MutationEngine, project_id: str) -> None:
        self.engine = engine
        self.project_id = project_id
        self._scan_bytes = 0

    def _bounded_read(self, path: str) -> bytes | None:
        try:
            with regular_file(self.engine.storage._path(path)) as file:
                source = file.read(_MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            return None
        if len(source) > _MAX_FILE_BYTES:
            raise ProjectError(
                "context_scan_limit", "문맥 원본 파일이 안전한 조회 한도를 넘었습니다.", 413
            )
        return source

    def _paths(self, directory: str, suffixes: tuple[str, ...]) -> list[str]:
        # These directory names come only from the server's fixed scan rules.
        # WorkspaceStorage._path validates file paths and intentionally rejects
        # a top-level directory such as "docs".
        base = safe_path(self.engine.storage.repo / directory)
        if not base.exists():
            return []
        paths: list[str] = []
        for parent, directories, names in os.walk(base, followlinks=False):
            for name in (*directories, *names):
                item = safe_path(Path(parent) / name)
                if name.startswith("."):
                    if name == ".gitkeep" and name in names:
                        continue
                    raise ProjectError(
                        "context_private_path",
                        "자료 폴더의 숨김 경로는 문맥으로 읽을 수 없습니다.",
                        409,
                    )
                if item.is_file() and name.endswith(suffixes):
                    paths.append(item.relative_to(self.engine.storage.repo).as_posix())
                    if len(paths) > _MAX_FILES:
                        raise ProjectError(
                            "context_scan_limit",
                            "문맥 원본 파일 수가 안전한 조회 한도를 넘었습니다.",
                            413,
                        )
        return sorted(paths)

    def _preflight(self) -> None:
        total = count = 0
        for directory, suffixes in (
            *_SOURCE_RULES,
            ("catalog", (".json",)),
            ("summaries", (".md", ".meta.json")),
        ):
            for path in self._paths(directory, suffixes):
                count += 1
                size = self.engine.storage._path(path).stat().st_size
                total += size
                if count > _MAX_FILES or size > _MAX_FILE_BYTES or total > _MAX_SCAN_BYTES:
                    raise ProjectError(
                        "context_scan_limit", "문맥 원본 크기가 안전한 조회 한도를 넘었습니다.", 413
                    )

    def index(self) -> ResourceIndex:
        self._preflight()
        self._scan_bytes = 0
        try:
            # Fresh bytes are mandatory here: same size/mtime must not hide edits.
            return _BoundedResourceIndex(self)
        except (ValidationError, ValueError, UnicodeError) as error:
            if isinstance(error, ProjectError):
                raise
            raise ProjectError(
                "invalid_original",
                "문맥 원본의 형식을 확인해 주세요. 원본은 변경하지 않았습니다.",
                409,
            ) from error

    def summary(self, index: ResourceIndex, module: str | None) -> SourceSummary:
        """The stored project or module summary and whether its recorded dependencies are current."""
        scope: Literal["module", "project"] = "module" if module is not None else "project"
        stem = "project" if module is None else f"modules/{module}"
        path, meta_path = f"summaries/{stem}.md", f"summaries/{stem}.meta.json"
        source = self._bounded_read(path)
        metadata_bytes = self._bounded_read(meta_path)
        self._scan_bytes += sum(len(item) for item in (source, metadata_bytes) if item is not None)
        if self._scan_bytes > _MAX_SCAN_BYTES:
            raise ProjectError(
                "context_scan_limit", "문맥 원본 크기가 안전한 조회 한도를 넘었습니다.", 413
            )
        if source is None:
            return SourceSummary(state="missing", text="")
        digest = file_digest(source)
        text = ""
        state: Literal["fresh", "stale", "unverified"] = "unverified"
        if len(source) <= _MAX_SUMMARY_BYTES:
            try:
                text = source.decode("utf-8")
            except UnicodeError:
                text = ""
        if metadata_bytes is not None and len(metadata_bytes) <= _MAX_SUMMARY_BYTES and text:
            try:
                metadata = SummaryMetadata.model_validate(load_json(metadata_bytes))
                if metadata.scope != scope or metadata.module != module:
                    raise ValueError("summary sidecar ownership")
                current = all(
                    read_digest(index, item) == item.digest for item in metadata.dependencies
                )
                if metadata.inventory_digest is not None:
                    from gdp.summary_snapshot import inventory_digest

                    current = current and metadata.inventory_digest == inventory_digest(
                        index, scope, module
                    )
                if metadata.markdown_digest is not None:
                    current = current and metadata.markdown_digest == digest
                state = (
                    "stale"
                    if not current
                    else "fresh"
                    if metadata.coverage == "complete"
                    else "unverified"
                )
            except (ValidationError, ValueError, UnicodeError):
                state = "unverified"
        return SourceSummary(state=state, text=text)

    def source(
        self,
        index: ResourceIndex,
        resource_id: str,
        *,
        block_id: str | None = None,
        row_id: str | None = None,
    ) -> tuple[Source, ReadSetEntry] | None:
        """The current text of a fixed location and its read-set entry, or None if absent."""
        resource = index.resources.get(resource_id)
        if resource is None or resource.kind not in {"doc", "sheet", "asset", "view"}:
            return None
        title = resource.raw["title"]
        kind = resource.kind
        digest = resource.digest
        if block_id is not None:
            block = index.blocks.get(block_id)
            if block is None or block[0] != resource_id:
                return None
            kind, digest = "block", block[1].digest
            document = index.documents[resource_id]
            text = document.source[block[1].start : block[1].end].decode("utf-8")
        elif row_id is not None:
            row = index.rows.get(resource_id, {}).get(row_id)
            if row is None:
                return None
            kind, digest, text = "row", row.digest, canonical_json(row.raw).decode("utf-8")
        elif kind == "doc":
            text = index.documents[resource_id].source.decode("utf-8")
        elif kind == "sheet":
            kind = "schema"
            text = canonical_json(index.schemas[resource_id].raw).decode("utf-8")
        elif kind == "asset":
            # No blob bytes, upload tickets, filename paths or credentials are read.
            raw = {
                name: resource.raw[name]
                for name in (
                    "id",
                    "kind",
                    "module",
                    "status",
                    "title",
                    "description",
                    "description_status",
                    "tags",
                    "source_capture_id",
                )
            }
            text = canonical_json(raw).decode("utf-8")
        else:
            text = canonical_json(resource.raw).decode("utf-8")
        entry = ReadSetEntry(
            resource_id=resource_id,
            digest=digest,
            block_id=block_id,
            row_id=row_id,
            kind="schema"
            if kind == "schema"
            else "block"
            if block_id
            else "row"
            if row_id
            else "resource",
        )
        return Source(
            kind=cast(Literal["doc", "block", "schema", "row", "asset", "view"], kind),
            title=title,
            text=text,
        ), entry
