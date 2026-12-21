"""Readable document file names (ADR 0126): the one naming rule, without a project."""

from __future__ import annotations

import unicodedata

import pytest
from gdp.document_names import (
    aligned_path,
    carries_issued_id,
    document_filename,
    document_path,
    has_current_name,
    is_document_path,
    is_new_document_path,
    same_folder,
    source_document_id,
)
from gdp.project_backup_archive import archive_path

DOC = "doc_4bac6011-0cba-4ac3-980e-684a07318355"


@pytest.mark.parametrize(("title", "label"), [
    ("전투 공식", "전투 공식"),
    ("왜 3:1인가?", "왜 3 1인가"),
    ('a/b\\c*d?e"f<g>h|i#j%k', "a b c d e f g h i j k"),
    ("  앞뒤   공백과\t탭 ", "앞뒤 공백과 탭"),
    ("..숨김.. ", "숨김"),
    ("줄\n바꿈\x00", "줄 바꿈"),
    ("", "제목 없음"),
    ("???", "제목 없음"),
    ("CON", "_CON"),
    ("nul.txt", "_nul.txt"),
    ("console", "console"),
])
def test_titles_become_portable_readable_names(title: str, label: str) -> None:
    name = document_filename(DOC, title)
    assert name == f"{label}--4bac6011.md"
    path = f"docs/combat/{name}"
    assert archive_path(path) == path and is_document_path(path)


def test_decomposed_and_composed_hangul_give_one_name() -> None:
    decomposed = unicodedata.normalize("NFD", "전투 공식")
    assert decomposed != "전투 공식"
    assert document_filename(DOC, decomposed) == document_filename(DOC, "전투 공식")


@pytest.mark.parametrize("title", ["가" * 200, "a" + "가" * 200, "👩‍👩‍👧‍👦" * 30, "끝 공백 " * 60, "." + "점." * 100])
def test_long_titles_are_cut_at_a_character_and_stay_portable(title: str) -> None:
    name = document_filename(DOC, title)
    label = name.removesuffix("--4bac6011.md")
    assert 0 < len(label.encode("utf-8")) <= 120 and "�" not in label
    assert label == label.strip(". ") and not label.endswith("‍")
    assert len(name.encode("utf-8")) < 255 and archive_path(f"docs/combat/{name}")


def test_a_taken_name_gets_a_longer_id_without_regard_to_case() -> None:
    first = document_filename(DOC, "Boss")
    second = document_filename(DOC, "Boss", [first.upper()])
    third = document_filename(DOC, "Boss", [first, second])
    assert (first, second) == ("Boss--4bac6011.md", "Boss--4bac6011-0cba.md")
    assert third == f"Boss--{DOC.removeprefix('doc_')}.md"
    # Only the same folder counts, and a longer but current name is not renamed back and forth.
    assert document_path("combat", DOC, "Boss", [f"docs/story/{first}"]) == f"docs/combat/{first}"
    assert aligned_path(f"docs/combat/{second}", DOC, "Boss", [f"docs/combat/{second}"]) == f"docs/combat/{second}"


def test_aligning_keeps_the_folder_and_goes_back_to_the_id_name() -> None:
    old = f"docs/story/{DOC}.md"
    new = aligned_path(old, DOC, "새 제목", [old])
    assert new == "docs/story/새 제목--4bac6011.md" and same_folder(old, new)
    assert has_current_name(new, DOC, "새 제목") and not has_current_name(new, DOC, "또 다른 제목")
    assert aligned_path(new, DOC, "새 제목", [new], "id") == old


def test_import_paths_accept_both_names_of_the_issued_id_only() -> None:
    for name in (f"{DOC}.md", "제목--4bac6011.md"):
        assert is_new_document_path(f"docs/story/{name}", "story", DOC, "제목")
        assert not is_new_document_path(f"docs/other/{name}", "story", DOC, "제목")
        assert carries_issued_id(f"docs/story/{name}", DOC)
    assert not is_new_document_path("docs/story/다른 제목--4bac6011.md", "story", DOC, "제목")
    assert not carries_issued_id("docs/story/제목--9cec8262.md", DOC)


def test_the_id_comes_from_the_content_never_from_the_name() -> None:
    source = f"---\nformat_version: 1\nid: {DOC}\ntitle: 제목\nmodule: story\nstatus: draft\nsummary: ''\n" \
             "tags: []\naliases: []\nrelated_ids: []\n---\n".encode()
    assert source_document_id(source) == DOC
    assert source_document_id(b"# no metadata\n") is None and source_document_id(b"\xff\xfe") is None
    assert source_document_id(None) is None
