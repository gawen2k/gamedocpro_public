"""Read-only project structure facts: resources and resource-level relations.

The structure is *facts only*: every current document, sheet, media asset and
saved view with its fixed ID, plus the relations already written in the
originals (embeds, links, reference columns, related IDs, view targets) folded
to the owning resources. It never decides a tree shape. Clients apply their own
grouping rules (docs/adr/0108-project-tree-navigation.md), so changing the
navigation tree does not change this contract or the originals.

Nothing here writes originals, the search cache, recovery queues, Git or jobs.
Relations come from the memory reference graph (ADR 0101); if that graph cannot
be built (an unparsed document, an oversized project) the resources are still
returned and the relations are reported as unavailable instead of failing.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from gdp.contracts import Digest, Id, Status, StrictModel
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.reference_contracts import REFERENCE_KIND_ORDER, ReferenceKind, ReferenceTargetState
from gdp.reference_graph import Edge, reference_graph, resolve_target
from gdp.resource_index import Resource, ResourceIndex
from gdp.search_projection import source_manifest

StructureKind = Literal["doc", "sheet", "asset", "view"]
STRUCTURE_KINDS: tuple[StructureKind, ...] = ("doc", "sheet", "asset", "view")
# The most usable state wins when several written targets fold to one resource.
_STATE_RANK: dict[ReferenceTargetState, int] = {"current": 0, "archived": 1, "moved": 2, "missing": 3}
_KIND_RANK = {kind: rank for rank, kind in enumerate(REFERENCE_KIND_ORDER)}
# Graph failures that leave the resource list valid; anything else is raised.
_DEGRADED_CODES = frozenset({"reference_source_invalid", "reference_project_size"})
ModuleName = Annotated[str, Field(min_length=1, max_length=100)]


class StructureResource(StrictModel):
    id: Id
    kind: StructureKind
    title: str
    module: str
    status: Status | None = Field(description="보기는 자체 상태가 없어 null입니다.")  # i18n-ignore: API schema field description
    tags: list[str]
    aliases: list[str] = Field(default_factory=list, description="문서·시트를 짧은 이름으로 찾는 별칭 목록입니다.")  # i18n-ignore: API schema field description
    sheet_id: Id | None = Field(default=None, description="보기의 대상 시트 ID입니다.")  # i18n-ignore: API schema field description
    digest: Digest


class StructureRelation(StrictModel):
    kind: ReferenceKind
    source_id: Id
    target_id: Id = Field(description="대상의 현재 소유 자료 ID입니다. 대상이 없으면 원본에 적힌 ID입니다.")  # i18n-ignore: API schema field description
    target_state: ReferenceTargetState
    position: Annotated[int, Field(ge=0, description="출처 문서 안의 첫 블록 순서입니다. 문서가 아닌 출처는 0입니다.")]  # i18n-ignore: API schema field description
    count: Annotated[int, Field(ge=1)]


class StructureKindCounts(StrictModel):
    doc: Annotated[int, Field(ge=0)]
    sheet: Annotated[int, Field(ge=0)]
    asset: Annotated[int, Field(ge=0)]
    view: Annotated[int, Field(ge=0)]


class StructureModule(StrictModel):
    module: str
    counts: StructureKindCounts


class StructureIssue(StrictModel):
    code: str
    message: str


class StructureCoverage(StrictModel):
    partial: bool
    total_resources: Annotated[int, Field(ge=0)]
    returned_resources: Annotated[int, Field(ge=0)]
    total_relations: Annotated[int, Field(ge=0)]
    returned_relations: Annotated[int, Field(ge=0)]
    omitted_reason: Literal["char_budget", "byte_budget"] | None = None


class ProjectStructure(StrictModel):
    generation: Annotated[int, Field(ge=0)]
    manifest_digest: Digest
    module: str | None
    modules: list[StructureModule]
    resources: list[StructureResource]
    relations: list[StructureRelation]
    relations_state: Literal["complete", "unavailable"]
    relations_issue: StructureIssue | None
    coverage: StructureCoverage

    @model_validator(mode="after")
    def consistent(self) -> Self:
        coverage = self.coverage
        if coverage.returned_resources != len(self.resources) or coverage.returned_relations != len(self.relations):
            raise ValueError("structure coverage must count the returned entries")
        if (coverage.returned_resources > coverage.total_resources
                or coverage.returned_relations > coverage.total_relations):
            raise ValueError("structure coverage cannot return more than its total")
        complete = (coverage.returned_resources == coverage.total_resources
                    and coverage.returned_relations == coverage.total_relations)
        if coverage.partial == complete or (coverage.omitted_reason is None) != complete:
            raise ValueError("partial structure must name its omission")
        if (self.relations_state == "unavailable") != (self.relations_issue is not None):
            raise ValueError("only unavailable relations carry an issue")
        if self.relations_state == "unavailable" and (self.relations or coverage.total_relations):
            raise ValueError("unavailable relations are not listed")
        return self


PROJECT_STRUCTURE_SCHEMAS = {"project-structure": ProjectStructure}


def structure_resource(index: ResourceIndex, resource: Resource) -> StructureResource:
    raw = resource.raw
    if resource.kind == "view":
        sheet_id = str(raw["sheet_id"])
        sheet = index.resources.get(sheet_id)
        return StructureResource(
            id=resource.id, kind="view", title=str(raw["title"]),
            module=str(sheet.raw.get("module", "")) if sheet is not None else "",
            status=None, tags=[], sheet_id=sheet_id, digest=resource.digest)
    return StructureResource.model_validate({
        "id": resource.id, "kind": resource.kind, "title": str(raw["title"]), "module": str(raw["module"]),
        "status": raw["status"], "tags": [str(tag) for tag in raw.get("tags", [])],
        "aliases": [str(alias) for alias in raw.get("aliases", [])], "digest": resource.digest})


def _positions(index: ResourceIndex) -> Callable[[str, str | None], int]:
    cache: dict[str, dict[str, int]] = {}

    def position(source_id: str, block_id: str | None) -> int:
        document = index.documents.get(source_id)
        if document is None:
            return 0
        order = cache.get(source_id)
        if order is None:
            # Order among the fixed-ID blocks only; raw spans without an ID are not positions.
            identified = [block.id for block in document.blocks if block.id is not None]
            order = cache[source_id] = {block: number for number, block in enumerate(identified)}
        return order.get(block_id, len(order)) if block_id is not None else 0

    return position


def _relations(index: ResourceIndex, edges: Iterable[Edge], listed: set[str]) -> list[StructureRelation]:
    """Fold written edges to (kind, source resource, target resource); self references are dropped."""
    position = _positions(index)
    folded: dict[tuple[str, str, str], StructureRelation] = {}
    for edge in edges:
        if edge.source_resource_id not in listed:
            continue
        reference, state = resolve_target(index, edge)
        target_id = (reference.resource_id if reference is not None
                     else edge.target_written_resource_id or edge.target_id)
        if target_id == edge.source_resource_id:
            continue
        key = (edge.kind, edge.source_resource_id, target_id)
        where = position(edge.source_resource_id, edge.source_block_id)
        prior = folded.get(key)
        if prior is None:
            folded[key] = StructureRelation(kind=edge.kind, source_id=edge.source_resource_id, target_id=target_id,
                                            target_state=state, position=where, count=edge.count)
        else:
            folded[key] = prior.model_copy(update={
                "position": min(prior.position, where), "count": prior.count + edge.count,
                "target_state": min(prior.target_state, state, key=_STATE_RANK.__getitem__)})
    return sorted(folded.values(),
                  key=lambda item: (item.source_id, item.position, _KIND_RANK[item.kind], item.target_id))


def build_project_structure(engine: MutationEngine, project_id: str, *, module: str | None = None,
                            relation_kinds: Iterable[ReferenceKind] | None = None) -> ProjectStructure:
    """Current resources and folded relations of one index generation (read-only).

    ``module`` keeps that module's resources and every relation touching them, so
    a client can tell whether a module's sheet is embedded by a document elsewhere."""
    kinds = set(relation_kinds) if relation_kinds is not None else None
    with engine.storage.read_batch():
        index = engine._index()
        generation = engine._generation()
        listed = sorted((resource for resource in index.resources.values() if resource.kind in STRUCTURE_KINDS),
                        key=lambda resource: resource.id)
        resources = [structure_resource(index, resource) for resource in listed]
        counts: dict[str, dict[str, int]] = {}
        for item in resources:
            counts.setdefault(item.module, dict.fromkeys(STRUCTURE_KINDS, 0))[item.kind] += 1
        relations: list[StructureRelation] = []
        issue: StructureIssue | None = None
        try:
            graph = reference_graph(engine, index, project_id)
        except ProjectError as error:
            if error.code not in _DEGRADED_CODES:
                raise
            issue = StructureIssue(code=error.code, message=error.message)
        else:
            relations = _relations(index, graph.edges(), {item.id for item in resources})
        if kinds is not None:
            relations = [item for item in relations if item.kind in kinds]
        if module is not None:
            selected = {item.id for item in resources if item.module == module}
            resources = [item for item in resources if item.id in selected]
            relations = [item for item in relations if item.source_id in selected or item.target_id in selected]
        resources.sort(key=lambda item: (item.module, STRUCTURE_KINDS.index(item.kind), item.title, item.id))
        manifest = source_manifest(index)
        if engine._generation() != generation or not index.is_current():
            raise ProjectError("stale_digest", "구조 조회 중 원본 세대가 변경되었습니다. 다시 시도해 주세요.", 412)
    return ProjectStructure(
        generation=generation, manifest_digest=manifest, module=module,
        modules=[StructureModule(module=name, counts=StructureKindCounts.model_validate(counts[name]))
                 for name in sorted(counts)],
        resources=resources, relations=relations,
        relations_state="unavailable" if issue is not None else "complete", relations_issue=issue,
        coverage=StructureCoverage(partial=False, total_resources=len(resources), returned_resources=len(resources),
                                   total_relations=len(relations), returned_relations=len(relations)),
    )


