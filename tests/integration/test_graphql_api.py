"""POST /graphql behaviour beyond the trace replay (ADR 0204 §4, §5, §7; issue 0197; IT-4, IT-5)."""

from __future__ import annotations

import io
import logging
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from issue_tracker.domain.models import Issue
from issue_tracker.services.comments import CommentService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.pagination import encode_cursor
from issue_tracker.services.teams import TeamService

ISSUES = (
    "query($f:IssueFilter,$n:Int,$a:String,$o:PaginationOrderBy){issues(filter:$f,first:$n,after:$a,orderBy:$o)"
    "{pageInfo{hasNextPage hasPreviousPage startCursor endCursor} nodes{identifier title}}}"
)


def _seed(env, count=3, project="weather-app", **kwargs):
    with env.maker() as s:
        p = TeamService(s).get_project_ref(project, team_id=env.wea)
        return [LinearIssueService(s).create(p.id, f"Issue {n:03d}", **kwargs).number for n in range(count)]


def _idents(data):
    return [n["identifier"] for n in data["issues"]["nodes"]]


# -- transport, auth and errors -----------------------------------------------------------------


def test_bad_key_is_401_with_authentication_error_body(api_env):
    for headers in ({}, {"Authorization": "it_wrong"}, {"Authorization": "Bearer "}):
        response = api_env.gql.raw("{ viewer { name } }", headers=headers)
        assert response.status_code == 401
        assert response.json() == {
            "errors": [{"message": "Authentication required", "extensions": {"code": "AUTHENTICATION_ERROR"}}]
        }


def test_session_cookie_is_not_accepted(api_env):
    client = TestClient(api_env.client.app)
    assert client.post("/setup", data={"username": "admin", "password": "secret"}).status_code in (200, 303)
    response = client.post("/graphql", json={"query": "{ viewer { name } }"})
    assert response.status_code == 401  # a logged-in browser session alone never authenticates


def test_query_and_validation_errors_are_http_200(api_env):
    parse = api_env.gql.error("{ viewer { name ", code="GRAPHQL_PARSE_FAILED")
    unknown_field = api_env.gql.error("{ issues { nodes { estimate } } }", code="GRAPHQL_VALIDATION_FAILED")
    unknown_filter = api_env.gql.error('{ issues(filter:{assignee:{id:{eq:"x"}}}) { nodes { id } } }')
    wrong_variable_type = api_env.gql.error("query($n:Float){ issues(first:$n){ nodes { id } } }")
    bad_variable = api_env.gql.error("query($n:Int){ issues(first:$n){ nodes { id } } }", {"n": "ten"})
    for body in (parse, unknown_field, unknown_filter, wrong_variable_type):
        assert "data" not in body or body["data"] is None
    assert bad_variable["data"] is None


@pytest.mark.parametrize(
    "content, status",
    [
        (b"not json", 400),
        (b"[1, 2]", 200),
        (b'{"query": 5}', 200),
        (b'{"query": "{viewer{name}}", "variables": [1]}', 200),
    ],
)
def test_malformed_bodies_are_errors_not_500(api_env, content, status):
    response = api_env.client.post(
        "/graphql", content=content, headers={"Authorization": api_env.key_a, "Content-Type": "application/json"}
    )
    assert response.status_code == status and response.json()["errors"]


def test_unknown_or_missing_ids_are_not_found_with_null_data(api_env):
    for query in (
        '{ issue(id:"WEA-1") { id } }',
        '{ issue(id:"00000000-0000-4000-8000-000000000000") { id } }',
        '{ issue(id:"not an id") { id } }',
        '{ team(id:"NOPE") { id } }',
        '{ project(id:"no such project") { id } }',
        '{ initiative(id:"00000000-0000-4000-8000-000000000000") { id } }',
    ):
        body = api_env.gql.error(query, code="NOT_FOUND")
        assert body["data"] is None


def test_viewer_is_the_key(api_env):
    data = api_env.gql("{ viewer { id name displayName email } }")
    assert data["viewer"]["name"] == data["viewer"]["displayName"] == "weather-app"
    assert data["viewer"]["email"] is None


# -- lookups, scalars, urls ---------------------------------------------------------------------


