"""Query depth and worst-case size limits (issue 0197 review, blocker 1).

The type graph has cycles (Issue.team -> Team.projects -> Project.issues -> Issue.team), so a
short query could ask for exponentially many objects. Queries past MAX_DEPTH or MAX_COST are
validation errors (HTTP 200, code QUERY_TOO_COMPLEX) and never execute. W below is ROUND_TRIP, the
extra cost of a field that runs its own query per parent object.
"""

from __future__ import annotations

import time

import pytest

import issue_tracker.graphql.schema as schema_module
from issue_tracker.graphql.limits import MAX_COST, MAX_DEPTH, ROUND_TRIP, measure
from issue_tracker.graphql.schema import get_schema
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.teams import TeamService

CODE = "QUERY_TOO_COMPLEX"
W = ROUND_TRIP
ISSUE = "id identifier title"
# The reviewer's cycle: each level multiplies by 50 projects x 50 issues.
CYCLE_2 = (
    "{ issues { nodes { team { projects { nodes { issues { nodes { team { projects { nodes { "
    "issues { nodes { id } } } } } } } } } } } } }"
)
CYCLE_3 = (
    "{ issues(first:250) { nodes { team { projects { nodes { issues(first:250) { nodes { team { projects { nodes { "
    "issues(first:250) { nodes { team { projects { nodes { issues { nodes { id } } } } } } } } } } } } } } } } } }"
)


def _cost(query: str, variables: dict | None = None) -> tuple[int, int]:
    from graphql import parse

    [(_, depth, nodes)] = measure(get_schema(), parse(query), variables)
    return depth, nodes


@pytest.fixture
def seeded(api_env):
    with api_env.maker() as s:
        project = TeamService(s).get_project_ref("weather-app", team_id=api_env.wea)
        for n in range(5):
            LinearIssueService(s).create(project.id, f"Issue {n}")
    return api_env