def bounded_structure(structure: ProjectStructure, fits: Callable[[ProjectStructure], bool | str]) -> ProjectStructure:
    """Shrink a structure to a size limit, keeping resources in their listed order.

    ``fits`` returns True when the structure fits, or the omission reason
    (``char_budget`` or ``byte_budget``) when it does not. Only relations whose
    source and target are both returned are kept, so no returned relation points
    to a resource the caller cannot see in the same result."""
    verdict = fits(structure)
    if verdict is True:
        return structure
    shown = len(structure.resources)

    def cut(count: int, reason: str) -> ProjectStructure:
        kept = structure.resources[:count]
        ids = {item.id for item in kept}
        relations = [item for item in structure.relations if item.source_id in ids and item.target_id in ids]
        return structure.model_copy(update={
            "resources": kept, "relations": relations,
            "coverage": StructureCoverage(
                partial=True, total_resources=structure.coverage.total_resources, returned_resources=len(kept),
                total_relations=structure.coverage.total_relations, returned_relations=len(relations),
                omitted_reason="byte_budget" if reason == "byte_budget" else "char_budget"),
        })

    result = structure
    while verdict is not True and shown:
        reason = str(verdict)
        shown = max(0, min(shown - 1, shown * 9 // 10))
        result = cut(shown, reason)
        verdict = fits(result)
    return result