def test_lookups_by_uuid_or_key(api_env):
    _seed(api_env, 1)
    team = api_env.gql('{ team(id:"wea") { id key } }')["team"]
    assert api_env.gql("query($t:String!){ team(id:$t) { key } }", {"t": team["id"]})["team"]["key"] == "WEA"
    issue = api_env.gql('{ issue(id:"WEA-9001") { id identifier number url } }')["issue"]
    assert issue["number"] == 9001 and isinstance(issue["number"], int)
    assert issue["url"] == "http://testserver/i/WEA-9001"
    by_uuid = api_env.gql("query($i:String!){ issue(id:$i) { identifier } }", {"i": issue["id"].upper()})
    assert by_uuid["issue"]["identifier"] == "WEA-9001"
    project = api_env.gql('{ project(id:"weather-app") { id name state teams { nodes { key } } } }')["project"]
    assert project["teams"]["nodes"] == [{"key": "WEA"}]
    again = api_env.gql("query($p:String!){ project(id:$p) { name } }", {"p": project["id"]})
    assert again["project"]["name"] == "weather-app"


def test_float_and_datetime_serialization(api_env):
    [number] = _seed(api_env, 1, priority=3)
    data = api_env.gql('{ issue(id:"WEA-9001") { number priority sortOrder createdAt updatedAt state { position } } }')[
        "issue"
    ]
    for key in ("number", "priority", "sortOrder"):
        assert type(data[key]) is int, key
    assert type(data["state"]["position"]) is int
    for key in ("createdAt", "updatedAt"):
        parsed = datetime.strptime(data[key], "%Y-%m-%dT%H:%M:%S.%fZ")
        assert data[key].endswith("Z") and len(data[key].split(".")[1]) == 4  # 3 digits + Z
        assert abs(parsed.replace(tzinfo=UTC) - datetime.now(UTC)) < timedelta(minutes=5)
    api_env.gql('mutation { issueUpdate(id:"WEA-9001", input:{sortOrder: 2.25}) { success } }')
    assert api_env.gql('{ issue(id:"WEA-9001") { sortOrder } }')["issue"]["sortOrder"] == 2.25


def test_comment_author_mapping_and_url(api_env):
    _seed(api_env, 1)
    with api_env.maker() as s:
        issue = LinearIssueService(s).get_by_identifier("WEA-9001")
        for kind, name in (("user", "owner"), ("api_key", "api-key:ci"), ("bot", "GitHub")):
            CommentService(s).create(issue.id, f"by {kind}", kind, name)
    nodes = api_env.gql(
        '{ issue(id:"WEA-9001") { comments { nodes { id body url user { id name displayName email } '
        "botActor { name } issue { identifier } } } } }"
    )["issue"]["comments"]["nodes"]
    by_body = {n["body"]: n for n in nodes}
    assert by_body["by bot"]["user"] is None and by_body["by bot"]["botActor"] == {"name": "GitHub"}
    for kind, name in (("user", "owner"), ("api_key", "api-key:ci")):
        node = by_body[f"by {kind}"]
        assert node["botActor"] is None
        assert node["user"]["name"] == node["user"]["displayName"] == name and node["user"]["email"] is None
    first = nodes[0]
    assert first["url"] == f"http://testserver/i/WEA-9001#comment-{first['id']}"
    assert first["issue"] == {"identifier": "WEA-9001"}


def test_graphql_writes_record_the_api_key_actor(api_env):
    _seed(api_env, 1)
    api_env.gql('mutation { issueUpdate(id:"WEA-9001", input:{title:"Renamed"}) { success } }')
    api_env.gql('mutation { commentCreate(input:{issueId:"WEA-9001", body:"hi"}) { success } }')
    with api_env.maker() as s:
        from issue_tracker.domain.models import Comment, IssueEvent

        actors = {e.actor for e in s.query(IssueEvent).filter(IssueEvent.event_type.in_(["updated", "comment"]))}
        assert actors == {"api-key:weather-app"}
        assert s.query(Comment).one().author_kind == "api_key"


