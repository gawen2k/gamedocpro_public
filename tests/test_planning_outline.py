"""Outline, search and wider reads for the planning tools (docs/planning-mcp-improvements.md, phase 1).

``get_document_outline`` and ``search_project`` are read tools: nothing is stored, and pages are bounded by the
result size with a cursor. ``read_source`` reads up to 32 targets. Real local app and Git.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from gdp.planning import MAX_SOURCE_TARGETS, MCP_RESULT_CHARS
from planning_fixture import PlanningEnv, planning_env
from test_workspace_api import ORIGIN
from test_planning_read import call, snapshot

pytestmark = pytest.mark.integration

HEADER = """---
format_version: 1
id: {id}
title: {title}
module: {module}
status: {status}
summary: ''
tags: []
aliases: []
related_ids: []
---
"""


def write(env: PlanningEnv, document_id: str, blocks: list[tuple[str, str]], *, title: str = "NPC 파라미터",
          module: str = "exploration", status: str = "draft", tail: str = "") -> None:
    body = "".join(f"\n:::gd-block{{#{block_id}}}\n{text}\n:::\n" for block_id, text in blocks)
    folder = env.repo / "docs" / module
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{document_id}.md").write_text(
        HEADER.format(id=document_id, title=title, module=module, status=status) + body + tail)


def error(env: PlanningEnv, name: str, arguments: dict[str, object]) -> dict[str, object]:
    result = env.rpc("tools/call", name=name, arguments=arguments)
    assert result["isError"] is True
    structured = result["structuredContent"]
    assert isinstance(structured, dict)
    failure = structured["error"]
    assert isinstance(failure, dict)
    return failure


NPC_BLOCKS = [
    ("blk_npc_title", "## 6. NPC 파라미터 전체 설계\n\n파라미터 개요 문단."),
    ("blk_npc_identity", "```markdown\n# 코드 안의 예시 제목\n```\n\n### 6-1. 정체성\n\n이름과 나이.\n\n### 6-2. MBTI / 성격"),
    ("blk_npc_plain", "제목이 없는 문단입니다. 개발 Phase 3에서 다룹니다."),
    ("blk_npc_setext", "말투 적응 시스템\n---\n\n> ## 인용 안의 제목"),
]


def test_outline_lists_headings_by_block_and_matches_read_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        write(env, "doc_npc", NPC_BLOCKS)
        tools = {tool["name"]: tool for tool in env.rpc("tools/list")["tools"]}  # type: ignore[union-attr]
        listed = tools["get_document_outline"]
        assert listed["annotations"] == {"title": "문서 제목 구조", "readOnlyHint": True, "destructiveHint": False,
                                         "openWorldHint": False}
        assert "저장하지 않습니다" in listed["description"] and "read_source" in listed["description"]
        assert listed["inputSchema"]["additionalProperties"] is False

        env.api.get("resources?kind=doc&limit=1&offset=0")  # The web has already read this project once.
        before = snapshot(tmp_path / "state"), snapshot(tmp_path / "projects")
        request = {"project_id": env.project, "document_ids": ["doc_npc"]}
        outline, size = call(env, "get_document_outline", request)
        assert size <= MCP_RESULT_CHARS
        assert set(outline) == {"project_id", "generation", "documents", "next_cursor", "coverage"}
        assert outline["next_cursor"] is None
        assert outline["coverage"] == {"partial": False, "total_documents": 1, "returned_documents": 1, "start": 0,
                                       "truncated_documents": 0}
        [document] = outline["documents"]  # type: ignore[misc]
        assert document["title"] == "NPC 파라미터" and document["module"] == "exploration"
        assert document["block_count"] == 4 and document["outline_state"] == "complete"
        assert [(item["level"], item["text"], item["block_id"], item["line"]) for item in document["headings"]] == [
            (2, "6. NPC 파라미터 전체 설계", "blk_npc_title", 1),
            (3, "6-1. 정체성", "blk_npc_identity", 5),
            (3, "6-2. MBTI / 성격", "blk_npc_identity", 9),
            (2, "말투 적응 시스템", "blk_npc_setext", 1),
        ]
        # Only blocks with a heading by default; the plain paragraph block is left out.
        assert [item["block_id"] for item in document["blocks"]] == ["blk_npc_title", "blk_npc_identity", "blk_npc_setext"]
        assert set(document["blocks"][0]) == {"block_id", "kind", "digest", "chars"}

        read, _ = call(env, "read_source", {"project_id": env.project, "targets": [
            {"resource_id": "doc_npc"}, {"resource_id": "doc_npc", "block_id": "blk_npc_identity"}]})
        whole, block = read["sources"]  # type: ignore[misc]
        assert whole["reference"]["digest"] == document["digest"]
        assert block["reference"]["digest"] == document["blocks"][1]["digest"]

        every, _ = call(env, "get_document_outline", {**request, "include_blocks": True})
        assert [item["block_id"] for item in every["documents"][0]["blocks"]] == [  # type: ignore[index]
            "blk_npc_title", "blk_npc_identity", "blk_npc_plain", "blk_npc_setext"]
        assert (snapshot(tmp_path / "state"), snapshot(tmp_path / "projects")) == before
        assert str(env.repo) not in json.dumps(outline, ensure_ascii=False)


def test_outline_filters_reports_raw_regions_and_refuses_unknown_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        write(env, "doc_story", [("blk_story", "# 1막\n\n시작.")], title="스토리", module="story")
        write(env, "doc_old", [("blk_old", "# 옛 문서")], title="옛 문서", module="story", status="archived")
        write(env, "doc_raw", [("blk_raw", "## 블록 안 제목")], title="원문 구간", module="story",
              tail="\n## 블록 밖 원문 제목\n")
        story, _ = call(env, "get_document_outline", {"project_id": env.project, "module": "story"})
        assert [item["document_id"] for item in story["documents"]] == ["doc_raw", "doc_story"]  # type: ignore[index]
        raw = story["documents"][0]  # type: ignore[index]
        assert raw["outline_state"] == "raw_content" and raw["raw_regions"] == 1
        assert [item["text"] for item in raw["headings"]] == ["블록 안 제목"]

        archived, _ = call(env, "get_document_outline", {"project_id": env.project, "archive": "archived_only"})
        assert [item["document_id"] for item in archived["documents"]] == ["doc_old"]  # type: ignore[index]
        everything, _ = call(env, "get_document_outline", {"project_id": env.project, "archive": "current_first"})
        ids = [item["document_id"] for item in everything["documents"]]  # type: ignore[index]
        assert ids[-1] == "doc_old" and {"doc_forest_a", "doc_forest_b", "doc_story"} <= set(ids)
        named, _ = call(env, "get_document_outline", {"project_id": env.project, "document_ids": ["doc_story", "doc_old"]})
        assert [item["document_id"] for item in named["documents"]] == ["doc_story", "doc_old"]  # type: ignore[index]

        missing = error(env, "get_document_outline", {"project_id": env.project, "document_ids": ["doc_story", "doc_none"]})
        assert missing["code"] == "source_missing" and missing["details"] == {"document_ids": ["doc_none"]}
        both = error(env, "get_document_outline", {"project_id": env.project, "document_ids": ["doc_story"],
                                                   "module": "story"})
        assert both["code"] == "invalid_request"
        assert error(env, "get_document_outline", {"project_id": env.project, "document_ids": ["sheet_x"]})["code"] == (
            "invalid_request")


def test_outline_pages_cover_every_document_once_within_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        for number in range(24):
            write(env, f"doc_page_{number:02d}", [
                (f"blk_page_{number:02d}_{part}", "\n\n".join(f"## {number}-{part}-{line}. 긴 제목 {'가' * 40}"
                                                         for line in range(4)))
                for part in range(3)], title=f"쪽 문서 {number}", module="paged")
        request = {"project_id": env.project, "module": "paged", "max_result_chars": 8_000}
        seen: list[str] = []
        cursor = None
        pages = 0
        while True:
            page, size = call(env, "get_document_outline", {**request, **({"cursor": cursor} if cursor else {})})
            assert size <= 8_000
            documents = page["documents"]
            assert isinstance(documents, list) and documents
            seen.extend(item["document_id"] for item in documents)
            assert all(len(item["headings"]) == 12 and "truncated" not in item for item in documents)
            pages += 1
            cursor = page["next_cursor"]
            assert page["coverage"]["partial"] is (cursor is not None)  # type: ignore[index]
            if cursor is None:
                break
        assert pages > 1 and seen == [f"doc_page_{number:02d}" for number in range(24)]

        changed = error(env, "get_document_outline", {**request, "include_blocks": True, "cursor": cursor or "x"})
        assert changed["code"] == "outline_cursor"
        first, _ = call(env, "get_document_outline", request)
        other = error(env, "get_document_outline", {**request, "include_blocks": True, "cursor": first["next_cursor"]})
        assert other["code"] == "outline_cursor"

        # One document larger than a page is cut, blocks first, and says how much was left out.
        write(env, "doc_huge", [(f"blk_huge_{part}", "\n\n".join(f"## {part}-{line}. {'나' * 60}" for line in range(10)))
                                for part in range(12)], title="큰 문서", module="huge")
        huge, size = call(env, "get_document_outline", {"project_id": env.project, "module": "huge",
                                                        "max_result_chars": 8_000})
        assert size <= 8_000
        [cut] = huge["documents"]  # type: ignore[misc]
        assert cut["truncated"] is True and cut["omitted_headings"] > 0
        assert cut["omitted_blocks"] + len(cut["blocks"]) == 12
        assert len(cut["headings"]) + cut["omitted_headings"] == 120
        assert huge["coverage"]["partial"] is True and huge["coverage"]["truncated_documents"] == 1  # type: ignore[index]


def test_search_project_returns_locations_not_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        long_text = "달빛 정령 규칙입니다. " + "본문을 길게 이어 갑니다. " * 200
        write(env, "doc_moon", [("blk_moon_1", long_text), ("blk_moon_2", "## 달빛 정령\n\n두 번째 블록.")],
              title="달빛 정령 설정")
        tools = {tool["name"]: tool for tool in env.rpc("tools/list")["tools"]}  # type: ignore[union-attr]
        assert tools["search_project"]["annotations"]["readOnlyHint"] is True  # type: ignore[index]
        assert "정규식" in tools["search_project"]["description"]

        before = snapshot(env.repo)
        request = {"project_id": env.project, "query": "달빛 정령"}
        warm, _ = call(env, "search_project", request)
        assert warm["cache"] == {"state": "rebuilt"}  # the first search builds the cache in runtime state
        found, size = call(env, "search_project", request)
        assert size <= MCP_RESULT_CHARS
        assert set(found) == {"project_id", "query", "items", "total_count", "returned_count", "current_count",
                              "archived_count", "has_more", "next_cursor", "generation", "cache", "coverage"}
        items = found["items"]
        assert isinstance(items, list) and items
        locations = {(item["kind"], item["resource_id"], item.get("block_id")) for item in items}
        assert ("block", "doc_moon", "blk_moon_1") in locations and ("doc", "doc_moon", None) in locations
        block = next(item for item in items if item.get("block_id") == "blk_moon_1")
        assert len(block["snippet"]) <= 600 < len(long_text) and "text" not in block
        assert block["link"] == f"{ORIGIN}/p/{env.project}/docs/doc_moon?block=blk_moon_1"
        read, _ = call(env, "read_source", {"project_id": env.project,
                                             "targets": [{"resource_id": "doc_moon", "block_id": "blk_moon_1"}]})
        assert read["sources"][0]["reference"]["digest"] == block["digest"]  # type: ignore[index]
        assert snapshot(env.repo) == before

        only_docs, _ = call(env, "search_project", {**request, "kinds": ["doc"]})
        assert {item["kind"] for item in only_docs["items"]} == {"doc"}  # type: ignore[union-attr]
        assert error(env, "search_project", {**request, "query": "!!"})["code"] == "search_query"


def test_search_project_pages_fit_the_budget_and_the_cursor_continues_without_changing_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with planning_env(tmp_path, monkeypatch) as env:
        for number in range(30):
            write(env, f"doc_lantern_{number:02d}", [(f"blk_lantern_{number:02d}", "등불 " + "기록 " * 120)],
                  title=f"등불 문서 {number}")
        request = {"project_id": env.project, "query": "등불", "kinds": ["block"], "limit": 25,
                   "max_result_chars": 8_000}
        first, size = call(env, "search_project", request)
        assert size <= 8_000
        assert first["coverage"] == {"partial": True, "limited_by": "char_budget"}
        assert first["has_more"] is True and 1 <= first["returned_count"] < 25  # type: ignore[operator]
        seen = [item["resource_id"] for item in first["items"]]  # type: ignore[union-attr]
        cursor = first["next_cursor"]
        pages = 1
        while cursor:
            page, size = call(env, "search_project", {**request, "cursor": cursor})
            assert size <= 8_000
            seen.extend(item["resource_id"] for item in page["items"])  # type: ignore[union-attr]
            cursor = page["next_cursor"]
            pages += 1
        assert pages > 2 and sorted(seen) == [f"doc_lantern_{number:02d}" for number in range(30)]
        assert len(seen) == len(set(seen))
        assert error(env, "search_project", {**request, "cursor": "not-a-cursor"})["code"] == "search_cursor"


def test_read_source_reads_up_to_32_targets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert MAX_SOURCE_TARGETS == 32
    with planning_env(tmp_path, monkeypatch) as env:
        write(env, "doc_many", [(f"blk_many_{number:02d}", f"블록 {number}") for number in range(33)], title="여러 블록")
        targets = [{"resource_id": "doc_many", "block_id": f"blk_many_{number:02d}"} for number in range(33)]
        read, _ = call(env, "read_source", {"project_id": env.project, "targets": targets[:32]})
        assert len(read["sources"]) == 32 and read["coverage"]["partial"] is False  # type: ignore[arg-type,index]
        assert error(env, "read_source", {"project_id": env.project, "targets": targets})["code"] == "invalid_request"
