"""Incremental ResourceIndex rebuilds must equal the full scan (ADR 0104).

Every view built from a predecessor is compared with two references over real
temporary Git originals: the original full scan given the same predecessor
(identical reuse of verified media) and a fresh view without one. Contents and
the iteration order of every public map must match, the predecessor must stay
unchanged, and every error must be the one the full scan raises.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from gdp.contracts import canonical_json, row_shard
from gdp.project_config import ProjectError
from gdp.resource_index import ResourceIndex
from gdp.sheet_codec import pretty_json
from gdp.storage import WorkspaceStorage
from pydantic import ValidationError

pytestmark = pytest.mark.integration
EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
BULK = "sheet_bulk"
DOC = "docs/exploration/doc_example.md"
SECONDARY = "docs/exploration/doc_secondary.md"
CAPTURE = "captures/2026-10/capture_record.json"
VIEW = "views/view_monsters.json"
ASSET = "assets/meta/asset_reference.json"


class FullScanIndex(ResourceIndex):
    """The pre-incremental behaviour: full scan order, parse reuse only."""

    def _scan(self) -> None:
        self._scan_full(reuse=False)


def git(repo: Path, *arguments: str) -> None:
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *arguments], cwd=repo,
                   capture_output=True, check=True)


def replace(path: Path, content: bytes) -> None:
    """Publish like the app: a new inode, so the stamp always changes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp-write")
    temporary.write_bytes(content)
    os.replace(temporary, path)


def bulk_row(row_id: str, label: str) -> bytes:
    return canonical_json({"row_id": row_id, "status": "draft", "values": {"col_label": label}}) + b"\n"


def write_bulk(repo: Path, rows: dict[str, str]) -> None:
    folder = repo / "sheets" / BULK
    shards: dict[str, list[bytes]] = {}
    for row_id in sorted(rows):
        shards.setdefault(row_shard(row_id), []).append(bulk_row(row_id, rows[row_id]))
    existing = {path.stem for path in (folder / "rows").glob("*.jsonl")} if (folder / "rows").exists() else set()
    for shard in existing - shards.keys():
        (folder / "rows" / f"{shard}.jsonl").unlink()
    for shard, lines in shards.items():
        target = folder / "rows" / f"{shard}.jsonl"
        content = b"".join(lines)
        if not target.exists() or target.read_bytes() != content:
            replace(target, content)


def bulk_schema(description: str) -> bytes:
    return pretty_json({
        "format_version": 1, "id": BULK, "title": "대량 시트", "module": "general", "status": "draft",
        "description": description, "tags": [], "aliases": [], "related_ids": [],
        "columns": [{"id": "col_label", "label": "이름", "kind": "text", "description": "",
                     "nullable": False, "editable": True}],
    })


