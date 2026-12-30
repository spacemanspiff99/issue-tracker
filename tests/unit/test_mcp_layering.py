"""The Linear MCP compat tools go through the service layer only (ADR 0204 §8, issue 0200)."""

from __future__ import annotations

import ast
from pathlib import Path

import issue_tracker.mcp as mcp_package

FORBIDDEN = ("sqlalchemy", "issue_tracker.repositories", "issue_tracker.domain.models", "issue_tracker.db")


def _imports(path: Path) -> list[str]:
    names = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
            names.extend(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def test_linear_compat_never_imports_the_orm_repositories_or_models():
    module = Path(mcp_package.__file__).parent / "linear_compat.py"
    imported = _imports(module)
    assert any(name.startswith("issue_tracker.services") for name in imported)
    for name in imported:
        assert not name.startswith(FORBIDDEN), f"linear_compat imports {name}"
