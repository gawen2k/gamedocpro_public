"""Rename a project: its ``project.yaml`` name as one ordinary uncommitted save (ADR 0123).

``project.yaml`` is the source of the name (the project list and every screen read it, ADR 0008); the
registry keeps only the copy made at registration. The new file goes through the same save queue as
document edits with the observed digest of ``project.yaml``, so a stale screen is refused, the change
shows on the changes screen and the user commits it. Nothing else in the file changes.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Any

import yaml

from gdp.contracts import canonical_json, new_id
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.project_contracts import ProjectMetadata

PATH = "project.yaml"
MAX_BYTES = 16_384  # the limit read_metadata applies
_DOMAIN = b"gdp-project-rename-v1\0"


def _fail(code: str, message: str, status: int) -> None:
    raise ProjectError(code, message, status)


def _metadata(source: bytes | None) -> ProjectMetadata:
    if source is None or len(source) > MAX_BYTES:
        raise ProjectError("invalid_project", "프로젝트 설정(project.yaml)을 읽을 수 없습니다.", 409)
    try:
        return ProjectMetadata.model_validate(yaml.safe_load(source.decode("utf-8")))
    except (ValueError, yaml.YAMLError) as error:
        raise ProjectError("invalid_project", "프로젝트 설정 형식을 확인할 수 없습니다. 원본은 유지됩니다.",
                           409) from error


def serialize(metadata: ProjectMetadata) -> bytes:
    """The same form project creation writes."""
    return yaml.safe_dump(metadata.model_dump(), allow_unicode=True, sort_keys=True).encode("utf-8")


def read_source(engine: MutationEngine) -> tuple[str, ProjectMetadata]:
    """The digest and validated content of the saved ``project.yaml``."""
    source = engine.storage.read_file(PATH)
    metadata = _metadata(source)
    assert source is not None
    return hashlib.sha256(source).hexdigest(), metadata


def current(engine: MutationEngine) -> dict[str, Any]:
    """The saved name and the digest a rename must send back."""
    digest, metadata = read_source(engine)
    return {"name": metadata.name, "digest": digest}


def rename_project(engine: MutationEngine, project_id: str, payload: dict[str, Any], *, idempotency_key: str,
                   authorize: Callable[[], None]) -> dict[str, Any]:
    """Save ``project.yaml`` with the new name. ``payload`` is ``{"request_id", "name", "expected_digest"}``.

    Returns the storage receipt with the saved ``name``. The same request replays its first receipt."""
    requested = payload["name"]
    if not isinstance(requested, str):
        _fail("invalid_project_name", "프로젝트 이름을 입력해 주세요.", 422)
    fingerprint = hashlib.sha256(_DOMAIN + canonical_json(
        {"project_id": project_id, "name": requested, "expected_digest": payload["expected_digest"]})).hexdigest()
    with engine.storage.locked():
        authorize()
        previous = engine.storage.lookup(idempotency_key, payload["request_id"], fingerprint)
        if previous is not None:
            return {**previous, "name": requested.strip()}
        digest, metadata = read_source(engine)
        if digest != payload["expected_digest"]:
            _fail("stale_digest", "프로젝트 설정이 그사이 바뀌었습니다. 최신 이름을 다시 읽고 시도해 주세요.", 412)
        if metadata.id != project_id:
            _fail("invalid_project", "프로젝트 설정의 ID가 이 프로젝트와 다릅니다.", 409)
        try:
            # The whole file is validated again: one line, 1-80 characters, trimmed (ADR 0008 contract).
            renamed = ProjectMetadata.model_validate({**metadata.model_dump(), "name": requested})
        except ValueError as error:
            raise ProjectError("invalid_project_name", "프로젝트 이름은 줄바꿈 없는 1~80자로 입력해 주세요.",
                               422) from error
        if renamed.name == metadata.name:
            _fail("project_name_unchanged", "지금 이름과 같습니다.", 422)
        content = serialize(renamed)
        operation_id = new_id("op")
        # i18n-ignore: Git commit message (with trailers) written to history
        message = (f"프로젝트 이름 변경: {metadata.name} → {renamed.name}\n\nOperation-ID: {operation_id}\n"
                   f"Request-ID: {payload['request_id']}\nActor: user\nResource-IDs: {project_id}")
        result = engine.storage.save({PATH: content}, {PATH: digest}, operation_id=operation_id,
                                     request_id=payload["request_id"], idempotency_key=idempotency_key,
                                     fingerprint=fingerprint, message=message, authorize=authorize)
        return {**result, "name": renamed.name}
