"""PostgreSQL-only defect classes through /graphql (issue 0197; IT-3, IT-4).

SQLite accepts what PostgreSQL rejects: over-long VARCHAR values, NUL bytes in text, integers
beyond INTEGER. Each must come back as a GraphQL error (HTTP 200, never INTERNAL_SERVER_ERROR) on
both backends, and must not write anything. The gate runs this file on SQLite and on PostgreSQL.
"""

from __future__ import annotations

import pytest

from issue_tracker.domain.models import Issue, Label
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.teams import TeamService

CREATE = "mutation($i:IssueCreateInput!){ issueCreate(input:$i){ success issue { title } } }"
UPDATE = "mutation($id:String!,$i:IssueUpdateInput!){ issueUpdate(id:$id, input:$i){ success issue { title } } }"


@pytest.fixture
def ids(api_env):
    with api_env.maker() as s:
        project = TeamService(s).get_project_ref("weather-app", team_id=api_env.wea)
        LinearIssueService(s).create(project.id, "Existing")  # WEA-9001
    data = api_env.gql('{ team(id:"WEA") { id } project(id:"weather-app") { id } }')
    return {"team": data["team"]["id"], "project": data["project"]["id"]}


def _new(ids, **extra):
    return {"i": {"teamId": ids["team"], "projectId": ids["project"], "title": "t", **extra}}


def test_title_is_capped_at_the_column_width(api_env, ids):
    assert api_env.gql(CREATE, _new(ids, title="x" * 240))["issueCreate"]["issue"]["title"] == "x" * 240
    api_env.gql.error(CREATE, _new(ids, title="x" * 241), code="INVALID_INPUT")
    api_env.gql.error(UPDATE, {"id": "WEA-9001", "i": {"title": "y" * 241}}, code="INVALID_INPUT")
    api_env.gql.error(CREATE, _new(ids, title="   "), code="INVALID_INPUT")
    with api_env.maker() as s:
        assert sorted(len(i.title) for i in s.query(Issue)) == [8, 240]


@pytest.mark.parametrize(
    "query, variables",
    [
        ('mutation { issueLabelCreate(input:{name:"%s"}) { success } }' % ("n" * 81), None),
        ('mutation { issueLabelCreate(input:{name:"ok", color:"%s"}) { success } }' % ("#" * 500), None),
        ('mutation { initiativeCreate(input:{name:"%s"}) { success } }' % ("n" * 161), None),
        ('mutation { initiativeCreate(input:{name:"ok", description:"%s"}) { success } }' % ("d" * 256), None),
        ('mutation { initiativeCreate(input:{name:"ok", status:"%s"}) { success } }' % ("s" * 50), None),
        (
            'mutation { attachmentCreate(input:{issueId:"WEA-9001", url:"https://e.com", title:"%s"}) { success } }'
            % ("t" * 251),
            None,
        ),
        (
            'mutation { attachmentCreate(input:{issueId:"WEA-9001", url:"https://e.com/%s", title:"t"}) { success } }'
            % ("u" * 3000),
            None,
        ),
        ('mutation { fileUpload(contentType:"%s", filename:"f.png", size:1) { success } }' % ("c" * 500), None),
        ("query($i:String!){ team(id:$i) { id } }", {"i": "K" * 5000}),
        ("query($i:String!){ project(id:$i) { id } }", {"i": "p" * 5000}),
        ("query($i:String!){ issue(id:$i) { id } }", {"i": "WEA-" + "9" * 40}),
        ("query($i:String!){ issue(id:$i) { id } }", {"i": "W" * 400 + "-1"}),
        ("query($i:String!){ initiative(id:$i) { id } }", {"i": "i" * 5000}),
        ("mutation($i:String!){ issueRelationDelete(id:$i) { success } }", {"i": "r" * 5000}),
    ],
)
def test_over_long_values_are_errors_not_500(api_env, ids, query, variables):
    body = api_env.gql.error(query, variables)
    assert body["data"] is None
    with api_env.maker() as s:
        assert s.query(Label).count() == 0


def test_long_filter_values_match_nothing(api_env, ids):
    query = "query($f:IssueFilter){ issues(filter:$f){ nodes { id } } }"
    for spec in (
        {"title": {"eq": "t" * 5000}},
        {"title": {"startsWith": "t" * 5000}},
        {"labels": {"name": {"in": ["l" * 5000]}}},
        {"team": {"key": {"eq": "K" * 5000}}},
        {"projectMilestone": {"name": {"eq": "m" * 5000}}},
        {"state": {"name": {"eq": "s" * 5000}}},
    ):
        assert api_env.gql(query, {"f": spec})["issues"]["nodes"] == [], spec


