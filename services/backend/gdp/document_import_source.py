"""The same bounded immutable spool, with a distinct Markdown identity domain."""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import cast

from gdp.document_import_contracts import DocumentImportSourceView
from gdp.project_config import ProjectError
from gdp.sheet_import_source import SheetImportSourceStore
from gdp.storage import WorkspaceStorage

MAX_DOCUMENT_BYTES = 8 * 1024 * 1024


def _translate(error: ProjectError) -> ProjectError:
    if error.code.startswith("sheet_import_source_"):
        return ProjectError(error.code.replace("sheet_import_source_", "document_import_source_", 1), error.message, error.status)
    return error


class _MarkdownSpool(SheetImportSourceStore):
    source_prefix = "idsource_"
    source_pattern = re.compile(r"idsource_[a-f0-9]{32}\Z")
    root_name = "document-import-sources"
    key_name = "document-import-source.key"
    view_model = DocumentImportSourceView
    fixed_kind = "md"
    allowed_kinds = frozenset({"md"})
    max_file_bytes = MAX_DOCUMENT_BYTES
    source_family = "document_import_v1"


class DocumentImportSourceStore:
    def __init__(self, storage: WorkspaceStorage, project_id: str) -> None:
        self._spool = _MarkdownSpool(storage, project_id)
        self.storage, self.root, self.key_path = storage, self._spool.root, self._spool.key_path

    def save(self, raw: bytes, *, key: str, request_id: str,
             authorize: Callable[[], None] | None = None) -> DocumentImportSourceView:
        try:
            return cast(DocumentImportSourceView, self._spool.save(raw, key=key, request_id=request_id, kind="md", authorize=authorize))
        except ProjectError as error:
            raise _translate(error) from error

    def read(self, source_id: str, *, authorize: Callable[[], None] | None = None) -> tuple[bytes, DocumentImportSourceView]:
        try:
            raw, view = self._spool.read(source_id, authorize=authorize)
            return raw, cast(DocumentImportSourceView, view)
        except ProjectError as error:
            raise _translate(error) from error

    def by_request(self, request_id: str, *, authorize: Callable[[], None] | None = None) -> DocumentImportSourceView | None:
        try:
            return cast(DocumentImportSourceView | None, self._spool.by_request(request_id, authorize=authorize))
        except ProjectError as error:
            if error.code == "document_import_source_missing":
                return None
            raise
