"""Closed metadata represented by the MD download's validated headers."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, field_validator

from gdp.contracts import Digest, Id, StrictModel, require_prefix


class DocumentExportInfo(StrictModel):
    format_version: Literal[1] = 1
    project_id: Id
    document_id: Id
    sha256: Digest
    size_bytes: Annotated[int, Field(ge=0, le=8388608)]
    storage_state: Literal["uninitialized", "saved", "saved_pending"]

    @field_validator("project_id")
    @classmethod
    def project_identity(cls, value: str) -> str:
        require_prefix(value, "proj")
        return value

    @field_validator("document_id")
    @classmethod
    def document_identity(cls, value: str) -> str:
        require_prefix(value, "doc")
        return value


DOC_EXPORT_SCHEMAS = {"document-export-info": DocumentExportInfo}
