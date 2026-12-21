"""Disposable SQLite projections over isolated Git originals, never user data."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import yaml

from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.search_contracts import SearchInput
from gdp.search_index import INDEX_VERSION, SearchIndex, compact_text, normalize_text, projection, source_manifest
from gdp.search_query import query_search, rebuild_search, search_status
from gdp.sheet_codec import pretty_json
from test_mutation import engine, git  # noqa: F401

pytestmark = pytest.mark.integration


def add_document(engine: MutationEngine, document_id: str, title: str, body: str, *, status: str = "draft", aliases: list[str] | None = None) -> Path:
    raw = {"format_version": 1, "id": document_id, "title": title, "module": "general",
           "status": status, "summary": "가상 검색 자료", "tags": ["기획"], "aliases": aliases or [], "related_ids": []}
    folder = engine.storage.repo / "docs/general"
    folder.mkdir(parents=True, exist_ok=True)
    source = "---\n" + yaml.safe_dump(raw, allow_unicode=True, sort_keys=False) + "---\n"
    source += f":::gd-block{{#blk_{document_id.removeprefix('doc_')}}}\n{body}\n:::\n"
    path = folder / f"{document_id}.md"
    path.write_text(source, encoding="utf-8")
    return path


def ask(engine: MutationEngine, query: str, **options: Any) -> Any:
    return query_search(engine, SearchInput.model_validate({"query": query, **options}))


def test_normalization_is_nfc_casefold_and_punctuation_space_aware() -> None:
    assert normalize_text("  가 STRAẞE, 합성!  ") == "가 strasse 합성"
    assert compact_text("강 화 / 숙 소") == "강화숙소"
    assert normalize_text('"OR" DROP; TABLE -- (x)') == "or drop table x"


def test_status_does_not_create_cache_and_first_query_builds_current_projection(engine: MutationEngine) -> None:
    add_document(engine, "doc_search", "장비 강화", "합성은 숙소에서 수행합니다.")
    cache = SearchIndex(engine.storage)
    status = search_status(engine)
    assert status.cache.state == "limited" and status.cache.reason == "index_missing"
    assert not cache.root.exists()
    first = ask(engine, "강화")
    assert first.cache.state == "rebuilt" and first.cache.fts5 and first.cache.korean_2gram
    assert cache.path.is_file() and first.cache.index_version == INDEX_VERSION
    assert first.cache.indexed_count > 0
    assert ask(engine, "강화").cache.state == "ready"
    assert search_status(engine).cache.state == "ready"
    if os.name != "nt":
        assert cache.root.stat().st_mode & 0o077 == 0 and cache.path.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("source", [b"---\nformat_version: 1\nid: doc_search\ntitle: Missing required metadata\n---\nOriginal body\n", b"\xffinvalid UTF-8 document"])
@pytest.mark.parametrize("warm", [False, True])
def test_invalid_document_is_explicit_and_preserves_original_and_existing_cache(engine: MutationEngine, source: bytes, warm: bool) -> None:
    path = add_document(engine, "doc_search", "강화", "합성")
    cache = SearchIndex(engine.storage)
    if warm:
        assert ask(engine, "강화").total_count > 0
    before_cache = cache.path.read_bytes() if cache.path.exists() else None
    path.write_bytes(source)
    status = search_status(engine)
    assert status.cache.state == "limited" and status.cache.reason == "search_source_invalid"
    for operation in (lambda: ask(engine, "강화"), lambda: rebuild_search(engine)):
        with pytest.raises(ProjectError) as failed:
            operation()
        assert failed.value.code == "search_source_invalid" and failed.value.status == 409
    with engine.storage.read_batch():
        index = engine._index()
        assert index.diagnostics
        with pytest.raises(ProjectError) as failed_projection:
            list(projection(index))
        assert failed_projection.value.code == "search_source_invalid"
        with pytest.raises(ProjectError) as failed_snapshot:
            with cache.snapshot(index, engine._generation()):
                pytest.fail("invalid originals must not create a search snapshot")
        assert failed_snapshot.value.code == "search_source_invalid"
    assert path.read_bytes() == source
    assert (cache.path.read_bytes() if cache.path.exists() else None) == before_cache
    assert not list(cache.root.glob("quarantine-*"))
    if not warm:
        assert not cache.root.exists()


def test_projection_includes_original_scalar_cells_and_media_caption_but_no_formula_or_view_data_copy(engine: MutationEngine) -> None:
    with engine.storage.read_batch():
        index = engine._index()
        entries = list(projection(index))
    kinds = {entry.kind for entry in entries}
    assert kinds == {"doc", "block", "sheet", "row", "cell", "asset", "view"}
    assert any(entry.kind == "cell" and entry.fields["value"] == "0.10" for entry in entries)
    view = next(entry for entry in entries if entry.kind == "view")
    assert view.fields == {"title": "일반 몬스터"}
    asset = next(entry for entry in entries if entry.kind == "asset")
    assert "description" in asset.fields and "blob" not in asset.fields
    caption = next(entry for entry in entries if entry.kind == "block" and entry.block_id == "blk_reference")
    assert caption.digest_scope == "block" and set(caption.fields) == {"body"}
    assert all(set(entry.fields) == {"value"} for entry in entries if entry.kind == "cell")
    assert all(all(field.startswith("cell:") for field in entry.fields) for entry in entries if entry.kind == "row")


def test_cache_contains_only_current_projection_not_original_versions(engine: MutationEngine) -> None:
    path = add_document(engine, "doc_search", "강화", "이전 고유표현 바늘구름")
    ask(engine, "바늘구름")
    path.write_text(path.read_text().replace("바늘구름", "새로운 고유표현 풀바람"))
    current = ask(engine, "풀바람")
    assert current.total_count > 0 and current.cache.state == "rebuilt"
    assert ask(engine, "바늘구름").total_count == 0
    cache = SearchIndex(engine.storage)
    with sqlite3.connect(cache.path) as db:
        assert not db.execute("SELECT fields FROM entries WHERE instr(fields,'바늘구름')>0").fetchall()
        assert not db.execute("SELECT norm FROM entries_fts WHERE instr(norm,'바늘구름')>0").fetchall()
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert not any("history" in name or "versions" in name for name in tables)


def test_normal_explicit_rebuild_refreshes_current_cache_without_archiving_old_results(engine: MutationEngine) -> None:
    path = add_document(engine, "doc_search", "강화", "이전 고유표현 바늘구름")
    ask(engine, "바늘구름")
    cache = SearchIndex(engine.storage)
    identity = cache.path.stat().st_ino
    path.write_text(path.read_text().replace("바늘구름", "풀바람"))
    assert rebuild_search(engine).cache.state == "rebuilt"
    assert rebuild_search(engine).cache.state == "rebuilt"
    assert cache.path.stat().st_ino == identity
    assert not list(cache.root.glob("quarantine-*"))
    assert ask(engine, "바늘구름").total_count == 0 and ask(engine, "풀바람").total_count > 0
    with sqlite3.connect(cache.path) as db:
        assert not db.execute("SELECT fields FROM entries WHERE instr(fields,'바늘구름')>0").fetchall()


def test_explicit_rebuild_repairs_projection_payload_without_archiving_healthy_schema(engine: MutationEngine) -> None:
    add_document(engine, "doc_search", "강화", "본문")
    ask(engine, "강화")
    cache = SearchIndex(engine.storage)
    with sqlite3.connect(cache.path) as db:
        db.execute("UPDATE entries SET fields='broken' WHERE key='doc:doc_search'")
    with pytest.raises(ProjectError) as failed:
        ask(engine, "강화")
    assert failed.value.code == "search_cache_corrupt"
    assert rebuild_search(engine).cache.state == "rebuilt"
    assert ask(engine, "강화").total_count > 0
    assert not list(cache.root.glob("quarantine-*"))


def test_changed_original_updates_only_changed_sql_projection_rows(engine: MutationEngine) -> None:
    path = add_document(engine, "doc_search", "강화", "초기 본문")
    add_document(engine, "doc_other", "별도 자료", "그대로 유지")
    ask(engine, "강화")
    cache = SearchIndex(engine.storage)
    with sqlite3.connect(cache.path) as db:
        db.execute("CREATE TABLE probe(key TEXT)")
        db.execute("CREATE TRIGGER changed AFTER UPDATE ON entries BEGIN INSERT INTO probe VALUES(new.key); END")
        db.execute("CREATE TRIGGER inserted AFTER INSERT ON entries BEGIN INSERT INTO probe VALUES(new.key); END")
    path.write_text(path.read_text().replace("초기 본문", "수정 본문"))
    ask(engine, "수정")
    with sqlite3.connect(cache.path) as db:
        touched = {row[0] for row in db.execute("SELECT key FROM probe")}
    assert touched == {"doc:doc_search", "block:blk_search"}


def test_cache_deletion_rebuilds_from_same_originals_without_changing_git_or_staging(engine: MutationEngine) -> None:
    add_document(engine, "doc_search", "강화", "합성")
    (engine.storage.repo / "user.txt").write_text("user\n")
    git(engine.storage.repo, "add", "--", "user.txt")
    before_staging = git(engine.storage.repo, "diff", "--cached", "--binary")
    before_head = git(engine.storage.repo, "rev-parse", "HEAD")
    before_files = {path: path.read_bytes() for directory in ("docs", "sheets", "assets", "views")
                    for path in (engine.storage.repo / directory).rglob("*") if path.is_file()}
    first = ask(engine, "합성")
    cache = SearchIndex(engine.storage)
    cache.path.unlink()  # Only this test's disposable cache, never operational data.
    second = ask(engine, "합성")
    assert [item.model_dump() for item in second.items] == [item.model_dump() for item in first.items]
    assert second.cache.state == "rebuilt" and first.manifest_digest == second.manifest_digest
    assert before_files == {path: path.read_bytes() for path in before_files}
    assert git(engine.storage.repo, "diff", "--cached", "--binary") == before_staging
    assert git(engine.storage.repo, "rev-parse", "HEAD") == before_head
    assert engine.storage.status()["pending_count"] == 0


def test_corrupt_cache_is_explicit_and_only_requested_rebuild_quarantines_it(engine: MutationEngine) -> None:
    add_document(engine, "doc_search", "강화", "합성")
    ask(engine, "강화")
    cache = SearchIndex(engine.storage)
    cache.path.write_bytes(b"broken sqlite projection")
    assert search_status(engine).cache.reason == "search_cache_corrupt"
    with pytest.raises(ProjectError) as failed:
        ask(engine, "강화")
    assert failed.value.code == "search_cache_corrupt" and failed.value.status == 503
    assert cache.path.read_bytes() == b"broken sqlite projection"
    restored = rebuild_search(engine)
    assert restored.cache.state == "rebuilt"
    quarantined = list(cache.root.glob("quarantine-*-index.sqlite3"))
    assert len(quarantined) == 1 and quarantined[0].read_bytes() == b"broken sqlite projection"
    assert ask(engine, "강화").total_count > 0


@pytest.mark.parametrize("key,value,code", [("version", "foreign-v99", "search_cache_schema"), ("identity", "foreign-project", "search_cache_identity"), ("indexed_count", "99999999", "search_cache_corrupt")])
def test_foreign_identity_schema_and_inconsistent_counts_are_not_empty_results(engine: MutationEngine, key: str, value: str, code: str) -> None:
    ask(engine, "숲")
    cache = SearchIndex(engine.storage)
    with sqlite3.connect(cache.path) as db:
        db.execute("UPDATE metadata SET value=? WHERE key=?", (value, key))
    with pytest.raises(ProjectError) as error:
        ask(engine, "숲")
    assert error.value.code == code and error.value.status == 503
    assert search_status(engine).cache.reason == code


@pytest.mark.parametrize("suffix", ["", "-journal", "-wal", "-shm"])
def test_cache_and_journal_hardlinks_cannot_modify_other_files(engine: MutationEngine, tmp_path: Path, suffix: str) -> None:
    cache = SearchIndex(engine.storage)
    cache.root.parent.mkdir(mode=0o700, exist_ok=True)
    cache.root.mkdir(mode=0o700)
    target = tmp_path / "foreign.sqlite3"
    target.write_bytes(b"never alter foreign fixture")
    target.chmod(0o600)
    os.link(target, cache.root / (cache.path.name + suffix))
    with pytest.raises(ProjectError) as error:
        ask(engine, "숲")
    assert error.value.code == "search_cache_path"
    assert target.read_bytes() == b"never alter foreign fixture"


def test_cache_symlink_is_rejected_before_sqlite_opens_target(engine: MutationEngine, tmp_path: Path) -> None:
    cache = SearchIndex(engine.storage)
    cache.root.parent.mkdir(mode=0o700, exist_ok=True)
    cache.root.mkdir(mode=0o700)
    target = tmp_path / "outside.db"
    target.write_bytes(b"outside")
    cache.path.symlink_to(target)
    with pytest.raises(ProjectError):
        ask(engine, "숲")
    assert target.read_bytes() == b"outside"
    assert search_status(engine).cache.state == "limited"


def test_fts5_missing_is_explicit_and_does_not_create_empty_cache(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.search_index as module

    monkeypatch.setattr(module, "fts5_available", lambda: False)
    assert search_status(engine).cache.fts5 is False
    with pytest.raises(ProjectError) as failed:
        ask(engine, "강화")
    assert failed.value.code == "search_unavailable" and failed.value.status == 503
    assert not SearchIndex(engine.storage).root.exists()


@pytest.mark.parametrize("limit_name,value", [("MAX_ENTRIES", 1), ("MAX_TEXT_BYTES", 1), ("MAX_POSTINGS", 1)])
def test_projection_limits_fail_without_changing_originals(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, limit_name: str, value: int) -> None:
    import gdp.search_index as module

    before = (engine.storage.repo / "docs/exploration/doc_example.md").read_bytes()
    monkeypatch.setattr(module, limit_name, value)
    with pytest.raises(ProjectError) as failed:
        ask(engine, "숲")
    assert failed.value.code == "search_project_size" and failed.value.status == 422
    assert (engine.storage.repo / "docs/exploration/doc_example.md").read_bytes() == before


def test_manifest_uses_actual_search_source_bytes_and_ignores_media_blobs(engine: MutationEngine) -> None:
    with engine.storage.read_batch():
        first = source_manifest(engine._index())
    path = engine.storage.repo / "views/view_monsters.json"
    path.write_bytes(b"\n" + path.read_bytes())
    with engine.storage.read_batch():
        second = source_manifest(engine._index())
    assert first != second
    assert not any(path.startswith("assets/blobs/") for path in engine._index().files)
