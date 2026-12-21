"""The one cache exception: private thumbnails."""

from __future__ import annotations

from starlette.requests import Request
from starlette.responses import Response

# The browser may keep a thumbnail for this user but must revalidate it (ETag, 304) each time.
THUMBNAIL_CACHE_CONTROL = "private, no-cache"
_THUMBNAIL_TYPES = {"image/jpeg", "image/webp"}


def allow_private_thumbnail_cache(request: Request) -> None:
    """Called by the thumbnail route (ADR 0117 section 4)."""
    request.state.private_thumbnail = True


def response_cache_control(request: Request, response: Response) -> str:
    """Both HTTP guards must retain the same cache exception."""
    if (
        getattr(request.state, "private_thumbnail", False) is True
        and request.method in {"GET", "HEAD"}
        and "set-cookie" not in response.headers
        and (
            response.status_code == 304
            or (response.status_code == 200 and response.headers.get("content-type") in _THUMBNAIL_TYPES)
        )
    ):
        return THUMBNAIL_CACHE_CONTROL
    return "no-store"