@pytest.fixture
def storage(tmp_path: Path) -> WorkspaceStorage:
    repo = tmp_path / "repo"
    (repo / "docs/exploration").mkdir(parents=True)
    source = (EXAMPLES / "documents/reference.md").read_bytes()
    (repo / DOC).write_bytes(source)
    secondary = source.replace(b"doc_example", b"doc_secondary").split(b":::gd-block", 1)[0]
    secondary += b":::gd-block{#blk_secondary}\nSecondary original\n:::\n"
    (repo / SECONDARY).write_bytes(secondary)
    for directory in ("sheets", "assets", "views"):
        shutil.copytree(EXAMPLES / directory, repo / directory)
    (repo / "settings").mkdir()
    (repo / "settings/settings_combat.json").write_bytes(pretty_json(
        {"id": "settings_combat", "format_version": 1, "combat": {"max_level": 10}}))
    # Planning records left from before ADR 0111: kept in the repository, never read by the index.
    (repo / CAPTURE).parent.mkdir(parents=True)
    (repo / CAPTURE).write_bytes(pretty_json({
        "format_version": 1, "id": "capture_record", "project_id": "proj_" + "a" * 32, "text": "기록 원문",
        "attachment_ids": [], "created_at": "2026-10-13T00:00:00Z", "selection": {}, "status": "saved"}))
    (repo / "conversations/conv_example").mkdir(parents=True)
    (repo / "conversations/conv_example/msg_example.json").write_bytes(pretty_json({
        "format_version": 1, "id": "msg_example", "conversation_id": "conv_example", "project_id": "proj_" + "a" * 32,
        "capture_id": "capture_record", "created_at": "2026-10-13T00:00:00Z", "role": "user"}))
    (repo / "redirects").mkdir()
    (repo / "redirects/doc_retired.json").write_bytes(pretty_json(
        {"format_version": 1, "id": "doc_retired", "redirect_id": "doc_example"}))
    (repo / "sheets" / BULK / "rows").mkdir(parents=True)
    (repo / "sheets" / BULK / "schema.json").write_bytes(bulk_schema("처음"))
    write_bulk(repo, {f"row_bulk{number:03d}": f"이름 {number}" for number in range(60)})
    git(repo, "init", "-q", "-b", "design")
    git(repo, "config", "user.name", "Fixture User")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "Initial originals")
    return WorkspaceStorage(repo, tmp_path / "state")


def contents(index: ResourceIndex) -> dict[str, Any]:
    """Every public map as ordered items; verification state compared separately."""
    return {
        "resources": list(index.resources.items()),
        "documents": list(index.documents.items()),
        "schemas": list(index.schemas.items()),
        "rows": [(key, list(value.items())) for key, value in index.rows.items()],
        "row_data": [(key, list(value.items())) for key, value in index.row_data.items()],
        "shards": [(key, list(value.items())) for key, value in index.shards.items()],
        "row_sheets": list(index.row_sheets.items()),
        "blocks": list(index.blocks.items()),
        "redirects": list(index.redirects.items()),
        "diagnostics": list(index.diagnostics),
        "files": list(index.files.items()),
        "path_ids": list(index._path_ids.items()),
    }


def verification(index: ResourceIndex) -> tuple[set[str], dict[str, Any], dict[str, Any]]:
    return set(index.verified_assets), dict(index.blob_digests), dict(index.stamps)


def rebuild(storage: WorkspaceStorage, previous: ResourceIndex) -> ResourceIndex:
    before = (contents(previous), verification(previous))
    built = ResourceIndex(storage, previous)
    reference = FullScanIndex(storage, previous)
    fresh = ResourceIndex(storage)
    assert contents(built) == contents(reference) == contents(fresh)
    assert verification(built) == verification(reference)
    # The predecessor is shared, never edited.
    assert (contents(previous), verification(previous)) == before
    assert built.is_current() and built.previous is None
    return built


def edit_json(path: Path, change: Any) -> None:
    raw = json.loads(path.read_bytes())
    change(raw)
    replace(path, pretty_json(raw))


