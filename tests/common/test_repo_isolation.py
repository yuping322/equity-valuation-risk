"""Static isolation audit gate ensuring zero implicit dependencies on lixinger-openapi."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
TESTS_ROOT = REPO_ROOT / "tests"
SCRIPTS_ROOT = REPO_ROOT / "scripts"

FORBIDDEN_SUBSTRINGS = (
    "query_data",
    ".claude/plugins",
    "/working_dir/",
    "/dev/shm/",
    "sys.path.insert",
)
FORBIDDEN_IMPORTS = ("lixinger_openapi",)


def _iter_python_files() -> list[Path]:
    files: list[Path] = []
    for root in (SRC_ROOT, TESTS_ROOT, SCRIPTS_ROOT):
        if root.exists():
            files.extend(sorted(root.rglob("*.py")))
    return files


def test_no_forbidden_coupling_or_hardcoded_paths() -> None:
    violations: list[str] = []
    this_file = Path(__file__).resolve()
    for py_file in _iter_python_files():
        if py_file.resolve() == this_file:
            continue
        content = py_file.read_text(encoding="utf-8", errors="ignore")
        rel = py_file.relative_to(REPO_ROOT)
        for lineno, line in enumerate(content.splitlines(), start=1):
            for token in FORBIDDEN_SUBSTRINGS:
                if token in line:
                    violations.append(f"{rel}:{lineno}: forbidden '{token}' -> {line.strip()[:100]}")
        tree = ast.parse(content, filename=str(rel))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in FORBIDDEN_IMPORTS:
                        violations.append(f"{rel}:{node.lineno}: forbidden import '{alias.name}'")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in FORBIDDEN_IMPORTS:
                    violations.append(f"{rel}:{node.lineno}: forbidden from-import '{node.module}'")
    assert not violations, "Repository isolation violations detected:\n" + "\n".join(violations)


def test_no_committed_sqlite_artifacts() -> None:
    sqlite_files = [
        p.relative_to(REPO_ROOT)
        for p in REPO_ROOT.rglob("*.sqlite*")
        if ".venv" not in p.parts and ".git" not in p.parts
    ]
    assert not sqlite_files, f"Found unexpected SQLite files in repository: {sqlite_files}"