def test_issue_permalink_route(api_env):
    _seed(api_env, 1)
    anonymous = TestClient(api_env.client.app)
    assert anonymous.get("/i/WEA-9001", follow_redirects=False).headers["location"] == "/login"
    client = TestClient(api_env.client.app)
    client.post("/setup", data={"username": "admin", "password": "secret"})
    response = client.get("/i/WEA-9001", follow_redirects=False)
    with api_env.maker() as s:
        issue_id = LinearIssueService(s).get_by_identifier("WEA-9001").id
    assert response.status_code == 302 and response.headers["location"] == f"/issues/{issue_id}"
    page = client.get(response.headers["location"])
    assert page.status_code == 200 and "Issue 000" in page.text  # the redirect target renders a Linear issue
    long_number = "WEA-" + "9" * 5000  # past Python's int-conversion limit
    for missing in ("WEA-1", "WEA-99999999999999", "NOPE-1", "garbage", "WEA-%00", "W" * 300 + "-1", long_number):
        assert client.get(f"/i/{missing}", follow_redirects=False).status_code == 404, missing


# -- pagination and ordering ---------------------------------------------------------------------


def test_default_order_is_created_at_newest_first_and_first_defaults_to_50(api_env):
    _seed(api_env, 55)
    data = api_env.gql(ISSUES)
    assert len(data["issues"]["nodes"]) == 50 and data["issues"]["pageInfo"]["hasNextPage"] is True
    assert _idents(data)[0] == "WEA-9055" and _idents(data)[-1] == "WEA-9006"
    rest = api_env.gql(ISSUES, {"a": data["issues"]["pageInfo"]["endCursor"]})
    assert _idents(rest) == [f"WEA-{n}" for n in range(9005, 9000, -1)]
    assert rest["issues"]["pageInfo"]["hasNextPage"] is False and rest["issues"]["pageInfo"]["hasPreviousPage"] is True


def test_first_is_capped_at_250_and_negative_is_an_error(api_env):
    _seed(api_env, 260)
    assert len(api_env.gql(ISSUES, {"n": 1000})["issues"]["nodes"]) == 250
    assert api_env.gql(ISSUES, {"n": 0})["issues"]["nodes"] == []
    api_env.gql.error(ISSUES, {"n": -1}, code="INVALID_INPUT")


def test_order_by_updated_at_and_cursor_walk_has_no_gaps(api_env):
    _seed(api_env, 7)
    api_env.gql('mutation { issueUpdate(id:"WEA-9002", input:{title:"touched"}) { success } }')
    seen, after = [], None
    while True:
        data = api_env.gql(ISSUES, {"n": 2, "a": after, "o": "updatedAt"})["issues"]
        seen.extend(n["identifier"] for n in data["nodes"])
        if not data["pageInfo"]["hasNextPage"]:
            break
        after = data["pageInfo"]["endCursor"]
    assert seen[0] == "WEA-9002" and sorted(seen) == [f"WEA-{n}" for n in range(9001, 9008)]


def _b64(value) -> str:
    import base64
    import json

    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "cursor",
    [
        "garbage!!",
        "x" * 600,
        _b64([]),
        _b64({"t": 1, "a": 2, "b": 3}),
        _b64(["t", "not a date", 1]),
        _b64(["t", "2026-01-01T00:00:00+00:00", 9_999_999_999_999]),  # id beyond INTEGER
        _b64(["t", "2026-01-01T00:00:00+00:00", -1]),
        _b64(["t", "2026-01-01T00:00:00+00:00", True]),
        _b64(["t", "0001-01-01T00:00:00+05:00", 1]),  # leaves datetime's range when moved to UTC
        _b64(["t", "9999-12-31T23:59:59-05:00", 1]),
        _b64(["n", 1, 1]),  # a number where issues sort by datetime
        _b64(["s", "a\x00b", 1]),
        "\u00e9t\u00e9",
    ],
)
def test_malformed_cursors_are_errors_not_500(api_env, cursor):
    _seed(api_env, 2)
    body = api_env.gql.error(ISSUES, {"a": cursor}, code="INVALID_INPUT")
    assert body["data"] is None
    # Every other connection decodes cursors the same way: an error or a page, never a 500.
    for query in (
        'query($a:String){ issue(id:"WEA-9001") { comments(after:$a) { nodes { id } } } }',
        "query($a:String){ teams(after:$a) { nodes { id } } }",
        'query($a:String){ team(id:"WEA") { states(after:$a) { nodes { id } } labels(after:$a) { nodes { id } } } }',
        'query($a:String){ project(id:"Relay67") { issues(after:$a) { nodes { id } } } }',
    ):
        response = api_env.gql.raw(query, {"a": cursor})
        assert response.status_code == 200
        codes = [e["extensions"]["code"] for e in response.json().get("errors", [])]
        assert "INTERNAL_SERVER_ERROR" not in codes


