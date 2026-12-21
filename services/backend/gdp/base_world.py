"""The base world of a project: a read-only link to modules of one other project (ADR 0127).

``project.yaml`` holds only the other project's fixed ID and module names. Nothing is copied: every
read opens the base project itself. One that cannot be opened here is only reported as
``inaccessible``. The link is not followed further.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from gdp.contracts import Digest, StrictModel, canonical_json, new_id
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.project_contracts import BaseWorldLink, ProjectMetadata
from gdp.project_rename import PATH, read_source, serialize
from gdp.project_structure import STRUCTURE_KINDS, StructureResource, structure_resource
from gdp.resource_index import ResourceIndex

BaseWorldState = Literal["none", "available", "inaccessible", "unavailable"]
_DOMAIN = b"gdp-base-world-v1\0"


class BaseWorldView(StrictModel):
    digest: Digest
    link: BaseWorldLink | None
    state: BaseWorldState
    name: str | None
    resources: list[StructureResource]
    missing_modules: list[str]


@dataclass(frozen=True, slots=True)
class OpenedBase:
    """The linked project. ``engine`` is None unless available."""

    link: BaseWorldLink
    state: BaseWorldState
    name: str | None = None
    engine: MutationEngine | None = None


def current_link(engine: MutationEngine) -> BaseWorldLink | None:
    return read_source(engine)[1].base_world


def open_base(link: BaseWorldLink, base_engine: Callable[[str], MutationEngine]) -> OpenedBase:
    try:
        engine = base_engine(link.project_id)
        with engine.storage.read_batch():
            metadata: ProjectMetadata = read_source(engine)[1]
    except ProjectError as error:
        if error.status == 401:  # the local session ended, not a fact about the base project
            raise
        return OpenedBase(link, "inaccessible" if error.status in {403, 404} else "unavailable")
    return OpenedBase(link, "available", metadata.name, engine)


def linked_resources(index: ResourceIndex, modules: list[str]) -> list[StructureResource]:
    """Current resources of the linked modules, in module order as linked, then kind and title."""
    order = {module: position for position, module in enumerate(modules)}
    listed = [structure_resource(index, resource) for resource in index.resources.values()
              if resource.kind in STRUCTURE_KINDS]
    return sorted((item for item in listed if item.module in order),
                  key=lambda item: (order[item.module], STRUCTURE_KINDS.index(item.kind), item.title, item.id))


def view(engine: MutationEngine, base_engine: Callable[[str], MutationEngine]) -> BaseWorldView:
    digest, metadata = read_source(engine)
    link = metadata.base_world
    if link is None:
        return BaseWorldView(digest=digest, link=None, state="none", name=None,
                             resources=[], missing_modules=[])
    base = open_base(link, base_engine)
    state, name, resources = base.state, base.name, []
    if base.engine is not None:
        try:
            with base.engine.storage.read_batch():
                resources = linked_resources(base.engine._index(), link.modules)
        except ProjectError:  # a broken base project must not hide this project's own screen
            state, name = "unavailable", None
    found = {item.module for item in resources}
    return BaseWorldView(
        digest=digest, link=link, state=state, name=name, resources=resources,
        missing_modules=[module for module in link.modules if module not in found] if state == "available" else [])


def set_link(engine: MutationEngine, project_id: str, base: BaseWorldLink | None, *, request_id: str,
             expected_digest: str, idempotency_key: str, authorize: Callable[[], None],
             base_engine: Callable[[str], MutationEngine]) -> dict[str, Any]:
    """Save the link in ``project.yaml`` as one uncommitted change. Removing it does not open the base project."""
    fingerprint = hashlib.sha256(_DOMAIN + canonical_json({
        "project_id": project_id, "base": base.model_dump() if base is not None else None,
        "expected_digest": expected_digest})).hexdigest()
    with engine.storage.locked():
        authorize()
        previous = engine.storage.lookup(idempotency_key, request_id, fingerprint)
        if previous is not None:
            return previous
    if base is not None:
        # Read outside this project's lock: two projects linking each other must not wait on each other.
        _require_modules(project_id, base, base_engine)
    with engine.storage.locked():
        authorize()
        previous = engine.storage.lookup(idempotency_key, request_id, fingerprint)
        if previous is not None:
            return previous
        digest, metadata = read_source(engine)
        if digest != expected_digest:
            raise ProjectError("stale_digest", "프로젝트 설정이 그사이 바뀌었습니다. 최신 설정을 다시 읽고 시도해 주세요.", 412)
        if metadata.id != project_id:
            raise ProjectError("invalid_project", "프로젝트 설정의 ID가 이 프로젝트와 다릅니다.", 409)
        if metadata.base_world == base:
            raise ProjectError("base_world_unchanged", "지금 설정과 같습니다.", 422)
        operation_id = new_id("op")
        # i18n-ignore: Git commit title stored in history
        title = f"기반 세계관 연결: {base.project_id}" if base is not None else "기반 세계관 연결 해제"
        message = (f"{title}\n\nOperation-ID: {operation_id}\nRequest-ID: {request_id}\nActor: user\n"
                   f"Resource-IDs: {project_id}")
        return engine.storage.save(
            {PATH: serialize(metadata.model_copy(update={"base_world": base}))}, {PATH: digest},
            operation_id=operation_id, request_id=request_id, idempotency_key=idempotency_key,
            fingerprint=fingerprint, message=message, authorize=authorize)


def _require_modules(project_id: str, base: BaseWorldLink, base_engine: Callable[[str], MutationEngine]) -> None:
    if base.project_id == project_id:
        raise ProjectError("base_world_self", "자기 자신은 기반 세계관으로 연결할 수 없습니다.", 422)
    opened = open_base(base, base_engine)
    if opened.engine is None:
        raise ProjectError("base_world_inaccessible", "기반 세계관으로 쓸 프로젝트를 열 수 없습니다. 프로젝트를 확인해 주세요.", 404)
    with opened.engine.storage.read_batch():
        found = {item.module for item in linked_resources(opened.engine._index(), base.modules)}
    if missing := [module for module in base.modules if module not in found]:
        raise ProjectError("base_world_module_missing", f"기반 프로젝트에 자료가 없는 모듈입니다: {', '.join(missing)}", 422)
