"""Work and memory bounds of /graphql (issue 0197, review 3: B3, B4, M1, L2).

B3: the limits bound the work for the whole document, not per operation, and run before
graphql-core's rules. B4: large text columns are read only when the operation selects them, in one
query per list, and only after their size is checked. M1: the response guard counts what is sent.
"""

from __future__ import annotations

import contextlib
import re
import signal

import pytest
from graphql import parse, specified_rules
from sqlalchemy import event

import issue_tracker.graphql.limits as limits
import issue_tracker.graphql.schema as schema_module
from issue_tracker.graphql.limits import MAX_TOKENS, measure
from issue_tracker.graphql.schema import MAX_RESPONSE_BYTES, get_schema
from issue_tracker.services.comments import CommentService
from issue_tracker.services.initiatives import InitiativeService
from issue_tracker.services.issue_search import IssueSearchService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import TeamService

CODE = "QUERY_TOO_COMPLEX"


@contextlib.contextmanager
def deadline(seconds: int):
    """Fail, instead of running for minutes, when the block takes too long (main thread only)."""

    def expired(*_args):
        raise AssertionError(f"still running after {seconds} s")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


# -- B3: one work budget for the whole document -------------------------------------------------

# Each unit is one selection of a different kind; 2,000 operations spread the same big fragment.
_UNITS = {
    "fields": ("__typename ", ""),
    "spreads": ("...E ", "fragment E on Query { __typename } "),
    "inline-fragments": ("... { __typename } ", ""),
}


@pytest.mark.parametrize("kind", list(_UNITS))
def test_many_operations_share_one_measuring_budget(kind, monkeypatch):
    unit, extra = _UNITS[kind]
    query = extra + "fragment F on Query { " + unit * 4000 + "} "
    query += " ".join(f"query q{n} {{ ...F }}" for n in range(2000))
    document = parse(query)
    visits = []
    visit = limits._Measure.visit

    def counting(self):
        visits.append(None)
        visit(self)

    monkeypatch.setattr(limits._Measure, "visit", counting)
    # The deadline only stops the old per-operation behaviour (minutes); the assert is on the work.
    with deadline(60), pytest.raises(Exception, match="selections"):
        measure(get_schema(), document, {})
    assert len(visits) == limits.MAX_VISITS + 1