def test_cursor_of_a_deleted_or_unknown_row_resumes_by_value(api_env):
    _seed(api_env, 4)
    stale = encode_cursor(datetime.now(UTC) + timedelta(days=1), 2_000_000)  # no such row: newer than all
    assert len(api_env.gql(ISSUES, {"a": stale})["issues"]["nodes"]) == 4


# -- filters --------------------------------------------------------------------------------------


@pytest.fixture
def filtered(api_env):
    with api_env.maker() as s:
        teams, issues = TeamService(s), LinearIssueService(s)
        web = teams.get_project_ref("weather-app", team_id=api_env.wea)
        relay = teams.get_project_ref("Relay67", team_id=api_env.wea)
        states = {st.name: st.id for st in teams.list_states(api_env.wea)}
        bug = LabelService(s).create(api_env.wea, "bug")
        ux = LabelService(s).create(api_env.wea, "ux")
        m1 = MilestoneService(s).create(relay.id, "R1")
        parent = issues.create(web.id, "Parent 100%", priority=1, state_id=states["In Progress"])  # 9001
        issues.create(web.id, "Child_one", priority=2, parent_id=parent.id, label_ids=[bug.id])  # 9002
        issues.create(relay.id, "R67-01 relay", priority=3, label_ids=[ux.id, bug.id], milestone_id=m1.id)  # 9003
        issues.create(relay.id, "r67-02 lower", priority=0, state_id=states["Done"])  # 9004
        return {
            "web": web.id,
            "relay": relay.id,
            "parent_uuid": parent.uuid,
            "m1": m1.uuid,
            "web_public": api_env.gql('{ project(id:"weather-app") { id } }')["project"]["id"],
        }


@pytest.mark.parametrize(
    "spec, expected",
    [
        ({"title": {"startsWith": "R67-"}}, [9003]),
        ({"title": {"startsWith": "Parent 100%"}}, [9001]),
        ({"title": {"startsWith": "Child%"}}, []),  # % is literal
        ({"title": {"startsWith": "Child_"}}, [9002]),
        ({"title": {"eq": "child_one"}}, []),
        ({"title": {"eqIgnoreCase": "child_ONE"}}, [9002]),
        ({"title": {"in": ["Child_one", "nope"]}}, [9002]),
        ({"title": {"nin": ["Child_one"]}}, [9004, 9003, 9001]),
        ({"title": {"neq": "Child_one"}}, [9004, 9003, 9001]),
        ({"number": {"eq": 9002}}, [9002]),
        ({"number": {"in": [9001, 9004, 9001.5, 1e15, -3]}}, [9004, 9001]),
        ({"priority": {"eq": 3}}, [9003]),
        ({"priority": {"in": [1, 2]}}, [9002, 9001]),
        ({"priority": {"nin": [0, 3]}}, [9002, 9001]),
        ({"priority": {"null": True}}, []),
        ({"state": {"name": {"eq": "In Progress"}}}, [9001]),
        ({"state": {"type": {"nin": ["completed", "canceled"]}}}, [9003, 9002, 9001]),
        ({"state": {"type": {"in": ["completed"]}, "name": {"eq": "Done"}}}, [9004]),
        ({"labels": {"name": {"in": ["ux"]}}}, [9003]),
        ({"labels": {"name": {"eq": "bug"}}}, [9003, 9002]),
        ({"labels": {"name": {"eq": "BUG"}}}, []),
        ({"team": {"key": {"eq": "WEA"}}}, [9004, 9003, 9002, 9001]),
        ({"team": {"key": {"eq": "OTH"}}}, []),
        ({"project": {"name": {"eq": "Relay67"}}}, [9004, 9003]),
        ({"projectMilestone": {"name": {"eq": "R1"}}}, [9003]),
        ({"projectMilestone": {"name": {"eq": "r1"}}}, []),
        ({"projectMilestone": {"name": {"neq": "R1"}}}, [9004, 9002, 9001]),
        ({"projectMilestone": {"name": {"null": True}}}, [9004, 9002, 9001]),
        ({"parent": {"null": False}}, [9002]),
        ({"createdAt": {"gte": "-P1D"}}, [9004, 9003, 9002, 9001]),
        ({"updatedAt": {"gte": "-P7D", "lte": "P1D"}}, [9004, 9003, 9002, 9001]),
        ({"updatedAt": {"gt": "P1W"}}, []),
        ({"updatedAt": {"lt": "2000-01-01"}}, []),
        ({"updatedAt": {"gte": "2000-01-01T00:00:00Z"}}, [9004, 9003, 9002, 9001]),
        ({"title": {"startsWith": "R67"}, "priority": {"eq": 0}}, []),  # ANDed
    ],
)
def test_issue_filter_fields(api_env, filtered, spec, expected):
    data = api_env.gql(ISSUES, {"f": spec})
    assert _idents(data) == [f"WEA-{n}" for n in expected]


