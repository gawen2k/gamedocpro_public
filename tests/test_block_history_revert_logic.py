"""Pure stored-evidence, CRLF, reference and one-body preservation proofs."""

from __future__ import annotations

import copy
import hashlib

import pytest

from block_history_revert_logic_fixture import actual, envelope, source, version
from gdp.block_history_revert_logic import (
    BlockHistoryRevertUnavailableError, changes_for, materialized, prepare_fingerprint, preview_for,
)
from gdp.codec import parse_document
from gdp.project_config import ProjectError


def test_closed_change_set_binds_full_current_raw_and_exact_fixed_block() -> None:
    value = envelope()
    change = changes_for(value)
    assert len(change.operations) == 1 and change.operations[0].op == "replace_block"
    assert change.operations[0].body == value.history.before.blocks[0].body
    assert [read.kind for read in change.read_set] == ["resource", "block"]
    assert change.read_set[0].digest == value.source_digest
    assert change.read_set[1].digest == value.current_block.digest
    assert change.operations[0].expected_digest == value.current_block.digest
    assert prepare_fingerprint(value.project_id, value.document_id, value.input) == prepare_fingerprint(value.project_id, value.document_id, value.input)


def test_materialization_preserves_all_current_bytes_outside_body_and_all_ids() -> None:
    before, applied = source("과거 120\n"), source("적용 150\n")
    current = applied.replace("선택 밖 원문 001".encode(), "별도 저장한 선택 밖 원문 002".encode()).replace("현재 제목".encode(), "새 현재 제목".encode())
    value = envelope(before, applied, current)
    result = materialized(value)
    old = value.current_block
    new = next(block for block in parse_document(result, allow_tables=True).blocks if block.id == "blk_one")
    assert result[:new.body_start] == current[:old.body_start]
    assert result[new.body_end:] == current[old.body_end:]
    assert new.body == "과거 120\n" and "선택 밖 원문 002" in result.decode()
    assert [block.id for block in parse_document(result).blocks] == [block.id for block in parse_document(current).blocks]


def test_bom_crlf_unknown_directive_and_numeric_exception_are_preserved() -> None:
    extra = ':::future-callout{#blk_unknown mode="keep"}\n보존할 사용자 원문  001\n:::\n'
    before, applied = source("HP 120 보스 제외 미정 001\n", newline="\r\n", bom=True, extra=extra), source("HP 150 보스 제외 미정 001\n", newline="\r\n", bom=True, extra=extra)
    value = envelope(before, applied)
    result = materialized(value)
    assert result == before and result.startswith(b"\xef\xbb\xbf") and b"\r\n" in result
    assert b"future-callout" in result and "보스 제외 미정 001" in result.decode()


def test_legitimate_past_link_change_is_restored_without_ai_link_preservation_rule() -> None:
    before = source("[과거 근거](../old.md#details) · [원문](https://example.invalid/old)\n")
    applied = source("[새 근거](../new.md#new) · [원문](https://example.invalid/new)\n")
    assert materialized(envelope(before, applied)) == before


@pytest.mark.parametrize("body", ["| 이름 | 값 |\n| --- | --- |\n| 몬스터 | 120 |\n", "```text\n[코드](relative.md)\n```\n", ""])
def test_supported_table_code_and_empty_prior_body_restore_verbatim(body: str) -> None:
    before = source(body)
    applied = source("다른 적용 본문 150\n")
    assert materialized(envelope(before, applied)) == before


def test_later_current_header_format_changes_remain_current() -> None:
    before, applied = source("과거 본문\n"), source("적용 본문\n")
    current = applied.replace(b":::gd-block{#blk_one}", b":::gd-block{  #blk_one }")
    result = materialized(envelope(before, applied, current))
    assert b":::gd-block{  #blk_one }" in result and "과거 본문" in result.decode()


