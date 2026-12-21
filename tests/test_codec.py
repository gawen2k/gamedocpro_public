"""M0 byte-preservation evidence for T14/T15 and stale write rejection."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from gdp.codec import RevisionConflict, parse_document, replace_block, serialize_document

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
SOURCE = (EXAMPLES / "documents/reference.md").read_bytes()
HEADER = SOURCE[: SOURCE.index(b":::gd-block")].rstrip(b"\n") + b"\n"


def document(body: str) -> bytes:
    return HEADER + body.encode()


def test_no_op_preserves_every_byte_including_bom_crlf_spaces() -> None:
    source = b"\xef\xbb\xbf" + SOURCE.replace(b"\n", b"\r\n") + b"  \r\n"
    parsed = parse_document(source)
    assert serialize_document(parsed) == source
    assert parsed.to_bytes() == source
    assert parsed.digest == hashlib.sha256(source).hexdigest()
    assert parsed.metadata["id"] == "doc_example"
    assert not parsed.diagnostics
    block = next(block for block in parsed.blocks if block.id == "blk_overview")
    assert replace_block(source, "blk_overview", block.digest, block.body) == source


def test_one_block_change_preserves_all_surrounding_bytes() -> None:
    parsed = parse_document(SOURCE)
    block = next(block for block in parsed.blocks if block.id == "blk_overview")
    replacement = "## 검토 중\n한글 수정. 보스 예외와 체력 120은 유지합니다.\n"
    result = replace_block(SOURCE, "blk_overview", block.digest, replacement)
    assert result == SOURCE[: block.body_start] + replacement.encode() + SOURCE[block.body_end :]
    assert parse_document(result).blocks != parsed.blocks
    before = {block.id: block for block in parsed.blocks if block.id is not None}
    after = {block.id: block for block in parse_document(result).blocks if block.id is not None}
    for block_id in ("blk_reference", "blk_monsters", "blk_unknown"):
        assert after[block_id].digest == before[block_id].digest
        assert after[block_id].attrs == before[block_id].attrs
        assert after[block_id].body == before[block_id].body


def test_unicode_offsets_are_bytes_and_cover_directive_exactly() -> None:
    parsed = parse_document(SOURCE)
    media = next(block for block in parsed.blocks if block.id == "blk_reference")
    assert SOURCE[media.start : media.end].startswith(b":::gd-media")
    assert SOURCE[media.start : media.end].endswith(b":::\n")
    assert SOURCE[media.body_start : media.body_end].decode() == media.body
    assert media.attrs == {"asset": "asset_reference"}
    assert media.start > len(SOURCE[: media.start].decode())


def test_media_context_preserves_literal_html_math_and_whitespace_with_safe_replacement() -> None:
    body = '조건 120과  2칸. <script>window.bad = true</script> $literal$\n'
    source = document(':::gd-media{#blk_media asset="asset_reference"}\n' + body + ':::\n')
    parsed = parse_document(source)
    block = next(item for item in parsed.blocks if item.id == "blk_media")
    assert block.kind == "gd-media" and block.editable and block.body == body
    assert serialize_document(parsed) == source
    replaced = replace_block(source, block.id, block.digest, body.replace("120", "121"))
    assert replaced == source.replace(b"120", b"121")
    with pytest.raises(ValueError):
        replace_block(source, block.id, block.digest, "escaped\n:::\n# injected")


@pytest.mark.parametrize("fence", ["```", "~~~~"])
def test_fenced_directives_are_not_live_blocks(fence: str) -> None:
    source = document(
        f"{fence}markdown\n:::gd-block{{#blk_fake}}\n가짜\n:::\n{fence}\n\n:::gd-block{{#blk_real}}\n실제\n:::\n"
    )
    parsed = parse_document(source)
    assert [block.id for block in parsed.blocks if block.id] == ["blk_real"]
    assert serialize_document(parsed) == source


def test_code_fence_inside_block_can_contain_closing_directive() -> None:
    source = document(
        ":::gd-block{#blk_code}\n```md\n:::\n:::gd-block{#blk_fake}\n```\n본문\n:::\n"
    )
    parsed = parse_document(source)
    assert len(parsed.blocks) == 1
    assert parsed.blocks[0].id == "blk_code"
    assert parsed.blocks[0].editable
    assert "#blk_fake" in parsed.blocks[0].body


@pytest.mark.parametrize(
    "content",
    [
        ':::gd-block{#blk_raw mystery="preserve"}\n본문\n:::\n',
        ':::gd-block{#blk_raw}\n<div onclick="bad()">보존</div>\n:::\n',
        ":::future{#blk_raw}\n보존\n:::\n",
        ":::unknown\n:::gd-block{#blk_hidden}\n숨겨짐\n:::\n:::\n",
        ":::gd-block{#blk_raw}\n[^note]: 각주\n:::\n",
        ':::gd-block{#blk_raw}\n{{gd-value settings="settings_a" path="/x"}}\n:::\n',
        ':::gd-block{#blk_raw}\n:::gd-media{#blk_nested asset="asset_x"}\n설명\n:::\n:::\n',
        ":::gd-block{#blk_raw}\n끝나지 않은 블록\n",
        ':::gd-media{#blk_raw asset="../../secret"}\n설명\n:::\n',
        ':::gd-media{#blk_raw asset="asset_a" asset="asset_b"}\n설명\n:::\n',
        ':::gd-sheet{#blk_raw sheet="sheet_a"}\n비어 있지 않은 본문\n:::\n',
    ],
)
def test_unknown_syntax_is_opaque_and_preserved(content: str) -> None:
    source = document(content)
    parsed = parse_document(source)
    assert serialize_document(parsed) == source
    assert all(not block.editable and block.kind == "unsupported/raw" for block in parsed.blocks)


def test_plain_markdown_is_explicitly_raw_in_m0() -> None:
    parsed = parse_document(document("## 식별자 없는 제목\n보존용 원문입니다.\n"))
    assert len(parsed.blocks) == 1
    assert not parsed.blocks[0].editable
    assert parsed.blocks[0].kind == "unsupported/raw"


def test_unknown_block_cannot_be_changed() -> None:
    block = next(block for block in parse_document(SOURCE).blocks if block.id == "blk_unknown")
    with pytest.raises(ValueError, match="read-only"):
        replace_block(SOURCE, "blk_unknown", block.digest, "삭제하면 안 됩니다.")


def test_stale_target_is_rejected_but_other_block_change_does_not_conflict() -> None:
    parsed = parse_document(SOURCE)
    overview = next(block for block in parsed.blocks if block.id == "blk_overview")
    media = next(block for block in parsed.blocks if block.id == "blk_reference")
    changed = replace_block(SOURCE, "blk_overview", overview.digest, "새 문장\n")
    with pytest.raises(RevisionConflict):
        replace_block(changed, "blk_overview", overview.digest, "오래된 변경\n")
    final = replace_block(changed, "blk_reference", media.digest, "새 설명\n")
    assert "새 문장" in final.decode() and "새 설명" in final.decode()


@pytest.mark.parametrize(
    "body", ["본문\n:::\n다른 블록", "<script>alert(1)</script>", "```\n닫히지 않음"]
)
def test_replacement_cannot_escape_container_or_add_unsupported_syntax(body: str) -> None:
    block = next(block for block in parse_document(SOURCE).blocks if block.id == "blk_overview")
    with pytest.raises(ValueError, match="unsupported"):
        replace_block(SOURCE, "blk_overview", block.digest, body)


def test_missing_final_newline_uses_original_delimiter_style() -> None:
    source = document(":::gd-block{#blk_crlf}\r\n본문\r\n:::\r\n")
    block = parse_document(source).blocks[0]
    result = replace_block(source, "blk_crlf", block.digest, "수정")
    assert result.endswith("수정\r\n:::\r\n".encode())


def test_duplicate_ids_disable_editing_for_whole_document() -> None:
    source = document(":::gd-block{#blk_same}\n첫째\n:::\n:::gd-block{#blk_same}\n둘째\n:::\n")
    parsed = parse_document(source)
    assert parsed.diagnostics
    assert all(not block.editable for block in parsed.blocks)
    with pytest.raises(ValueError, match="uniquely"):
        replace_block(source, "blk_same", parsed.blocks[0].digest, "변경")


@pytest.mark.parametrize(
    "source",
    [
        b":::gd-block{#blk_missing}\nbody\n:::\n",
        SOURCE.replace(b"status: draft", b"status: unknown"),
        SOURCE.replace(b"status: draft", b"status: draft\nstatus: approved"),
        SOURCE.replace(b"status: draft", b"status: !!python/object:bad {}"),
    ],
)
def test_invalid_metadata_retains_raw_source_and_disables_edits(source: bytes) -> None:
    parsed = parse_document(source)
    assert parsed.diagnostics
    assert parsed.to_bytes() == source
    assert all(not block.editable for block in parsed.blocks)


@pytest.mark.parametrize(
    "body",
    [
        "![설명](asset.png)\n",
        "| 이름 | 체력 |\n| --- | --- |\n| 고블린 | 120 |\n",
        "이름 | 체력\n--- | ---\n고블린 | 120\n",
        "[자료][reference]\n\n[reference]: https://example.com\n",
        "[자료][]\n",
        "[shortcut]\n",
        "- [ ] 미정 항목\n",
        "1. [x] 완료 항목\n",
        "    indented code\n",
        "\tindented code\n",
        "수식 $x^2$\n",
        "$$\nx + y\n$$\n",
        r"수식 \(x+y\)" + "\n",
        "<https://example.com>\n",
        "<person@example.com>\n",
        "제목 {: .custom-class}\n",
    ],
)
def test_editor_unsupported_markdown_is_read_only_without_losing_bytes(body: str) -> None:
    source = document(":::gd-block{#blk_editor_raw}\n" + body + ":::\n")
    parsed = parse_document(source)
    block = next(block for block in parsed.blocks if block.id == "blk_editor_raw")
    assert block.kind == "unsupported/raw"
    assert not block.editable
    assert parsed.to_bytes() == source
    assert block.body == body
    with pytest.raises(ValueError, match="read-only"):
        replace_block(source, block.id or "", block.digest, "본문을 단순화하면 안 됩니다.\n")


@pytest.mark.parametrize(
    "body",
    [
        "## 제목\n한글 **강조**와 *기울임*, `MON_001` 코드.\n",
        "- 일반 몬스터\n- 보스는 예외\n",
        "1. 먼저 읽기\n2. 다음 행동\n",
        "[공식 사이트](https://example.com)\n",
        "> 인용 문단\n",
        "```markdown\n![image](a.png)\n| 표 |\n- [ ] task\n$x$\n```\n",
    ],
)
def test_editor_supported_subset_remains_editable(body: str) -> None:
    source = document(":::gd-block{#blk_safe}\n" + body + ":::\n")
    block = next(block for block in parse_document(source).blocks if block.id == "blk_safe")
    assert block.editable
    assert replace_block(source, "blk_safe", block.digest, block.body) == source


@pytest.mark.parametrize(
    "body",
    [
        "| 이름 | 체력 |\n| --- | ---: |\n| 고블린 | 120 |\n",
        "이름 | 체력\n:--- | ---:\n고블린 | 120\n",
        "표 앞의 조건.\n\n| 이름 | 체력 |\n| :---: | --- |\n| 고블린 | 120 |\n\n보스는 예외.\n",
        "| 이름 | 설명 |\n| --- | --- |\n| A\\|B | [규칙](https://example.test) |\n",
        "| 이름 |\n| --- |\n| 고블린 |\n",
    ],
)
def test_workspace_table_mode_recognizes_only_explicit_tables_without_changing_m0(body: str) -> None:
    source = document(":::gd-block{#blk_table}\n" + body + ":::\n")
    default = next(block for block in parse_document(source).blocks if block.id == "blk_table")
    assert default.kind == "unsupported/raw" and not default.editable
    parsed = parse_document(source, allow_tables=True)
    table = next(block for block in parsed.blocks if block.id == "blk_table")
    assert table.kind == "gd-block" and table.editable
    assert table.body == body
    assert parsed.to_bytes() == source
    assert replace_block(source, "blk_table", table.digest, body, allow_tables=True) == source


def test_workspace_table_change_preserves_bom_crlf_other_block_and_escaped_pipes() -> None:
    source = b"\xef\xbb\xbf" + document(
        ":::gd-block{#blk_table}\n| 이름 | 체력 |\n| --- | --- |\n| A\\|B | 120 |\n:::\n"
        ":::gd-block{#blk_other}\n보스는 예외.  두 칸 유지.\n:::\n"
    ).replace(b"\n", b"\r\n")
    parsed = parse_document(source, allow_tables=True)
    table = next(block for block in parsed.blocks if block.id == "blk_table")
    replacement = table.body.replace("120", "121")
    changed = replace_block(source, table.id or "", table.digest, replacement, allow_tables=True)
    assert changed == source[: table.body_start] + replacement.encode() + source[table.body_end :]
    other = next(block for block in parsed.blocks if block.id == "blk_other")
    reparsed = parse_document(changed, allow_tables=True)
    assert next(block for block in reparsed.blocks if block.id == "blk_other").digest == other.digest
    assert "A\\|B" in next(block for block in reparsed.blocks if block.id == "blk_table").body
    with pytest.raises(RevisionConflict):
        replace_block(changed, table.id or "", table.digest, replacement, allow_tables=True)


@pytest.mark.parametrize(
    "body",
    [
        "일반 문장의 a | b 표현\n",
        "| 이름 | 체력 |\n| --- | --- |\n| A | 120 | extra |\n",
        "| 이름 | 체력 |\n| -- | --- |\n| A | 120 |\n",
        "| 이름 | 체력 |\n| --- | --- |\n| A\\\\|B | 120 |\n",
        "| 이름 | 체력 |\n| --- | --- |\n| <img src=x onerror=alert(1)> | 120 |\n",
        "| 이름 | 체력 |\n| --- | --- |\n| ![그림](asset.png) | 120 |\n",
        "| 이름 | 체력 |\n| --- | --- |\n| $x$ | 120 |\n",
        "| 이름 | 체력 |\n| --- | --- |\n| [shortcut] | 120 |\n",
        "| 이름 | 체력 |\n| --- | --- |\n| [^footnote] | 120 |\n",
        "| 이름 | 체력 |\n| --- | --- |\n| A | 120 |\n- [ ] 미정 항목\n",
        "| 이름 | 체력 |\n| --- | --- |\n| A | 120 |\n{{gd-value settings=\"settings_a\"}}\n",
    ],
)
def test_workspace_table_mode_keeps_invalid_tables_and_unsafe_markdown_raw(body: str) -> None:
    source = document(":::gd-block{#blk_table}\n" + body + ":::\n")
    parsed = parse_document(source, allow_tables=True)
    table = next(block for block in parsed.blocks if block.id == "blk_table")
    assert table.kind == "unsupported/raw" and not table.editable
    assert parsed.to_bytes() == source and table.body == body
    original = document(":::gd-block{#blk_table}\n| 이름 | 체력 |\n| --- | --- |\n| A | 120 |\n:::\n")
    block = next(block for block in parse_document(original, allow_tables=True).blocks if block.id)
    with pytest.raises(ValueError, match="unsupported"):
        replace_block(original, "blk_table", block.digest, body, allow_tables=True)


@pytest.mark.parametrize(
    "body",
    [
        "인라인 코드 `<script>alert(1)</script>` 와 `<HP>` 표기.\n",
        "코드 기호 `a | b`, `arr[0]`, `$gold`, `{#blk}` 는 그대로 보존한다.\n",
        "조건: HP<MaxHP 일 때 발동하며 a<b 규칙을 유지한다.\n",
        "- 상위 항목\n    - 4칸 중첩 항목\n",
        "- 1단계\n  - 2단계\n    - 3단계\n      - 4단계\n",
        "1. 첫째\n    - 혼합 중첩 항목\n    1. 중첩 번호 항목\n",
        "## 말투 적응 시스템\n**말투 적응 시스템** 설명\n- 항목 1\n    - 하위 항목\n\n| 구분 | 설명 |\n| --- | --- |\n| **보스** | `<HP>` 유지 |\n",
    ],
)
def test_inline_code_comparisons_and_nested_lists_remain_editable(body: str) -> None:
    source = document(":::gd-block{#blk_rich}\n" + body + ":::\n")
    parsed = parse_document(source, allow_tables=True)
    block = next(item for item in parsed.blocks if item.id == "blk_rich")
    assert block.kind == "gd-block" and block.editable and block.body == body
    assert parsed.to_bytes() == source
    assert replace_block(source, "blk_rich", block.digest, body, allow_tables=True) == source


@pytest.mark.parametrize(
    "body",
    [
        "<div\n  onclick=\"alert(1)\">multiline</div>\n",
        "<!-- hidden comment -->\n",
        "- 상위 항목\n\n    indented code after list\n",
    ],
)
def test_multiline_html_comments_and_indented_code_after_list_stay_raw(body: str) -> None:
    source = document(":::gd-block{#blk_unsafe}\n" + body + ":::\n")
    parsed = parse_document(source, allow_tables=True)
    block = next(item for item in parsed.blocks if item.id == "blk_unsafe")
    assert block.kind == "unsupported/raw" and not block.editable and block.body == body


def test_markdown_headings_match_the_shared_viewer_fixture() -> None:
    """The outline scanner (gdp.markdown_outline) and the web block viewer (apps/web/src/markdownHeadings.test.ts) share one fixture."""
    import json
    from pathlib import Path

    from gdp.markdown_outline import markdown_headings

    fixture = json.loads((Path(__file__).parent / "fixtures/markdown-headings.json").read_text(encoding="utf-8"))
    assert len(fixture["cases"]) >= 20
    for case in fixture["cases"]:
        found = [[item.level, item.text, item.line] for item in markdown_headings(case["body"].encode())]
        assert found == case["headings"], case["name"]
    crlf = markdown_headings(b"# A\r\n\r\nB\r\n---\r\n")
    assert [(item.level, item.text, item.line) for item in crlf] == [(1, "A", 1), (2, "B", 3)]
