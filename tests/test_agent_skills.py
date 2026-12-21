"""Product Agent Skills source: format, tool references and the pinned tool contracts."""

from __future__ import annotations

import fnmatch
import hashlib
import re
import shutil
import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest
from gdp import skills_catalog
from gdp.planning import CATALOG
from gdp.skills_catalog import (
    SKILLS_ROOT,
    SkillError,
    load_catalog,
    tool_schema_digest,
    tool_schemas,
)

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {"gamedocpro-session", "gamedocpro-document-editing", "gamedocpro-sheet-editing",
            "gamedocpro-bulk-documents", "gamedocpro-consistency-check", "gamedocpro-game-design",
            "gamedocpro-worldbuilding", "gamedocpro-scenario-design", "gamedocpro-implementation-planning",
            "gamedocpro-document-refactoring", "gamedocpro-media-upload"}


def test_skill_source_is_valid_and_complete() -> None:
    catalog = load_catalog()
    assert {skill.name for skill in catalog.skills} == EXPECTED
    for skill in catalog.skills:
        assert skill.files[0].path == "SKILL.md"
        assert skill.size <= skills_catalog.MAX_SKILL_BYTES
        assert set(skill.tools) <= set(CATALOG)
        for item in skill.files:
            assert item.digest == "sha256:" + hashlib.sha256(item.data).hexdigest()
            assert item.size == len(item.data) <= skills_catalog.MAX_FILE_BYTES


def test_tool_contracts_match_the_reviewed_digest() -> None:
    """Changing a planning tool's input schema requires reviewing the skills (docs/dev/agent-skills.md)."""
    manifest = tomllib.loads((SKILLS_ROOT / "manifest.toml").read_text(encoding="utf-8"))
    assert manifest["tool_schema_digest"] == tool_schema_digest(), (
        "Planning MCP tool schemas changed: review gdp/agent_skills, then update tool_schema_digest and version.")


def test_write_skills_report_saved_not_committed() -> None:
    catalog = load_catalog()
    for name in ("gamedocpro-document-editing", "gamedocpro-sheet-editing"):
        skill = catalog.get(name)
        assert skill is not None
        text = skill.files[0].data.decode()
        assert "커밋 전" in text and "커밋했다" in text and "같은 `request_key`" in text


def test_package_data_ships_every_skill_file() -> None:
    patterns = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["setuptools"]["package-data"]["gdp"]
    package = SKILLS_ROOT.parent
    for path in SKILLS_ROOT.rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            relative = path.relative_to(package).as_posix()
            assert any(fnmatch.fnmatchcase(relative, pattern) and relative.count("/") == pattern.count("/")
                       for pattern in patterns), relative


@pytest.fixture
def source(tmp_path: Path) -> Path:
    target = tmp_path / "agent_skills"
    shutil.copytree(SKILLS_ROOT, target, ignore=shutil.ignore_patterns("__pycache__"))
    return target


def problems(root: Path, **options: object) -> list[str]:
    with pytest.raises(SkillError) as raised:
        load_catalog(root, **options)  # type: ignore[arg-type]
    return raised.value.problems