@pytest.mark.parametrize("fault", ["changed_body", "crlf_only_current", "unknown_target", "historical_header", "reorder", "path_move", "added_block", "no_change"])
def test_unsupported_or_changed_target_has_closed_unavailable_reason(fault: str) -> None:
    before, applied, current = source("과거 120\n"), source("적용 150\n"), None
    options = {}
    if fault == "changed_body":
        current = source("그 뒤 다시 수정한 값 999\n")
    elif fault == "crlf_only_current":
        before, applied = source("과거 120\n", newline="\r\n"), source("적용 150\n", newline="\r\n")
        current = applied.replace(b"\r\n", b"\n")
    elif fault == "unknown_target":
        before = before.replace(b":::gd-block{#blk_one}", b":::future{#blk_one}")
    elif fault == "historical_header":
        applied = applied.replace(b":::gd-block{#blk_one}", b":::gd-block{  #blk_one }")
    elif fault == "reorder":
        applied = source("", blocks=[("blk_other", "선택 밖 원문 001\n"), ("blk_one", "적용 150\n")])
    elif fault == "path_move":
        options["after_path"] = "docs/other/a.md"
    elif fault == "added_block":
        before = source("", blocks=[("blk_other", "선택 밖 원문 001\n")])
    else:
        applied = before
    with pytest.raises(BlockHistoryRevertUnavailableError) as error:
        materialized(envelope(before, applied, current, **options))
    assert error.value.reason in {"changed_block", "unsupported_target", "unsupported_change", "no_change"}


def test_unrelated_block_insertions_in_same_commit_do_not_fake_target_reorder() -> None:
    before = source("과거 120\n")
    applied = source("", blocks=[("blk_inserted", "추가 블록\n"), ("blk_one", "적용 150\n"), ("blk_other", "선택 밖 원문 001\n")])
    result = materialized(envelope(before, applied))
    assert "추가 블록" in result.decode() and "과거 120" in result.decode()
    assert parse_document(result).blocks[1].id == "blk_inserted"


@pytest.mark.parametrize("target", ["relative.md", "../relative.md#part", "#fragment", "?query=1", "file%20name.md"])
def test_folder_relocation_rejects_ambiguous_past_relative_or_fragment_link(target: str) -> None:
    before, applied = source(f"[원래 링크]({target})\n"), source("적용된 일반 본문\n")
    with pytest.raises(BlockHistoryRevertUnavailableError) as error:
        materialized(envelope(before, applied, current_path="docs/new/a.md"))
    assert error.value.reason == "ambiguous_references"


@pytest.mark.parametrize("body", ["plain text 120\n", "[외부](https://example.invalid/old#part)\n", "[루트](/fixed/doc)\n", "```md\n[코드](relative.md)\n```\n"])
def test_folder_relocation_preserves_reference_independent_prior_body(body: str) -> None:
    before, applied = source(body), source("적용 본문\n")
    result = materialized(envelope(before, applied, current_path="docs/new/a.md"))
    assert next(block for block in parse_document(result).blocks if block.id == "blk_one").body == body


def test_same_folder_rename_allows_other_relative_target_but_refuses_self_reference() -> None:
    before, applied = source("[다른 원문](other.md#part)\n"), source("적용 본문\n")
    assert "other.md#part" in materialized(envelope(before, applied, current_path="docs/sample/new.md")).decode()
    with pytest.raises(BlockHistoryRevertUnavailableError) as error:
        materialized(envelope(source("[자기 원문](a.md#part)\n"), applied, current_path="docs/sample/new.md"))
    assert error.value.reason == "ambiguous_references"


def test_unmatched_inline_backtick_runs_do_not_hide_a_live_relative_link() -> None:
    before = source("text ```[실제 링크](relative.md)````\n")
    applied = source("적용 본문\n")
    with pytest.raises(BlockHistoryRevertUnavailableError) as error:
        materialized(envelope(before, applied, current_path="docs/new/a.md"))
    assert error.value.reason == "ambiguous_references"


def test_matched_inline_code_can_contain_different_backtick_runs_and_literal_link() -> None:
    body = "text ``code `[문자 그대로](relative.md)` code``\n"
    before, applied = source(body), source("적용 본문\n")
    assert next(block for block in parse_document(materialized(envelope(before, applied, current_path="docs/new/a.md"))).blocks
                if block.id == "blk_one").body == body


