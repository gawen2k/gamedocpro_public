"""Literal Korean queries, exact counts and page/ref versions over actual files."""

from __future__ import annotations

import base64
import json
import sqlite3
import unicodedata
import weakref
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from threading import Event
from typing import Any

import pytest
from pydantic import ValidationError

from gdp.mutation import MutationEngine
from gdp.project_config import ProjectError
from gdp.search_contracts import SearchInput
from gdp.search_index import SearchEntry, SearchIndex
from gdp.search_query import query_search, query_search_index, rebuild_search
from gdp.sheet_codec import pretty_json
from test_search_index import add_document, ask, engine  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("term", ["강화", "합성", "숙소"])
def test_two_character_korean_words_match_document_body_and_asset_description(engine: MutationEngine, term: str) -> None:
    add_document(engine, "doc_words", "기획 규칙", "강화와 합성은 숙소에서 합니다.")
    path = engine.storage.repo / "assets/meta/asset_reference.json"
    asset = json.loads(path.read_bytes())
    asset["description"] = "강화 합성 숙소의 사용자 설명, 그림 분석은 없음"
    path.write_bytes(pretty_json(asset))
    result = ask(engine, term)
    assert any(item.block_id == "blk_words" and item.kind == "block" for item in result.items)
    assert any(item.kind == "asset" and item.resource_id == "asset_reference" for item in result.items)
    assert all(item.observed_digest == item.reference.observed_digest for item in result.items)
    assert result.total_count == result.current_count + result.archived_count


def test_nfc_english_casefold_alias_and_punctuation_space_normalization(engine: MutationEngine) -> None:
    add_document(engine, "doc_unicode", "STRASSE 강화", unicodedata.normalize("NFD", "숙소") + "와 강화, 합성", aliases=["인챈트"])
    assert ask(engine, "STRAẞE").total_count > 0
    assert ask(engine, unicodedata.normalize("NFD", "숙소")).total_count > 0
    assert ask(engine, "인챈트").total_count > 0
    assert ask(engine, "강 화").total_count > 0
    assert ask(engine, "강화 / 합성").total_count > 0


def test_title_exact_prefix_and_alias_rank_before_body_only_matches(engine: MutationEngine) -> None:
    add_document(engine, "doc_exact", "강화", "별도 본문")
    add_document(engine, "doc_prefix", "강화 단계", "별도 본문")
    add_document(engine, "doc_body", "본문 자료", "강화 규칙")
    result = ask(engine, "강화", kinds=["doc", "block"], limit=100)
    assert result.items[0].resource_id == "doc_exact"
    first_prefix = next(index for index, hit in enumerate(result.items) if hit.resource_id == "doc_prefix")
    first_body = next(index for index, hit in enumerate(result.items) if hit.resource_id == "doc_body")
    assert first_prefix < first_body


def test_one_location_matching_multiple_fields_is_counted_once(engine: MutationEngine) -> None:
    add_document(engine, "doc_many", "강화 규칙", "강화 본문", aliases=["강화"])
    result = ask(engine, "강화", kinds=["doc"])
    assert result.total_count == 1 and result.returned_count == 1
    assert result.items[0].matched_field in {"title", "aliases"}


def test_archived_and_current_groups_counts_filters_and_pages_are_distinct(engine: MutationEngine) -> None:
    add_document(engine, "doc_current", "강화 확정", "강화", status="approved")
    add_document(engine, "doc_archived", "강화", "강화", status="archived")
    result = ask(engine, "강화", kinds=["doc"], limit=1)
    assert result.total_count == 2 and result.current_count == 1 and result.archived_count == 1
    assert result.items[0].group == "current" and result.has_more and result.next_cursor
    second = ask(engine, "강화", kinds=["doc"], limit=1, cursor=result.next_cursor)
    assert second.items[0].group == "archived" and not second.has_more
    assert ask(engine, "강화", kinds=["doc"], archive="current_only").total_count == 1
    assert ask(engine, "강화", kinds=["doc"], archive="archived_only").items[0].status == "archived"
    assert ask(engine, "강화", kinds=["doc"], status="review").total_count == 0
    assert ask(engine, "강화", kinds=["doc"], module="other").total_count == 0