def test_random_changes_match_the_full_scan_in_contents_and_order(storage: WorkspaceStorage) -> None:
    repo = storage.repo
    generator = random.Random(104)
    rows = {f"row_bulk{number:03d}": f"이름 {number}" for number in range(60)}
    next_row = 60
    extra_documents: list[str] = []
    modes: list[str] = []

    def edit_block() -> None:
        source = (repo / DOC).read_bytes()
        replace(repo / DOC, source.replace("검증용 가상 데이터".encode(), f"검증 {generator.random()}".encode(), 1)
                if "검증용 가상 데이터".encode() in source
                else source.replace(b"## ", f"## {generator.randrange(10)} ".encode(), 1))

    def edit_cell() -> None:
        row_id = generator.choice(sorted(rows))
        rows[row_id] = f"수정 {generator.random()}"
        write_bulk(repo, rows)

    def add_row() -> None:
        nonlocal next_row
        rows[f"row_bulk{next_row:03d}"] = f"새 행 {next_row}"
        next_row += 1
        write_bulk(repo, rows)

    def delete_row() -> None:
        del rows[generator.choice(sorted(rows))]
        write_bulk(repo, rows)

    def add_document() -> None:
        document_id = f"doc_extra{len(extra_documents)}"
        replace(repo / f"docs/extra/{document_id}.md",
                (repo / SECONDARY).read_bytes().replace(b"doc_secondary", document_id.encode())
                .replace(b"blk_secondary", f"blk_{document_id}".encode()))
        extra_documents.append(document_id)

    def delete_document() -> None:
        if extra_documents:
            (repo / f"docs/extra/{extra_documents.pop()}.md").unlink()

    def toggle_invalid() -> None:
        path = repo / "docs/extra/broken.md"
        if path.exists() and generator.random() < 0.5:
            path.unlink()
        else:
            replace(path, f"앞부분 없는 문서 {generator.random()}\n".encode())

    def same_bytes() -> None:
        replace(repo / SECONDARY, (repo / SECONDARY).read_bytes())

    def edit_capture() -> None:
        edit_json(repo / CAPTURE, lambda raw: raw.update(text=f"수정한 입력 {generator.random()}"))

    def edit_view() -> None:
        edit_json(repo / VIEW, lambda raw: raw.update(title=f"보기 {generator.random()}"))

    def edit_asset() -> None:
        edit_json(repo / ASSET, lambda raw: raw.update(description=f"설명 {generator.random()}"))

    def edit_schema() -> None:
        replace(repo / "sheets" / BULK / "schema.json", bulk_schema(f"설명 {generator.random()}"))

    recorded = [0]

    def add_message() -> None:
        # A capture with its user message, as the removed chat input saved them. The index
        # no longer reads these files, so they must not disturb the incremental rebuild.
        recorded[0] += 1
        number = recorded[0]
        conversation = generator.choice(("conv_example", f"conv_added{number:03d}"))
        capture_id, message_id = f"capture_added{number:03d}", f"msg_added{number:03d}"
        replace(repo / f"captures/2026-11/{capture_id}.json", pretty_json({
            "format_version": 1, "id": capture_id, "project_id": "proj_" + "a" * 32,
            "text": f"추가 입력 {generator.random()}", "attachment_ids": [],
            "created_at": "2026-11-23T00:00:00Z", "selection": {}, "status": "saved"}))
        replace(repo / f"conversations/{conversation}/{message_id}.json", pretty_json({
            "format_version": 1, "id": message_id, "conversation_id": conversation,
            "project_id": "proj_" + "a" * 32, "capture_id": capture_id,
            "created_at": "2026-11-23T00:00:00Z", "role": "user"}))

    changes = [edit_block, edit_cell, add_row, delete_row, add_document, delete_document, toggle_invalid,
               same_bytes, edit_capture, edit_view, edit_asset, edit_schema, add_message]
    current = ResourceIndex(storage)
    current.verify_asset("asset_reference")
    for _step in range(60):
        for change in generator.sample(changes, generator.choice((1, 1, 2))):
            change()
        current = rebuild(storage, current)
        modes.append(current.build_mode)
        if generator.random() < 0.5:
            current.verify_asset("asset_reference")
    assert {"fast", "general"} <= set(modes)
    assert "full" not in modes
    assert recorded[0] > 0


