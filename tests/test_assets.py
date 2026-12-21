"""Safe byte detection, range parsing and upload contract boundaries."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from gdp.asset_api import byte_range
from gdp.assets import StartAssetUpload, detected_media
from gdp.project_config import ProjectError


@pytest.mark.parametrize(("source", "kind", "mime", "extension"), [
    (b"\x89PNG\r\n\x1a\n", "image", "image/png", "png"),
    (b"\xff\xd8\xfffake", "image", "image/jpeg", "jpg"),
    (b"RIFF1234WAVE", "audio", "audio/wav", "wav"),
    (b"ID3\x04\0\0", "audio", "audio/mpeg", "mp3"),
    (b"\0\0\0\x18ftypmp42", "video", "video/mp4", "mp4"),
    (b"<svg><script>alert(1)</script></svg>", "file", "application/octet-stream", "bin"),
    (b"<html><script>alert(1)</script></html>", "file", "application/octet-stream", "bin"),
    (b"", "file", "application/octet-stream", "bin"),
])
def test_detection_uses_bytes_and_preserves_unsafe_unknown_downloads(
    source: bytes, kind: str, mime: str, extension: str,
) -> None:
    assert detected_media(source) == (kind, mime, extension)


@pytest.mark.parametrize(("header", "expected"), [
    (None, (0, 9, False)), ("bytes=0-3", (0, 3, True)),
    ("bytes=6-", (6, 9, True)), ("bytes=-3", (7, 9, True)),
    ("bytes=-100", (0, 9, True)), ("bytes=0-100", (0, 9, True)),
])
def test_media_ranges(header: str | None, expected: tuple[int, int, bool]) -> None:
    assert byte_range(header, 10) == expected


@pytest.mark.parametrize("header", ["bytes=10-", "bytes=5-1", "bytes=-0", "bytes=0-1,3-4", "bytes=-", "bytes=" + "9" * 5000 + "-"])
def test_invalid_ranges_are_bounded_and_rejected(header: str) -> None:
    with pytest.raises(ProjectError) as error:
        byte_range(header, 10)
    assert error.value.status == 416


@pytest.mark.parametrize("filename", ["../a.png", "a/b.png", "C:\\a.png", "evil\r\nheader.png", "..", "a\0.png"])
def test_upload_filename_is_display_metadata_not_a_path(filename: str) -> None:
    with pytest.raises(ValidationError):
        StartAssetUpload(request_id="req_test", asset_id="asset_test", original_filename=filename,
                         size_bytes=1, title="원본", storage_mode="plain_git")


def test_implicit_lfs_and_missing_description_do_not_generate_content_facts() -> None:
    upload = StartAssetUpload(request_id="req_test", asset_id="asset_test",
                              original_filename="unknown.bin", size_bytes=1, title="원본")
    assert upload.storage_mode == "lfs"
    assert upload.description == ""