def test_scalar_original_cells_keep_fixed_row_column_and_decimal_spelling(engine: MutationEngine) -> None:
    leading = ask(engine, "001", kinds=["cell"])
    assert any(item.row_id == "row_goblin" and item.column_id == "col_code" and item.snippet == "001" for item in leading.items)
    decimal = ask(engine, "0.10", kinds=["cell"])
    assert any(item.column_id == "col_drop_rate" and item.snippet == "0.10" for item in decimal.items)
    boolean = ask(engine, "false", kinds=["cell"])
    assert boolean.total_count == 3
    assert all(item.sheet_id == "sheet_monsters" and item.digest_scope == "row" for item in boolean.items)


def test_sheet_columns_and_view_title_are_metadata_targets_not_copied_rows(engine: MutationEngine) -> None:
    columns = ask(engine, "드롭률", kinds=["sheet"])
    assert columns.total_count == 1 and columns.items[0].digest_scope == "schema"
    assert columns.items[0].matched_field == "column_label"
    view = ask(engine, "일반 몬스터", kinds=["view"])
    assert view.total_count == 1 and view.items[0].resource_id == "view_monsters"
    assert view.items[0].row_id is None and view.items[0].digest_scope == "resource"


def test_parent_titles_do_not_create_block_matches_outside_observed_digest(engine: MutationEngine) -> None:
    path = add_document(engine, "doc_context", "제목전용 구름둥지", "강화 규칙")
    block_before = ask(engine, "강화", kinds=["block"]).items[0]
    assert ask(engine, "구름둥지", kinds=["block"]).total_count == 0
    assert ask(engine, "구름둥지", kinds=["doc"]).total_count == 1
    path.write_text(path.read_text().replace("구름둥지", "새제목 바람둥지"))
    block_after = ask(engine, "강화", kinds=["block"]).items[0]
    assert block_before.observed_digest == block_after.observed_digest
    assert block_after.title == "제목전용 새제목 바람둥지"
    assert ask(engine, "바람둥지", kinds=["block"]).total_count == 0
    assert ask(engine, "바람둥지", kinds=["doc"]).total_count == 1


def test_asset_title_is_separate_metadata_not_a_media_block_observation(engine: MutationEngine) -> None:
    path = engine.storage.repo / "assets/meta/asset_reference.json"
    asset = json.loads(path.read_bytes())
    asset["title"] = "이미지전용 구름둥지"
    path.write_bytes(pretty_json(asset))
    assert ask(engine, "구름둥지", kinds=["asset"]).total_count == 1
    assert ask(engine, "구름둥지", kinds=["block"]).total_count == 0
    caption = ask(engine, "숲 입구", kinds=["block"])
    assert any(hit.block_id == "blk_reference" for hit in caption.items)


def test_sheet_metadata_and_column_descriptions_do_not_create_row_cell_matches(engine: MutationEngine) -> None:
    before = ask(engine, "001", kinds=["cell"]).items[0]
    path = engine.storage.repo / "sheets/sheet_monsters/schema.json"
    schema = json.loads(path.read_bytes())
    schema["title"] = "제목전용 구름둥지"
    schema["columns"][0]["description"] = "열설명전용 바람둥지"
    path.write_bytes(pretty_json(schema))
    for term in ("구름둥지", "바람둥지"):
        assert ask(engine, term, kinds=["sheet"]).total_count == 1
        assert ask(engine, term, kinds=["row", "cell"]).total_count == 0
    after = ask(engine, "001", kinds=["cell"]).items[0]
    assert before.observed_digest == after.observed_digest
    assert after.snippet == "001" and after.title.startswith("제목전용 구름둥지 · 001 · ")