NUL_CASES = [
    ("query($i:String!){ issue(id:$i) { id } }", {"i": "WEA-9001\x00"}),
    ("query($i:String!){ team(id:$i) { id } }", {"i": "WEA\x00"}),
    ("query($i:String!){ project(id:$i) { id } }", {"i": "weather-app\x00"}),
    ("query($f:IssueFilter){ issues(filter:$f) { nodes { id } } }", {"f": {"title": {"startsWith": "a\x00"}}}),
    ("query($f:IssueFilter){ issues(filter:$f) { nodes { id } } }", {"f": {"labels": {"name": {"in": ["\x00"]}}}}),
    ("query($a:String){ issues(after:$a) { nodes { id } } }", {"a": "\x00"}),
    (CREATE, None),  # filled in below with a NUL title
    (UPDATE, {"id": "WEA-9001", "i": {"description": "d\x00"}}),
    (
        "mutation($i:CommentCreateInput!){ commentCreate(input:$i){ success } }",
        {"i": {"issueId": "WEA-9001", "body": "\x00"}},
    ),
    ("mutation($i:IssueLabelCreateInput!){ issueLabelCreate(input:$i){ success } }", {"i": {"name": "a\x00b"}}),
    ('mutation($c:String!){ fileUpload(contentType:$c, filename:"f.png", size:1){ success } }', {"c": "image/png\x00"}),
    ('mutation($f:String!){ fileUpload(contentType:"image/png", filename:$f, size:1){ success } }', {"f": "a\x00.png"}),
    ("mutation($i:InitiativeCreateInput!){ initiativeCreate(input:$i){ success } }", {"i": {"name": "x\x00"}}),
    (
        "mutation($i:AttachmentCreateInput!){ attachmentCreate(input:$i){ success } }",
        {"i": {"issueId": "WEA-9001", "url": "https://e.com/\x00", "title": "t"}},
    ),
]


@pytest.mark.parametrize("case", range(len(NUL_CASES)))
def test_nul_bytes_in_any_argument_are_refused(api_env, ids, case):
    query, variables = NUL_CASES[case]
    if variables is None:
        variables = _new(ids, title="bad\x00title")
    body = api_env.gql.error(query, variables, code="INVALID_INPUT")
    assert body.get("data") is None
    # The same NUL written as a GraphQL string escape in the query text is refused too.
    literal = api_env.gql.error('{ issue(id:"WEA-9001\\u0000") { id } }', code="INVALID_INPUT")
    assert literal["data"] is None
    with api_env.maker() as s:
        assert s.query(Issue).count() == 1 and s.query(Label).count() == 0


@pytest.mark.parametrize(
    "query, variables",
    [
        ("query($n:Int){ issues(first:$n) { nodes { id } } }", {"n": 2**31}),
        ("query($n:Int){ issues(first:$n) { nodes { id } } }", {"n": -(2**31) - 1}),
        ("{ issues(first: 99999999999) { nodes { id } } }", None),
        (CREATE, None),  # priority 2**31, filled in below
        (UPDATE, {"id": "WEA-9001", "i": {"priority": 99}}),
        (UPDATE, {"id": "WEA-9001", "i": {"priority": -1}}),
        (
            'mutation($s:Int!){ fileUpload(contentType:"image/png", filename:"f.png", size:$s){ success } }',
            {"s": 2**40},
        ),
        ("query($i:String!){ issue(id:$i) { id } }", {"i": f"WEA-{2**31}"}),
        ("query($i:String!){ issue(id:$i) { id } }", {"i": f"WEA-{2**63}"}),
        ("query($i:String!){ issue(id:$i) { id } }", {"i": "WEA-" + "9" * 5000}),  # int-conversion limit
        ("query($i:String!){ issue(id:$i) { id } }", {"i": "WEA-" + "0" * 5000 + "1"}),
    ],
)
def test_out_of_range_integers_are_errors_not_500(api_env, ids, query, variables):
    if variables is None and query == CREATE:
        variables = _new(ids, priority=2**31)
    api_env.gql.error(query, variables)


def test_out_of_range_numbers_in_filters_match_nothing(api_env, ids):
    query = "query($f:IssueFilter){ issues(filter:$f){ nodes { identifier } } }"
    for spec in ({"number": {"eq": 1e300}}, {"number": {"in": [2**31, -1, 0.5]}}, {"priority": {"in": [1e300]}}):
        assert api_env.gql(query, {"f": spec})["issues"]["nodes"] == []
    assert api_env.gql(query, {"f": {"number": {"eq": 9001}}})["issues"]["nodes"] == [{"identifier": "WEA-9001"}]