def test_unchanged_id_order_copies_and_replaces_only_the_changed_entries(storage: WorkspaceStorage) -> None:
    first = ResourceIndex(storage)
    first.verify_asset("asset_reference")
    rows = {f"row_bulk{number:03d}": f"이름 {number}" for number in range(60)}
    rows["row_bulk007"] = "바뀐 이름"
    write_bulk(storage.repo, rows)
    changed_path = f"sheets/{BULK}/rows/{row_shard('row_bulk007')}.jsonl"
    second = rebuild(storage, first)
    assert second.build_mode == "fast"
    assert second.resources["row_bulk007"] is not first.resources["row_bulk007"]
    assert second.resources["row_bulk008"] is first.resources["row_bulk008"]
    assert second.shards[changed_path] is not first.shards[changed_path]
    assert second.rows[BULK] is not first.rows[BULK]
    # An unchanged sheet's row map and every unchanged parse are shared.
    assert second.rows["sheet_monsters"] is first.rows["sheet_monsters"]
    assert second.documents["doc_example"] is first.documents["doc_example"]
    assert "asset_reference" in second.verified_assets

    source = (storage.repo / DOC).read_bytes()
    replace(storage.repo / DOC, source.replace("검증용 가상 데이터".encode(), "고친 문장".encode(), 1))
    third = rebuild(storage, second)
    assert third.build_mode == "fast"
    assert third.documents["doc_example"] is not second.documents["doc_example"]
    overview = next(block for block in third.documents["doc_example"].blocks if block.id == "blk_overview")
    assert third.blocks["blk_overview"] == ("doc_example", overview)
    assert third.blocks["blk_overview"][1] is overview
    assert third.resources["row_bulk007"] is second.resources["row_bulk007"]


def test_id_changes_replay_the_scan_order_with_reused_objects(storage: WorkspaceStorage) -> None:
    first = ResourceIndex(storage)
    rows = {f"row_bulk{number:03d}": f"이름 {number}" for number in range(60)}
    rows["row_bulk000a"] = "중간에 추가한 행"
    write_bulk(storage.repo, rows)
    second = rebuild(storage, first)
    assert second.build_mode == "general"
    assert second.resources["row_bulk001"] is first.resources["row_bulk001"]
    assert second.resources["col_label"] is first.resources["col_label"]
    assert second.resources["doc_example"] is first.resources["doc_example"]
    assert "msg_example" not in second.resources and "capture_record" not in second.resources
    assert second.redirects["doc_retired"] is first.redirects["doc_retired"]
    assert second.blocks["blk_overview"] is first.blocks["blk_overview"]

    replace(storage.repo / "sheets" / BULK / "schema.json", bulk_schema("열 설명 변경"))
    third = rebuild(storage, second)
    assert third.build_mode == "general"
    assert third.resources["row_bulk001"] is not second.resources["row_bulk001"]


def test_legacy_planning_records_are_not_read_and_their_edits_reuse_the_index(storage: WorkspaceStorage) -> None:
    first = ResourceIndex(storage)
    assert not any(path.startswith(("captures/", "conversations/")) for path in first.files)
    assert not {"capture_record", "msg_example", "conv_example"} & set(first.resources)
    edit_json(storage.repo / CAPTURE, lambda raw: raw.update(created_at="잘못된 시각"))
    (storage.repo / "conversations/conv_example/msg_example.json").write_bytes(b"not json")
    second = rebuild(storage, first)
    assert second.build_mode != "full" and not second.diagnostics
    assert contents(second)["resources"] == contents(first)["resources"]


def full_error(storage: WorkspaceStorage) -> BaseException:
    with pytest.raises((ProjectError, ValidationError)) as caught:
        ResourceIndex(storage)
    return caught.value