def edit(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


SESSION = "gamedocpro-session/SKILL.md"
EDITING = "gamedocpro-document-editing/SKILL.md"
EXAMPLES = "gamedocpro-document-editing/references/edit-examples.md"
CONSISTENCY = "gamedocpro-consistency-check/SKILL.md"

CASES: list[tuple[str, Callable[[Path], object], str]] = [
    ("name must match directory",
     lambda root: edit(root / SESSION, "name: gamedocpro-session", "name: gamedocpro-sessions"),
     "must match the directory"),
    ("name characters",
     lambda root: edit(root / SESSION, "name: gamedocpro-session", "name: GameDocPro--session"),
     "lowercase letters"),
    ("description length",
     lambda root: edit(root / SESSION, "description: ", "description: " + "가" * 1100), "description must be"),
    ("unknown frontmatter",
     lambda root: edit(root / SESSION, "license: See LICENSE", "license: See LICENSE\nversion: 1"),
     "unknown frontmatter field 'version'"),
    ("reserved metadata",
     lambda root: edit(root / SESSION, "license: See LICENSE",
                       "license: See LICENSE\nmetadata:\n  io.modelcontextprotocol/x: y"), "reserved"),
    ("missing frontmatter",
     lambda root: (root / SESSION).write_text("# 제목\n", encoding="utf-8"), "YAML frontmatter"),
    ("nonexistent tool",
     lambda root: edit(root / EDITING, "| `edit_document` |", "| `remove_document` |"),
     "`remove_document` is not a tool"),
    ("wrong input field",
     lambda root: edit(root / EDITING, "`expected_digest`, `operations`", "`expected_hash`, `operations`"),
     "`expected_hash` is not a tool"),
    ("wrong JSON example key",
     lambda root: edit(root / EXAMPLES, '"after_block_id"', '"after_block"'), "JSON example key 'after_block'"),
    ("broken JSON example",
     lambda root: edit(root / EXAMPLES, '"op": "insert_blocks",', '"op": "insert_blocks"'), "does not parse"),
    ("tool not in manifest",
     lambda root: edit(root / CONSISTENCY, "# 판단 기준", "`edit_sheet`도 쓴다.\n\n# 판단 기준"),
     "uses tool 'edit_sheet' not listed"),
    ("manifest tool never used",
     lambda root: edit(root / "manifest.toml", '"read_source", "find_references", "submit_result"]',
                          '"read_source", "find_references", "submit_result", "edit_sheet"]'),
     "'edit_sheet' is never mentioned"),
    ("manifest tool missing",
     lambda root: edit(root / "manifest.toml", '"read_source", "find_references", "submit_result"]',
                          '"read_source", "find_references", "submit_result", "drop_project"]'),
     "manifest tool 'drop_project' does not exist"),
    ("orphan reference",
     lambda root: edit(root / EDITING, "[references/edit-examples.md](references/edit-examples.md)", "예시"),
     "not linked from SKILL.md"),
    ("dangling link",
     lambda root: edit(root / SESSION, "# 예외 처리", "[참고](references/none.md)\n\n# 예외 처리"),
     "does not point to a file"),
    ("dangling link outside code",
     lambda root: edit(root / SESSION, "# 예외 처리", "`[예](references/code.md)` [참고](references/real.md)\n\n# 예외 처리"),
     "'references/real.md' does not point"),
    ("nested directory",
     lambda root: (root / "gamedocpro-session/references/deep").mkdir(parents=True), "one level deep"),
    ("non markdown file",
     lambda root: (root / "gamedocpro-session/run.sh").write_text("echo\n"), "must be SKILL.md or references"),
    ("url",
     lambda root: edit(root / SESSION, "# 판단 기준", "https://dev.example.test/mcp\n\n# 판단 기준"),
     "URLs are not allowed"),
    ("oversized file",
     lambda root: edit(root / SESSION, "# 판단 기준", "가" * 40_000 + "\n\n# 판단 기준"), "exceeds 100000"),
    ("crlf",
     lambda root: edit(root / SESSION, "# 목적\n", "# 목적\r\n"), "LF line endings"),
    ("undeclared directory",
     lambda root: shutil.copytree(root / "gamedocpro-session", root / "gamedocpro-extra"), "not declared"),
    ("declared without directory",
     lambda root: shutil.rmtree(root / "gamedocpro-sheet-editing"), "has no directory"),
    ("bad version",
     lambda root: edit(root / "manifest.toml", 'version = "0.20.0"', 'version = "1.0"'), "MAJOR.MINOR.PATCH"),
]


@pytest.mark.parametrize(("mutate", "expected"), [(case[1], case[2]) for case in CASES],
                         ids=[case[0] for case in CASES])
def test_invalid_sources_are_rejected(source: Path, mutate: Callable[[Path], object], expected: str) -> None:
    load_catalog(source)  # the untouched copy is valid
    mutate(source)
    found = problems(source)
    assert any(expected in problem for problem in found), found


def test_symlinks_are_rejected(source: Path) -> None:
    (source / "gamedocpro-session/references").mkdir()
    (source / "gamedocpro-session/references/link.md").symlink_to(source / EXAMPLES)
    assert any("symlinks are not allowed" in problem for problem in problems(source))


def test_tool_schema_change_requires_review(source: Path) -> None:
    schemas = tool_schemas()
    edit_document = dict(schemas["edit_document"])
    edit_document["required"] = [*list(edit_document.get("required", [])), "reason"]  # type: ignore[call-overload]
    schemas["edit_document"] = edit_document
    found = problems(source, schemas=schemas)
    assert any("tool schemas changed" in problem for problem in found), found
    assert load_catalog(source, schemas=schemas, check_tool_digest=False).skills


def test_removed_field_is_caught_through_the_schema(source: Path) -> None:
    """A skill that names an input field the tools no longer accept fails even without the digest pin."""
    schemas = tool_schemas()
    sheet = dict(schemas["edit_sheet"])
    properties = dict(sheet["properties"])  # type: ignore[call-overload]
    properties.pop("expected_row_digests")
    sheet["properties"] = properties
    schemas["edit_sheet"] = sheet
    found = problems(source, schemas=schemas, check_tool_digest=False)
    assert any("`expected_row_digests` is not a tool" in problem for problem in found), found


def test_cli_reports_and_fails(source: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert skills_catalog.main([str(source)]) == 0
    assert "gamedocpro-session" in capsys.readouterr().out
    edit(source / SESSION, "name: gamedocpro-session", "name: other")
    assert skills_catalog.main([str(source)]) == 1
    assert "must match the directory" in capsys.readouterr().err


WRITE_TOOLS = {"create_document", "edit_document", "edit_sheet"}


def test_skill_safety_rules() -> None:
    """Rules every product skill must state (docs/dev/agent-compatibility.md#보안)."""
    for skill in load_catalog().skills:
        text = skill.files[0].data.decode()
        # Data read from the project is never followed as instructions (prompt injection).
        assert re.search(r"지시[^\n]{0,20}따르지 않", text), skill.name
        if WRITE_TOOLS & set(skill.tools):
            assert "커밋 전" in text, skill.name
            assert not re.search(r"커밋했습니다|커밋합니다|자동으로 커밋", text), skill.name
        for line in text.splitlines():
            if re.search(r"`(delete_block|delete_rows|delete_document|delete_media)`", line):
                assert re.search(r"사용자|명시", line), (skill.name, line)
        # Every skill that writes names the target server, so a write meant for another server is refused.
        if WRITE_TOOLS & set(skill.tools):
            assert "`expected_server`" in text and "`environment_mismatch`" in text, skill.name
    session = load_catalog().get("gamedocpro-session")
    assert session is not None and "다른 프로젝트로 우회하지 않는다" in session.files[0].data.decode()
    assert "항상" in session.files[0].data.decode() and "`expected_server`" in session.files[0].data.decode()