def test_id_filters_resolve_within_the_team(api_env, filtered):
    def run(spec):
        return _idents(api_env.gql(ISSUES, {"f": spec}))

    assert run({"project": {"id": {"eq": filtered["web_public"]}}}) == ["WEA-9002", "WEA-9001"]
    assert run({"project": {"id": {"neq": filtered["web_public"]}}}) == ["WEA-9004", "WEA-9003"]
    assert run({"parent": {"id": {"eq": filtered["parent_uuid"]}}}) == ["WEA-9002"]
    assert run({"parent": {"id": {"in": ["WEA-9001"]}}}) == ["WEA-9002"]
    assert run({"projectMilestone": {"id": {"eq": filtered["m1"]}}}) == ["WEA-9003"]
    assert run({"id": {"eq": filtered["parent_uuid"]}}) == ["WEA-9001"]
    assert run({"id": {"in": ["not-a-uuid"]}}) == []
    assert run({"project": {"id": {"eq": "00000000-0000-4000-8000-000000000000"}}}) == []


@pytest.mark.parametrize("value", ["yesterday", "P", "-PXD", "P99999999999D", "2026-13-45", "x" * 100, "-P1Y2M"])
def test_bad_or_extreme_durations(api_env, value):
    query = "query($f:IssueFilter){issues(filter:$f){nodes{id}}}"
    if value == "-P1Y2M":  # valid: years and months are approximated as 365 and 30 days
        api_env.gql(query, {"f": {"updatedAt": {"gte": value}}})
        return
    api_env.gql.error(query, {"f": {"updatedAt": {"gte": value}}})
    api_env.gql.error('{issues(filter:{createdAt:{lt:"' + value + '"}}){nodes{id}}}')


# -- writes ---------------------------------------------------------------------------------------


