"""List the Korean message literals of the server that the English catalog (gdp/i18n_en) must cover.

    python scripts/i18n_server_keys.py                 # every key, one JSON object per line
    python scripts/i18n_server_keys.py storage.py      # only the given files (names inside services/backend/gdp)
    python scripts/i18n_server_keys.py --missing storage.py   # only keys the catalog does not cover yet

A key is the exact Korean string literal, or for an f-string its template with every ``{expression}`` kept as written.
Docstrings, lines marked ``# i18n-ignore`` and the modules in EXCLUDED (text that AI agents read) are skipped.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "services" / "backend" / "gdp"
HANGUL = re.compile("[\u1100-\u11ff\u3130-\u318f\uac00-\ud7a3]")
EXCLUDED_DIRS = {"agent_skills", "i18n_en", "__pycache__"}
EXCLUDED_FILES = {"i18n.py", "agent_guidance.py"}
EXCLUDED_PREFIXES = ("planning",)  # MCP: read by AI agents


def source_files() -> list[Path]:
    return sorted(
        path for path in PACKAGE.rglob("*.py")
        if not (set(path.relative_to(PACKAGE).parts[:-1]) & EXCLUDED_DIRS)
        and path.name not in EXCLUDED_FILES
        and not path.name.startswith(EXCLUDED_PREFIXES)
    )


def _template(node: ast.JoinedStr) -> str:
    out = ""
    for part in node.values:
        if isinstance(part, ast.Constant):
            out += str(part.value)
        elif isinstance(part, ast.FormattedValue):
            spec = ""
            if part.format_spec is not None:
                spec = ":" + "".join(str(item.value) for item in part.format_spec.values if isinstance(item, ast.Constant))
            conversion = {115: "!s", 114: "!r", 97: "!a"}.get(part.conversion, "")
            out += "{" + ast.unparse(part.value) + conversion + spec + "}"
    return out


def collect(path: Path) -> list[tuple[int, str]]:
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()
    tree = ast.parse(text)
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docstrings.add(id(first.value))
    found: list[tuple[int, str]] = []

    def ignored(line: int) -> bool:
        return "i18n-ignore" in lines[line - 1] or (line > 1 and "i18n-ignore" in lines[line - 2])

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.JoinedStr):
            key = _template(node)
            if HANGUL.search(key) and not ignored(node.lineno):
                found.append((node.lineno, key))
            for part in node.values:  # Korean words inside the substituted expressions are separate literals
                if isinstance(part, ast.FormattedValue):
                    visit(part.value)
            return
        if (isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
                and HANGUL.search(node.value) and not ignored(node.lineno)):
            found.append((node.lineno, node.value))
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return found


def collect_all(files: list[Path] | None = None) -> dict[str, list[str]]:
    """Map each key to the ``file:line`` places that use it."""
    keys: dict[str, list[str]] = {}
    for path in files or source_files():
        for line, key in collect(path):
            keys.setdefault(key, []).append(f"{path.relative_to(PACKAGE)}:{line}")
    return keys


if __name__ == "__main__":
    args = sys.argv[1:]
    only_missing = "--missing" in args
    selected = [PACKAGE / name for name in args if not name.startswith("--")] or None
    catalog: dict[str, str] = {}
    if only_missing:
        sys.path.insert(0, str(PACKAGE.parent))
        from gdp import i18n_en

        catalog = i18n_en.load()
    for key, places in collect_all(selected).items():
        if not only_missing or key not in catalog:
            print(json.dumps({"key": key, "at": places[:3]}, ensure_ascii=False))
