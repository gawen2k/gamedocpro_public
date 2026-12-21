"""Fixed-ID history projection tests; no model or Git process is involved."""

from __future__ import annotations

import json

import pytest

from gdp.history_contracts import DocumentHistoryVersion
from gdp.history_projection import document_change, document_version, snapshot_from_versions
from gdp.project_config import ProjectError


def source(document_id: str = "doc_one", blocks: list[tuple[str, str, str]] | None = None,
           *, title: str = "가상 문서", raw: str = "") -> bytes:
    metadata = {
        "format_version": 1, "id": document_id, "title": title, "module": "sample",
        "status": "idea", "summary": "검증 원문", "tags": [], "aliases": [], "related_ids": [],
    }
    front = "---\n" + "\n".join(f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in metadata.items()) + "\n---\n"
    text = front + raw
    for block_id, body, attributes in blocks if blocks is not None else [("blk_one", "본문 120\n", "")]:
        text += f":::gd-block{{#{block_id}{attributes}}}\n{body}:::\n"
    return text.encode("utf-8")


def version(value: bytes, path: str = "docs/sample/a.md") -> dict:
    return document_version(path, "a" * 40, value)


def project(old: list[dict], new: list[dict], document_id: str = "doc_one") -> dict:
    return document_change(document_id, snapshot_from_versions(old), snapshot_from_versions(new))


def test_exact_bom_crlf_unicode_unknown_and_unkeyed_source_is_preserved() -> None:
    raw = source(raw="Unwrapped raw  \n", blocks=[])
    raw += b':::future-callout{#blk_unknown mode="keep"}\n\xec\x9b\x90\xeb\xac\xb8  \n:::\n'
    raw = b"\xef\xbb\xbf" + raw.replace(b"\n", b"\r\n")
    result = version(raw)
    parsed = DocumentHistoryVersion.model_validate(result)
    assert parsed.source.encode("utf-8") == raw
    assert len(parsed.blocks) == 1 and parsed.blocks[0].kind == "unsupported/raw"
    assert not parsed.blocks[0].editable
    assert parsed.blocks[0].source.encode() == raw[parsed.blocks[0].start:parsed.blocks[0].end]
    assert "Unwrapped raw  \r\n" in parsed.source


def test_metadata_changes_compare_values_without_rewriting_raw() -> None:
    old = version(source(title="제목 A"))
    new = version(source(title="제목 B"))
    result = project([old], [new])
    assert result["metadata_changes"] == [{"field": "title", "before": "제목 A", "after": "제목 B"}]
    assert result["block_changes"] == [] and result["source_changed"]


def test_block_body_and_header_attributes_have_separate_changes() -> None:
    old = version(source(blocks=[("blk_one", "120\n", "")]))
    new = version(source(blocks=[("blk_one", "150\n", ' role="literal"')]))
    change = project([old], [new])["block_changes"][0]
    assert change["changes"] == ["body", "kind", "attrs"]
    assert change["after"]["attrs"] == {"role": "literal"}
    assert change["before"]["block_id"] == change["after"]["block_id"]


def test_added_removed_fixed_ids_do_not_reorder_unchanged_survivors() -> None:
    old = version(source(blocks=[("blk_one", "A\n", ""), ("blk_two", "B\n", "")]))
    new = version(source(blocks=[("blk_new", "N\n", ""), ("blk_two", "B\n", "")]))
    changes = {item["block_id"]: item["changes"] for item in project([old], [new])["block_changes"]}
    assert changes == {"blk_new": ["added"], "blk_one": ["removed"]}


def test_true_reorder_keeps_ids_and_exact_raw_bodies() -> None:
    first = ("blk_one", "A\n", "")
    second = ("blk_two", "B\n", "")
    result = project([version(source(blocks=[first, second]))], [version(source(blocks=[second, first]))])
    assert {tuple(item["changes"]) for item in result["block_changes"]} == {("reordered",)}
    assert all(item["before"]["body"] == item["after"]["body"] for item in result["block_changes"])


def test_move_between_documents_reports_actual_before_after_owners() -> None:
    before = [version(source()), version(source("doc_two", blocks=[]), "docs/sample/b.md")]
    after = [version(source(blocks=[])), version(source("doc_two"), "docs/sample/b.md")]
    result = project(before, after)
    change = result["block_changes"][0]
    assert change["changes"] == ["relocated"]
    assert change["before"]["document_id"] == "doc_one"
    assert change["after"]["document_id"] == "doc_two"
    assert change["before"]["source"] == change["after"]["source"]


def test_whole_document_merge_is_relocation_not_discarded_block() -> None:
    before = [version(source()), version(source("doc_two", [("blk_two", "B\n", "")]), "docs/sample/b.md")]
    after = [version(source(blocks=[])), version(source("doc_two", [("blk_two", "B\n", ""), ("blk_one", "본문 120\n", "")]), "docs/sample/b.md")]
    result = project(before, after)
    assert result["block_changes"][0]["changes"] == ["relocated"]
    assert result["block_changes"][0]["after"]["document_id"] == "doc_two"


def test_path_rename_alone_relocates_no_block_but_another_folder_does() -> None:
    raw = source()
    result = project([version(raw)], [version(raw, "docs/sample/renamed.md")])
    assert not result["source_changed"] and result["path_changed"]
    assert result["block_changes"] == []
    moved = project([version(raw)], [version(raw, "docs/other/a.md")])
    assert moved["path_changed"] and moved["block_changes"][0]["changes"] == ["relocated"]


def test_header_only_whitespace_is_raw_source_change() -> None:
    raw = source()
    changed = raw.replace(b":::gd-block{#blk_one}", b":::gd-block{  #blk_one }")
    result = project([version(raw)], [version(changed)])
    assert result["block_changes"][0]["changes"] == ["source"]


@pytest.mark.parametrize("change", ["invalid_utf8", "missing_metadata", "duplicate_metadata", "invalid_block_id"])
def test_invalid_source_never_guesses_encoding_or_identity(change: str) -> None:
    raw = source()
    if change == "invalid_utf8":
        raw += b"\xff"
    elif change == "missing_metadata":
        raw = b"raw only\n"
    elif change == "duplicate_metadata":
        raw = raw.replace(b"id: \"doc_one\"", b'id: "doc_one"\nid: "doc_two"')
    else:
        raw = raw.replace(b"#blk_one", b"#blk_/")
    with pytest.raises(ProjectError) as problem:
        version(raw)
    assert problem.value.code == "history_invalid_document" and problem.value.status == 422


@pytest.mark.parametrize("collision", ["same_document", "same_block", "local_block"])
def test_local_and_global_fixed_id_ambiguity_is_rejected(collision: str) -> None:
    with pytest.raises(ProjectError) as problem:
        if collision == "same_document":
            snapshot_from_versions([version(source()), version(source(blocks=[]), "docs/sample/b.md")])
        elif collision == "same_block":
            snapshot_from_versions([version(source()), version(source("doc_two"), "docs/sample/b.md")])
        else:
            version(source(blocks=[("blk_one", "A\n", ""), ("blk_one", "B\n", "")]))
    assert problem.value.code == "history_ambiguous_id" and problem.value.status == 409


def test_oversized_document_fails_before_parsing_or_truncation() -> None:
    with pytest.raises(ProjectError) as problem:
        version(b"x" * (256 * 1024 + 1))
    assert problem.value.code == "history_budget" and problem.value.status == 413