def test_issue_create_and_update_all_inputs(api_env):
    data = api_env.gql('{ team(id:"WEA") { id states { nodes { id name } } } project(id:"Relay67") { id } }')
    states = {s["name"]: s["id"] for s in data["team"]["states"]["nodes"]}
    label = api_env.gql(
        'mutation { issueLabelCreate(input:{name:"x", color:"#112233", description:"d"}) '
        "{ success issueLabel { id name color description } } }"
    )["issueLabelCreate"]["issueLabel"]
    assert label["color"] == "#112233" and label["description"] == "d"
    with api_env.maker() as s:
        relay = TeamService(s).get_project_ref("Relay67", team_id=api_env.wea)
        milestone = MilestoneService(s).create(relay.id, "R9", target_date="2027-01-31").uuid
    created = api_env.gql(
        "mutation($i:IssueCreateInput!){ issueCreate(input:$i){ success issue { id identifier priority priorityLabel "
        "state { name } labels { nodes { name } } projectMilestone { name targetDate } project { name } "
        "team { key } description } } }",
        {
            "i": {
                "teamId": data["team"]["id"],
                "projectId": data["project"]["id"],
                "title": "  New  ",
                "description": "**md**",
                "priority": 2,
                "stateId": states["Planned"],
                "labelIds": [label["id"]],
                "projectMilestoneId": milestone,
                "estimate": 5,
                "sortOrder": 99,
            }
        },
    )["issueCreate"]["issue"]
    assert created["priorityLabel"] == "High" and created["state"]["name"] == "Planned"
    assert created["labels"]["nodes"] == [{"name": "x"}] and created["project"] == {"name": "Relay67"}
    assert created["projectMilestone"] == {"name": "R9", "targetDate": "2027-01-31"}
    updated = api_env.gql(
        "mutation($id:String!,$i:IssueUpdateInput!){ issueUpdate(id:$id, input:$i){ success issue { title priority "
        "labels { nodes { name } } projectMilestone { name } updatedAt } } }",
        {"id": created["identifier"], "i": {"labelIds": [], "projectMilestoneId": None, "priority": 4, "title": "T"}},
    )["issueUpdate"]["issue"]
    assert updated["labels"]["nodes"] == [] and updated["projectMilestone"] is None and updated["priority"] == 4


def test_state_moves_set_completed_and_canceled_at(api_env):
    _seed(api_env, 1)
    states = {
        s["name"]: s["id"]
        for s in api_env.gql('{ team(id:"WEA") { states { nodes { id name } } } }')["team"]["states"]["nodes"]
    }
    move = 'mutation($s:String!){ issueUpdate(id:"WEA-9001", input:{stateId:$s}){ issue { completedAt canceledAt } } }'
    done = api_env.gql(move, {"s": states["Done"]})["issueUpdate"]["issue"]
    assert done["completedAt"].endswith("Z") and done["canceledAt"] is None
    canceled = api_env.gql(move, {"s": states["Canceled"]})["issueUpdate"]["issue"]
    assert canceled["completedAt"] is None and canceled["canceledAt"].endswith("Z")
    reopened = api_env.gql(move, {"s": states["Planned"]})["issueUpdate"]["issue"]
    assert reopened == {"completedAt": None, "canceledAt": None}


def test_file_upload_validation(api_env):
    query = "mutation($c:String!,$f:String!,$s:Int!){ fileUpload(contentType:$c, filename:$f, size:$s){ success } }"
    api_env.gql.error(query, {"c": "image/svg+xml", "f": "x.svg", "s": 10}, code="INVALID_INPUT")
    api_env.gql.error(query, {"c": "image/png", "f": "x.png", "s": 26 * 1024 * 1024}, code="INVALID_INPUT")
    api_env.gql.error(query, {"c": "image/png", "f": "x.png", "s": 0}, code="INVALID_INPUT")
    api_env.gql.error(query, {"c": "image/png", "f": "x.png", "s": 2**31})  # not a 32-bit Int
    data = api_env.gql(
        'mutation{ fileUpload(contentType:"application/pdf", filename:"../../etc/pass wd.pdf", size:5)'
        "{ uploadFile { filename assetUrl uploadUrl } } }"
    )["fileUpload"]["uploadFile"]
    assert data["filename"] == "pass_wd.pdf" and data["assetUrl"].endswith("/pass_wd.pdf")


def test_attachment_external_url_and_foreign_asset(api_env):
    _seed(api_env, 1)
    ok = api_env.gql(
        'mutation { attachmentCreate(input:{issueId:"WEA-9001", url:"https://example.com/x", title:"t"})'
        "{ success attachment { id title url } } }"
    )["attachmentCreate"]
    assert ok["attachment"]["url"] == "https://example.com/x"
    bad = api_env.gql.error(
        'mutation { attachmentCreate(input:{issueId:"WEA-9001", url:"javascript:alert(1)", title:"t"}) { success } }',
        code="INVALID_INPUT",
    )
    assert bad["data"] is None


# -- batch loading --------------------------------------------------------------------------------