def test_a_document_past_the_token_limit_is_refused_before_validation(api_env, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("validated a document past the token limit")

    monkeypatch.setattr(schema_module, "validate", refuse)
    query = "{ viewer { " + "id " * MAX_TOKENS + "} }"
    body = api_env.gql.error(query, code=CODE)
    assert "tokens" in body["errors"][0]["message"]


def test_limits_run_before_the_standard_rules(api_env, monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("graphql-core rules ran on a query past the limits")

    monkeypatch.setattr(schema_module, "validate", refuse)
    api_env.gql.error("{ " + " ".join(f"a{n}: __typename" for n in range(65)) + " }", code=CODE)


def test_a_huge_variable_default_is_not_a_500(api_env):
    query = "query($n: Int = " + "9" * 5000 + ") { issues(first: $n) { nodes { id } } }"
    response = api_env.gql.raw(query)
    assert response.status_code == 200 and response.json()["errors"]


# -- L2: introspection depth ----------------------------------------------------------------------


def test_nested_introspection_is_refused(api_env):
    assert "MaxIntrospectionDepthRule" in [rule.__name__ for rule in specified_rules]
    nested = "name"
    for _ in range(3):
        nested = f"fields {{ type {{ {nested} }} }}"
    body = api_env.gql.error(f"{{ __schema {{ types {{ {nested} }} }} }}", code="GRAPHQL_VALIDATION_FAILED")
    assert "introspection depth" in body["errors"][0]["message"].lower()
    assert body.get("data") is None
    assert api_env.gql("{ __schema { types { fields { type { name } } } } }")["__schema"]["types"]


# -- B4: large text columns -----------------------------------------------------------------------

# Columns that hold unbounded text.
LARGE_COLUMNS = (
    "issues.description",
    "issues.summary",
    "issues.proposed_approach",
    "issues.acceptance_criteria",
    "issues.close_note",
    "comments.body",
    "labels.description",
    "project_milestones.description",
    "initiatives.content",
)


class Statements:
    def __init__(self):
        self.all: list[str] = []

    def reading(self, column: str) -> list[str]:
        """Statements that return the column's text (a length() of it does not count)."""
        table, name = column.split(".")
        pattern = re.compile(rf"\b{table}(?:_\d+)?\.{name}\b")
        found = []
        for sql in self.all:
            selected = sql.split("FROM")[0]
            selected = re.sub(r"(octet_length|length\(CAST)\([^)]*\)[^,]*", "", selected)
            if sql.lstrip().upper().startswith("SELECT") and pattern.search(selected):
                found.append(sql)
        return found


@contextlib.contextmanager
def statements(api_env):
    engine = api_env.maker.kw["bind"]
    recorded = Statements()

    def record(_conn, _cursor, sql, *_args):
        recorded.all.append(sql)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield recorded
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.fixture
def tree(api_env):
    """Six issues with a parent, children, relations, comments, labels, milestones, an initiative."""
    with api_env.maker() as s:
        project = TeamService(s).get_project_ref("weather-app", team_id=api_env.wea)
        labels = LabelService(s)
        label = labels.create(api_env.wea, "bug", "#aabbcc", "label text")
        milestone = MilestoneService(s).create(project.id, "M1", description="milestone text")
        issues = LinearIssueService(s)
        parent = issues.create(project.id, "Parent", description="parent text")
        children = [
            issues.create(
                project.id,
                f"Child {n}",
                description=f"text {n}",
                parent_id=parent.id,
                label_ids=[label.id],
                milestone_id=milestone.id,
            )
            for n in range(5)
        ]
        for child in children:
            CommentService(s).create(child.id, f"body of {child.title}", "user", "admin", team_id=api_env.wea)
            RelationService(s).create(child.id, parent.id, "related", "admin", team_id=api_env.wea)
        InitiativeService(s).create(api_env.wea, "Init", content="initiative text")
    return api_env


_NO_TEXT = {
    "issues": "{ issues { nodes { id title } } }",
    "issue": '{ issue(id: "WEA-9001") { id } }',
    "children": "{ issues { nodes { children { nodes { id } } } } }",
    "parent": "{ issues { nodes { parent { id title } } } }",
    "relations": "{ issues { nodes { relations { nodes { issue { id } relatedIssue { id } } } } } }",
    "inverse": "{ issues { nodes { inverseRelations { nodes { issue { id } relatedIssue { id } } } } } }",
    "comments": "{ issues { nodes { comments { nodes { id issue { id } } } } } }",
    "labels": "{ issues { nodes { labels { nodes { name } } } } }",
    "milestones": "{ issues { nodes { projectMilestone { name } project { projectMilestones { nodes { name } } } } } }",
    "project-issues": '{ project(id: "weather-app") { issues { nodes { id } } } }',
    "team": '{ team(id: "WEA") { labels { nodes { name } } projects { nodes { issues { nodes { id } } } } } }',
    "initiatives": "{ initiatives { nodes { name } } }",
    "skipped": "{ issues { nodes { id description @skip(if: true) "
    "comments { nodes { body @include(if: false) } } } } }",
}


@pytest.mark.parametrize("query", list(_NO_TEXT.values()), ids=list(_NO_TEXT))
def test_text_that_is_not_selected_is_not_read(tree, query):
    with statements(tree) as seen:
        tree.gql(query)
    for column in LARGE_COLUMNS:
        assert not seen.reading(column), column


_ONE_QUERY = {
    "issues": ("{ issues { nodes { description } } }", "issues.description", 1),
    "aliases": ("{ a: issues { nodes { description } } b: issues { nodes { description } } }", "issues.description", 2),
    "fragment": (
        "{ issues { nodes { ...F } } } fragment F on Issue { ... on Issue { d: description } }",
        "issues.description",
        1,
    ),
    "project-issues": (
        '{ project(id: "weather-app") { issues { nodes { description } } } }',
        "issues.description",
        1,
    ),
    "children": ("{ issues { nodes { children { nodes { description } } } } }", "issues.description", 1),
    "parent": ("{ issues { nodes { parent { description } } } }", "issues.description", 1),
    "related": (
        "{ issues { nodes { relations { nodes { relatedIssue { description } } } } } }",
        "issues.description",
        1,
    ),
    "comments": ("{ issues { nodes { comments { nodes { body } } } } }", "comments.body", 1),
    "comment-issue": (
        "{ issues { nodes { comments { nodes { issue { description } } } } } }",
        "issues.description",
        1,
    ),
    "labels": ("{ issues { nodes { labels { nodes { description } } } } }", "labels.description", 1),
    "milestone": (
        "{ issues { nodes { projectMilestone { description } } } }",
        "project_milestones.description",
        1,
    ),
    "initiatives": ("{ initiatives { nodes { content } } }", "initiatives.content", 1),
}


@pytest.mark.parametrize("query, column, reads", list(_ONE_QUERY.values()), ids=list(_ONE_QUERY))
def test_selected_text_is_read_once_per_list_not_per_object(tree, query, column, reads):
    with statements(tree) as seen:
        data = tree.gql(query)
    assert len(seen.reading(column)) <= reads, seen.reading(column)
    assert "text" in str(data) or "body of" in str(data)


def test_a_chain_of_relationship_loads_reads_no_text(api_env):
    """A relationship load matches loader options by its whole path, not by the loaded class."""
    with api_env.maker() as s:
        project = TeamService(s).get_project_ref("weather-app", team_id=api_env.wea)
        parent_id = None
        for n in range(4):
            issue = LinearIssueService(s).create(project.id, f"Gen {n}", description="text", parent_id=parent_id)
            parent_id = issue.id
    with statements(api_env) as seen:
        data = api_env.gql('{ issue(id: "WEA-9004") { parent { parent { parent { identifier } } } } }')
    assert data["issue"]["parent"]["parent"]["parent"]["identifier"] == "WEA-9001"
    assert not seen.reading("issues.description")


def test_selected_text_is_still_returned(tree):
    data = tree.gql(
        '{ issue(id: "WEA-9002") { description parent { description } comments { nodes { body } } '
        "labels { nodes { description } } projectMilestone { description } } }"
    )["issue"]
    assert data == {
        "description": "text 0",
        "parent": {"description": "parent text"},
        "comments": {"nodes": [{"body": "body of Child 0"}]},
        "labels": {"nodes": [{"description": "label text"}]},
        "projectMilestone": {"description": "milestone text"},
    }


def test_mutations_still_see_the_old_description(tree):
    update = 'mutation { issueUpdate(id: "WEA-9002", input: {description: "new"}) { issue { description } } }'
    assert tree.gql(update)["issueUpdate"]["issue"]["description"] == "new"
    with tree.maker() as s:
        assert LinearIssueService(s).resolve("WEA-9002", team_id=tree.wea).description == "new"


def test_other_callers_of_the_services_still_load_text(tree):
    tree.gql("{ issues { nodes { id } } }")
    with tree.maker() as s:
        page = IssueSearchService(s).search(tree.wea)
    assert all(issue.description for issue in page.issues)  # detached: nothing was deferred


@pytest.mark.parametrize(
    "query, column",
    [
        ("{ issues { nodes { description } } }", "issues.description"),
        ("{ issues { nodes { comments { nodes { body } } } } }", "comments.body"),
    ],
    ids=["descriptions", "comments"],
)
def test_oversized_text_is_refused_before_it_is_read(api_env, query, column):
    big = "x" * (1024 * 1024)
    with api_env.maker() as s:
        project = TeamService(s).get_project_ref("weather-app", team_id=api_env.wea)
        for n in range(9):
            issue = LinearIssueService(s).create(project.id, f"Big {n}", description=big)
        for _n in range(9):  # all on one issue: one page of comments
            CommentService(s).create(issue.id, big, "user", "admin", team_id=api_env.wea)
    with statements(api_env) as seen:
        body = api_env.gql.error(query, code="RESPONSE_TOO_LARGE")
    assert body["data"] is None
    assert not seen.reading(column), "the text was loaded before the size was checked"


# -- M1: the guard counts what is sent ----------------------------------------------------------


@pytest.mark.parametrize("char", ["\x01", '"', "\n"], ids=["control", "quote", "newline"])
def test_response_guard_counts_escaped_bytes(api_env, char):
    escaped = {"\x01": 6, '"': 2, "\n": 2}[char]
    with api_env.maker() as s:
        project = TeamService(s).get_project_ref("weather-app", team_id=api_env.wea)
        # Half the limit unescaped, over it once escaped.
        length = MAX_RESPONSE_BYTES // escaped + 1024
        LinearIssueService(s).create(project.id, "Escapes", description=char * length)
    body = api_env.gql.error("{ issues { nodes { description } } }", code="RESPONSE_TOO_LARGE")
    assert body["data"] is None


def test_response_guard_counts_long_aliases(api_env):
    with api_env.maker() as s:
        project = TeamService(s).get_project_ref("weather-app", team_id=api_env.wea)
        for n in range(120):
            LinearIssueService(s).create(project.id, f"Issue {n}")
    fields = " ".join(f"a{n}{'x' * 1400}: id" for n in range(60))
    query = "{ issues(first: 250) { nodes { " + fields + " } } }"
    assert len(query) < 100_000
    response = api_env.gql.raw(query)
    assert len(response.content) <= MAX_RESPONSE_BYTES
    assert response.json()["errors"][0]["extensions"]["code"] == "RESPONSE_TOO_LARGE"


def test_text_read_ahead_for_other_parents_is_bounded(api_env):
    """Nested text is read for every parent's page at once, but never more than a response's worth."""
    big = "x" * (1024 * 1024)
    with api_env.maker() as s:
        project = TeamService(s).get_project_ref("weather-app", team_id=api_env.wea)
        for n in range(12):
            issue = LinearIssueService(s).create(project.id, f"Big {n}")
            CommentService(s).create(issue.id, big, "user", "admin", team_id=api_env.wea)
    with statements(api_env) as seen:
        body = api_env.gql.error("{ issues { nodes { comments { nodes { body } } } } }", code="RESPONSE_TOO_LARGE")
    assert body["data"] is None
    # 12 MiB is too much to read ahead, so it goes parent by parent and stops at the limit.
    assert len(seen.reading("comments.body")) <= 8
