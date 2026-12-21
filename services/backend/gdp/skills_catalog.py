"""GameDocPro product Agent Skills: load, validate and fingerprint the single skill source.

The skills in ``gdp/agent_skills/`` tell an external AI how to use the planning MCP tools.
They are guidance only; every permission and integrity rule stays enforced by the server.
This module is platform neutral: the Skills over MCP adapter and the OpenAI plugin package
builder read the same :class:`SkillCatalog` (docs/dev/agent-skills-plan.md).

Rules checked here combine the Agent Skills specification (agentskills.io), the MCP Skills
extension and the smallest documented host limits (Claude Code: 100 KB per text file and
400 KB per skill), plus GameDocPro rules: every inline code word must be a real tool, tool
input field/value or a reviewed vocabulary entry, and the tool contracts the skills were
reviewed against are pinned by :func:`tool_schema_digest`.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import yaml

SKILLS_ROOT = Path(__file__).with_name("agent_skills")
MANIFEST = "manifest.toml"
SKILL_FILE = "SKILL.md"
REFERENCES = "references"

NAME_PREFIX = "gamedocpro-"
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_COMPATIBILITY = 500
MAX_BODY_LINES = 500
MAX_FILE_BYTES = 100_000
MAX_SKILL_BYTES = 400_000
MAX_SKILL_FILES = 512
ALLOWED_SUFFIXES = frozenset({".md"})
FRONTMATTER_KEYS = frozenset({"name", "description", "license", "compatibility", "metadata", "allowed-tools"})
RESERVED_METADATA_PREFIX = "io.modelcontextprotocol/"

_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_FENCE = re.compile(r"^(```+|~~~+)([^\n`]*)\n(.*?)^\1[ \t]*$", re.MULTILINE | re.DOTALL)
_INLINE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_WORD = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*(?:\.[a-z][a-z0-9]*(?:_[a-z0-9]+)*)*$")
_LINK = re.compile(r"\]\(([^)\s]+)\)")
_URL = re.compile(r"\bhttps?://", re.IGNORECASE)
_JSON_LITERALS = frozenset({"true", "false", "null"})


class SkillError(ValueError):
    """The skill source is invalid; ``problems`` lists every finding."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class SkillFile:
    path: str  # relative to the skill root, POSIX form
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def digest(self) -> str:
        return "sha256:" + hashlib.sha256(self.data).hexdigest()


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    frontmatter: Mapping[str, object]
    tools: tuple[str, ...]
    files: tuple[SkillFile, ...]  # SKILL.md first, then sorted paths

    @property
    def size(self) -> int:
        return sum(item.size for item in self.files)


@dataclass(frozen=True)
class SkillCatalog:
    version: str
    tool_schema_digest: str
    skills: tuple[Skill, ...]

    def get(self, name: str) -> Skill | None:
        return next((skill for skill in self.skills if skill.name == name), None)


def tool_schemas() -> dict[str, dict[str, object]]:
    """Input JSON Schema of every planning MCP tool, as ``tools/list`` publishes it."""
    from gdp.planning import CATALOG

    return {name: model.model_json_schema() for name, (model, _) in CATALOG.items()}


def tool_schema_digest(schemas: Mapping[str, object] | None = None) -> str:
    canonical = json.dumps(tool_schemas() if schemas is None else schemas, ensure_ascii=False,
                           sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()


def schema_words(schemas: Mapping[str, object]) -> set[str]:
    """Property names and string enum/const values anywhere in the tool schemas."""
    words: set[str] = set()

    def visit(node: object) -> None:
        if isinstance(node, dict):
            properties = node.get("properties")
            if isinstance(properties, dict):
                words.update(key for key in properties if isinstance(key, str))
            for key in ("enum", "const"):
                value = node.get(key)
                for item in value if isinstance(value, list) else [value]:
                    if isinstance(item, str):
                        words.add(item)
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    visit(dict(schemas))
    return words


def _split_frontmatter(text: str) -> tuple[str, str] | None:
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---\n", 4)
    if end < 0:
        return None
    return text[4:end], text[end + 5:]


def _frontmatter_problems(where: str, directory: str, raw: object) -> list[str]:
    if not isinstance(raw, dict):
        return [f"{where}: frontmatter must be a YAML mapping"]
    problems = [f"{where}: unknown frontmatter field {key!r}" for key in raw if key not in FRONTMATTER_KEYS]
    name = raw.get("name")
    if not isinstance(name, str) or not 1 <= len(name) <= MAX_NAME or not _NAME.fullmatch(name):
        problems.append(f"{where}: name must be 1-{MAX_NAME} lowercase letters, digits and single hyphens")
    else:
        if name != directory:
            problems.append(f"{where}: name {name!r} must match the directory {directory!r}")
        if not name.startswith(NAME_PREFIX):
            problems.append(f"{where}: name must start with {NAME_PREFIX!r}")
    description = raw.get("description")
    if not isinstance(description, str) or not description.strip() or len(description) > MAX_DESCRIPTION:
        problems.append(f"{where}: description must be 1-{MAX_DESCRIPTION} characters")
    for key, limit in (("license", 200), ("compatibility", MAX_COMPATIBILITY), ("allowed-tools", 1000)):
        value = raw.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > limit):
            problems.append(f"{where}: {key} must be a non-empty string of at most {limit} characters")
    metadata = raw.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, dict) or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in metadata.items()):
            problems.append(f"{where}: metadata must map strings to strings")
        elif any(key.startswith(RESERVED_METADATA_PREFIX) for key in metadata):
            problems.append(f"{where}: metadata keys with {RESERVED_METADATA_PREFIX!r} are reserved")
    return problems