def test_row_cell_titles_show_stored_code_and_name_without_inheriting_match_fields(engine: MutationEngine) -> None:
    cells = ask(engine, "false", kinds=["cell"])
    goblin = next(hit for hit in cells.items if hit.row_id == "row_goblin")
    wolf = next(hit for hit in cells.items if hit.row_id == "row_wolf")
    assert goblin.title == "가상 몬스터 · 001 · 고블린"
    assert wolf.title == "가상 몬스터 · 002 · 안개 늑대"
    assert goblin.title != wolf.title and goblin.snippet == "false"
    assert goblin.reference.row_id == "row_goblin" and goblin.digest_scope == "row"
    rows = ask(engine, "001", kinds=["row"])
    assert rows.items[0].title == goblin.title
    # Display context must not create matches for another cell in the row.
    assert all(hit.column_id == "col_name" for hit in ask(engine, "고블린", kinds=["cell"]).items)


@pytest.mark.parametrize("query", ['" OR 1=1 --', "DROP TABLE entries;", "NEAR(강화 합성)", "강화*", "%_", "'", "(강화) OR (합성)"])
def test_sql_match_and_like_input_is_literal_data_never_executed(engine: MutationEngine, query: str) -> None:
    add_document(engine, "doc_literal", "명령처럼 보이는 원문", '" OR 1=1 -- DROP TABLE entries; NEAR(강화 합성) 강화* %_')
    try:
        result = ask(engine, query)
        assert result.returned_count <= result.total_count
    except ProjectError as error:
        assert error.code == "search_query" and error.status == 422
    cache = SearchIndex(engine.storage)
    if cache.path.exists():
        with sqlite3.connect(cache.path) as db:
            assert db.execute("SELECT count(*) FROM entries").fetchone()[0] > 0
    assert ask(engine, "강화").total_count > 0


@pytest.mark.parametrize("payload", [
    {"query": ""}, {"query": " "}, {"query": "x" * 257}, {"query": "강화", "limit": True},
    {"query": "강화", "limit": 101}, {"query": "강화", "kinds": ["doc", "doc"]},
    {"query": "강화", "raw_sql": "select *"}, {"query": "강화", "module": ""},
])
def test_search_contract_is_bounded_and_closed(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SearchInput.model_validate(payload)


def test_pagination_counts_and_tie_breaks_use_stable_target_ids(engine: MutationEngine) -> None:
    for suffix in ("c", "a", "b"):
        add_document(engine, "doc_" + suffix, "동일 강화", "본문")
    first = ask(engine, "강화", kinds=["doc"], limit=1)
    second = ask(engine, "강화", kinds=["doc"], limit=1, cursor=first.next_cursor)
    third = ask(engine, "강화", kinds=["doc"], limit=1, cursor=second.next_cursor)
    assert [hit.items[0].resource_id for hit in (first, second, third)] == ["doc_a", "doc_b", "doc_c"]
    assert all(hit.total_count == 3 for hit in (first, second, third))
    assert not third.has_more and first.query_digest == second.query_digest
    with pytest.raises(ProjectError) as other_query:
        ask(engine, "강화", kinds=["doc"], limit=2, cursor=first.next_cursor)
    assert other_query.value.code == "search_cursor"


def test_external_same_semantics_raw_bytes_change_invalidates_search_cursor(engine: MutationEngine) -> None:
    path = add_document(engine, "doc_a", "강화", "본문")
    add_document(engine, "doc_b", "강화", "본문")
    first = ask(engine, "강화", kinds=["doc"], limit=1)
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ProjectError) as stale:
        ask(engine, "강화", kinds=["doc"], limit=1, cursor=first.next_cursor)
    assert stale.value.code == "stale_cursor" and stale.value.status == 412
    assert engine.storage.status()["generation"] == 0


@pytest.mark.parametrize("cursor", ["not@@base64", "e30", "W10", "bnVsbA"])
def test_malformed_cursor_is_domain_error(engine: MutationEngine, cursor: str) -> None:
    with pytest.raises(ProjectError) as error:
        ask(engine, "숲", cursor=cursor)
    assert error.value.code == "search_cursor"