def test_html_entities_cannot_disguise_a_relative_self_reference_after_rename() -> None:
    before, applied = source("[자기 원문](a&#46;md#part)\n"), source("적용 본문\n")
    with pytest.raises(BlockHistoryRevertUnavailableError) as error:
        materialized(envelope(before, applied, current_path="docs/sample/new.md"))
    assert error.value.reason == "ambiguous_references"


def test_html_entity_in_absolute_link_keeps_its_location_independent_meaning() -> None:
    before, applied = source("[외부](https://example.invalid/?a=1&amp;b=2)\n"), source("적용 본문\n")
    result = materialized(envelope(before, applied, current_path="docs/new/a.md"))
    assert "?a=1&amp;b=2" in result.decode()


@pytest.mark.parametrize("field", ["current_block", "historical_metadata", "historical_blob", "historical_claim"])
def test_stored_envelope_is_reparsed_instead_of_trusting_projected_fields(field: str) -> None:
    value = envelope()
    if field == "current_block":
        value = value.model_copy(update={"current_block": value.current_block.model_copy(update={"position": 100})})
    elif field == "historical_metadata":
        historic = value.history.before.model_copy(update={"metadata": {**value.history.before.metadata, "title": "invented"}})
        value = value.model_copy(update={"history": value.history.model_copy(update={"before": historic})})
    elif field == "historical_blob":
        historic = value.history.before.model_copy(update={"blob_oid": "f" * 40})
        value = value.model_copy(update={"history": value.history.model_copy(update={"before": historic})})
    else:
        value = value.model_copy(update={"history": value.history.model_copy(update={"block_changes": []})})
    with pytest.raises(ProjectError) as error:
        materialized(value)
    assert error.value.code == "block_history_revert_evidence"


def test_preview_requires_actual_mutation_diff_and_exact_single_path_projection() -> None:
    value = envelope()
    result = materialized(value)
    proof = actual(value, result)
    preview = preview_for(value, proof)
    assert preview.current_source == value.current_source and preview.projected_source.encode() == result
    assert preview.before == value.current_block.body and preview.after == value.history.before.blocks[0].body
    assert preview.changed_files == preview.changed_resources == 1 and preview.read_count == 2
    for field, corrupt in {"changed_paths": [], "resource_ids": [], "diffs": [], "id_map": {"doc_one": "doc_other"}}.items():
        forged = copy.deepcopy(proof)
        forged[field] = corrupt
        with pytest.raises(ProjectError) as error:
            preview_for(value, forged)
        assert error.value.code == "block_history_revert_preview"


@pytest.mark.parametrize("kind", ["body", "projected_document", "diff"])
def test_review_budgets_never_publish_truncated_or_partly_valid_body(kind: str) -> None:
    if kind == "body":
        value = envelope(source("x" * 65536 + "\n"), source("new\n"))
        action = lambda: materialized(value)
    elif kind == "projected_document":
        before, applied = source("x" * 60000 + "\n"), source("new\n")
        current = applied + b"\n" + b"other raw " * 22000
        value = envelope(before, applied, current)
        action = lambda: materialized(value)
    else:
        value = envelope(source("x\n" * 32000), source("y\n" * 32000))
        projected = materialized(value)
        action = lambda: preview_for(value, actual(value, projected))
    with pytest.raises(ProjectError) as error:
        action()
    assert error.value.code == "block_history_revert_budget" and error.value.status == 413


def test_sha256_historical_blob_identity_uses_git_object_hash_not_plain_content_hash() -> None:
    value = envelope()
    before, after = value.history.before, value.history.after

    def sha256_version(version):
        raw = version.source.encode()
        oid = hashlib.sha256(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        return version.model_copy(update={"blob_oid": oid})

    history = value.history.model_copy(update={"head_oid": "a" * 64,
        "commit": value.history.commit.model_copy(update={"commit_oid": "c" * 64, "parent_oids": ["b" * 64]}),
        "parent_oid": "b" * 64, "before": sha256_version(before), "after": sha256_version(after)})
    value = value.model_copy(update={"input": value.input.model_copy(update={"head_oid": "a" * 64, "commit_oid": "c" * 64}), "history": history})
    assert materialized(value) == before.source.encode()
