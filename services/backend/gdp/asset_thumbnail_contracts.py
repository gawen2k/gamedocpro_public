"""HTTP contract for an unavailable thumbnail (ADR 0117 section 4)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

ThumbnailReason = Literal[
    "unsupported_type", "too_large", "decode_failed", "content_missing", "generator_unavailable"
]


class ThumbnailUnavailableDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: ThumbnailReason


class ThumbnailUnavailableError(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: Literal["thumbnail_unavailable"]
    message: str
    details: ThumbnailUnavailableDetails


class ThumbnailUnavailableResponse(BaseModel):
    """404 body: no thumbnail for this image, and why. The web then follows the reason."""

    model_config = ConfigDict(extra="forbid")
    detail: ThumbnailUnavailableError


THUMBNAIL_SCHEMAS = {"thumbnail-unavailable": ThumbnailUnavailableResponse}