def test_non_finite_floats_are_refused(api_env, ids):
    """Python's json module accepts NaN and Infinity; graphql-core's Float input coercion refuses them."""
    for token in ("NaN", "Infinity", "-Infinity"):
        content = (
            '{"query": "mutation($s:Float){ issueUpdate(id:\\"WEA-9001\\", input:{sortOrder:$s}){ success } }",'
            ' "variables": {"s": ' + token + "}}"
        )
        response = api_env.client.post(
            "/graphql", content=content, headers={"Authorization": api_env.key_a, "Content-Type": "application/json"}
        )
        assert response.status_code == 200 and response.json()["errors"], token
    with api_env.maker() as s:
        assert s.query(Issue).one().sort_order == 0.0


def test_huge_sort_order_round_trips(api_env, ids):
    api_env.gql(UPDATE, {"id": "WEA-9001", "i": {"sortOrder": 1e300}})
    assert api_env.gql('{ issue(id:"WEA-9001") { sortOrder } }')["issue"]["sortOrder"] == 1e300
    api_env.gql(UPDATE, {"id": "WEA-9001", "i": {"sortOrder": 2**60}})
    value = api_env.gql('{ issue(id:"WEA-9001") { sortOrder } }')["issue"]["sortOrder"]
    assert value == 2**60  # large whole floats stay floats in JSON (beyond 2**53 an int would mislead)


def test_bad_dates_are_errors(api_env, ids):
    for value in ("2026-02-30", "tomorrow", "2026-1-1", "9" * 40):
        api_env.gql.error(
            'mutation($d:TimelessDate){ initiativeCreate(input:{name:"x", targetDate:$d}){ success } }', {"d": value}
        )
    data = api_env.gql(
        'mutation { initiativeCreate(input:{name:"x", targetDate:"2027-02-28"}) { initiative { targetDate } } }'
    )
    assert data["initiativeCreate"]["initiative"]["targetDate"] == "2027-02-28"


def test_deeply_nested_query_is_an_error_not_500(api_env, ids):
    query = '{ issue(id:"WEA-9001") { ' + "parent { " * 400 + "id" + " }" * 400 + " } }"
    response = api_env.gql.raw(query)
    assert response.status_code == 200
    codes = [e["extensions"]["code"] for e in response.json().get("errors", [])]
    assert "INTERNAL_SERVER_ERROR" not in codes
    huge = api_env.client.post(
        "/graphql", content=b"{" + b" " * (3 * 1024 * 1024) + b"}", headers={"Authorization": api_env.key_a}
    )
    assert huge.status_code == 413


def test_identifier_with_thousands_of_digits_is_not_found(api_env, ids):
    """int() of more than 4300 digits raises ValueError; it must be NOT_FOUND, not a 500."""
    for value in ("WEA-" + "9" * 5000, "wea-" + "1" * 4301, "WEA-" + "0" * 5000 + "1"):
        body = api_env.gql.error("query($i:String!){ issue(id:$i) { id } }", {"i": value}, code="NOT_FOUND")
        assert body["data"] is None
    # Leading zeros still name the issue, however many there are.
    for value in ("WEA-0009001", "WEA-" + "0" * 5000 + "9001"):
        data = api_env.gql("query($i:String!){ issue(id:$i) { identifier } }", {"i": value})
        assert data["issue"]["identifier"] == "WEA-9001"


def test_body_cap_applies_while_streaming(api_env, ids):
    """The 2 MiB cap is enforced on a declared length and on chunked bodies, before buffering it all."""
    sent = []

    def chunks():
        for _ in range(64):  # 64 x 64 KiB = 4 MiB, chunked (no Content-Length)
            sent.append(1)
            yield b" " * 65536

    response = api_env.client.post(
        "/graphql", content=chunks(), headers={"Authorization": api_env.key_a, "Content-Type": "application/json"}
    )
    assert response.status_code == 413
    declared = api_env.client.post(
        "/graphql",
        content=b"{}",
        headers={"Authorization": api_env.key_a, "Content-Length": str(10**15), "Content-Type": "application/json"},
    )
    assert declared.status_code == 413
    # Unauthenticated bodies are refused before they are read at all.
    assert api_env.client.post("/graphql", content=chunks()).status_code == 401


def test_label_ids_are_capped_per_mutation(api_env, ids):
    too_many = [f"00000000-0000-4000-8000-{n:012d}" for n in range(101)]
    for query, variables in (
        (CREATE, _new(ids, labelIds=too_many)),
        (UPDATE, {"id": "WEA-9001", "i": {"labelIds": too_many}}),
    ):
        body = api_env.gql.error(query, variables, code="INVALID_INPUT")
        assert "at most 100" in body["errors"][0]["message"]
