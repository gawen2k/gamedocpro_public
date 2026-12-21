"""Tests for ADR 0125: MCP document uploads, auto-splitting, sections, short links, strict/dry_run, batch create and aliases."""

from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import urlsplit

import pytest
from gdp.codec import parse_document
from gdp.markdown_split import split_markdown_by_heading
from test_planning_local import issue, local_api, rpc, tool  # noqa: F401
from test_workspace_api import WorkspaceAPI

pytestmark = pytest.mark.integration


def call(api: WorkspaceAPI, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    response = rpc(api, token, "tools/call", name=name, arguments={"project_id": api.project_id, **arguments})
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()["result"]
    return result


def ok(api: WorkspaceAPI, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    reply = call(api, token, name, **arguments)
    assert not reply["isError"], reply
    content: dict[str, Any] = reply["structuredContent"]
    return content


def err(api: WorkspaceAPI, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    reply = call(api, token, name, **arguments)
    assert reply["isError"], reply
    error: dict[str, Any] = reply["structuredContent"]["error"]
    return error


# --- 3. Auto-splitting unit & MCP tests -------------------------------------------------------


def test_split_markdown_by_heading_ignores_fences_quotes_and_lists() -> None:
    md = (
        "# 문서 제목\n\n"
        "서문 본문입니다.\n\n"
        "```markdown\n"
        "## 코드 블록 안 제목\n"
        "```\n\n"
        "> ## 인용문 안 제목\n\n"
        "- ## 목록 안 제목\n\n"
        "## 첫 번째 장\n\n"
        "첫 번째 장 본문.\n\n"
        "### 하위 절\n\n"
        "하위 절 본문.\n\n"
        "## 두 번째 장\n\n"
        "두 번째 장 본문.\n"
    )
    chunks = split_markdown_by_heading(md, max_level=2)
    assert len(chunks) == 3
    assert "## 코드 블록 안 제목" in chunks[0]
    assert chunks[1].startswith("## 첫 번째 장") and "### 하위 절" in chunks[1]
    assert chunks[2].startswith("## 두 번째 장")

    single = split_markdown_by_heading(md, max_level=None)
    assert len(single) == 1


def test_create_document_markdown_auto_split_dry_run_and_strict_false(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    technical_md = (
        "# 그래픽 툴 가이드\n\n"
        "사용법: `tool` <ID> 옵션 [x, z] 및 [--verbose] 플래그.\n\n"
        "## 체크리스트\n\n"
        "- [ ] 셰이더 컴파일 확인\n"
        "- [x] 메시 검증 완료\n"
        "각주 예시[^1]와 금액 $10.\n\n"
        "## 참고\n\n"
        "일반 문단입니다.\n"
    )

    # dry_run with strict=True lists all violations without saving or consuming request_key.
    dry = ok(
        api, token, "create_document",
        request_key="adr0125-dry-strict-01",
        title="그래픽 툴 가이드",
        module="graphic_tech",
        markdown=technical_md,
        split_heading_level=2,
        strict=True,
        dry_run=True,
    )
    assert dry["saved"] is False and dry["dry_run"] is True and dry["valid"] is False
    assert dry["block_count"] == 3
    assert len(dry["issues"]) >= 3
    assert {item["rule"] for item in dry["issues"]} >= {"html", "task_list", "unsupported_markdown"}

    # strict=True real save fails with details.issues.
    rejected = err(
        api, token, "create_document",
        request_key="adr0125-dry-strict-01",
        title="그래픽 툴 가이드",
        module="graphic_tech",
        markdown=technical_md,
        split_heading_level=2,
        strict=True,
    )
    assert rejected["code"] == "invalid_block_body"
    assert len(rejected["details"]["issues"]) >= 1

    # strict=False saves ordinary Markdown verbatim; clean blocks stay plain gd-block.
    created = ok(
        api, token, "create_document",
        request_key="adr0125-dry-strict-01",
        title="그래픽 툴 가이드",
        module="graphic_tech",
        aliases=["kb-tools", "graphic-guide"],
        markdown=technical_md,
        split_heading_level=2,
        strict=False,
    )
    assert created["saved"] is True and created["committed"] is False
    assert len(created["blocks"]) == 3
    doc_id = created["document_id"]
    source = str(ok(api, token, "read_source", targets=[{"resource_id": doc_id}])["sources"][0]["text"])
    assert "<ID>" in source and "[x, z]" in source and "[--verbose]" in source and "- [ ] 셰이더" in source
    parsed = parse_document(source.encode("utf-8"), allow_tables=True)
    assert not parsed.diagnostics
    assert all(block.kind == "gd-block" and block.editable for block in parsed.blocks if block.id)
    # Block 2 ("## 참고") has no non-strict syntax so it has no mode="loose" attribute.
    identified = [block for block in parsed.blocks if block.id]
    assert identified[0].attrs == {"mode": "loose"}
    assert identified[1].attrs == {"mode": "loose"}
    assert identified[2].attrs == {}

    # strict=False still refuses container-breaking directives and unclosed code fences.
    bad_dir = err(
        api, token, "create_document",
        request_key="adr0125-bad-dir-0001",
        title="위험 지시문",
        blocks=["본문\n:::\n탈출"],
        strict=False,
    )
    assert bad_dir["code"] == "invalid_block_body" and bad_dir["details"]["rule"] == "directive"

    bad_fence = err(
        api, token, "create_document",
        request_key="adr0125-bad-fence-01",
        title="미닫힘 펜스",
        blocks=["```python\nprint(1)\n"],
        strict=False,
    )
    assert bad_fence["code"] == "invalid_block_body" and bad_fence["details"]["rule"] == "unclosed_code_fence"


# --- 4 & 7. Sections (read_section, replace_section, append_to_section) + Aliases -------------


def test_sections_and_aliases_end_to_end(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    md = (
        "# 얼굴 리깅 규격\n\n"
        "전체 개요입니다.\n\n"
        "## 설치\n\n"
        "설치 공통 안내.\n\n"
        "### Linux\n\n"
        "Linux 설치 단계.\n\n"
        "### Windows\n\n"
        "Windows 설치 단계.\n\n"
        "## 문제 해결\n\n"
        "### Linux\n\n"
        "Linux 오류 대응.\n"
    )
    created = ok(
        api, token, "create_document",
        request_key="adr0125-sec-create-01",
        title="얼굴 리깅 규격",
        module="graphic_tech",
        aliases=["face-spec"],
        markdown=md,
        split_heading_level=2,
    )
    doc_id = created["document_id"]

    # Aliases exposed in open_project, get_project_structure, get_document_outline.
    opened = ok(api, token, "open_project", module="graphic_tech")
    doc_entry = next(item for item in opened["resources"] if item["id"] == doc_id)
    assert doc_entry["aliases"] == ["face-spec"]

    structure = ok(api, token, "get_project_structure", module="graphic_tech")
    struct_entry = next(item for item in structure["resources"] if item["id"] == doc_id)
    assert struct_entry["aliases"] == ["face-spec"]

    outline = ok(api, token, "get_document_outline", document_aliases=["face-spec"])
    assert len(outline["documents"]) == 1
    assert outline["documents"][0]["document_id"] == doc_id
    assert outline["documents"][0]["aliases"] == ["face-spec"]

    # read_source works with document_alias.
    read_via_alias = ok(api, token, "read_source", targets=[{"document_alias": "face-spec"}])
    assert read_via_alias["sources"][0]["reference"]["resource_id"] == doc_id

    # read_section via alias with subsections & submit_result verification.
    sec = ok(api, token, "read_section", document_alias="face-spec", heading="설치")
    assert sec["document_id"] == doc_id
    assert sec["section"]["level"] == 2
    assert sec["section"]["path"] == "얼굴 리깅 규격 > 설치"
    assert "Linux 설치 단계." in sec["section"]["text"]
    assert "Windows 설치 단계." in sec["section"]["text"]
    assert "Linux 오류 대응." not in sec["section"]["text"]
    verified = ok(
        api, token, "submit_result",
        context_id=sec["context_id"],
        expected_context_digest=sec["context_digest"],
        result={"type": "answer", "text": "Linux와 Windows 설치 단계가 있습니다.", "evidence_source_ids": [1]},
    )
    assert verified["scope"] == "verified"

    # Ambiguous heading ("Linux" appears twice) returns 409 with path candidates; path resolves uniquely.
    ambiguous = err(api, token, "read_section", document_alias="face-spec", heading="Linux")
    assert ambiguous["code"] == "ambiguous_heading" and ambiguous["status"] == 409
    assert len(ambiguous["details"]["matches"]) == 2

    linux_trouble = ok(api, token, "read_section", document_alias="face-spec", heading="문제 해결 > Linux")
    assert "Linux 오류 대응." in linux_trouble["section"]["text"]
    assert "Linux 설치 단계." not in linux_trouble["section"]["text"]

    # Missing heading returns 404 with available headings.
    missing = err(api, token, "read_section", document_alias="face-spec", heading="없는 장")
    assert missing["code"] == "section_missing" and missing["status"] == 404
    assert any(item["text"] == "설치" for item in missing["details"]["headings"])

    # replace_section preserves start block ID and heading when body omits heading.
    start_blk = sec["section"]["start_block_id"]
    replaced = ok(
        api, token, "replace_section",
        request_key="adr0125-sec-replace-1",
        document_alias="face-spec",
        heading="설치",
        expected_digest=sec["document_digest"],
        body="간소화된 통합 설치 안내입니다.",
        preserve_heading=True,
    )
    assert replaced["saved"] is True
    assert replaced["replaced_block_ids"] == [start_blk]
    after_replace = ok(api, token, "read_section", document_alias="face-spec", heading="설치")
    assert "## 설치" in after_replace["section"]["text"]
    assert "간소화된 통합 설치 안내입니다." in after_replace["section"]["text"]
    assert "Windows 설치 단계." not in after_replace["section"]["text"]

    # append_to_section adds a new block at end of section without modifying existing block.
    appended = ok(
        api, token, "append_to_section",
        request_key="adr0125-sec-append-01",
        document_alias="face-spec",
        heading="설치",
        expected_digest=replaced["digest"],
        body="### macOS\n\nmacOS 추가 안내입니다.",
        as_new_block=True,
    )
    assert appended["saved"] is True and len(appended["inserted_block_ids"]) == 1
    after_append = ok(api, token, "read_section", document_alias="face-spec", heading="설치")
    assert "macOS 추가 안내입니다." in after_append["section"]["text"]
    assert len(after_append["section"]["block_ids"]) == 2

    # update_metadata can update aliases; duplicate aliases across documents trigger ambiguous_alias.
    updated = ok(
        api, token, "edit_document",
        request_key="adr0125-alias-update1",
        document_id=doc_id,
        expected_digest=appended["digest"],
        operations=[{"op": "update_metadata", "aliases": ["face-spec", "rigging"]}],
    )
    assert updated["metadata_updated"] is True
    second = ok(
        api, token, "create_document",
        request_key="adr0125-alias-dup-001",
        title="중복 별칭 테스트",
        aliases=["rigging"],
        blocks=["본문"],
    )
    assert second["saved"] is True
    dup_err = err(api, token, "read_section", document_alias="rigging", heading="설치")
    assert dup_err["code"] == "ambiguous_alias" and dup_err["status"] == 409


# --- 1. File upload (start_document_upload -> PUT -> complete_document_upload) ----------------


def test_document_upload_create_and_replace_large_markdown(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]
    # Build a ~110 KB technical Markdown file (larger than the 100 KB user scenario).
    sections = ["# 대형 스킬 문서\n\n개요 <ID> [x, z]\n"]
    for idx in range(1, 26):
        sections.append(f"## 장 {idx}\n\n" + (f"- 항목 {idx} 설정 값 [--flag] 테스트 문자열입니다.\n" * 70))
    raw_bytes = "\n".join(sections).encode("utf-8")
    assert len(raw_bytes) > 100_000
    sha = hashlib.sha256(raw_bytes).hexdigest()

    started = ok(
        api, token, "start_document_upload",
        request_key="adr0125-docup-start-1",
        filename="large-skill.md",
        size_bytes=len(raw_bytes),
        sha256=sha,
    )
    upload_id = started["upload_id"]
    ticket = started["upload"]
    assert ticket["method"] == "PUT"
    parsed_url = urlsplit(ticket["url"])
    put_path = parsed_url.path + ("?" + parsed_url.query if parsed_url.query else "")

    # Browser Origin is refused.
    origin_refused = api.client.put(
        put_path,
        content=raw_bytes,
        headers={**ticket["headers"], "Origin": "http://127.0.0.1:5173"},
    )
    assert origin_refused.status_code == 403

    # Actual PUT streams the 110 KB file directly.
    uploaded = api.client.put(put_path, content=raw_bytes, headers=ticket["headers"])
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["state"] == "uploaded"

    # Reusing the one-time ticket is refused.
    reused = api.client.put(put_path, content=raw_bytes, headers=ticket["headers"])
    assert reused.status_code == 409

    # dry_run reports strict issues without consuming the upload.
    dry = ok(
        api, token, "complete_document_upload",
        request_key="adr0125-docup-dry-001",
        upload_id=upload_id,
        mode="create",
        dry_run=True,
        title="대형 스킬 문서",
        split_heading_level=2,
        strict=True,
    )
    assert dry["saved"] is False and dry["valid"] is False and dry["block_count"] == 26

    # Complete with strict=False creates 26 blocks in one save.
    created = ok(
        api, token, "complete_document_upload",
        request_key="adr0125-docup-comp-01",
        upload_id=upload_id,
        mode="create",
        title="대형 스킬 문서",
        module="graphic_tech",
        aliases=["large-skill"],
        split_heading_level=2,
        strict=False,
    )
    assert created["saved"] is True and created["committed"] is False
    assert created["block_count"] == 26
    doc_id = created["document_id"]
    first_block_id = created["blocks"][0]["block_id"]

    # Idempotent replay returns same result.
    replayed = ok(
        api, token, "complete_document_upload",
        request_key="adr0125-docup-comp-01",
        upload_id=upload_id,
        mode="create",
        title="대형 스킬 문서",
        module="graphic_tech",
        aliases=["large-skill"],
        split_heading_level=2,
        strict=False,
    )
    assert replayed["replayed"] is True and replayed["document_id"] == doc_id

    # Replace existing document via alias with a new uploaded file; preserves first block ID.
    replacement_bytes = "# 갱신된 스킬\n\n새 개요.\n\n## 장 A\n\n새 본문.\n".encode()
    started2 = ok(
        api, token, "start_document_upload",
        request_key="adr0125-docup-start-2",
        filename="updated-skill.md",
        size_bytes=len(replacement_bytes),
        sha256=hashlib.sha256(replacement_bytes).hexdigest(),
    )
    parsed_url2 = urlsplit(started2["upload"]["url"])
    put_path2 = parsed_url2.path + ("?" + parsed_url2.query if parsed_url2.query else "")
    assert api.client.put(put_path2, content=replacement_bytes, headers=started2["upload"]["headers"]).status_code == 200

    replaced = ok(
        api, token, "complete_document_upload",
        request_key="adr0125-docup-comp-02",
        upload_id=started2["upload_id"],
        mode="replace",
        document_alias="large-skill",
        expected_digest=created["digest"],
        title="갱신된 스킬",
        split_heading_level=2,
    )
    assert replaced["saved"] is True and replaced["document_id"] == doc_id
    assert replaced["block_count"] == 2
    assert replaced["blocks"][0]["block_id"] == first_block_id


# --- 5 & 6. Short links (doc:<id>) & Batch document creation (create_documents) ---------------


def test_create_documents_batch_and_short_doc_links(local_api: WorkspaceAPI) -> None:  # noqa: F811
    api = local_api
    token = issue(api, "write")["token"]

    # Atomic failure: if doc 1 is invalid, doc 0 is NOT saved either.
    failed = err(
        api, token, "create_documents",
        request_key="adr0125-batch-fail-01",
        documents=[
            {"title": "정상 문서", "blocks": ["안전한 본문"]},
            {"title": "오류 문서", "blocks": ["<script>bad</script>"], "strict": True},
        ],
    )
    assert failed["code"] == "invalid_block_body"
    assert failed["details"]["document_index"] == 1
    assert "정상 문서" not in {item["title"] for item in ok(api, token, "open_project")["resources"]}

    # dry_run reports per-document validity.
    dry = ok(
        api, token, "create_documents",
        request_key="adr0125-batch-dry-001",
        dry_run=True,
        documents=[
            {"title": "배치 A", "markdown": "# A\n\n## A-1\n\n본문", "split_heading_level": 2},
            {"title": "배치 B", "blocks": ["<ID> [x, z]"], "strict": False},
        ],
    )
    assert dry["dry_run"] is True and dry["saved"] is False and dry["valid"] is True
    assert dry["documents"][0]["block_count"] == 2

    # Actual atomic batch creation.
    created = ok(
        api, token, "create_documents",
        request_key="adr0125-batch-ok-0001",
        documents=[
            {"title": "배치 A", "module": "graphic_tech", "aliases": ["batch-a"],
             "markdown": "# A\n\n## A-1\n\n본문", "split_heading_level": 2},
            {"title": "배치 B", "module": "graphic_tech", "aliases": ["batch-b"],
             "blocks": ["<ID> [x, z]"], "strict": False},
        ],
    )
    assert created["saved"] is True and len(created["documents"]) == 2
    doc_a = created["documents"][0]["document_id"]
    doc_b = created["documents"][1]["document_id"]
    blk_a = created["documents"][0]["blocks"][0]["block_id"]

    # Replay returns identical IDs and replayed=True.
    replayed = ok(
        api, token, "create_documents",
        request_key="adr0125-batch-ok-0001",
        documents=[
            {"title": "배치 A", "module": "graphic_tech", "aliases": ["batch-a"],
             "markdown": "# A\n\n## A-1\n\n본문", "split_heading_level": 2},
            {"title": "배치 B", "module": "graphic_tech", "aliases": ["batch-b"],
             "blocks": ["<ID> [x, z]"], "strict": False},
        ],
    )
    assert replayed["replayed"] is True
    assert [item["document_id"] for item in replayed["documents"]] == [doc_a, doc_b]

    # Short doc:<id> and gd://doc/<id> links are tracked in get_project_structure and find_references.
    index_doc = ok(
        api, token, "create_document",
        request_key="adr0125-short-link-01",
        title="목차 문서",
        module="graphic_tech",
        blocks=[f"- [배치 A](doc:{doc_a}#{blk_a})\n- [배치 B](gd://doc/{doc_b})"],
    )
    index_id = index_doc["document_id"]
    structure = ok(api, token, "get_project_structure", module="graphic_tech", relation_kinds=["link"])
    link_pairs = {(rel["source_id"], rel["target_id"]) for rel in structure["relations"] if rel["kind"] == "link"}
    assert (index_id, doc_a) in link_pairs
    assert (index_id, doc_b) in link_pairs

    refs = ok(
        api, token, "find_references",
        target={"target_kind": "block", "resource_id": doc_a, "block_id": blk_a},
        direction="incoming",
    )
    assert refs["total_count"] == 1 and refs["items"][0]["source"]["resource_id"] == index_id
