"""Bounded, project-owned upload staging and safe media metadata.

Upload state is temporary request/recovery state. Git remains the only version
history; a completed upload is published through the common Mutation Engine.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_validator

from gdp.contracts import Asset, Digest, Id, ReadSetEntry, canonical_json
from gdp.git_snapshot import lfs_executable
from gdp.project_config import ProjectError, private_directory, safe_path
from gdp.storage import WorkspaceStorage

PLAIN_GIT_MAX_BYTES = 8 * 1024 * 1024
LFS_MAX_BYTES = 128 * 1024 * 1024
MEDIA_COOKIE = "gdp_local_media"
_UPLOAD = re.compile(r"upload_[a-f0-9]{32}\Z")


class MediaInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class AssetInsertTarget(MediaInput):
    document_id: Id
    expected_digest: Digest
    block_id: Id
    after_block_id: Id | None = None
    body: str = Field(default="", max_length=100_000)


class StartAssetUpload(MediaInput):
    request_id: Id
    asset_id: Id
    original_filename: str = Field(min_length=1, max_length=255)
    size_bytes: int = Field(ge=0, le=LFS_MAX_BYTES)
    title: str = Field(min_length=1, max_length=500)
    module: str = Field(default="unclassified", max_length=500)
    description: str = Field(default="", max_length=100_000)
    tags: list[str] = Field(default_factory=list, max_length=100)
    storage_mode: Literal["lfs", "plain_git"] = "lfs"
    replace_target: ReadSetEntry | None = None
    insert_target: AssetInsertTarget | None = None
    inherit_asset_id: Id | None = None
    inherit_asset_digest: Digest | None = None

    @model_validator(mode="after")
    def shape(self) -> StartAssetUpload:
        if not self.request_id.startswith("req_") or not self.asset_id.startswith("asset_"):
            raise ValueError("Upload request and asset ID kinds must match")
        if self.replace_target and self.insert_target:
            raise ValueError("Select one insertion or replacement")
        if bool(self.inherit_asset_id) != bool(self.inherit_asset_digest):
            raise ValueError("Inherited asset requires its digest")
        if self.inherit_asset_id and not self.replace_target:
            raise ValueError("Only a replacement may inherit an asset description")
        if any(char in self.original_filename for char in "/\\\0\r\n"):
            raise ValueError("Original filename must be a single safe filename")
        if self.original_filename in {".", ".."}:
            raise ValueError("Invalid filename")
        if "\0" in self.title or not self.title.strip():
            raise ValueError("Upload title must be nonempty and contain no NUL")
        return self


class CompleteAssetUpload(MediaInput):
    request_id: Id
    expected_sha256: Digest | None = None


class EditAssetDescription(MediaInput):
    request_id: Id
    expected_digest: Digest
    description: str = Field(max_length=100_000)
    tags: list[str] = Field(max_length=100)
    source_capture_id: Id | None


class MediaCapabilities(MediaInput):
    lfs_available: bool
    plain_git_max_bytes: int
    lfs_max_bytes: int


class MediaUpload(MediaInput):
    upload_id: str
    asset_id: Id
    state: Literal["started", "uploaded", "complete"]
    size_bytes: int
    sha256: Digest | None
    storage_mode: Literal["lfs", "plain_git"]
    max_bytes: int


class MediaMutationResult(MediaInput):
    asset_id: Id
    saved: bool
    committed: bool
    synced: bool
    generation: int
    operation_id: str
    commit_oid: str | None
    resource_ids: list[str]


class MediaReference(ReadSetEntry):
    """Separate output name preserves optional fields in input read-set types."""


class AssetView(MediaInput):
    asset: Asset
    digest: Digest
    generation: int
    references: list[MediaReference]
    file_status: Literal["available", "missing", "corrupt"]
    content_url: str
    display: Literal["image", "audio", "video", "download"]


def capabilities() -> MediaCapabilities:
    # Probe the executable only. Do not install/configure LFS or invoke filters.
    executable = lfs_executable()
    try:
        result = subprocess.run([executable, "version"], capture_output=True,
                                check=False, timeout=5) if executable else None
        available = result is not None and result.returncode == 0 and result.stdout.startswith(b"git-lfs/")
    except (OSError, subprocess.TimeoutExpired):
        available = False
    return MediaCapabilities(lfs_available=available, plain_git_max_bytes=PLAIN_GIT_MAX_BYTES,
                             lfs_max_bytes=LFS_MAX_BYTES)


def detected_media(prefix: bytes) -> tuple[str, str, str]:
    """Recognize safe browser formats by bytes, never by the supplied extension."""
    if prefix.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image", "image/png", "png"
    if prefix.startswith(b"\xff\xd8\xff"):
        return "image", "image/jpeg", "jpg"
    if prefix.startswith((b"GIF87a", b"GIF89a")):
        return "image", "image/gif", "gif"
    if prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP":
        return "image", "image/webp", "webp"
    if prefix[:4] == b"RIFF" and prefix[8:12] == b"WAVE":
        return "audio", "audio/wav", "wav"
    if prefix.startswith(b"fLaC"):
        return "audio", "audio/flac", "flac"
    if prefix.startswith(b"ID3") or (len(prefix) > 1 and prefix[0] == 255 and prefix[1] & 0xE0 == 0xE0):
        return "audio", "audio/mpeg", "mp3"
    if prefix.startswith(b"OggS"):
        if b"theora" in prefix:
            return "video", "video/ogg", "ogv"
        return "audio", "audio/ogg", "ogg"
    if prefix[4:8] == b"ftyp":
        if prefix[8:12] in {b"M4A ", b"M4B "}:
            return "audio", "audio/mp4", "m4a"
        return "video", "video/mp4", "mp4"
    if prefix.startswith(b"\x1aE\xdf\xa3") and b"webm" in prefix[:512]:
        return "video", "video/webm", "webm"
    return "file", "application/octet-stream", "bin"


def blob_path(asset: Asset) -> str:
    blob = asset.blob
    return f"assets/blobs/{blob.sha256[:2]}/{blob.sha256}.{blob.extension}"


@contextmanager
def upload_publication(storage: WorkspaceStorage, permission: Callable[[], None] | None = None) -> Iterator[None]:
    """One locked spool change, checked again right before and after it."""
    with storage.locked():
        storage.require_current_write()
        if permission is not None:
            permission()
        yield
        storage.require_current_write()


class UploadStore:
    def __init__(self, storage: WorkspaceStorage, *, reclaim: bool = True) -> None:
        self.storage = storage
        self.root = storage.state / "uploads"
        if reclaim and not storage.restore_stopped:
            self.reclaim()

    def reclaim(self) -> None:
        """Recover abandoned stream files without disturbing active workers."""
        if not self.root.exists():
            return
        with self.storage.locked():
            self._reclaim()

    def _reclaim(self) -> None:
        if not self.root.exists():
            return
        safe_path(self.root)
        folders = {path.parent for name in ("content.part", "content.blob")
                   for path in self.root.glob("upload_*/" + name)}
        for folder in folders:
            upload_id = folder.name
            if self.storage.proof_identity is not None and upload_id in self.storage.proof_identity.legacy_job_ids:
                continue
            try:
                with self.lease(upload_id):
                    record = self.read(upload_id)
                    names = ["content.part"]
                    if record.get("cancelled") or record["state"] in {"started", "complete"}:
                        names.append("content.blob")
                    for name in names:
                        safe_path(self.folder(upload_id) / name).unlink(missing_ok=True)
            except ProjectError as error:
                if error.code not in {"upload_busy", "upload_missing", "upload_invalid"}:
                    raise

    def folder(self, upload_id: str) -> Path:
        if not _UPLOAD.fullmatch(upload_id):
            raise ProjectError("upload_missing", "업로드를 찾을 수 없습니다.", 404)
        return safe_path(self.root / upload_id)

    def read(self, upload_id: str) -> dict[str, Any]:
        path = self.folder(upload_id) / "upload.json"
        try:
            safe_path(path)
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "rb") as handle:
                info = os.fstat(handle.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_size > 2 * 1024 * 1024 + 4096
                        or (os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.geteuid()))):
                    raise ValueError("Invalid upload state")
                record = json.load(handle)
            if record["upload_id"] != upload_id:
                raise ValueError("Invalid upload identity")
            StartAssetUpload.model_validate(record["input"])
            return record
        except FileNotFoundError as error:
            raise ProjectError("upload_missing", "업로드를 찾을 수 없습니다.", 404) from error
        except (KeyError, TypeError, ValueError) as error:
            raise ProjectError("upload_invalid", "업로드 상태를 확인해 주세요.", 409) from error

    def write(self, record: dict[str, Any], *, permission: Callable[[], None] | None = None) -> None:
        with upload_publication(self.storage, permission):
            self._write(record)

    def _write(self, record: dict[str, Any]) -> None:
        folder = self.folder(record["upload_id"])
        private_directory(folder)
        descriptor, name = tempfile.mkstemp(prefix="upload-", dir=folder)
        temporary = Path(name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(canonical_json(record))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, folder / "upload.json")
            if os.name != "nt":
                descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        finally:
            temporary.unlink(missing_ok=True)

    def start(self, payload: StartAssetUpload, key: str, *,
              permission: Callable[[], None] | None = None) -> MediaUpload:
        limit = PLAIN_GIT_MAX_BYTES if payload.storage_mode == "plain_git" else LFS_MAX_BYTES
        if payload.size_bytes > limit:
            raise ProjectError("upload_too_large", "선택한 미디어 저장 방식의 용량을 초과했습니다.", 413)
        if payload.storage_mode == "lfs" and not capabilities().lfs_available:
            raise ProjectError("lfs_required", "Git LFS 설치 또는 제한된 일반 Git 저장을 선택해 주세요.", 409)
        raw = payload.model_dump(mode="json")
        fingerprint = hashlib.sha256(canonical_json(raw)).hexdigest()
        upload_id = self.id_for(key)
        with self.storage.locked():
            if (self.folder(upload_id) / "upload.json").exists():
                record = self.read(upload_id)
                if record["fingerprint"] != fingerprint:
                    raise ProjectError("idempotency_conflict", "이미 사용한 업로드 요청의 내용이 다릅니다.", 409)
                return self.view(record)
            # Prevent a request ID from being reused with a different start key.
            records = list(self.root.glob("upload_*/upload.json"))
            active = [self.read(path.parent.name) for path in records]
            if sum(item["state"] != "complete" and not item.get("cancelled") for item in active) >= 100:
                raise ProjectError("upload_capacity", "업로드 요청 상태를 정리한 뒤 다시 시도해 주세요.", 503)
            for path in records:
                previous = self.read(path.parent.name)
                if previous["input"]["request_id"] == payload.request_id:
                    raise ProjectError("idempotency_conflict", "이미 사용한 업로드 요청 ID입니다.", 409)
            record = {"upload_id": upload_id, "input": raw, "fingerprint": fingerprint,
                      "key": key, "state": "started", "sha256": None, "result": None}
            self.write(record, permission=permission)
            return self.view(record)

    def id_for(self, key: str) -> str:
        """The upload ID a start key always gets in this repository."""
        key_hash = hashlib.sha256(key.encode()).hexdigest()
        return "upload_" + uuid5(NAMESPACE_URL, self.storage.proof_repo + key_hash).hex

    @staticmethod
    def view(record: dict[str, Any]) -> MediaUpload:
        raw = record["input"]
        return MediaUpload(upload_id=record["upload_id"], asset_id=raw["asset_id"],
                           state=record["state"], size_bytes=raw["size_bytes"],
                           sha256=record["sha256"], storage_mode=raw["storage_mode"],
                           max_bytes=PLAIN_GIT_MAX_BYTES if raw["storage_mode"] == "plain_git" else LFS_MAX_BYTES)

    @contextmanager
    def lease(self, upload_id: str, *, permission: Callable[[], None] | None = None) -> Iterator[None]:
        folder = self.folder(upload_id)
        self.read(upload_id)
        descriptor: int | None = None
        try:
            with upload_publication(self.storage, permission):
                descriptor = os.open(folder / "lease.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
                info = os.fstat(descriptor)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ProjectError("upload_invalid", "업로드 잠금 파일을 확인해 주세요.", 409)
                if os.name == "nt":
                    import msvcrt
                    if info.st_size == 0:
                        os.write(descriptor, b"0")
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        except BlockingIOError as error:
            raise ProjectError("upload_busy", "업로드가 처리 중입니다. 잠시 후 다시 시도해 주세요.", 409) from error
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def cancel(self, upload_id: str, *, permission: Callable[[], None] | None = None) -> None:
        if self.read(upload_id).get("cancelled"):
            return
        with self.lease(upload_id, permission=permission), self.storage.locked():
            record = self.read(upload_id)
            if record["state"] == "complete":
                raise ProjectError("upload_complete", "완료된 원본은 업로드 취소로 삭제할 수 없습니다.", 409)
            with upload_publication(self.storage, permission):
                for name in ("content.part", "content.blob"):
                    safe_path(self.folder(upload_id) / name).unlink(missing_ok=True)
                # Keep the request identity after explicit cancellation.
                record["cancelled"] = True
                self.write(record, permission=permission)

    def content(self, upload_id: str) -> Path:
        return safe_path(self.folder(upload_id) / "content.blob")

