"""Reference graph derived from actual temporary Git originals (G1~G7)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest
import yaml

from gdp import reference_graph as graph_module
from gdp.contracts import canonical_json, row_shard
from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.reference_graph import (
    Edge,
    build_graph,
    edge_in_scope,
    parse_link,
    reference_graph,
    resolve_target,
    target_keys,
)
from gdp.sheet_codec import pretty_json
from test_mutation import engine, git  # noqa: F401

pytestmark = pytest.mark.integration

PROJECT = "project_example"


def write_document(engine: MutationEngine, document_id: str, blocks: str, *, title: str = "참조 자료",
                   status: str = "draft", related: list[str] | None = None, folder: str = "general") -> Path:
    raw = {"format_version": 1, "id": document_id, "title": title, "module": "general", "status": status,
           "summary": "참조 시험 자료", "tags": [], "aliases": [], "related_ids": related or []}
    path = engine.storage.repo / "docs" / folder / f"{document_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\n" + yaml.safe_dump(raw, allow_unicode=True, sort_keys=False) + "---\n" + blocks,
                    encoding="utf-8")
    return path


def write_link_sheet(engine: MutationEngine, rows: dict[str, dict[str, Any]], *,
                     sheet_id: str = "sheet_links", related: list[str] | None = None) -> None:
    folder = engine.storage.repo / "sheets" / sheet_id
    (folder / "rows").mkdir(parents=True, exist_ok=True)
    columns = [
        {"id": "col_label", "label": "이름", "kind": "text", "description": "", "nullable": False, "editable": True},
        {"id": "col_row", "label": "행", "kind": "ref", "description": "", "nullable": True, "editable": True,
         "constraints": {"ref_kind": "row"}},
        {"id": "col_doc", "label": "문서", "kind": "ref", "description": "", "nullable": True, "editable": True,
         "constraints": {"ref_kind": "doc"}},
        {"id": "col_sheet", "label": "시트", "kind": "ref", "description": "", "nullable": True, "editable": True,
         "constraints": {"ref_kind": "sheet"}},
        {"id": "col_asset", "label": "미디어", "kind": "ref", "description": "", "nullable": True, "editable": True,
         "constraints": {"ref_kind": "asset"}},
        {"id": "col_media", "label": "그림", "kind": "asset_ref", "description": "", "nullable": True,
         "editable": True},
    ]
    schema = {"format_version": 1, "id": sheet_id, "title": "참조 시트", "module": "general", "status": "draft",
              "description": "참조 열 시험", "tags": [], "aliases": [], "related_ids": related or [],
              "columns": columns}
    (folder / "schema.json").write_bytes(pretty_json(schema))
    shards: dict[str, list[bytes]] = {}
    for row_id in sorted(rows):
        values = {"col_label": row_id, "col_row": None, "col_doc": None, "col_sheet": None,
                  "col_asset": None, "col_media": None, **rows[row_id]}
        shards.setdefault(row_shard(row_id), []).append(
            canonical_json({"row_id": row_id, "status": "draft", "values": values}) + b"\n")
    for shard, lines in shards.items():
        (folder / "rows" / f"{shard}.jsonl").write_bytes(b"".join(lines))


def graph(engine: MutationEngine) -> Any:
    return reference_graph(engine, engine._index(), PROJECT)


def edges_from(engine: MutationEngine, resource_id: str) -> list[Edge]:
    return graph(engine).outgoing_edges(resource_id)


def incoming(engine: MutationEngine, kind: str, resource_id: str, *, block_id: str | None = None,
             row_id: str | None = None, column_id: str | None = None, scope: str = "contained") -> list[Edge]:
    index = engine._index()
    keys = target_keys(index, kind, resource_id, block_id, row_id, scope)
    return [edge for edge in reference_graph(engine, index, PROJECT).incoming_edges(keys)
            if edge_in_scope(edge, kind, block_id, row_id, column_id, scope, "incoming")]


def summary(edges: list[Edge]) -> set[tuple[str, str | None, str, str | None]]:
    return {(edge.kind, edge.source_block_id or edge.source_row_id, edge.target_id, edge.target_column_id)
            for edge in edges}


def test_g1_embeds_and_internal_path_links_name_the_source_block_and_exact_target(engine: MutationEngine) -> None:
    write_document(engine, "doc_links", (
        ':::gd-media{#blk_media asset="asset_reference"}\n그림 설명\n:::\n\n'
        ':::gd-sheet{#blk_table sheet="sheet_monsters" view="view_monsters"}\n:::\n\n'
        ":::gd-block{#blk_text}\n"
        f"[문서](/p/{PROJECT}/docs/doc_example) "
        f"[블록](/p/{PROJECT}/docs/doc_example?block=blk_overview) "
        f"[행](/p/{PROJECT}/sheets/sheet_monsters?row=row_goblin) "
        f"[셀](</p/{PROJECT}/sheets/sheet_monsters?row=row_wolf&col=col_hp>)\n"
        f"[정의]: /p/{PROJECT}/assets/asset_alternate\n"
        ":::\n"))
    assert summary(edges_from(engine, "doc_links")) == {
        ("embed_media", "blk_media", "asset_reference", None),
        ("embed_sheet", "blk_table", "sheet_monsters", None),
        ("embed_view", "blk_table", "view_monsters", None),
        ("link", "blk_text", "doc_example", None),
        ("link", "blk_text", "blk_overview", None),
        ("link", "blk_text", "row_goblin", None),
        ("link", "blk_text", "row_wolf", "col_hp"),
        ("link", "blk_text", "asset_alternate", None),
    }
    index = engine._index()
    cell = next(edge for edge in edges_from(engine, "doc_links") if edge.target_column_id == "col_hp")
    reference, state = resolve_target(index, cell)
    assert state == "current" and reference is not None
    assert (reference.target_kind, reference.resource_id, reference.row_id, reference.column_id) == (
        "cell", "sheet_monsters", "row_wolf", "col_hp")
    assert reference.observed_digest == index.rows["sheet_monsters"]["row_wolf"].digest


@pytest.mark.parametrize(("destination", "expected"), [
    ("gd://doc/doc_example", ("doc", "doc_example", None)),
    ("gd://doc/doc_example#blk_overview", ("block", "blk_overview", None)),
    ("gd://sheet/sheet_monsters", ("sheet", "sheet_monsters", None)),
    ("gd://sheet/sheet_monsters?row=row_goblin&col=col_hp", ("row", "row_goblin", "col_hp")),
    ("gd://asset/asset_reference", ("asset", "asset_reference", None)),
    ("gd://view/view_monsters", ("view", "view_monsters", None)),
    (f"/p/{PROJECT}/views/view_monsters", ("view", "view_monsters", None)),
])
def test_g2_logical_and_path_forms_are_recognised(destination: str, expected: tuple[str, str, str | None]) -> None:
    target = parse_link(destination, PROJECT)
    assert target is not None and (target.hint, target.target_id, target.column_id) == expected


@pytest.mark.parametrize("destination", [
    "/p/project_other/docs/doc_example",
    f"https://parkd.example/p/{PROJECT}/docs/doc_example",
    f"//parkd.example/p/{PROJECT}/docs/doc_example",
    f"/p/{PROJECT}/docs/sheet_monsters",
    f"/p/{PROJECT}/sheets/doc_example",
    f"/p/{PROJECT}/docs/doc_example?block=row_goblin",
    f"/p/{PROJECT}/docs/doc_example/extra",
    f"/p/{PROJECT}/docs/doc_example?block=blk_a&block=blk_b",
    "#blk_overview",
    "gd://doc/sheet_monsters",
    "gd://doc/doc_example#row_goblin",
    "gd://sheet/sheet_monsters?col=col_hp",
    "gd://sheet/sheet_monsters?row=bad",
    "gd://asset/asset_reference?row=row_goblin",
    "gd://unknown/doc_example",
    "relative/doc_example.md",
    "mailto:someone@example.invalid",
])
def test_g2_other_projects_hosts_wrong_prefixes_and_fragments_are_not_references(destination: str) -> None:
    assert parse_link(destination, PROJECT) is None


def test_g2_unrecognised_links_in_a_document_produce_no_edges(engine: MutationEngine) -> None:
    write_document(engine, "doc_noise", (
        ":::gd-block{#blk_noise}\n"
        f"[a](/p/project_other/docs/doc_example) [b](https://x.example/p/{PROJECT}/docs/doc_example) "
        f"[c](/p/{PROJECT}/docs/sheet_monsters) [d](#blk_noise) [e](gd://doc/doc_example)\n"
        ":::\n"))
    assert summary(edges_from(engine, "doc_noise")) == {("link", "blk_noise", "doc_example", None)}


def test_g3_only_non_null_reference_cells_are_cell_refs(engine: MutationEngine) -> None:
    write_link_sheet(engine, {
        "row_first": {"col_row": "row_goblin", "col_doc": "doc_example", "col_sheet": "sheet_monsters",
                      "col_asset": "asset_reference", "col_media": "asset_alternate"},
        "row_empty": {},
    })
    edges = edges_from(engine, "sheet_links")
    assert {(edge.kind, edge.source_kind, edge.source_row_id, edge.source_column_id, edge.target_id, edge.target_hint)
            for edge in edges} == {
        ("cell_ref", "cell", "row_first", "col_row", "row_goblin", "row"),
        ("cell_ref", "cell", "row_first", "col_doc", "doc_example", "doc"),
        ("cell_ref", "cell", "row_first", "col_sheet", "sheet_monsters", "sheet"),
        ("cell_ref", "cell", "row_first", "col_asset", "asset_reference", "asset"),
        ("cell_ref", "cell", "row_first", "col_media", "asset_alternate", "asset"),
    }


def test_g3_sheet_without_reference_columns_never_scans_rows(engine: MutationEngine,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    index = engine._index()
    monsters = [path for path in index.shards if path.startswith("sheets/sheet_monsters/")]
    assert monsters

    class Guard(dict[str, Any]):
        def items(self) -> Any:
            raise AssertionError("rows of a sheet without reference columns were scanned")

    for path in monsters:
        index.shards[path] = Guard(index.shards[path])
    built = build_graph(index, PROJECT)
    assert not [edge for edge in built.edges() if edge.kind == "cell_ref"]


def test_g4_related_ids_and_view_sheet_are_related_and_view_of(engine: MutationEngine) -> None:
    built = graph(engine)
    assert summary(built.outgoing_edges("doc_example")) >= {
        ("related", None, "sheet_monsters", None), ("related", None, "asset_reference", None)}
    assert {(edge.kind, edge.source_kind) for edge in built.outgoing_edges("doc_example")
            if edge.kind == "related"} == {("related", "doc")}
    assert summary(built.outgoing_edges("sheet_monsters")) == {("related", None, "doc_example", None)}
    assert summary(built.outgoing_edges("view_monsters")) == {("view_of", None, "sheet_monsters", None)}
    assert [edge.source_kind for edge in built.outgoing_edges("view_monsters")] == ["view"]


def test_g5_repeated_links_from_one_block_are_one_edge_with_a_count(engine: MutationEngine) -> None:
    link = f"/p/{PROJECT}/sheets/sheet_monsters"
    write_document(engine, "doc_repeat", f":::gd-block{{#blk_repeat}}\n[a]({link}) [b]({link})\n[c]: {link}\n:::\n")
    edges = edges_from(engine, "doc_repeat")
    assert [(edge.kind, edge.target_id, edge.count) for edge in edges] == [("link", "sheet_monsters", 3)]


def test_unaddressed_markdown_link_source_is_the_document(engine: MutationEngine) -> None:
    write_document(engine, "doc_plain", f"일반 문단 [시트](gd://sheet/sheet_monsters)\n")
    edges = edges_from(engine, "doc_plain")
    assert [(edge.kind, edge.source_kind, edge.source_block_id) for edge in edges] == [("link", "doc", None)]


def test_g6_moved_block_follows_its_id_and_title_changes_do_not_change_results(engine: MutationEngine) -> None:
    link = f"/p/{PROJECT}/docs/doc_source?block=blk_moving"
    write_document(engine, "doc_linker", f":::gd-block{{#blk_linker}}\n[이동 블록]({link})\n:::\n")
    write_document(engine, "doc_source", ":::gd-block{#blk_moving}\n옮길 원문\n:::\n")
    write_document(engine, "doc_dest", ":::gd-block{#blk_stay}\n남는 원문\n:::\n")
    before = incoming(engine, "doc", "doc_source")
    assert summary(before) == {("link", "blk_linker", "blk_moving", None)}
    _, state = resolve_target(engine._index(), before[0])
    assert state == "current"

    write_document(engine, "doc_source", ":::gd-block{#blk_other}\n다른 원문\n:::\n")
    write_document(engine, "doc_dest", ":::gd-block{#blk_stay}\n남는 원문\n:::\n\n:::gd-block{#blk_moving}\n옮길 원문\n:::\n",
                   title="새 제목")
    assert incoming(engine, "doc", "doc_source") == []
    after = incoming(engine, "doc", "doc_dest")
    assert summary(after) == {("link", "blk_linker", "blk_moving", None)}
    reference, state = resolve_target(engine._index(), after[0])
    assert state == "moved" and reference is not None
    assert (reference.resource_id, reference.block_id) == ("doc_dest", "blk_moving")
    write_document(engine, "doc_dest", ":::gd-block{#blk_stay}\n남는 원문\n:::\n\n:::gd-block{#blk_moving}\n옮길 원문\n:::\n",
                   title="또 다른 제목")
    assert incoming(engine, "doc", "doc_dest") == after


def test_target_states_missing_and_archived(engine: MutationEngine) -> None:
    write_document(engine, "doc_old", ":::gd-block{#blk_old}\n보관\n:::\n", status="archived")
    write_document(engine, "doc_pointer", ":::gd-block{#blk_pointer}\n[x](gd://doc/doc_old) [y](gd://view/view_gone)\n:::\n",
                   related=["doc_gone", "sheet_monsters"])
    index = engine._index()
    states = {edge.target_id: resolve_target(index, edge)[1] for edge in graph(engine).outgoing_edges("doc_pointer")}
    assert states == {"doc_old": "archived", "view_gone": "missing", "doc_gone": "missing", "sheet_monsters": "current"}
    assert all(resolve_target(index, edge)[0] is None
               for edge in graph(engine).outgoing_edges("doc_pointer") if edge.target_id.endswith("_gone"))


def test_scope_contained_and_exact_for_sheet_rows_and_cells(engine: MutationEngine) -> None:
    write_link_sheet(engine, {"row_a": {"col_row": "row_goblin", "col_sheet": "sheet_monsters"}})
    write_document(engine, "doc_cell", ":::gd-block{#blk_cell}\n[c](gd://sheet/sheet_monsters?row=row_goblin&col=col_hp)\n:::\n")
    contained = summary(incoming(engine, "sheet", "sheet_monsters"))
    exact = summary(incoming(engine, "sheet", "sheet_monsters", scope="exact"))
    assert ("cell_ref", "row_a", "row_goblin", None) in contained
    assert ("cell_ref", "row_a", "row_goblin", None) not in exact
    assert ("cell_ref", "row_a", "sheet_monsters", None) in exact
    row_exact = summary(incoming(engine, "row", "sheet_monsters", row_id="row_goblin", scope="exact"))
    row_contained = summary(incoming(engine, "row", "sheet_monsters", row_id="row_goblin"))
    assert row_exact == {("cell_ref", "row_a", "row_goblin", None)}
    assert row_contained == row_exact | {("link", "blk_cell", "row_goblin", "col_hp")}
    cell = summary(incoming(engine, "cell", "sheet_monsters", row_id="row_goblin", column_id="col_hp", scope="exact"))
    assert cell == {("link", "blk_cell", "row_goblin", "col_hp")}


def test_g7_only_the_changed_owner_is_extracted_again(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    write_document(engine, "doc_one", ":::gd-block{#blk_one}\n[x](gd://doc/doc_example)\n:::\n")
    write_document(engine, "doc_two", ":::gd-block{#blk_two}\n[x](gd://doc/doc_one)\n:::\n")
    write_link_sheet(engine, {"row_a": {"col_doc": "doc_one"}})
    calls: list[str] = []
    original = graph_module.extract_owner

    def counted(index: Any, owner: Any, project_id: str) -> Any:
        calls.append(owner.path)
        return original(index, owner, project_id)

    monkeypatch.setattr(graph_module, "extract_owner", counted)
    first = graph(engine)
    assert len(calls) == len(first.extracts)
    calls.clear()
    assert graph(engine) is first and calls == []
    write_document(engine, "doc_two", ":::gd-block{#blk_two}\n[x](gd://doc/doc_one) [y](gd://sheet/sheet_links)\n:::\n")
    second = graph(engine)
    assert calls == ["docs/general/doc_two.md"]
    fresh = build_graph(engine._index(), PROJECT)
    assert {path: extract.edges for path, extract in second.extracts.items()} == {
        path: extract.edges for path, extract in fresh.extracts.items()}
    assert second.incoming.keys() == fresh.incoming.keys() and second.total == fresh.total


def test_sheet_schema_change_reextracts_its_shards(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    write_link_sheet(engine, {"row_a": {"col_doc": "doc_one"}})
    graph(engine)
    calls: list[str] = []
    original = graph_module.extract_owner

    def counted(index: Any, owner: Any, project_id: str) -> Any:
        calls.append(owner.path)
        return original(index, owner, project_id)

    monkeypatch.setattr(graph_module, "extract_owner", counted)
    write_link_sheet(engine, {"row_a": {"col_doc": "doc_one"}}, related=["doc_example"])
    graph(engine)
    assert "sheets/sheet_links/schema.json" in calls
    assert any(path.startswith("sheets/sheet_links/rows/") for path in calls)


def test_unparsed_document_is_a_source_error_not_a_partial_graph(engine: MutationEngine) -> None:
    bad = engine.storage.repo / "docs/general/doc_bad.md"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(ProjectError) as error:
        graph(engine)
    assert (error.value.code, error.value.status) == ("reference_source_invalid", 409)


def test_view_without_its_sheet_names_the_view_not_a_document(engine: MutationEngine) -> None:
    (engine.storage.repo / "views/view_orphan.json").write_bytes(pretty_json({
        "id": "view_orphan", "sheet_id": "sheet_gone", "title": "대상 없는 보기", "filter": None, "sort": [],
        "visible_columns": ["col_name"]}))
    with pytest.raises(ProjectError) as error:
        graph(engine)
    assert (error.value.code, error.value.status) == ("reference_source_invalid", 409)
    assert "보기의 대상 시트" in error.value.message and "문서 원문" not in error.value.message


def test_unparsed_document_message_names_the_document(engine: MutationEngine) -> None:
    write_document(engine, "doc_bad", "")
    (engine.storage.repo / "docs/general/doc_bad.md").write_bytes(b"\xff\xfe not utf-8")
    with pytest.raises(ProjectError) as error:
        graph(engine)
    assert "문서 원문" in error.value.message


def test_graph_build_lock_is_per_engine_not_global(engine: MutationEngine) -> None:
    class OtherEngine:
        pass

    other = OtherEngine()
    assert graph_module._engine_lock(engine) is graph_module._engine_lock(engine)
    assert graph_module._engine_lock(other) is not graph_module._engine_lock(engine)
    # Another project's long build holds only its own lock; this project's query still completes.
    with graph_module._engine_lock(other):
        done = threading.Event()
        worker = threading.Thread(target=lambda: (graph(engine), done.set()))
        worker.start()
        worker.join(timeout=30)
        assert done.is_set()


def test_reference_count_limit_is_explicit(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(graph_module, "MAX_REFERENCES", 2)
    with pytest.raises(ProjectError) as error:
        build_graph(engine._index(), PROJECT)
    assert (error.value.code, error.value.status) == ("reference_project_size", 422)


def test_graph_building_writes_no_original_cache_or_queue(engine: MutationEngine) -> None:
    write_document(engine, "doc_one", ":::gd-block{#blk_one}\n[x](gd://doc/doc_example)\n:::\n")
    engine._index()
    repo, state = engine.storage.repo, engine.storage.state

    def files(root: Path) -> dict[Path, bytes]:
        return {path: path.read_bytes() for path in root.rglob("*") if path.is_file() and ".git" not in path.parts}

    before, state_before = files(repo), files(state)
    status_before, head_before = git(repo, "status", "--porcelain"), git(repo, "rev-parse", "HEAD")
    graph(engine)
    assert files(repo) == before and files(state) == state_before
    assert git(repo, "status", "--porcelain") == status_before and git(repo, "rev-parse", "HEAD") == head_before


# --- Incremental edge index (F2 fixed cost) ----------------------------------

def index_contents(built: Any) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """Key -> sorted edges; order inside a key is not part of the contract."""
    incoming_view = {key: sorted(map(repr, edges)) for key, edges in built.incoming.items()}
    sources = {edge.source_resource_id for edge in built.edges()}
    outgoing_view = {source: sorted(map(repr, built.outgoing_edges(source))) for source in sources}
    assert set(built.outgoing) == sources
    return incoming_view, outgoing_view


def synthetic_edge(source: str, target: str, *, row: str | None = None) -> Edge:
    return Edge("cell_ref" if row else "link", "cell" if row else "doc", source, None, row,
                "col_doc" if row else None, target, "doc", None, None, 1)


def test_incremental_index_matches_a_full_build_and_leaves_the_base_unchanged(engine: MutationEngine) -> None:
    write_document(engine, "doc_one", ":::gd-block{#blk_one}\n[x](gd://doc/doc_example)\n:::\n")
    write_document(engine, "doc_two", ":::gd-block{#blk_two}\n[x](gd://doc/doc_one)\n:::\n",
                   related=["sheet_links"])
    write_document(engine, "doc_three", ":::gd-block{#blk_three}\n[x](gd://doc/doc_one)\n:::\n")
    write_document(engine, "doc_four", ":::gd-block{#blk_four}\n[x](gd://doc/doc_kept)\n:::\n")
    rows = {f"row_{number:03d}": {"col_doc": "doc_one" if number % 2 else "doc_two"} for number in range(40)}
    write_link_sheet(engine, rows)
    first = graph(engine)
    before = index_contents(first)
    assert len({path for path in first.extracts if path.startswith("sheets/sheet_links/rows/")}) > 1

    # A document edit, one cell in one shard, and a deleted document.
    write_document(engine, "doc_two", ":::gd-block{#blk_two}\n[x](gd://doc/doc_three) [y](gd://sheet/sheet_links)\n:::\n")
    write_link_sheet(engine, {**rows, "row_000": {"col_doc": "doc_three"}})
    (engine.storage.repo / "docs/general/doc_one.md").unlink()
    second = graph(engine)
    fresh = build_graph(engine._index(), PROJECT)
    assert index_contents(second) == index_contents(fresh)
    assert second.total == fresh.total
    assert index_contents(first) == before
    # Keys and sources the changes did not touch share the base graph's tuples.
    assert second.incoming["doc_kept"] is first.incoming["doc_kept"]
    assert "doc_one" in first.outgoing and second.outgoing["doc_four"] is first.outgoing["doc_four"]
    untouched = [path for path in first.extracts
                 if path.startswith("sheets/sheet_links/rows/") and second.extracts[path] is first.extracts[path]]
    assert untouched
    assert second.outgoing["sheet_links"][untouched[0]] is first.outgoing["sheet_links"][untouched[0]]
    assert "doc_one" not in second.outgoing


def test_incremental_index_follows_random_owner_changes() -> None:
    import random

    from gdp.reference_graph import ReferenceGraph, _OwnerExtract

    generator = random.Random(20261122)
    paths = [f"owner_{number}" for number in range(30)]
    targets = [f"doc_{number}" for number in range(12)]

    def extract(path: str, version: int) -> _OwnerExtract:
        source = "sheet_shared" if int(path.split("_")[1]) % 3 == 0 else f"doc_{path}"
        edges = tuple(synthetic_edge(source, target, row=f"row_{path}_{index}" if source == "sheet_shared" else None)
                      for index, target in enumerate(generator.sample(targets, generator.randint(0, 5))))
        return _OwnerExtract((path, str(version), ""), edges)

    extracts = {path: extract(path, 0) for path in paths}
    current = ReferenceGraph(PROJECT, extracts)
    for version in range(1, 40):
        changed = dict(current.extracts)
        for path in generator.sample(paths, generator.randint(0, 20)):
            if generator.random() < 0.2:
                changed.pop(path, None)
            else:
                changed[path] = extract(path, version)
        base_view = index_contents(current)
        derived = ReferenceGraph(PROJECT, changed, current)
        full = ReferenceGraph(PROJECT, changed)
        assert index_contents(derived) == index_contents(full)
        assert derived.total == full.total == sum(len(item.edges) for item in changed.values())
        assert index_contents(current) == base_view
        current = derived


def test_incremental_index_keeps_the_reference_limit(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    write_document(engine, "doc_one", ":::gd-block{#blk_one}\n[x](gd://doc/doc_example)\n:::\n")
    first = graph(engine)
    monkeypatch.setattr(graph_module, "MAX_REFERENCES", first.total)
    write_document(engine, "doc_one", ":::gd-block{#blk_one}\n[x](gd://doc/doc_example) [y](gd://sheet/sheet_monsters)\n:::\n")
    with pytest.raises(ProjectError) as error:
        build_graph(engine._index(), PROJECT, first)
    assert (error.value.code, error.value.status) == ("reference_project_size", 422)