@pytest.mark.parametrize("case", [
    "duplicate_document_id", "duplicate_block_id", "duplicate_row_id",
    "invalid_view", "linked_path",
])
def test_every_error_comes_from_the_full_scan(storage: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch,
                                              caplog: pytest.LogCaptureFixture, case: str) -> None:
    repo = storage.repo
    first = ResourceIndex(storage)
    if case == "duplicate_document_id":
        replace(repo / SECONDARY, (repo / SECONDARY).read_bytes().replace(b"id: doc_secondary", b"id: doc_example"))
    elif case == "duplicate_block_id":
        replace(repo / SECONDARY, (repo / SECONDARY).read_bytes().replace(b"blk_secondary", b"blk_overview"))
    elif case == "duplicate_row_id":
        # A row ID that the example monster sheet already owns.
        write_bulk(repo, {**{f"row_bulk{number:03d}": f"이름 {number}" for number in range(60)},
                          "row_goblin": "다른 시트의 행 ID"})
    elif case == "invalid_view":
        edit_json(repo / VIEW, lambda raw: raw.update(sort="정렬 아님"))
    else:
        target = repo / "docs/elsewhere.md"
        target.write_bytes((repo / SECONDARY).read_bytes())
        (repo / "docs/exploration/linked.md").symlink_to(target)
    expected = full_error(storage)
    calls: list[bool] = []
    original = ResourceIndex._scan_full

    def counted(self: ResourceIndex, *, reuse: bool) -> None:
        calls.append(reuse)
        original(self, reuse=reuse)

    monkeypatch.setattr(ResourceIndex, "_scan_full", counted)
    with pytest.raises(type(expected)) as caught:
        ResourceIndex(storage, first)
    assert str(caught.value) == str(expected)
    if isinstance(expected, ProjectError):
        assert isinstance(caught.value, ProjectError)
        assert (caught.value.code, caught.value.status) == (expected.code, expected.status)
    # Whichever incremental path saw the violation, the full scan decided it.
    assert calls[-1] is False
    # An original's own error is expected there, not an incremental defect.
    assert not [record for record in caplog.records if record.name == "gdp.resource_index"]


@pytest.mark.parametrize("path", ["fast", "general"])
def test_an_incremental_defect_falls_back_and_is_recorded(
    storage: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, path: str,
) -> None:
    first = ResourceIndex(storage)
    if path == "fast":
        edit_json(storage.repo / VIEW, lambda raw: raw.update(title="결함 주입"))
        target = "_scan_changed"
    else:
        write_bulk(storage.repo, {f"row_bulk{number:03d}": f"이름 {number}" for number in range(61)})
        target = "_scan_full"
    original = getattr(ResourceIndex, target)

    def defective(self: ResourceIndex, *args: Any, **kwargs: Any) -> Any:
        if target == "_scan_changed" or kwargs.get("reuse"):
            raise KeyError("incremental defect")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ResourceIndex, target, defective)
    with caplog.at_level("WARNING", logger="gdp.resource_index"):
        built = ResourceIndex(storage, first)
    monkeypatch.undo()
    assert (built.build_mode, built.incremental_fallback) == ("full", "KeyError")
    [record] = [record for record in caplog.records if record.name == "gdp.resource_index"]
    assert record.levelname == "WARNING" and record.exc_info is not None
    assert record.exc_info[0] is KeyError
    assert contents(built) == contents(FullScanIndex(storage, first))


def test_a_source_error_during_the_incremental_build_is_not_logged(
    storage: WorkspaceStorage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    first = ResourceIndex(storage)
    edit_json(storage.repo / VIEW, lambda raw: raw.update(title="원본 오류 뒤 성공"))

    def vanished(self: ResourceIndex, previous: ResourceIndex) -> bool:
        raise FileNotFoundError("an original changed during the incremental build")

    monkeypatch.setattr(ResourceIndex, "_scan_changed", vanished)
    with caplog.at_level("WARNING", logger="gdp.resource_index"):
        built = ResourceIndex(storage, first)
    assert (built.build_mode, built.incremental_fallback) == ("full", "FileNotFoundError")
    assert not [record for record in caplog.records if record.name == "gdp.resource_index"]


def test_engine_cache_uses_the_incremental_view(storage: WorkspaceStorage) -> None:
    from gdp.mutation import MutationEngine

    engine = MutationEngine(storage)
    first = engine._index()
    assert first.build_mode == "full"
    edit_json(storage.repo / VIEW, lambda raw: raw.update(title="엔진 보기"))
    second = engine._index()
    assert second is not first and second.build_mode == "fast"
    assert first.incremental_fallback is None and second.incremental_fallback is None
    assert second.resources["view_monsters"].raw["title"] == "엔진 보기"
    assert engine._index() is second
