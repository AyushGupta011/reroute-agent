"""Enforce Clean Architecture: app/domain must only import Python stdlib or app.domain."""

import ast
import sys
from pathlib import Path

DOMAIN_DIR = Path(__file__).resolve().parents[2] / "app" / "domain"


def test_domain_imports_only_stdlib() -> None:
    py_files = sorted(DOMAIN_DIR.rglob("*.py"))
    assert py_files, "Expected Python files in app/domain"
    stdlib = set(sys.stdlib_module_names)
    violations: list[str] = []

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in stdlib and not alias.name.startswith("app.domain"):
                        violations.append(f"{path.name}:{node.lineno} imports {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                if node.level > 0:
                    continue
                top = node.module.split(".")[0]
                if top not in stdlib and not node.module.startswith("app.domain"):
                    violations.append(f"{path.name}:{node.lineno} imports from {node.module}")

    assert not violations, "Domain layer import violations:\n" + "\n".join(violations)