@pytest.fixture
def never_execute(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a query past the limits reached execution")

    monkeypatch.setattr(schema_module, "execute", refuse)


@pytest.mark.parametrize("query", [CYCLE_2, CYCLE_3], ids=["cycle-depth-2", "cycle-depth-3"])
def test_cyclic_queries_are_refused_before_execution(seeded, never_execute, query):
    started = time.monotonic()
    body = seeded.gql.error(query, code=CODE)
    assert time.monotonic() - started < 2
    assert body.get("data") is None
    [error] = body["errors"]
    assert set(error) <= {"message", "extensions", "locations"} and "Traceback" not in error["message"]


def test_depth_limit_boundary(seeded):
    def chain(levels: int) -> str:  # issue { parent { ... { id } } }: depth = levels + 2
        return '{ issue(id:"WEA-9001") { ' + "parent { " * levels + "id" + " }" * levels + " } }"

    assert _cost(chain(MAX_DEPTH - 2))[0] == MAX_DEPTH
    assert seeded.gql(chain(MAX_DEPTH - 2))["issue"]["parent"] is None
    body = seeded.gql.error(chain(MAX_DEPTH - 1), code=CODE)
    assert "deep" in body["errors"][0]["message"]


def test_cost_limit_boundary_with_aliases(seeded):
    # Each alias is a root query (W) + 1 connection + 199 issues = 250; 100 of them is exactly MAX_COST.
    assert W + 1 + 199 == 250 and MAX_COST == 100 * 250
    aliases = " ".join(f"a{n}: issues(first:199) {{ nodes {{ id }} }}" for n in range(100))
    exact = "{ " + aliases + " }"
    assert _cost(exact) == (3, MAX_COST)
    data = seeded.gql(exact)
    assert len(data) == 100 and len(data["a0"]["nodes"]) == 5
    over = "{ " + aliases.replace("a0: issues(first:199)", "a0: issues(first:200)") + " }"  # one more
    body = seeded.gql.error(over, code=CODE)
    assert str(MAX_COST) in body["errors"][0]["message"]


@pytest.mark.parametrize(
    "query, variables, cost",
    [
        ("{ issues { nodes { id } } }", None, W + 1 + 50),  # first omitted: 50
        ("{ issues(first: 10) { nodes { id } } }", None, W + 1 + 10),
        ("{ issues(first: 9999) { nodes { id } } }", None, W + 1 + 250),  # capped like execution
        ("{ issues(first: -5) { nodes { id } } }", None, W + 1),
        ("query($n:Int){ issues(first:$n) { nodes { id } } }", {"n": 7}, W + 1 + 7),
        ("query($n:Int){ issues(first:$n) { nodes { id } } }", {}, W + 1 + 50),
        ("query($n:Int = 3){ issues(first:$n) { nodes { id } } }", {}, W + 1 + 3),
        ("query($n:Int = 3){ issues(first:$n) { nodes { id } } }", {"n": 20}, W + 1 + 20),
        ("query($n:Int){ issues(first:$n) { nodes { id } } }", {"n": "x"}, W + 1 + 250),  # not an int
        ("{ viewer { id name } }", None, W + 1),
        # batch-loaded issue connections cost their objects only
        ("{ issues(first:2) { nodes { labels(first:3) { nodes { id } } } } }", None, W + 1 + 2 + 2 + 6),
        ("{ issues(first:2) { pageInfo { hasNextPage } nodes { id } } }", None, W + 1 + 1 + 2),
        # per-parent connections add W per parent object
        ('{ team(id:"WEA") { states { nodes { id } } } }', None, W + 1 + W + 1 + 50),
        (
            "{ issues(first:2) { nodes { team { projects(first:3) { nodes { id } } } } } }",
            None,
            W + 1 + 2 + 2 + 2 * W + 2 + 6,
        ),
        # aliases count separately
        ("{ a: issues(first:2) { nodes { id } } b: issues(first:2) { nodes { id } } }", None, 2 * (W + 3)),
        # a fragment counts once per spread, inline fragments where they appear
        (
            "{ issues(first:2) { nodes { ...F ...F } } } fragment F on Issue { comments(first:3) { nodes { id } } }",
            None,
            W + 1 + 2 + 2 * (2 + 6),
        ),
        ("{ issues(first:2) { nodes { ... on Issue { team { id } } } } }", None, W + 1 + 2 + 2),
    ],
)
def test_cost_estimate(query, variables, cost):
    assert _cost(query, variables)[1] == cost


def test_fragments_and_inline_fragments_cannot_hide_cost(seeded, never_execute):
    fragment = (
        "{ issues(first:250) { nodes { ...T } } } "
        "fragment T on Issue { team { ... on Team { projects(first:250) { nodes { ...P } } } } } "
        "fragment P on Project { issues(first:250) { nodes { id } } }"
    )
    seeded.gql.error(fragment, code=CODE)
    cyclic = (
        "{ issues { nodes { ...A } } } fragment A on Issue { parent { ...B } } fragment B on Issue { parent { ...A } }"
    )
    body = seeded.gql.error(cyclic, code="GRAPHQL_VALIDATION_FAILED")  # NoFragmentCycles; no endless walk
    assert body.get("data") is None and "within itself" in str(body["errors"])


def test_legitimate_nested_queries_still_run(seeded):
    query = (
        "{ issues(first:50) { nodes { identifier team { key } state { name } labels { nodes { name } } "
        "comments(first:20) { nodes { body user { name } } } parent { identifier } } } }"
    )
    assert _cost(query) == (6, W + 1 + 50 * 4 + 50 * 50 + 50 + 50 * 20 * 2 + 50)
    data = seeded.gql(query)
    assert len(data["issues"]["nodes"]) == 5
    data = seeded.gql(
        '{ team(id:"WEA") { states { nodes { name } } labels { nodes { name } } '
        "projects { nodes { name issues(first:20) { nodes { identifier } } } } } }"
    )
    assert {p["name"] for p in data["team"]["projects"]["nodes"]} == {"weather-app", "Relay67"}


def test_limits_apply_to_every_operation_in_the_document(seeded, never_execute):
    query = "query Small { viewer { id } } query Big " + CYCLE_2
    response = seeded.gql.raw(query)
    assert response.status_code == 200
    assert CODE in [e["extensions"]["code"] for e in response.json()["errors"]]


def test_unknown_fields_still_get_the_normal_validation_error(seeded):
    body = seeded.gql.error("{ issues { nodes { nope { id } } } }", code="GRAPHQL_VALIDATION_FAILED")
    assert CODE not in [e["extensions"]["code"] for e in body["errors"]]


def test_heaviest_trace_query_is_admitted():
    """relay67 set_linear_states.py (trace lines 4-6) is the most expensive real query: 20,451."""
    import json
    from pathlib import Path

    lines = (Path(__file__).parents[1] / "fixtures/linear_traces/relay67.jsonl").read_text().splitlines()
    query = json.loads(lines[3])["graphql"]
    depth, cost = _cost(query, {"prefix": "R67-"})
    assert (depth, cost) == (7, 1 + W + 100 * 4 + 100 * 50 * 4) == (7, 20_451)
    assert cost <= MAX_COST and depth <= MAX_DEPTH