def test_list_fields_are_batch_loaded_per_request(api_env, monkeypatch):
    _seed(api_env, 12)
    calls = {"labels": 0, "comments": 0, "relations": 0}
    for cls, name, kind in (
        (LabelService, "labels_for_issues", "labels"),
        (CommentService, "for_issues", "comments"),
    ):
        original = getattr(cls, name)

        def counted(self, *args, _original=original, _kind=kind, **kwargs):
            calls[_kind] += 1
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(cls, name, counted)
    data = api_env.gql(
        "{ issues(first:12) { nodes { identifier labels { nodes { name } } comments(first:3) { nodes { id } } } } }"
    )
    assert len(data["issues"]["nodes"]) == 12
    assert calls["labels"] == 1 and calls["comments"] == 1  # one load per kind, not one per issue


# -- logging (IT-5) -------------------------------------------------------------------------------


def test_key_query_and_variables_never_reach_the_logs(api_env, monkeypatch):
    _seed(api_env, 1)
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.DEBUG)
    root = logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    marker = "SECRET-MARKER-7f3a"
    try:
        api_env.gql('{ issue(id:"WEA-9001") { title } }')  # success
        api_env.gql.error("query($t:String!){ issue(id:$t) { title } }", {"t": marker})  # NOT_FOUND
        api_env.gql.error("{ " + marker + " }")  # validation error with the marker in the query text
        api_env.gql.raw("{ viewer { name } }", headers={"Authorization": api_env.key_a + "x"})  # 401

        def boom(*_args, **_kwargs):
            raise RuntimeError(f"driver says {marker}")

        monkeypatch.setattr(LinearIssueService, "resolve", boom)
        internal = api_env.gql.raw('{ issue(id:"' + marker + '") { title } }').json()
        assert internal["errors"][0]["extensions"]["code"] == "INTERNAL_SERVER_ERROR"
        assert marker not in internal["errors"][0]["message"]
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    text = stream.getvalue()
    assert "request complete" in text and "graphql resolver failed: RuntimeError" in text
    assert api_env.key_a not in text and api_env.key_a[:12] not in text
    assert marker not in text and "issue(id" not in text


def test_no_issue_rows_are_left_half_written_by_a_failed_create(api_env):
    data = api_env.gql('{ team(id:"WEA") { id } project(id:"Relay67") { id } }')
    api_env.gql.error(
        "mutation($i:IssueCreateInput!){ issueCreate(input:$i){ success } }",
        {
            "i": {
                "teamId": data["team"]["id"],
                "projectId": data["project"]["id"],
                "title": "x",
                "labelIds": ["00000000-0000-4000-8000-000000000000"],
            }
        },
        code="NOT_FOUND",
    )
    with api_env.maker() as s:
        assert s.query(Issue).count() == 0


def test_issue_comments_order_by_updated_at(api_env):
    """orderBy: updatedAt sorts comments by their last edit, newest first; the default is createdAt."""
    _seed(api_env, 1)
    base = datetime(2026, 12, 1, tzinfo=UTC)
    with api_env.maker() as s:
        issue = LinearIssueService(s).get_by_identifier("WEA-9001")
        comments = [CommentService(s).create(issue.id, f"c{n}", "user", "u") for n in range(3)]
        # c0 is the oldest but was edited last; c1 was edited before c2 was written.
        for comment, created, updated in zip(comments, (0, 1, 2), (9, 5, 2), strict=True):
            comment.created_at = base + timedelta(hours=created)
            comment.updated_at = base + timedelta(hours=updated)
        s.commit()
    query = (
        'query($o:PaginationOrderBy,$a:String){ issue(id:"WEA-9001"){ comments(orderBy:$o, first:2, after:$a){ '
        "nodes { body } pageInfo { hasNextPage endCursor } } } }"
    )
    by_update = api_env.gql(query, {"o": "updatedAt"})["issue"]["comments"]
    assert [n["body"] for n in by_update["nodes"]] == ["c0", "c1"]
    rest = api_env.gql(query, {"o": "updatedAt", "a": by_update["pageInfo"]["endCursor"]})["issue"]["comments"]
    assert [n["body"] for n in rest["nodes"]] == ["c2"] and not rest["pageInfo"]["hasNextPage"]
    for order in ("createdAt", None):
        by_create = api_env.gql(query, {"o": order})["issue"]["comments"]
        assert [n["body"] for n in by_create["nodes"]] == ["c2", "c1"]