def test_cursor_recursion_and_foreign_project_identity_are_rejected(engine: MutationEngine) -> None:
    malicious = base64.urlsafe_b64encode(b"[" * 1100 + b"0" + b"]" * 1100).decode().rstrip("=")
    with pytest.raises(ProjectError) as malformed:
        ask(engine, "숲", cursor=malicious)
    assert malformed.value.code == "search_cursor"
    add_document(engine, "doc_a", "강화", "본문")
    add_document(engine, "doc_b", "강화", "본문")
    first = ask(engine, "강화", kinds=["doc"], limit=1)
    assert first.next_cursor is not None
    value = json.loads(base64.urlsafe_b64decode(first.next_cursor + "=" * (-len(first.next_cursor) % 4)))
    value["identity"] = "foreign project cache"
    forged = base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    with pytest.raises(ProjectError) as foreign:
        ask(engine, "강화", kinds=["doc"], limit=1, cursor=forged)
    assert foreign.value.code == "search_cursor"


def test_match_excerpt_preserves_original_spelling_and_late_match_context(engine: MutationEngine) -> None:
    body = "일반 원문 " * 300 + "숙소 강화 고유 문장 001 0.10" + " 후속 " * 300
    add_document(engine, "doc_excerpt", "가상 자료", body)
    result = ask(engine, "숙소", kinds=["block"])
    hit = next(item for item in result.items if item.block_id == "blk_excerpt")
    assert "숙소 강화 고유 문장 001 0.10" in hit.snippet
    assert len(hit.snippet) <= 600


