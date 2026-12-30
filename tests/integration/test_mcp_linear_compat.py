"""0200: Linear MCP compat tools (ADR 0204 §6), every call made through FastMCP's call_tool.

Runs on SQLite by default and on PostgreSQL through TEST_DATABASE_URL.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from sqlalchemy import event

from issue_tracker.domain.models import Issue, IssueEvent, IssueLabelLink, IssueRelation, Project, Team
from issue_tracker.mcp import linear_compat
from issue_tracker.mcp import server as mcp_server
from issue_tracker.services.comments import CommentService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import TeamService
from issue_tracker.services.tracker import DomainError, IssueService, ProjectService

COMPAT = {
    "list_teams",
    "list_projects",
    "list_issues",
    "get_issue",
    "save_issue",
    "list_comments",
    "save_comment",
    "list_milestones",
    "save_milestone",
}
UNKNOWN_UUID = "00000000-0000-4000-8000-000000000000"
HUGE = 10**30


class Mcp:
    def __init__(self, env):
        self.env = env
        self.server = mcp_server.build_server(env.maker)

    def raw(self, tool: str, /, **arguments) -> str:
        content = asyncio.run(self.server.call_tool(tool, arguments))
        assert len(content) == 1, content
        return content[0].text

    def __call__(self, tool: str, /, **arguments):
        return json.loads(self.raw(tool, **arguments))

    def error(self, tool: str, /, **arguments) -> str:
        """The message of a call that must fail as a clean tool error."""
        with pytest.raises(ToolError) as caught:
            self.raw(tool, **arguments)
        message = str(caught.value)
        assert "Traceback" not in message and "sqlalchemy" not in message.lower() and "psycopg" not in message
        return message


@pytest.fixture
def mcp(api_env) -> Mcp:
    """WEA: two issues (WEA-9001 blocks WEA-9002) in weather-app, one in Relay67; a label, a
    milestone, comments. OTH: one issue, so tool calls span two teams."""
    with api_env.maker() as s:
        teams, issues = TeamService(s), LinearIssueService(s)
        projects = {p.name: p.id for p in teams.list_projects(api_env.wea)}
        LabelService(s).create(api_env.wea, "bug")
        LabelService(s).create(api_env.wea, "theme:ux")
        MilestoneService(s).create(projects["Relay67"], "R1 Launch", target_date="2027-01-31")
        first = issues.create(projects["weather-app"], "Fix the radar", description="radar body", priority=2)
        second = issues.create(projects["weather-app"], "Ship 100% of the maps", priority=3)
        issues.create(projects["Relay67"], "R67-01 Scaffold", priority=1)
        issues.create(teams.list_projects(api_env.oth)[0].id, "Other team issue")
        RelationService(s).create(first.id, second.id, "blocks")
        comments = CommentService(s)
        for n in range(3):
            comments.create(first.id, f"comment {n}", "user", "owner")
    return Mcp(api_env)


def _snapshot(mcp: Mcp, identifier: str) -> dict:
    return mcp("get_issue", id=identifier, includeRelations=True)


# -- reads ----------------------------------------------------------------------------------------


def test_list_teams(mcp):
    teams = mcp("list_teams")
    assert [(t["key"], t["name"]) for t in teams] == [("OTH", "Other"), ("WEA", "Weather")]
    assert all(set(t) == {"id", "key", "name"} and len(t["id"]) == 36 for t in teams)


def test_list_projects(mcp):
    every = mcp("list_projects")
    assert [(p["name"], p["team"]) for p in every] == [("other", "OTH"), ("Relay67", "WEA"), ("weather-app", "WEA")]
    assert all(set(p) == {"id", "name", "team"} for p in every)
    assert [p["name"] for p in mcp("list_projects", team="WEA", query="relay")] == ["Relay67"]
    assert len(mcp("list_projects", limit=1)) == 1
    assert "NOPE" in mcp.error("list_projects", team="NOPE")
    assert "limit" in mcp.error("list_projects", limit=101)
    assert "limit" in mcp.error("list_projects", limit=0)
    assert mcp("list_projects", query="a\x00b") == []


def test_legacy_projects_are_invisible(mcp):
    with mcp.env.maker() as s:
        project = ProjectService(s).create_project("Legacy")
        legacy = IssueService(s).create_issue(project.id, "Legacy issue", "- [ ] x")
        legacy_uuid = legacy.uuid
    assert "Legacy" not in {p["name"] for p in mcp("list_projects")}
    assert "not found" in mcp.error("list_issues", project="Legacy")
    assert "not found" in mcp.error("get_issue", id=legacy_uuid)


def test_list_issues_compact_shape_and_filters(mcp):
    out = mcp("list_issues", team="WEA")
    assert set(out) == {"issues", "nextCursor"} and out["nextCursor"] is None
    assert all(set(i) == {"identifier", "title", "state", "priority", "url"} for i in out["issues"])
    by_id = {i["identifier"]: i for i in out["issues"]}
    assert set(by_id) == {"WEA-9001", "WEA-9002", "WEA-9003"}
    assert by_id["WEA-9001"] == {
        "identifier": "WEA-9001",
        "title": "Fix the radar",
        "state": "Pending",
        "priority": 2,
        "url": "http://testserver/i/WEA-9001",
    }

    def found(**filters):
        return {i["identifier"] for i in mcp("list_issues", team="WEA", **filters)["issues"]}

    mcp("save_issue", id="WEA-9002", state="Done", labels=["bug"])
    assert found(project="weather-app") == {"WEA-9001", "WEA-9002"}
    assert found(query="RADAR") == {"WEA-9001"}  # title substring, any case
    assert found(query="100%") == {"WEA-9002"}
    assert found(query="0%_") == set()  # % and _ are literal
    assert found(state="done") == {"WEA-9002"}
    assert found(label="BUG") == {"WEA-9002"}
    assert found(priority=1) == {"WEA-9003"}
    assert found(createdAt="-P7D") == {"WEA-9001", "WEA-9002", "WEA-9003"}
    assert found(updatedAt="2999-01-01") == set()
    # project alone implies the team, although two teams exist
    assert len(mcp("list_issues", project="Relay67")["issues"]) == 1


def test_list_issues_pages_fields_and_ignored_include_archived(mcp):
    seen, cursor = [], None
    for _ in range(5):
        page = mcp("list_issues", team="WEA", limit=1, **({"cursor": cursor} if cursor else {}))
        seen += [i["identifier"] for i in page["issues"]]
        cursor = page["nextCursor"]
        if cursor is None:
            break
    assert sorted(seen) == ["WEA-9001", "WEA-9002", "WEA-9003"]
    out = mcp("list_issues", team="WEA", fields=["identifier", "state", "no-such-field"], includeArchived=True)
    assert all(set(i) == {"identifier", "state"} for i in out["issues"])
    assert "fields" in mcp.error("list_issues", team="WEA", fields=["nothing"])


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({}, "team"),  # two teams: stdio has no implicit one
        ({"team": "NOPE"}, "NOPE"),
        ({"team": "WEA", "project": "nope"}, "Project 'nope' was not found"),
        ({"team": "OTH", "project": "Relay67"}, "not found"),
        ({"team": "WEA", "state": "Nope"}, "state 'Nope' was not found"),
        ({"team": "WEA", "label": "nope"}, "Label 'nope' was not found"),
        ({"team": "WEA", "limit": 101}, "limit"),
        ({"team": "WEA", "limit": 0}, "limit"),
        ({"team": "WEA", "limit": HUGE}, "limit"),
        ({"team": "WEA", "priority": 5}, "priority"),
        ({"team": "WEA", "priority": HUGE}, "priority"),
        ({"team": "WEA", "cursor": "garbage"}, "Cursor is not valid"),
        ({"team": "WEA", "cursor": "a\x00"}, "Cursor is not valid"),
        ({"team": "WEA", "createdAt": "yesterday"}, "createdAt"),
        ({"team": "WEA", "updatedAt": "-P99999999999D"}, "updatedAt"),
        ({"team": "WEA", "query": "a\x00b"}, "NUL"),
        ({"team": "a\x00b"}, "not found"),
        ({"team": "WEA", "state": "a\x00b"}, "not found"),
        ({"team": "WEA", "label": "a\x00b"}, "not found"),
        ({"team": "WEA", "assignee": "me"}, "Unsupported argument"),
    ],
)
def test_list_issues_errors(mcp, arguments, expected):
    assert expected in mcp.error("list_issues", **arguments)


def test_get_issue(mcp):
    out = mcp("get_issue", id="WEA-9001")
    assert out["identifier"] == "WEA-9001" and out["description"] == "radar body" and out["state"] == "Pending"
    assert out["project"] == "weather-app" and out["labels"] == [] and out["parentId"] is None
    assert "relations" not in out and "comments" not in out
    with mcp.env.maker() as s:
        uuid = LinearIssueService(s).get_by_identifier("WEA-9001").uuid
    assert mcp("get_issue", id=uuid) == out
    full = mcp("get_issue", id="WEA-9001", includeRelations=True)
    assert full["relations"] == {
        "blocks": ["WEA-9002"],
        "blockedBy": [],
        "relatedTo": [],
        "duplicateOf": None,
        "duplicatedBy": [],
    }
    assert mcp("get_issue", id="WEA-9002", includeRelations=True)["relations"]["blockedBy"] == ["WEA-9001"]
    assert mcp("get_issue", id="WEA-9001", fields=["state"]) == {"state": "Pending"}
    assert mcp("get_issue", id="WEA-9001", includeRelations=True, fields=["state", "relations"]) == {
        "state": "Pending",
        "relations": full["relations"],
    }
    assert "relations" not in mcp("get_issue", id="WEA-9001", fields=["state", "relations"])


@pytest.mark.parametrize("ref", ["WEA-1", "NOPE-1", UNKNOWN_UUID, "garbage", "a\x00b", f"WEA-{HUGE}", ""])
def test_get_issue_unknown_id(mcp, ref):
    assert "not found" in mcp.error("get_issue", id=ref)


def test_list_comments(mcp):
    out = mcp("list_comments", issueId="WEA-9001")
    assert [c["body"] for c in out["comments"]] == ["comment 2", "comment 1", "comment 0"]  # newest first
    assert all(set(c) == {"id", "createdAt", "author", "body"} and c["author"] == "owner" for c in out["comments"])
    assert out["comments"][0]["createdAt"].endswith("Z") and out["nextCursor"] is None

    mcp("save_comment", id=out["comments"][2]["id"], body="comment 0 edited")
    for order, expected in (
        ("createdAt", ["comment 2", "comment 1", "comment 0 edited"]),
        ("updatedAt", ["comment 0 edited", "comment 2", "comment 1"]),
    ):
        seen, cursor = [], None
        for _ in range(5):
            args = {"cursor": cursor} if cursor else {}
            page = mcp("list_comments", issueId="WEA-9001", limit=2, orderBy=order, **args)
            assert len(page["comments"]) <= 2
            seen += [c["body"] for c in page["comments"]]
            cursor = page["nextCursor"]
            if cursor is None:
                break
        assert seen == expected, order


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"issueId": "WEA-1"}, "not found"),
        ({"issueId": "WEA-9001", "limit": 51}, "limit"),
        ({"issueId": "WEA-9001", "limit": 0}, "limit"),
        ({"issueId": "WEA-9001", "limit": HUGE}, "limit"),
        ({"issueId": "WEA-9001", "cursor": "garbage"}, "ursor"),
        ({"issueId": "WEA-9001", "cursor": "a\x00"}, "ursor"),
        ({"issueId": "WEA-9001", "orderBy": "updatedAt", "cursor": "garbage"}, "ursor"),
        ({"issueId": "WEA-9001", "orderBy": "title"}, "orderBy"),
        ({"issueId": "a\x00"}, "not found"),
        ({}, "issueId"),
    ],
)
def test_list_comments_errors(mcp, arguments, expected):
    assert expected in mcp.error("list_comments", **arguments)


# -- writes ----------------------------------------------------------------------------------------


def test_save_issue_create_with_everything(mcp):
    body = "## Acceptance Criteria\n- [ ] one\n"
    out = mcp(
        "save_issue",
        team="WEA",
        project="Relay67",
        title="R67-02 New",
        description=body,
        priority=2,
        state="planned",
        labels=["bug", "theme:ux"],
        milestone="R1 Launch",
        parentId="WEA-9003",
        relatedTo=["WEA-9001"],
        blocks=["WEA-9002"],
        blockedBy=["WEA-9003"],
    )
    assert out == {"identifier": "WEA-9004", "url": "http://testserver/i/WEA-9004", "state": "Planned"}
    got = _snapshot(mcp, "WEA-9004")
    assert got["description"] == body and got["priority"] == 2 and got["project"] == "Relay67"
    assert got["labels"] == ["bug", "theme:ux"] and got["milestone"] == "R1 Launch" and got["parentId"] == "WEA-9003"
    assert got["relations"]["relatedTo"] == ["WEA-9001"]
    assert got["relations"]["blocks"] == ["WEA-9002"] and got["relations"]["blockedBy"] == ["WEA-9003"]
    with mcp.env.maker() as s:
        issue = LinearIssueService(s).get_by_identifier("WEA-9004")
        assert {e.actor for e in s.query(IssueEvent).filter_by(issue_id=issue.id)} == {"mcp"}


def test_save_issue_update(mcp):
    out = mcp(
        "save_issue",
        id="WEA-9001",
        title="Radar fixed",
        description="new",
        priority=1,
        state="Done",
        labels=["bug"],
        removeBlocks=["WEA-9002"],
        blockedBy=["WEA-9002"],  # reverses the edge: removals happen first
    )
    assert out == {"identifier": "WEA-9001", "url": "http://testserver/i/WEA-9001", "state": "Done"}
    got = _snapshot(mcp, "WEA-9001")
    assert (got["title"], got["description"], got["priority"], got["labels"]) == ("Radar fixed", "new", 1, ["bug"])
    assert got["relations"]["blocks"] == [] and got["relations"]["blockedBy"] == ["WEA-9002"]
    with mcp.env.maker() as s:
        issue = LinearIssueService(s).get_by_identifier("WEA-9001")
        assert issue.closed_by == "mcp"
    mcp("save_issue", id="WEA-9001", description="", labels=[])
    got = _snapshot(mcp, "WEA-9001")
    assert got["description"] is None and got["labels"] == [] and got["title"] == "Radar fixed"


def test_save_issue_stores_json_looking_text_unchanged(mcp):
    for text in ('{"a": 1}', "[1, 2]", "null"):
        mcp("save_issue", id="WEA-9001", title=text, description=text)
        got = _snapshot(mcp, "WEA-9001")
        assert (got["title"], got["description"]) == (text, text)


def test_save_issue_explicit_null_is_refused_for_text(mcp):
    before = _snapshot(mcp, "WEA-9001")
    assert "description" in mcp.error("save_issue", id="WEA-9001", description=None)
    assert _snapshot(mcp, "WEA-9001") == before


def test_save_issue_patch_is_unsupported_and_nothing_is_applied(mcp):
    before = _snapshot(mcp, "WEA-9001")
    for patch in ("@@ -1 +1 @@", {"find": "a"}, None, ""):
        message = mcp.error("save_issue", id="WEA-9001", state="Done", title="x", patch=patch)
        assert "unsupported argument" in message.lower() and "patch" in message
    assert _snapshot(mcp, "WEA-9001") == before


def test_save_issue_unknown_argument_is_refused(mcp):
    before = _snapshot(mcp, "WEA-9001")
    message = mcp.error("save_issue", id="WEA-9001", title="x", removeBlockedBy=["WEA-9002"])
    assert "Unsupported argument" in message and "removeBlockedBy" in message
    assert _snapshot(mcp, "WEA-9001") == before


FAILING_WRITES = [
    ({"state": "Nope"}, "state 'Nope' was not found"),
    ({"state": "a\x00"}, "not found"),
    ({"labels": ["bug", "nope"]}, "Label 'nope' was not found"),
    ({"labels": ["a\x00"]}, "not found"),
    ({"milestone": "nope"}, "Milestone 'nope' was not found"),
    ({"milestone": "a\x00"}, "not found"),
    ({"priority": 9}, "priority"),
    ({"priority": HUGE}, "priority"),
    ({"parentId": "WEA-424242"}, "not found"),
    ({"parentId": "OTH-1"}, "not found"),
    ({"relatedTo": ["WEA-424242"]}, "not found"),
    ({"blocks": ["WEA-9003", "WEA-424242"]}, "not found"),
    ({"blockedBy": ["garbage"]}, "not found"),
    ({"blocks": ["OTH-1"]}, "same team"),
    ({"blocks": [f"WEA-{HUGE}"]}, "not found"),
    ({"blocks": ["WEA-9003"] * 51}, "blocks"),
    ({"title": "a\x00b"}, "NUL"),
    ({"title": "t" * 241}, "240"),
    ({"description": "a\x00b"}, "NUL"),
    ({"team": "OTH"}, "team"),
]


@pytest.mark.parametrize(("arguments", "expected"), FAILING_WRITES)
def test_failed_save_issue_update_leaves_no_partial_write(mcp, arguments, expected):
    mcp("save_issue", id="WEA-9003", state="Planned")
    before = _snapshot(mcp, "WEA-9001")
    # A valid title, state, label and relation change ride along with the failing part.
    call = {"id": "WEA-9001", "title": "changed", "state": "Done", "labels": ["bug"], "relatedTo": ["WEA-9003"]}
    assert expected in mcp.error("save_issue", **{**call, **arguments})
    assert _snapshot(mcp, "WEA-9001") == before
    assert _snapshot(mcp, "WEA-9003")["relations"]["relatedTo"] == []


@pytest.mark.parametrize(("arguments", "expected"), FAILING_WRITES)
def test_failed_save_issue_create_leaves_no_partial_write(mcp, arguments, expected):
    call = {"team": "WEA", "project": "weather-app", "title": "never", "relatedTo": ["WEA-9003"]}
    assert expected in mcp.error("save_issue", **{**call, **arguments})
    assert len(mcp("list_issues", team="WEA")["issues"]) == 3
    assert _snapshot(mcp, "WEA-9003")["relations"]["relatedTo"] == []
    # The rolled back attempt did not use up a number.
    assert mcp("save_issue", project="weather-app", title="next")["identifier"] == "WEA-9004"


def test_save_issue_relation_failures_roll_back_earlier_relation_writes(mcp):
    before = _snapshot(mcp, "WEA-9001")
    cycle = mcp.error("save_issue", id="WEA-9001", removeBlocks=["WEA-9002"], blocks=["WEA-9003"],
                      blockedBy=["WEA-9003"])
    assert "cycle" in cycle
    assert "already has" in mcp.error("save_issue", id="WEA-9001", title="x", blocks=["WEA-9002"])
    assert "does not block" in mcp.error("save_issue", id="WEA-9001", title="x", removeBlocks=["WEA-9003"])
    assert _snapshot(mcp, "WEA-9001") == before


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"title": "no project"}, "project is required"),
        ({"project": "weather-app"}, "title is required"),
        ({"project": "nope", "title": "x"}, "not found"),
        ({"team": "OTH", "project": "weather-app", "title": "x"}, "not found"),
        ({"team": "NOPE", "project": "weather-app", "title": "x"}, "not found"),
        ({"project": "weather-app", "title": "x", "removeBlocks": ["WEA-9001"]}, "removeBlocks"),
        ({"project": "weather-app", "title": "x", "state": "Duplicate"}, "duplicate"),
        ({"id": "WEA-424242", "title": "x"}, "not found"),
        ({"id": UNKNOWN_UUID, "title": "x"}, "not found"),
        ({"id": "", "title": "x"}, "not found"),
        ({"id": "WEA-9001", "project": "Relay67"}, "cannot be moved"),
        ({"id": "WEA-9001", "state": "Duplicate"}, "duplicate relation"),
    ],
)
def test_save_issue_errors(mcp, arguments, expected):
    assert expected in mcp.error("save_issue", **arguments)
    assert len(mcp("list_issues", team="WEA")["issues"]) == 3


def test_save_comment_create_and_edit(mcp):
    created = mcp("save_comment", issueId="WEA-9002", body='{"looks": "like json"}')
    assert set(created) == {"id", "url"}
    assert created["url"] == f"http://testserver/i/WEA-9002#comment-{created['id']}"
    assert mcp("save_comment", id=created["id"], body="edited") == created
    (comment,) = mcp("list_comments", issueId="WEA-9002")["comments"]
    assert comment["body"] == "edited" and comment["author"] == "mcp"


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"body": "x"}, "issueId"),
        ({"issueId": "WEA-9001", "id": UNKNOWN_UUID, "body": "x"}, "not both"),
        ({"issueId": "WEA-424242", "body": "x"}, "not found"),
        ({"id": UNKNOWN_UUID, "body": "x"}, "Comment was not found"),
        ({"id": "a\x00", "body": "x"}, "Comment was not found"),
        ({"issueId": "WEA-9001", "body": "a\x00b"}, "NUL"),
        ({"issueId": "WEA-9001", "body": "   "}, "body is required"),
        ({"issueId": "WEA-9001"}, "body"),
    ],
)
def test_save_comment_errors(mcp, arguments, expected):
    assert expected in mcp.error("save_comment", **arguments)
    assert len(mcp("list_comments", issueId="WEA-9001")["comments"]) == 3


def test_milestones(mcp):
    (launch,) = mcp("list_milestones", project="Relay67")
    assert set(launch) == {"id", "name", "targetDate"}
    assert launch["name"] == "R1 Launch" and launch["targetDate"] == "2027-01-31"
    created = mcp("save_milestone", project="Relay67", name="R2 Polish", description="theme")
    assert set(created) == {"id", "name"} and created["name"] == "R2 Polish"
    renamed = mcp("save_milestone", project="Relay67", id=created["id"], name="R2 Shine")
    assert renamed == {"id": created["id"], "name": "R2 Shine"}
    assert [m["name"] for m in mcp("list_milestones", project="Relay67")] == ["R1 Launch", "R2 Shine"]
    with mcp.env.maker() as s:
        assert MilestoneService(s).get(created["id"]).description == "theme"  # kept when omitted
    assert mcp("list_milestones", project="weather-app") == []


@pytest.mark.parametrize(
    ("tool", "arguments", "expected"),
    [
        ("list_milestones", {"project": "nope"}, "not found"),
        ("list_milestones", {"project": "a\x00"}, "not found"),
        ("list_milestones", {}, "project"),
        ("save_milestone", {"project": "nope", "name": "x"}, "not found"),
        ("save_milestone", {"project": "Relay67", "name": "R1 Launch"}, "already exists"),
        ("save_milestone", {"project": "Relay67", "name": "a\x00b"}, "NUL"),
        ("save_milestone", {"project": "Relay67", "name": "n" * 161}, "160"),
        ("save_milestone", {"project": "Relay67", "name": "x", "description": "a\x00"}, "NUL"),
        ("save_milestone", {"project": "Relay67", "name": "x", "id": UNKNOWN_UUID}, "Milestone was not found"),
        ("save_milestone", {"project": "Relay67"}, "name"),
    ],
)
def test_milestone_errors(mcp, tool, arguments, expected):
    assert expected in mcp.error(tool, **arguments)
    assert [m["name"] for m in mcp("list_milestones", project="Relay67")] == ["R1 Launch"]


def test_save_milestone_refuses_a_milestone_of_another_project(mcp):
    (launch,) = mcp("list_milestones", project="Relay67")
    assert "another project" in mcp.error("save_milestone", project="weather-app", id=launch["id"], name="x")


# -- IT-4 ------------------------------------------------------------------------------------------


def _schemas(server) -> dict[str, dict]:
    return {t.name: t.inputSchema for t in asyncio.run(server.list_tools())}


def test_compat_tools_publish_typed_bounded_schemas(mcp):
    schemas = _schemas(mcp.server)
    assert COMPAT <= set(schemas) and COMPAT <= set(mcp_server.smoke()["tools"])
    for name in COMPAT:
        for argument, spec in schemas[name].get("properties", {}).items():
            assert "type" in spec or "anyOf" in spec, f"{name}.{argument} is untyped"
    assert "patch" not in schemas["save_issue"]["properties"]
    limits = {"list_projects": (20, 100), "list_issues": (20, 100), "list_comments": (10, 50)}
    for name, (default, maximum) in limits.items():
        limit = schemas[name]["properties"]["limit"]
        assert (limit["default"], limit["minimum"], limit["maximum"]) == (default, 1, maximum)
    assert schemas["get_issue"]["properties"]["includeRelations"]["default"] is False
    assert schemas["get_issue"]["required"] == ["id"]
    assert set(schemas["list_comments"]["required"]) == {"issueId"}


def test_nothing_is_written_to_stdout(mcp, capfd):
    mcp("list_teams")
    mcp.error("get_issue", id="WEA-1")
    mcp.error("save_issue", id="WEA-9001", blocks=["WEA-1"])
    assert capfd.readouterr().out == ""


def test_existing_tools_keep_their_schemas(mcp):
    """Recorded from the base commit (9a31963) before the compat tools were registered."""
    base = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "mcp" / "base_tool_schemas.json").read_text())
    schemas = _schemas(mcp.server)
    assert len(base) == 20 and set(schemas) == set(base) | COMPAT
    assert {name: schemas[name] for name in base} == base
    assert mcp_server.smoke()["tools"] == list(schemas)


# -- large text (services/text_loading.py) ---------------------------------------------------------


def test_large_text_comes_back_whole(mcp):
    description, body = "d" * 300_000, "b" * 300_000
    mcp("save_issue", id="WEA-9002", description=description)
    created = mcp("save_comment", issueId="WEA-9002", body=body)
    assert mcp("get_issue", id="WEA-9002")["description"] == description
    for order in ("createdAt", "updatedAt"):
        (comment,) = mcp("list_comments", issueId="WEA-9002", orderBy=order)["comments"]
        assert (comment["id"], comment["body"]) == (created["id"], body), order


def test_list_issues_never_selects_descriptions(mcp, engine):
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        assert len(mcp("list_issues", team="WEA", project="weather-app", query="the")["issues"]) == 2
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert any("issues.title" in s for s in statements)
    assert not [s for s in statements if "issues.description" in s or "issues.acceptance_criteria" in s]


# -- save_issue is one transaction -----------------------------------------------------------------


def _rows(env) -> dict[str, object]:
    """Everything a save_issue could leave behind, including both number counters."""
    with env.maker() as s:
        counts = {m.__name__: s.query(m).count() for m in (Issue, IssueLabelLink, IssueRelation, IssueEvent)}
        counts["next_number"] = s.get(Team, env.wea).next_number
        counts["next_sequence"] = {p.name: p.next_sequence for p in s.query(Project)}
    return counts


# Valid until the last step: the issue, labels, milestone, relatedTo and blocks are all written first.
EVERYTHING = {
    "project": "Relay67",
    "title": "never",
    "state": "Done",
    "labels": ["bug", "theme:ux"],
    "milestone": "R1 Launch",
    "relatedTo": ["WEA-9001"],
    "blocks": ["WEA-9002"],
}


def test_bad_last_step_after_a_full_create_leaves_nothing(mcp):
    before = _rows(mcp.env)
    assert "not found" in mcp.error("save_issue", **EVERYTHING, blockedBy=["WEA-9003", "WEA-424242"])
    assert _rows(mcp.env) == before
    assert mcp("save_issue", **EVERYTHING, blockedBy=["WEA-9003"])["identifier"] == "WEA-9004"
    assert _rows(mcp.env)["next_number"] == before["next_number"] + 1


def test_integrity_error_in_the_last_step_leaves_nothing(mcp, monkeypatch):
    """A service that catches IntegrityError rolls back and raises; it never retries or commits."""
    before = _rows(mcp.env)
    # As if another writer added the edge after the duplicate check: the unique index refuses it.
    monkeypatch.setattr(RelationService, "_find", lambda *_args: None)
    assert "already has" in mcp.error("save_issue", **EVERYTHING, blockedBy=["WEA-9003", "WEA-9003"])
    assert _rows(mcp.env) == before


@pytest.mark.parametrize("blocked_by", [["WEA-9003"], ["WEA-424242"]], ids=["success", "failure"])
def test_save_issue_restores_session_commit(mcp, blocked_by):
    with mcp.env.maker() as s:
        with contextlib.suppress(DomainError):
            linear_compat.save_issue(s, **EVERYTHING, blockedBy=blocked_by)
        assert s.commit.__func__ is type(s).commit
        assert "commit" not in vars(s)
        s.add(Team(key="NEW", name="New"))
        s.commit()
    with mcp.env.maker() as s:
        assert s.query(Team).filter_by(key="NEW").count() == 1
