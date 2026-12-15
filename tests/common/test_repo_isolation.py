"""Static isolation audit gate ensuring zero implicit dependencies on lixinger-openapi and core zero-pollution."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"
CORE_ROOT = SRC_ROOT / "equity_valuation_risk" / "core"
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

CORE_FORBIDDEN_IMPORTS = (
    "matplotlib",
    "mcp",
    "requests",
    "akshare",
    "equity_valuation_risk.presentation",
    "equity_valuation_risk.agent_bridge",
    "equity_valuation_risk.providers",
)
CORE_FORBIDDEN_SUBPACKAGES = ("presentation", "agent_bridge", "providers")


def _iter_python_files() -> list[Path]:
    files: list[Path] = []
    for root in (SRC_ROOT, TESTS_ROOT, SCRIPTS_ROOT):
        if root.exists():
            files.extend(sorted(root.rglob("*.py")))
    return files


def _matches_forbidden_module(module_name: str, forbidden: tuple[str, ...]) -> str | None:
    for prefix in forbidden:
        if module_name == prefix or module_name.startswith(f"{prefix}."):
            return prefix
    return None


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


def test_core_zero_pollution() -> None:
    """Assert that no Python file under src/equity_valuation_risk/core/ imports forbidden packages."""
    if not CORE_ROOT.exists():
        return

    violations: list[str] = []
    for py_file in sorted(CORE_ROOT.rglob("*.py")):
        content = py_file.read_text(encoding="utf-8", errors="ignore")
        rel = py_file.relative_to(REPO_ROOT)
        tree = ast.parse(content, filename=str(rel))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    matched = _matches_forbidden_module(alias.name, CORE_FORBIDDEN_IMPORTS)
                    if matched:
                        violations.append(f"{rel}:{node.lineno}: forbidden core import '{alias.name}'")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level == 0:
                    matched = _matches_forbidden_module(mod, CORE_FORBIDDEN_IMPORTS)
                    if matched:
                        violations.append(f"{rel}:{node.lineno}: forbidden core from-import '{mod}'")
                    elif mod == "equity_valuation_risk":
                        for alias in node.names:
                            if alias.name in CORE_FORBIDDEN_SUBPACKAGES:
                                violations.append(
                                    f"{rel}:{node.lineno}: forbidden core from-import 'equity_valuation_risk.{alias.name}'"
                                )
                else:
                    # Resolve relative imports from core/ (level >= 2 reaches equity_valuation_risk.*)
                    rel_parts = py_file.relative_to(CORE_ROOT).parts
                    # Package depth inside core: e.g. core/foo.py -> depth 1, core/sub/foo.py -> depth 2
                    depth_inside_core = len(rel_parts)
                    if node.level == depth_inside_core + 1:
                        # Relative import anchored at equity_valuation_risk
                        if mod:
                            top = mod.split(".")[0]
                            if top in CORE_FORBIDDEN_SUBPACKAGES:
                                violations.append(
                                    f"{rel}:{node.lineno}: forbidden relative core import '{'.' * node.level}{mod}'"
                                )
                        else:
                            for alias in node.names:
                                if alias.name in CORE_FORBIDDEN_SUBPACKAGES:
                                    violations.append(
                                        f"{rel}:{node.lineno}: forbidden relative core import '{'.' * node.level}{alias.name}'"
                                    )

    assert not violations, "Core zero-pollution violations detected:\n" + "\n".join(violations)
