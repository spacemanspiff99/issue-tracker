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


def test_cost_limit_boundary(seeded, monkeypatch):
    """A query costing exactly MAX_COST runs; one more is refused (the ceiling is patched to that cost)."""
    import issue_tracker.graphql.limits as limits

    aliases = " ".join(f"a{n}: issues(first:199) {{ nodes {{ id }} }}" for n in range(40))
    exact = "{ " + aliases + " }"
    cost = 40 * (W + 1 + 199 * 2)
    monkeypatch.setattr(limits, "MAX_COST", cost)
    monkeypatch.setattr(limits, "_SATURATED", cost + 1)
    assert _cost(exact) == (3, cost)
    data = seeded.gql(exact)
    assert len(data) == 40 and len(data["a0"]["nodes"]) == 5
    over = "{ " + aliases.replace("a0: issues(first:199)", "a0: issues(first:200)") + " }"  # 2 more
    body = seeded.gql.error(over, code=CODE)
    assert str(cost) in body["errors"][0]["message"]


@pytest.mark.parametrize(
    "query, variables, cost",
    [
        # every leaf value costs 1 per parent object; every object 1; a page of nodes first x that
        ("{ issues { nodes { id } } }", None, W + 1 + 50 * 2),  # first omitted: 50
        ("{ issues(first: 10) { nodes { id } } }", None, W + 1 + 10 * 2),
        ("{ issues(first: 9999) { nodes { id } } }", None, W + 1 + 250 * 2),  # capped like execution
        ("{ issues(first: -5) { nodes { id } } }", None, W + 1),
        ("query($n:Int){ issues(first:$n) { nodes { id } } }", {"n": 7}, W + 1 + 7 * 2),
        ("query($n:Int){ issues(first:$n) { nodes { id } } }", {}, W + 1 + 50 * 2),
        ("query($n:Int = 3){ issues(first:$n) { nodes { id } } }", {}, W + 1 + 3 * 2),
        ("query($n:Int = 3){ issues(first:$n) { nodes { id } } }", {"n": 20}, W + 1 + 20 * 2),
        ("query($n:Int){ issues(first:$n) { nodes { id } } }", {"n": "x"}, W + 1 + 250 * 2),  # not an int
        ("{ viewer { id name } }", None, W + 1 + 2),
        ("{ __typename viewer { __typename } }", None, 1 + W + 1 + 1),
        # aliased leaves each cost 1 per parent object
        ("{ issues(first:10) { nodes { a:description b:description c:title } } }", None, W + 1 + 10 * 4),
        # batch-loaded issue connections cost their objects and leaves only
        ("{ issues(first:2) { nodes { labels(first:3) { nodes { id } } } } }", None, W + 1 + 2 * (1 + 1 + 3 * 2)),
        ("{ issues(first:2) { pageInfo { hasNextPage } nodes { id } } }", None, W + 1 + 2 + 2 * 2),
        # per-parent connections add W per parent object
        ('{ team(id:"WEA") { states { nodes { id } } } }', None, W + 1 + W + 1 + 50 * 2),
        (
            "{ issues(first:2) { nodes { team { projects(first:3) { nodes { id } } } } } }",
            None,
            W + 1 + 2 * (1 + 1 + W + 1 + 3 * 2),
        ),
        # aliases count separately
        ("{ a: issues(first:2) { nodes { id } } b: issues(first:2) { nodes { id } } }", None, 2 * (W + 1 + 4)),
        # a fragment counts once per spread, inline fragments where they appear
        (
            "{ issues(first:2) { nodes { ...F ...F } } } fragment F on Issue { comments(first:3) { nodes { id } } }",
            None,
            W + 1 + 2 * (1 + 2 * (1 + 3 * 2)),
        ),
        ("{ issues(first:2) { nodes { ... on Issue { team { id } } } } }", None, W + 1 + 2 * (1 + 2)),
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
    # per issue: identifier 1, team{key} 2, state{name} 2, labels 1 + 50 x 2, comments 1 + 20 x 4, parent 2
    assert _cost(query) == (6, W + 1 + 50 * (1 + 1 + 2 + 2 + 101 + 81 + 2))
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
    """relay67 set_linear_states.py (trace lines 4-6) is the most expensive real query: 46,001."""
    import json
    from pathlib import Path

    lines = (Path(__file__).parents[1] / "fixtures/linear_traces/relay67.jsonl").read_text().splitlines()
    query = json.loads(lines[3])["graphql"]
    depth, cost = _cost(query, {"prefix": "R67-"})
    # per issue: id identifier title 3, state{name type} 3, labels 1 + 50 x 2,
    # inverseRelations 1 + 50 x (1 + type + issue{identifier title state{type}} 5) = 351
    per_issue = 3 + 3 + 101 + 351
    assert (depth, cost) == (7, W + 1 + 100 * (1 + per_issue)) == (7, 46_001)
    assert cost <= MAX_COST and depth <= MAX_DEPTH


# -- review 2: fragment re-walks, response keys and response size ----------------------------------


def _doubling_chain(n: int) -> str:
    """F0 spreads F1 twice, F1 spreads F2 twice, ...: 2**n expansions of a 1.5 KB query."""
    fragments = " ".join(f"fragment F{i} on Issue {{ ...F{i + 1} ...F{i + 1} }}" for i in range(n))
    return '{ issue(id:"WEA-9001") { ...F0 } } ' + fragments + f" fragment F{n} on Issue {{ id }}"


@pytest.mark.parametrize("n", [20, 24, 40])
def test_fragment_doubling_chain_is_refused_fast(seeded, never_execute, n):
    started = time.monotonic()
    body = seeded.gql.error(_doubling_chain(n), code=CODE)
    assert time.monotonic() - started < 1
    assert body.get("data") is None


def test_each_fragment_is_measured_once(monkeypatch):
    """Even with the ceiling lifted, a 40-level doubling chain is measured in linear time."""
    import issue_tracker.graphql.limits as limits

    monkeypatch.setattr(limits, "MAX_COST", 10**30)
    monkeypatch.setattr(limits, "_SATURATED", 10**30)
    started = time.monotonic()
    depth, cost = _cost(_doubling_chain(40))
    assert time.monotonic() - started < 1
    assert (depth, cost) == (2, W + 1 + 2**40)  # merged keys: the response has one "id"


def test_repeated_and_nested_fragments_are_still_accepted(seeded):
    query = (
        "{ issues(first:5) { nodes { ...I parent { ...I parent { ...I } } children { nodes { ...I } } } } } "
        "fragment I on Issue { ...Ids state { ...S } labels { nodes { name } } } "
        "fragment Ids on Issue { id identifier title } fragment S on WorkflowState { name type }"
    )
    depth, cost = _cost(query)
    assert depth == 7 and cost < MAX_COST
    assert len(seeded.gql(query)["issues"]["nodes"]) == 5


@pytest.mark.parametrize("aliases", [65, 100, 1000, 3000])
def test_alias_floods_are_refused_without_executing(seeded, never_execute, aliases):
    fields = " ".join(f"a{n}:description" for n in range(aliases))
    started = time.monotonic()
    body = seeded.gql.error("{ issues(first:250) { nodes { " + fields + " } } }", code=CODE)
    assert time.monotonic() - started < 2
    assert "more than 64" in body["errors"][0]["message"]


def test_response_keys_are_counted_after_merging_fragments(seeded):
    half = " ".join(f"a{n}:title" for n in range(40))
    other = " ".join(f"b{n}:title" for n in range(40))
    query = (
        "{ issues(first:5) { nodes { ...A ...B } } } "
        f"fragment A on Issue {{ {half} }} fragment B on Issue {{ ... on Issue {{ {other} }} }}"
    )
    seeded.gql.error(query, code=CODE)
    # 64 keys, some repeated across fragments, is fine: repeats merge into one response key.
    keys = " ".join(f"a{n}:title" for n in range(64))
    ok = (
        "{ issues(first:5) { nodes { ...A ...B } } } "
        + f"fragment A on Issue {{ {keys} }} fragment B on Issue {{ {keys} }}"
    )
    assert seeded.gql.raw(ok).json().get("errors") is None


def test_field_visit_budget(seeded, never_execute):
    """64 x (1 + 62 + 2 x (1 + 63)) = 12,224 field nodes, each selection set within 64 keys."""
    leaves62 = " ".join(f"l{n}:id" for n in range(62))
    leaves63 = " ".join(f"l{n}:id" for n in range(63))
    issue = 'issue(id:"WEA-9001") { ' + leaves62 + " p:parent { " + leaves63 + " } q:parent { " + leaves63 + " } }"
    query = "{ " + " ".join(f"r{n}:{issue}" for n in range(64)) + " }"
    assert len(query) < 100_000
    body = seeded.gql.error(query, code=CODE)
    assert "fields once fragments are expanded" in body["errors"][0]["message"]


def test_response_size_guard_stops_execution(api_env):
    """Unbounded text (descriptions) can make a cheap query huge: execution stops past 8 MiB."""
    with api_env.maker() as s:
        project = TeamService(s).get_project_ref("weather-app", team_id=api_env.wea)
        for n in range(3):
            LinearIssueService(s).create(project.id, f"Big {n}", description="x" * (1024 * 1024))
    query = "{ issues { nodes { a:description b:description c:description } } }"
    assert _cost(query)[1] < MAX_COST
    started = time.monotonic()
    response = api_env.gql.raw(query)
    assert response.status_code == 200 and time.monotonic() - started < 10
    body = response.json()
    assert body["data"] is None and [e["extensions"]["code"] for e in body["errors"]] == ["RESPONSE_TOO_LARGE"]
    assert len(response.content) < 1000
    # Two copies of each (6 MiB) are under the limit and come back whole.
    data = api_env.gql("{ issues { nodes { a:description b:description } } }")
    assert sum(len(n["a"]) + len(n["b"]) for n in data["issues"]["nodes"]) == 6 * 1024 * 1024