def _code_problems(where: str, text: str, known: set[str]) -> list[str]:
    """Inline code words and JSON example keys must be names that exist."""
    problems: list[str] = []
    prose = text
    for match in _FENCE.finditer(text):
        prose = prose.replace(match.group(0), "")
        if match.group(2).strip() != "json":
            continue
        try:
            example = json.loads(match.group(3))
        except json.JSONDecodeError as error:
            problems.append(f"{where}: JSON example does not parse ({error.msg})")
            continue
        for key in sorted(_json_keys(example) - known):
            problems.append(f"{where}: JSON example key {key!r} is not a tool field or vocabulary word")
    for word in sorted({match.group(1) for match in _INLINE.finditer(prose)}):
        if not _WORD.fullmatch(word) or word in _JSON_LITERALS:
            continue
        unknown = [part for part in word.split(".") if part not in known]
        if unknown:
            problems.append(f"{where}: `{word}` is not a tool, tool field or vocabulary word")
    return problems


def _json_keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _json_keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _json_keys(item)}
    return set()


def _skill_files(directory: Path) -> Iterator[tuple[str, Path]]:
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        yield relative, path


def _load_skill(directory: Path, tools: tuple[str, ...], tool_names: set[str],
                known: set[str]) -> tuple[Skill | None, list[str]]:
    where = directory.name
    problems: list[str] = []
    files: list[SkillFile] = []
    for relative, path in _skill_files(directory):
        parts = PurePosixPath(relative).parts
        if path.is_symlink():
            problems.append(f"{where}/{relative}: symlinks are not allowed")
            continue
        if any(part.startswith(".") or part == "__pycache__" for part in parts):
            problems.append(f"{where}/{relative}: hidden or cache entries are not allowed")
            continue
        if path.is_dir():
            if relative != REFERENCES:
                problems.append(f"{where}/{relative}: only a {REFERENCES}/ directory one level deep is allowed")
            continue
        if relative != SKILL_FILE and (len(parts) != 2 or parts[0] != REFERENCES):
            problems.append(f"{where}/{relative}: files must be {SKILL_FILE} or {REFERENCES}/<file>")
            continue
        if path.suffix not in ALLOWED_SUFFIXES:
            problems.append(f"{where}/{relative}: only Markdown text files are allowed")
            continue
        data = path.read_bytes()
        if len(data) > MAX_FILE_BYTES:
            problems.append(f"{where}/{relative}: {len(data)} bytes exceeds {MAX_FILE_BYTES}")
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            problems.append(f"{where}/{relative}: must be UTF-8 text")
            continue
        if "\x00" in text or "\r" in text or text.startswith("﻿"):
            problems.append(f"{where}/{relative}: use LF line endings without BOM or NUL")
        if _URL.search(text):
            problems.append(f"{where}/{relative}: URLs are not allowed; environment addresses come from the server")
        files.append(SkillFile(relative, data))

    main = next((item for item in files if item.path == SKILL_FILE), None)
    if main is None:
        return None, [*problems, f"{where}: {SKILL_FILE} is missing"]
    text = main.data.decode("utf-8", "replace")
    split = _split_frontmatter(text)
    if split is None:
        return None, [*problems, f"{where}/{SKILL_FILE}: must start with a --- YAML frontmatter block"]
    header, body = split
    try:
        frontmatter = yaml.safe_load(header)
    except yaml.YAMLError:
        return None, [*problems, f"{where}/{SKILL_FILE}: frontmatter is not valid YAML"]
    problems += _frontmatter_problems(f"{where}/{SKILL_FILE}", where, frontmatter)
    if body.count("\n") + 1 > MAX_BODY_LINES:
        problems.append(f"{where}/{SKILL_FILE}: body exceeds {MAX_BODY_LINES} lines")

    reference_paths = {item.path for item in files if item.path != SKILL_FILE}
    # Files this skill links to; inline code, fenced examples and scheme links (gd://, https://) are not files.
    prose = _INLINE.sub("", _FENCE.sub("", body))
    linked = {target.split("#", 1)[0] for target in _LINK.findall(prose) if "://" not in target}
    for target in sorted(linked - {""}):
        if target not in reference_paths:
            problems.append(f"{where}/{SKILL_FILE}: link {target!r} does not point to a file in this skill")
    for orphan in sorted(reference_paths - linked):
        problems.append(f"{where}/{orphan}: not linked from {SKILL_FILE}")

    problems += [f"{where}: manifest tool {name!r} does not exist" for name in tools if name not in tool_names]
    mentioned: set[str] = set()
    for item in files:
        content = item.data.decode("utf-8", "replace")
        problems += _code_problems(f"{where}/{item.path}", content, known)
        mentioned |= {word for word in _INLINE.findall(content) if word in tool_names}
    problems += [f"{where}: uses tool {name!r} not listed in the manifest" for name in sorted(mentioned - set(tools))]
    problems += [f"{where}: manifest tool {name!r} is never mentioned" for name in tools
                 if name in tool_names and name not in mentioned]

    if len(files) > MAX_SKILL_FILES:
        problems.append(f"{where}: more than {MAX_SKILL_FILES} files")
    if sum(item.size for item in files) > MAX_SKILL_BYTES:
        problems.append(f"{where}: total size exceeds {MAX_SKILL_BYTES} bytes")
    if problems or not isinstance(frontmatter, dict):
        return None, problems
    ordered = (main, *sorted((item for item in files if item is not main), key=lambda item: item.path))
    return Skill(name=str(frontmatter["name"]), description=str(frontmatter["description"]),
                 frontmatter=dict(frontmatter), tools=tools, files=ordered), []