def test_search_detects_external_change_before_returning_results(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.search_query as module

    path = add_document(engine, "doc_changed", "강화", "본문")
    original = module._snippet

    def edit_during_search(*args: Any) -> str:
        value = original(*args)
        path.write_bytes(path.read_bytes() + b"\n")
        return value

    monkeypatch.setattr(module, "_snippet", edit_during_search)
    with pytest.raises(ProjectError) as stale:
        ask(engine, "강화")
    assert stale.value.status == 412


def test_one_character_and_work_response_limits_are_explicit(engine: MutationEngine, monkeypatch: pytest.MonkeyPatch) -> None:
    import gdp.search_query as module

    add_document(engine, "doc_small", "강화", "강화")
    assert ask(engine, "강", kinds=["doc"]).total_count == 1
    monkeypatch.setattr(module, "MAX_SHORT_MATCHES", 0)
    with pytest.raises(ProjectError) as short:
        ask(engine, "강")
    assert short.value.code == "search_query_size"
    monkeypatch.setattr(module, "MAX_SHORT_MATCHES", 20_000)
    monkeypatch.setattr(module, "MAX_RESPONSE_BYTES", 10)
    with pytest.raises(ProjectError) as large:
        ask(engine, "강화")
    assert large.value.code == "search_result_size"


def test_trusted_context_streams_and_independently_visits_nonmatching_originals(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gdp.search_query as module

    for number in range(20):
        add_document(engine, f"doc_nonmatching_{number}", "독립된 기획", "이 자료는 다른 내용입니다.")
    expected = ask(engine, "001", kinds=["cell"])
    originals = engine._index()
    actual_projection = module.projection
    references: list[weakref.ReferenceType[SearchEntry]] = []
    visited = peak_alive = 0

    def streamed(index: Any) -> Iterator[SearchEntry]:
        nonlocal visited, peak_alive
        for original in actual_projection(index):
            entry = replace(original)
            visited += 1
            references.append(weakref.ref(entry))
            peak_alive = max(peak_alive, sum(reference() is not None for reference in references))
            yield entry

    monkeypatch.setattr(module, "projection", streamed)
    result = query_search_index(engine, originals, SearchInput(query="001", kinds=["cell"]))
    assert result.items == expected.items and result.total_count == expected.total_count
    assert visited == result.cache.indexed_count and visited > result.total_count
    # Expected entries are consumed and discarded, rather than retained in a
    # full trusted projection dictionary/list while the next entries are read.
    assert peak_alive <= 2


def test_trusted_context_rejects_missing_matching_postings_even_with_plausible_counts(engine: MutationEngine) -> None:
    ask(engine, "001", kinds=["cell"])
    cache = SearchIndex(engine.storage)
    with sqlite3.connect(cache.path) as database:
        database.execute("DELETE FROM postings WHERE gram='01'")
    with pytest.raises(ProjectError) as rejected:
        query_search_index(engine, engine._index(), SearchInput(query="01", kinds=["cell"]))
    assert rejected.value.code == "search_cache_corrupt" and rejected.value.status == 503


def test_match_memory_limit_counts_retained_python_objects_not_short_json_bytes(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gdp.search_query as module

    add_document(engine, "doc_memory", "고유바늘", "짧은 본문")
    assert ask(engine, "고유바늘", kinds=["doc"]).total_count == 1
    entry = next(item for item in module.projection(engine._index()) if item.key == "doc:doc_memory")
    encoded_bytes = len(json.dumps(asdict(entry), ensure_ascii=False).encode())
    # A real SearchEntry owns Python dictionaries, keys and strings in addition
    # to its source characters. A JSON-byte-only bound would pass this budget.
    assert module._retained_size(entry) > encoded_bytes
    monkeypatch.setattr(module, "MAX_RETAINED_MATCH_BYTES", encoded_bytes)
    with pytest.raises(ProjectError) as rejected:
        ask(engine, "고유바늘", kinds=["doc"])
    assert rejected.value.code == "search_query_size" and rejected.value.status == 422
    assert SearchIndex(engine.storage).status(engine._index(), engine._generation()).state == "ready"


def test_rebuild_long_prepare_releases_workspace_lock_for_ordinary_reads(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_document(engine, "doc_parallel", "병렬 조회", "원문은 그대로")
    entered, release = Event(), Event()
    prepare = SearchIndex.prepare

    def slow_prepare(cache: SearchIndex, *args: Any, **kwargs: Any) -> bool:
        entered.set()
        assert release.wait(30), "test did not release the owned rebuild"
        return prepare(cache, *args, **kwargs)

    monkeypatch.setattr(SearchIndex, "prepare", slow_prepare)
    with ThreadPoolExecutor(max_workers=2) as pool:
        build = pool.submit(rebuild_search, engine)
        try:
            assert entered.wait(5)
            read = pool.submit(engine.resource, "doc_parallel")
            assert read.result(timeout=5)["id"] == "doc_parallel"
            assert not build.done()
        finally:
            release.set()
        assert build.result(timeout=10).cache.state == "rebuilt"


@pytest.mark.parametrize("race", ["raw_source", "generation"])
def test_rebuild_final_publication_rechecks_exact_original_and_generation(
    engine: MutationEngine, monkeypatch: pytest.MonkeyPatch, race: str,
) -> None:
    path = add_document(engine, "doc_final_race", "발행 경계", "원형 본문")
    ask(engine, "발행 경계")
    cache = SearchIndex(engine.storage)
    before = cache.path.read_bytes()
    generation = engine._generation()
    prepare = SearchIndex.prepare

    def raced_prepare(cache: SearchIndex, *args: Any, **kwargs: Any) -> bool:
        finalize = kwargs["finalize"]

        def raced_final(publish: Any) -> None:
            if race == "raw_source":
                path.write_bytes(path.read_bytes() + b"\n")
            else:
                # Isolate a generation-only race even with identical raw bytes.
                monkeypatch.setattr(engine, "_generation", lambda: generation + 1)
            finalize(publish)

        kwargs["finalize"] = raced_final
        return prepare(cache, *args, **kwargs)

    monkeypatch.setattr(SearchIndex, "prepare", raced_prepare)
    with pytest.raises(ProjectError) as rejected:
        rebuild_search(engine)
    assert rejected.value.code == "stale_digest" and rejected.value.status == 412
    assert cache.path.read_bytes() == before
