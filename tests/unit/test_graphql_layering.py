"""GraphQL resolvers go through the service layer only (ADR 0204 §8, issue 0197)."""

from __future__ import annotations

import ast
from pathlib import Path

import issue_tracker.graphql as graphql_package

FORBIDDEN = ("sqlalchemy", "issue_tracker.repositories", "issue_tracker.domain.models", "issue_tracker.db")


def _imports(path: Path) -> list[str]:
    names = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def test_graphql_modules_never_import_the_orm_repositories_or_models():
    modules = sorted(Path(graphql_package.__file__).parent.glob("*.py"))
    assert {m.name for m in modules} >= {"__init__.py", "context.py", "resolvers.py", "scalars.py", "schema.py"}
    for module in modules:
        for name in _imports(module):
            assert not name.startswith(FORBIDDEN), f"{module.name} imports {name}"


def test_every_resolver_matches_an_sdl_field_and_camel_case_fields_have_resolvers():
    from issue_tracker.graphql.resolvers import RESOLVERS
    from issue_tracker.graphql.schema import get_schema

    schema = get_schema()
    for type_name, fields in RESOLVERS.items():
        assert set(fields) <= set(schema.type_map[type_name].fields), type_name
    # Object types backed by ORM rows: any camelCase field needs an explicit resolver, because the
    # default resolver would read a missing attribute and return null.
    for type_name in (
        "Team",
        "WorkflowState",
        "IssueLabel",
        "Project",
        "ProjectMilestone",
        "Issue",
        "Comment",
        "IssueRelation",
        "Attachment",
        "Initiative",
    ):
        for field in schema.type_map[type_name].fields:
            if field != field.lower():
                assert field in RESOLVERS.get(type_name, {}), f"{type_name}.{field}"
    for field in schema.type_map["Mutation"].fields:
        assert field in RESOLVERS["Mutation"], field
    for field in schema.type_map["Query"].fields:
        assert field in RESOLVERS["Query"], field