def _string_list(value: object) -> list[str] | None:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return None


def load_catalog(root: Path = SKILLS_ROOT, *, schemas: Mapping[str, object] | None = None,
                 check_tool_digest: bool = True) -> SkillCatalog:
    """Read and validate every skill under ``root``; raise :class:`SkillError` with all findings."""
    schemas = tool_schemas() if schemas is None else schemas
    problems: list[str] = []
    try:
        manifest = tomllib.loads((root / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise SkillError([f"{MANIFEST}: cannot be read ({error})"]) from error

    version = manifest.get("version")
    if not isinstance(version, str) or not _SEMVER.fullmatch(version):
        problems.append(f"{MANIFEST}: version must be MAJOR.MINOR.PATCH")
    pinned = manifest.get("tool_schema_digest")
    current = tool_schema_digest(schemas)
    if not isinstance(pinned, str) or not _DIGEST.fullmatch(pinned):
        problems.append(f"{MANIFEST}: tool_schema_digest must be sha256:<64 hex>")
    elif check_tool_digest and pinned != current:
        problems.append(f"{MANIFEST}: tool schemas changed ({current}); review the skills, then update "
                        "tool_schema_digest and version")
    vocabulary = _string_list(manifest.get("vocabulary", []))
    if vocabulary is None:
        problems.append(f"{MANIFEST}: vocabulary must be a list of strings")
        vocabulary = []
    declared = manifest.get("skills")
    if not isinstance(declared, dict):
        raise SkillError([*problems, f"{MANIFEST}: [skills.<name>] tables are required"])

    tool_names = set(schemas)
    known = tool_names | schema_words(schemas) | set(vocabulary)
    directories = {path.name for path in root.iterdir() if path.is_dir() and path.name != "__pycache__"}
    problems += [f"{MANIFEST}: skill {name!r} has no directory" for name in sorted(set(declared) - directories)]
    problems += [f"{name}: directory is not declared in {MANIFEST}" for name in sorted(directories - set(declared))]

    skills: list[Skill] = []
    for name in sorted(set(declared) & directories):
        entry = declared[name]
        tools = _string_list(entry.get("tools")) if isinstance(entry, dict) else None
        if not tools or len(set(tools)) != len(tools):
            problems.append(f"{MANIFEST}: skills.{name}.tools must be a non-empty list of distinct tool names")
            continue
        skill, found = _load_skill(root / name, tuple(tools), tool_names, known)
        problems += found
        if skill is not None:
            skills.append(skill)
    if problems:
        raise SkillError(problems)
    return SkillCatalog(version=str(version), tool_schema_digest=current, skills=tuple(skills))


def main(argv: Iterable[str] | None = None) -> int:
    """``python -m gdp.skills_catalog [root]``: validate and list the skills."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    root = Path(arguments[0]) if arguments else SKILLS_ROOT
    try:
        catalog = load_catalog(root)
    except SkillError as error:
        for problem in error.problems:
            print(problem, file=sys.stderr)
        return 1
    print(f"skills {catalog.version} · tools {catalog.tool_schema_digest}")
    for skill in catalog.skills:
        print(f"{skill.name}: {len(skill.files)} files, {skill.size} bytes, tools {', '.join(skill.tools)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
