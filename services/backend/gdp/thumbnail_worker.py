"""Thumbnail worker process (ADR 0117 section 4, stage 5).

The server runs the Rust generator in separate low-priority processes so a slow or failing
decode can be stopped at the time limit without touching the web process, and so background
work yields the CPU to user saves and searches.

Frames on stdin/stdout are ``>IQ`` (header length, data length), a JSON header and raw bytes.
The worker first sends ``{"status": ..., "version": ...}``. Each request header is
``{"width", "max_pixels", "max_alloc"}`` with the original image bytes; each reply header is
``{"ok": true, "format", "width", "height", "source_width", "source_height", "animated"}`` with
the thumbnail bytes, or ``{"ok": false, "reason", "detail"}``.
"""

from __future__ import annotations

import contextlib
import json
import os
import struct
import sys
from typing import IO, Any

FRAME = struct.Struct(">IQ")
MAX_HEADER = 64 * 1024
NICE = 10


def write_frame(stream: IO[bytes], header: dict[str, Any], data: bytes = b"") -> None:
    encoded = json.dumps(header, separators=(",", ":")).encode()
    stream.write(FRAME.pack(len(encoded), len(data)))
    stream.write(encoded)
    if data:
        stream.write(data)
    stream.flush()


def read_exact(stream: IO[bytes], size: int) -> bytes | None:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_frame(stream: IO[bytes], max_data: int) -> tuple[dict[str, Any], bytes] | None:
    raw = read_exact(stream, FRAME.size)
    if raw is None:
        return None
    header_size, data_size = FRAME.unpack(raw)
    if header_size > MAX_HEADER or data_size > max_data:
        raise ValueError("frame too large")
    header = read_exact(stream, header_size)
    data = read_exact(stream, data_size) if data_size else b""
    if header is None or data is None:
        return None
    decoded = json.loads(header)
    if not isinstance(decoded, dict):
        raise ValueError("frame header must be an object")
    return decoded, data


def main() -> int:
    from gdp import thumbnail_native

    output = sys.stdout.buffer
    # Nothing else may write to the frame stream.
    sys.stdout = sys.stderr
    with contextlib.suppress(OSError):
        os.nice(NICE)
    generator, status = thumbnail_native.load()
    version = generator.info.get("version", "") if generator is not None else ""
    write_frame(output, {"status": status, "version": version})
    if generator is None:
        return 0
    while True:
        frame = read_frame(sys.stdin.buffer, 1 << 31)
        if frame is None:
            return 0
        header, data = frame
        try:
            made = generator.generate(
                data,
                int(header["width"]),
                max_pixels=int(header["max_pixels"]),
                max_alloc=int(header["max_alloc"]),
            )
        except thumbnail_native.ThumbnailUnavailable as error:
            write_frame(output, {"ok": False, "reason": error.reason, "detail": error.detail})
            continue
        write_frame(
            output,
            {
                "ok": True,
                "format": made.format,
                "width": made.width,
                "height": made.height,
                "source_width": made.source_width,
                "source_height": made.source_height,
                "animated": made.animated,
            },
            made.data,
        )


if __name__ == "__main__":
    raise SystemExit(main())
