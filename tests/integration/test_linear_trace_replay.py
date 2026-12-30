"""0202: replay every line of the Linear trace fixtures against an isolated app and database.

Every line of tests/fixtures/linear_traces/*.jsonl is accounted for by exactly one of:

* REPLAYS: the line's GraphQL (verbatim from the trace, or, for weather-app, the exact requests
  scripts/linear.py sends for that subcommand; see linear_client.py) runs against POST /graphql on
  a fresh database seeded to match the trace. The replay returns one value per entry in the
  line's ``reads``; the harness checks that the set of keys equals ``reads`` exactly, so a read
  cannot be dropped silently.
* NOT_API: lines that send nothing to the tracker (argparse errors, --help, workflow files).
* DEFERRED: lines owned by another issue (GitHub automation, 0199).

Lines that ran through the Linear MCP (relay67 49-57) replay through the compat tools with FastMCP's
call_tool. Reads of tools the ADR puts out of scope are listed in OUT_OF_SCOPE, never dropped.

Lines whose GraphQL is not recorded (relay67 13, 46, 47, 48) are replayed with an inferred query and
marked INFERRED, so the gap stays visible.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from linear_client import LinearPy, normalize_comment
from mcp.server.fastmcp.exceptions import ToolError

from issue_tracker.mcp import server as mcp_server
from issue_tracker.services.comments import CommentService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import TeamService

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "linear_traces"
DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _lines(repo: str) -> list[tuple[int, dict]]:
    path = FIXTURES / f"{repo}.jsonl"
    return [(n, json.loads(text)) for n, text in enumerate(path.read_text().splitlines(), 1) if text.strip()]


TRACE = {(repo, n): record for repo in ("weather-app", "relay67") for n, record in _lines(repo)}


# -- seed -----------------------------------------------------------------------------------------


class World:
    """Team WEA as the traces describe it: projects weather-app and Relay67, the interview states,
    the label styles the traces name, R67- issues with blocks edges and a milestone, comments by
    users and a bot. Team OTH holds data a WEA key must never see."""

    def __init__(self, env):
        self.env = env
        self.gql = env.gql
        with env.maker() as s:
            teams, issues, labels = TeamService(s), LinearIssueService(s), LabelService(s)
            wea = env.wea
            projects = {p.name: p for p in teams.list_projects(wea)}
            state = {st.name: st.id for st in teams.list_states(wea)}
            lab = {
                name: labels.create(wea, name).id
                for name in ("release-1.0", "theme:ux", "release-1L1", "owner-action", "claude-session", "bug")
            }
            web, relay = projects["weather-app"].id, projects["Relay67"].id
            ac = "## Summary\nx\n\n## Acceptance Criteria\n- [ ] one\n- [x] two tests/test_x.py\n"

            def mk(project, title, st, priority=3, labels_=(), parent=None, description=None):
                issue = issues.create(project, title, description=description, priority=priority, state_id=state[st])
                if labels_ or parent:
                    issues.update(issue.id, label_ids=[lab[n] for n in labels_], parent_id=parent or None)
                return issue

            self.umbrella = mk(web, "Umbrella: release 1.0", "Planned", 3, ["release-1.0"])  # WEA-9001
            self.child = mk(web, "Child task", "In Review", 2, ["release-1.0", "theme:ux"], self.umbrella.id, ac)
            self.done = mk(web, "Shipped thing", "Done", 4)  # WEA-9003
            self.urgent = mk(web, "Urgent bug", "In Progress", 1, ["bug"])  # WEA-9004
            self.canonical = mk(web, "Canonical issue", "Planned", 3)  # WEA-9005
            self.dupe = mk(web, "Same as canonical", "Pending", 3)  # WEA-9006
            self.r1 = mk(relay, "R67-01 Scaffold", "Planned", 2, ["claude-session"])
            self.r2 = mk(relay, "R67-02 Wire up", "Planned", 3, ["claude-session"])
            self.r3 = mk(relay, "R67-03 Owner gate", "Planned", 3, ["claude-session", "owner-action"])
            for n, issue in enumerate((self.r1, self.r2, self.r3), 1):
                issues.update(issue.id, sort_order=float(n))
            RelationService(s).create(self.r1.id, self.r2.id, "blocks")
            milestones = MilestoneService(s)
            self.milestone = milestones.create(relay, "R1 Launch")
            milestones.create(relay, "R2 Polish")
            self.tracking = mk(relay, "R1 Launch: release tracking", "Planned")
            self.work_done = mk(relay, "R67-04 Launch work", "Done")
            self.work_canceled = mk(relay, "Dropped launch work", "Canceled")
            for issue in (self.tracking, self.work_done, self.work_canceled):
                milestones.assign(issue.id, self.milestone.uuid)
            comments = CommentService(s)
            comments.create(self.umbrella.id, "[S-dev1-aaaa1111] claiming this", "user", "owner")
            comments.create(self.umbrella.id, "PR #12 opened", "bot", "GitHub")
            comments.create(
                self.umbrella.id, "**Continuation prompt: finish release**\n\nnext steps", "api_key", "api-key:x"
            )
            comments.create(self.umbrella.id, "[S-dev1-bbbb2222] after the handoff", "user", "owner")
            oth_project = teams.list_projects(env.oth)[0]
            self.secret = issues.create(oth_project.id, "B secret")
            comments.create(self.secret.id, "team B only", "user", "b-owner")
            self.ids = {
                name: (issue.uuid, f"WEA-{issue.number}")
                for name, issue in vars(self).items()
                if hasattr(issue, "number") and issue.team_id == wea
            }
        self.lp = LinearPy(self.gql)
        self.lp_relay = LinearPy(self.gql, "Relay67")

    def ident(self, name: str) -> str:
        return self.ids[name][1]

    def uuid(self, name: str) -> str:
        return self.ids[name][0]

    def team_id(self) -> str:
        return self.lp.routing()["team_id"]

    def project_id(self, name: str = "Relay67") -> str:
        return (self.lp if name == "weather-app" else self.lp_relay).routing()["project_id"]

    def state_id(self, name: str) -> str:
        return self.lp.resolve_state_id(name)

    def label_id(self, name: str) -> str:
        return self.lp.resolve_label_ids([name])[0]


@pytest.fixture
def world(api_env):
    return World(api_env)


def assert_datetime(value: str) -> None:
    assert isinstance(value, str) and DATETIME_RE.match(value), value


def assert_int(value) -> None:
    """Whole numbers come back as JSON integers (3, never 3.0)."""
    assert isinstance(value, int) and not isinstance(value, bool), repr(value)


# -- weather-app (scripts/linear.py) --------------------------------------------------------------


def wa_get(w, rec):
    out = w.lp.get(w.ident("child"))
    assert out["identifier"] == w.ident("child") and out["state"] == "In Review"
    assert out["url"] == f"http://testserver/i/{w.ident('child')}"
    assert_int(out["priority"])
    # INFERRED: the trace reads labels and parent, but linear.py `get` does not request them (its
    # output prints them as null). The same lookup with both fields proves the server serves them.
    full = w.lp.resolve_issue(w.ident("child"), "description labels{nodes{name}} parent{identifier}")
    labels = sorted(n["name"] for n in full["labels"]["nodes"])
    assert labels == ["release-1.0", "theme:ux"] and full["parent"]["identifier"] == w.ident("umbrella")
    reads = {
        "identifier": out["identifier"],
        "title": out["title"],
        "state(name)": out["state"],
        "description": out["description"],
        "url": out["url"],
        "priority": out["priority"],
        "labels": labels,
        "parent": full["parent"]["identifier"],
    }
    return {k: v for k, v in reads.items() if k in rec["reads"]}


def wa_get_fields(w, rec):
    out = w.lp.get(w.ident("child"), fields="identifier,state,url")
    assert list(out) == ["identifier", "state", "url"] and all(out.values())
    return {k: out[k] for k in rec["reads"]}


def wa_get_probe(w, rec):
    out = w.lp.get(w.ident("child"))
    assert out["state"] == "In Review" and "## Acceptance Criteria" in out["description"]
    return {"state": out["state"], "description": out["description"]}


def wa_comments(w, rec):
    out = w.lp.comments(w.ident("umbrella"))
    comments = out["comments"]
    assert len(comments) == 4
    authors = [c["author"] for c in comments]
    assert "GitHub (bot)" in authors and "owner" in authors
    created = [c["createdAt"] for c in comments]
    for value in created:
        assert_datetime(value)
    assert created == sorted(created, reverse=True), "newest first, as Linear"
    assert comments[0]["sessionTag"] == "S-dev1-bbbb2222"
    empty = w.lp.comments(w.ident("done"))
    assert empty["comments"] == []  # 'WEA-NNN: no comments'
    return {
        "identifier": out["identifier"],
        "comment count line": len(comments),
        "per-comment block: createdAt, author(user|botActor), body(first line often '[S-dev1-xxxxxxxx] ...')": [
            (c["createdAt"], c["author"], c["body"]) for c in comments
        ],
    }


def wa_comments_limit(w, rec):
    out = w.lp.comments(w.ident("umbrella"), limit=3)
    bodies = [c["body"] for c in out["comments"]]
    assert len(bodies) == 3 and bodies[0].startswith("[S-dev1-bbbb2222]")
    assert bodies[1].startswith("**Continuation prompt:")
    reads = {
        "latest comments for claim/handoff check": bodies,
        "newest comment body": bodies[0],
        "author": out["comments"][0]["author"],
        "createdAt": out["comments"][0]["createdAt"],
    }
    return {k: reads[k] for k in rec["reads"]}


def wa_comments_json(w, rec):
    out = w.lp.comments(w.ident("umbrella"))
    first = out["comments"][0]
    assert UUID_RE.match(first["id"])
    assert first["url"] == f"http://testserver/i/{w.ident('umbrella')}#comment-{first['id']}"
    return {
        "identifier": out["identifier"],
        "comments[].id": [c["id"] for c in out["comments"]],
        "comments[].body": [c["body"] for c in out["comments"]],
        "comments[].createdAt": [c["createdAt"] for c in out["comments"]],
        "comments[].url": [c["url"] for c in out["comments"]],
        "comments[].author": [c["author"] for c in out["comments"]],
    }


def wa_states(w, rec):
    nodes = w.lp.states()
    names = {n["name"] for n in nodes}
    assert {"Planned", "In Progress", "In Review", "Merged", "Done", "Duplicate"} <= names
    return {"name": [n["name"] for n in nodes], "type": [n["type"] for n in nodes]}


def wa_labels(w, rec):
    names = w.lp.labels()
    assert {"release-1.0", "theme:ux", "release-1L1"} <= set(names)
    return {"label names": names}


def wa_label_create(w, rec):
    created = w.lp.label_create("theme:new", color="#4ea7fc", description="new theme")
    assert created["name"] == "theme:new" and UUID_RE.match(created["id"])
    assert w.lp.label_create("THEME:NEW") == {"refused": "theme:new"}  # client-side refusal
    # The server refuses a duplicate name as well (case-insensitive), so a race cannot split a theme.
    body = w.gql.error(
        "mutation($input:IssueLabelCreateInput!){issueLabelCreate(input:$input){success issueLabel{id name}}}",
        {"input": {"teamId": w.team_id(), "name": "Theme:New"}},
    )
    assert body["data"] is None
    return {"created label name/id": (created["name"], created["id"])}


def wa_create_full(w, rec):
    out = w.lp.create(
        "<title>",
        description="## Summary\nmarkdown",
        priority=3,
        state="Planned",
        label=["release-1.0,theme:ux"],
        parent=w.ident("umbrella"),
    )
    assert out["identifier"] == "WEA-9013" and out["url"].endswith("/i/WEA-9013")
    got = w.lp.resolve_issue(out["identifier"], "labels{nodes{name}} parent{identifier} description")
    assert got["state"]["name"] == "Planned" and got["priority"] == 3 and got["parent"]["identifier"] == "WEA-9001"
    assert sorted(n["name"] for n in got["labels"]["nodes"]) == ["release-1.0", "theme:ux"]
    return {"identifier": out["identifier"], "url": out["url"]}


def wa_create_quiet(w, rec):
    out = w.lp.create("<title>", priority=3, label=["release-1.0,theme:ux"])
    got = w.lp.resolve_issue(out["identifier"])
    assert got["state"]["name"] == "Pending"  # the team default state
    return {"identifier": out["identifier"]}


def wa_create_ac(w, rec):
    body = rec["inputs"]["description"]
    out = w.lp.create("<title>", description=body, parent=w.ident("umbrella"))
    assert w.lp.get(out["identifier"])["description"] == body  # stored and returned byte for byte
    return {"identifier": out["identifier"]}


def wa_update_description(w, rec):
    text = "## Acceptance Criteria\n- [x] one https://github.com/x/y/pull/1\n- [x] two tests/test_x.py\n"
    out = w.lp.update(w.ident("child"), description=text)
    assert w.lp.get(w.ident("child"))["description"] == text
    url = w.lp.resolve_issue(out["identifier"])["url"]
    return {"identifier": out["identifier"], "url": url}


def wa_update_state(target):
    def replay(w, rec):
        override = None
        if "--force-reason" in rec["argv"] or "--umbrella" in rec["argv"]:
            override = "[S-dev1-xxxxxxxx] linear.py override: comment before the state change"
        out = w.lp.update(w.ident("child"), state=target, override_comment=override)
        assert out["state"]["name"] == target
        if override:
            newest = w.lp.comments(w.ident("child"), limit=1)["comments"][0]
            assert newest["body"] == override
        return {"state": out["state"]["name"]}

    return replay


def wa_update_labels_priority(w, rec):
    out = w.lp.update(w.ident("child"), label=["release-1L1,bug"], priority=1)
    assert sorted(n["name"] for n in out["labels"]["nodes"]) == ["bug", "release-1L1"]  # replaced
    priority = w.lp.resolve_issue(w.ident("child"))["priority"]
    assert_int(priority)
    assert priority == 1
    return {"labels": [n["name"] for n in out["labels"]["nodes"]], "priority": priority}


def wa_add_label(w, rec):
    out = w.lp.update(w.ident("child"), add_label=["release-1L1"])
    assert sorted(n["name"] for n in out["labels"]["nodes"]) == ["release-1.0", "release-1L1", "theme:ux"]
    return {"labels": [n["name"] for n in out["labels"]["nodes"]]}


def wa_reparent(w, rec):
    out = w.lp.update(w.ident("child"), parent=w.ident("canonical"))
    assert out["parent"]["identifier"] == w.ident("canonical")
    cleared = w.lp.update(w.ident("child"), parent="none")
    assert cleared["parent"] is None
    return {"parent": out["parent"]["identifier"]}


def wa_title(w, rec):
    w.lp.update(w.ident("child"), title="<new title>")
    return {"title": w.lp.get(w.ident("child"))["title"]}


def wa_comment(w, rec):
    message = rec["argv"][-1]
    out = w.lp.comment(w.ident("child"), message)
    newest = w.lp.comments(w.ident("child"), limit=1)["comments"][0]
    assert newest["body"] == message and newest["id"] == out["id"]
    assert newest["author"] == "api-key:weather-app"  # writes record the key's actor
    reads = {"comment id/url": (out["id"], out["url"]), "comment id": out["id"]}
    return {k: reads[k] for k in rec["reads"]}


def wa_handoff_read(w, rec):
    message = "[S-dev1-cccc3333] ## Handoff\n### Next\n- step"
    w.lp.comment(w.ident("umbrella"), message)
    out = w.lp.comments(w.ident("umbrella"), limit=3)["comments"]
    assert out[0]["body"] == message
    return {"newest comment body": out[0]["body"], "author": out[0]["author"], "createdAt": out[0]["createdAt"]}


def wa_list_default(w, rec):
    out = w.lp.list()
    idents = [i["identifier"] for i in out]
    assert w.ident("done") not in idents and w.ident("umbrella") in idents  # open states only
    assert all(i["stateType"] not in ("completed", "canceled") for i in out)
    assert not any(i.startswith("R67") for i in (x["title"] for x in out))  # current project only
    for issue in out:
        assert_int(issue["priority"])
        assert_datetime(issue["updatedAt"])
    updated = [i["updatedAt"] for i in out]
    assert updated == sorted(updated, reverse=True), "orderBy updatedAt, newest first; the strings sort"
    reads = {k: [i[k] for i in out] for k in ("identifier", "priority", "state", "title", "updatedAt")}
    return {k: reads[k] for k in rec["reads"]}


def wa_list_all(w, rec):
    out = w.lp.list(all_=True, limit=3)
    assert len(out) == 3
    every = w.lp.list(all_=True, limit=250)
    assert w.ident("done") in [i["identifier"] for i in every]
    return {k: [i[k] for i in out] for k in rec["reads"]}


def wa_list_label(w, rec):
    out = w.lp.list(label="release-1.0,theme:ux")
    assert {i["identifier"] for i in out} == {w.ident("umbrella"), w.ident("child")}
    return {k: [i[k] for i in out] for k in rec["reads"]}


def wa_list_state(w, rec):
    out = w.lp.list(state=["In Review,Planned"])
    assert {i["state"] for i in out} == {"In Review", "Planned"}
    assert {i["identifier"] for i in out} == {w.ident("umbrella"), w.ident("child"), w.ident("canonical")}
    return {k: [i[k] for i in out] for k in rec["reads"]}


def wa_list_updated_since(w, rec):
    recent = w.lp.list(all_=True, updated_since="7d")
    assert w.ident("done") in [i["identifier"] for i in recent]
    future = w.lp.list(all_=True, updated_since=(datetime.now(UTC) + timedelta(days=2)).strftime("%Y-%m-%d"))
    assert future == []
    for issue in recent:
        assert_datetime(issue["updatedAt"])
    return {k: [i[k] for i in recent] for k in rec["reads"]}


def wa_list_parent(w, rec):
    out = w.lp.list(parent=w.ident("umbrella"))
    assert [i["identifier"] for i in out] == [w.ident("child")]
    return {k: [i[k] for i in out] for k in rec["reads"]}


def wa_list_all_projects(w, rec):
    out = w.lp.list(all_=True, all_projects=True, limit=250)
    titles = [i["title"] for i in out]
    assert any(t.startswith("R67-") for t in titles) and "Shipped thing" in titles  # whole team
    assert "B secret" not in titles  # never another team
    return {k: [i[k] for i in out] for k in rec["reads"]}


def wa_list_urgent(w, rec):
    out = w.lp.list(priorities=[1, 2])
    assert {i["priority"] for i in out} <= {1, 2} and {i["identifier"] for i in out} == {
        w.ident("urgent"),
        w.ident("child"),
    }
    return {k: [i[k] for i in out] for k in rec["reads"]}


def wa_list_json_fields(w, rec):
    out = w.lp.list(all_=True)
    subset = [{k: i[k] for k in ("identifier", "state", "title")} for i in out]
    assert subset and all(all(v is not None for v in row.values()) for row in subset)
    return {k: [row[k] for row in subset] for k in rec["reads"]}


RELATION_CREATE = "mutation($i:IssueRelationCreateInput!){issueRelationCreate(input:$i){success}}"


def wa_relation_duplicate(w, rec):
    data = w.gql(
        RELATION_CREATE, {"i": {"issueId": w.uuid("dupe"), "relatedIssueId": w.uuid("canonical"), "type": "duplicate"}}
    )
    assert data == {"issueRelationCreate": {"success": True}}
    return {"data.issueRelationCreate.success": data["issueRelationCreate"]["success"]}


def wa_duplicate_close_comment(w, rec):
    w.lp.comment(w.ident("dupe"), f"[S-dev1-xxxxxxxx] Closed as duplicate of {w.ident('canonical')}: same thing")
    return {}


def wa_duplicate_state(w, rec):
    # Without the relation the move is refused (the trace: "fails/unsupported without prior relation").
    with pytest.raises(AssertionError) as refused:
        w.lp.update(w.ident("dupe"), state="Duplicate")
    assert "duplicate relation" in str(refused.value)
    wa_relation_duplicate(w, TRACE[("weather-app", 37)])
    out = w.lp.update(w.ident("dupe"), state="Duplicate")
    assert out["state"]["name"] == "Duplicate"
    canceled = w.gql("query($id:String!){issue(id:$id){canceledAt completedAt}}", {"id": w.ident("dupe")})["issue"]
    assert_datetime(canceled["canceledAt"])
    assert canceled["completedAt"] is None
    return {"state": out["state"]["name"]}


def wa_relation_delete(w, rec):
    created = w.gql(
        "mutation($i:IssueRelationCreateInput!){issueRelationCreate(input:$i){success issueRelation{id}}}",
        {"i": {"issueId": w.uuid("canonical"), "relatedIssueId": w.uuid("dupe"), "type": "related"}},
    )
    relation_id = created["issueRelationCreate"]["issueRelation"]["id"]
    data = w.gql("mutation($id:String!){issueRelationDelete(id:$id){success}}", {"id": relation_id})
    assert data["issueRelationDelete"]["success"] is True
    again = w.gql.error("mutation($id:String!){issueRelationDelete(id:$id){success}}", {"id": relation_id}, "NOT_FOUND")
    assert again["data"] is None
    return {"success": data["issueRelationDelete"]["success"]}


PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 40
FILE_UPLOAD = (  # INFERRED from the trace's field list; linear.py's helper is inline in transcripts
    "mutation($c:String!,$f:String!,$s:Int!){fileUpload(contentType:$c,filename:$f,size:$s)"
    "{success uploadFile{uploadUrl assetUrl contentType filename size headers{key value}}}}"
)


def _upload(w) -> dict:
    data = w.gql(FILE_UPLOAD, {"c": "image/png", "f": "screenshot.png", "s": len(PNG)})["fileUpload"]
    assert data["success"] is True
    upload = data["uploadFile"]
    headers = {h["key"]: h["value"] for h in upload["headers"]}
    assert headers == {"Content-Type": "image/png"}
    path = upload["uploadUrl"].removeprefix("http://testserver")
    assert w.env.client.put(path, content=PNG, headers=headers).status_code == 200  # every returned header
    return upload


def wa_upload(w, rec):
    upload = _upload(w)
    assert upload["assetUrl"].startswith("http://testserver/assets/") and upload["assetUrl"].endswith("/screenshot.png")
    # The asset is served to the same team's key (wired seam), not to another team's.
    asset = upload["assetUrl"].removeprefix("http://testserver")
    anonymous = w.env.client
    assert anonymous.get(asset, headers={"Authorization": w.env.key_a}).content == PNG
    assert anonymous.get(asset, headers={"Authorization": w.env.key_b}).status_code == 404
    return {
        "uploadFile.uploadUrl": upload["uploadUrl"],
        "uploadFile.assetUrl": upload["assetUrl"],
        "uploadFile.headers[]": upload["headers"],
    }


def wa_attach(w, rec):
    upload = _upload(w)
    data = w.gql(
        "mutation($i:AttachmentCreateInput!){attachmentCreate(input:$i){success}}",
        {"i": {"issueId": w.uuid("child"), "url": upload["assetUrl"], "title": "UI evidence"}},
    )
    assert data["attachmentCreate"]["success"] is True
    shown = w.gql("query($id:String!){issue(id:$id){attachments{nodes{id title url}}}}", {"id": w.uuid("child")})
    assert shown["issue"]["attachments"]["nodes"][0]["url"] == upload["assetUrl"]  # visible on the issue
    return {"success": data["attachmentCreate"]["success"]}


def wa_in_review_probe(w, rec):
    # 0199 (not built) moves the issue on PR open; simulate that write, then replay the read.
    w.lp.update(w.ident("canonical"), state="In Review")
    out = w.lp.get(w.ident("canonical"), fields="identifier,state,url")
    assert out["state"] == "In Review"
    return {"state": out["state"]}


def wa_ac_audit(w, rec):
    description = w.lp.get(w.ident("child"))["description"]
    assert "## Acceptance Criteria" in description
    return {"Linear issue ## Acceptance Criteria section": description}


def wa_helper_scripts(w, rec):
    out = w.lp.get(w.ident("umbrella"), fields="identifier,state")
    return {"issue identifiers": out["identifier"], "state": out["state"]}


# -- relay67 (its own scripts; GraphQL verbatim from the trace) ----------------------------------


def r_transport(w, rec):
    ok = w.env.client.post(
        "/graphql", json={"query": "{ viewer { name } }", "variables": {}}, headers={"Authorization": w.env.key_a}
    )
    assert ok.status_code == 200 and ok.json() == {"data": {"viewer": {"name": "weather-app"}}}  # raw key
    bearer = w.gql.raw("{ viewer { name } }", headers={"Authorization": f"Bearer {w.env.key_a}"})
    assert bearer.json()["data"]["viewer"]["name"] == "weather-app"
    bad = w.gql.error("{ viewer { nope } }")  # non-empty errors[] aborts the script
    assert bad["errors"][0]["extensions"]["code"] == "GRAPHQL_VALIDATION_FAILED"
    unauth = w.gql.raw("{ viewer { name } }", headers={})
    assert unauth.status_code == 401
    return {"data": ok.json()["data"], "errors": bad["errors"]}


def r_teams(w, rec):
    data = w.gql("query { teams(first:50) { nodes { id key name issueEstimationType } } }")["teams"]["nodes"]
    assert [t["key"] for t in data] == ["WEA"] and data[0]["issueEstimationType"] == "notUsed"
    small = w.gql("{ teams(first:20){nodes{id key}} }")["teams"]["nodes"]
    assert small == [{"id": data[0]["id"], "key": "WEA"}]
    return {"nodes[].id": data[0]["id"], "nodes[].key": data[0]["key"]}


TYPE_ORDER = ["triage", "backlog", "unstarted", "started", "completed", "canceled", "duplicate"]


def r_states_table(w, rec):
    teams = w.gql("{ teams(first:50) { nodes { id key name states { nodes { id name type position } } } } }")
    team = teams["teams"]["nodes"][0]
    states = team["states"]["nodes"]
    for s in states:
        assert_int(s["position"])
    names = {s["name"] for s in states}
    assert {"Planned", "Pending"} <= names
    table = sorted(states, key=lambda s: (TYPE_ORDER.index(s["type"]), s["position"]))
    assert table[0]["name"] == "Pending"
    return {
        "team.key": team["key"],
        "states[].id": [s["id"] for s in states],
        "states[].name": [s["name"] for s in states],
        "states[].type": [s["type"] for s in states],
        "states[].position": [s["position"] for s in states],
    }


RECONCILE_LIST = (
    "query($prefix:String!){ issues(first:100, filter:{title:{startsWith:$prefix}}) { nodes { id identifier title "
    "state{name type} labels{nodes{name}} inverseRelations{nodes{type issue{identifier title state{type}}}} } } }"
)


def _reconcile_targets(nodes) -> dict[str, str]:
    """set_linear_states.py's rule (trace line 5)."""
    targets = {}
    for node in nodes:
        if not re.match(r"^R67-(\d+)", node["title"]) or node["state"]["type"] in ("started", "completed"):
            continue
        labels = {n["name"] for n in node["labels"]["nodes"]}
        blockers = [
            r
            for r in node["inverseRelations"]["nodes"]
            if r["type"] == "blocks" and r["issue"]["state"]["type"] not in ("completed", "canceled")
        ]
        target = "Pending" if "owner-action" in labels or blockers else "Planned"
        if target != node["state"]["name"]:
            targets[node["id"]] = target
    return targets


def r_reconcile_list(w, rec):
    nodes = w.gql(RECONCILE_LIST, {"prefix": "R67-"})["issues"]["nodes"]
    assert all(n["title"].startswith("R67-") for n in nodes)
    r2 = next(n for n in nodes if n["title"].startswith("R67-02"))
    assert r2["inverseRelations"]["nodes"][0]["type"] == "blocks"
    assert r2["inverseRelations"]["nodes"][0]["issue"]["identifier"] == w.ident("r1")
    # % and _ are literal in startsWith, and matching is case-sensitive.
    assert w.gql(RECONCILE_LIST, {"prefix": "R67%"})["issues"]["nodes"] == []
    assert w.gql(RECONCILE_LIST, {"prefix": "r67-"})["issues"]["nodes"] == []
    return {
        "title (regex ^R67-(\\d+))": [n["title"] for n in nodes],
        "state.name": [n["state"]["name"] for n in nodes],
        "state.type": [n["state"]["type"] for n in nodes],
        "labels.nodes[].name": [[x["name"] for x in n["labels"]["nodes"]] for n in nodes],
        "inverseRelations.nodes[].type": r2["inverseRelations"]["nodes"][0]["type"],
        "inverseRelations.nodes[].issue.state.type": r2["inverseRelations"]["nodes"][0]["issue"]["state"]["type"],
        "inverseRelations.nodes[].issue.identifier": r2["inverseRelations"]["nodes"][0]["issue"]["identifier"],
    }


RECONCILE_UPDATE = (
    "mutation($id:String!,$input:IssueUpdateInput!){ issueUpdate(id:$id,input:$input)"
    "{ success issue{identifier state{name} } } }"
)


def _reconcile_run(w) -> list[dict]:
    nodes = w.gql(RECONCILE_LIST, {"prefix": "R67-"})["issues"]["nodes"]
    states = {
        s["name"]: s["id"]
        for s in w.gql("{ teams(first:50) { nodes { id key name states { nodes { id name type position } } } } }")[
            "teams"
        ]["nodes"][0]["states"]["nodes"]
    }
    results = []
    for issue_id, target in _reconcile_targets(nodes).items():
        results.append(w.gql(RECONCILE_UPDATE, {"id": issue_id, "input": {"stateId": states[target]}})["issueUpdate"])
    return results


def r_reconcile(w, rec):
    first = _reconcile_run(w)
    assert {r["issue"]["identifier"] for r in first} == {w.ident("r2"), w.ident("r3")}
    assert _reconcile_run(w) == []  # idempotent: the second run changes nothing
    return {"state.type": "checked", "labels": "checked", "blockers": "checked"}


def r_update_state(w, rec):
    results = _reconcile_run(w)
    assert results and all(r["success"] for r in results)
    assert {r["issue"]["state"]["name"] for r in results} == {"Pending"}
    one = results[0]
    return {"success": one["success"], "issue.identifier": one["issue"]["identifier"], "issue.state.name": "Pending"}


FETCH_ISSUE = "query($id:String!){ issue(id:$id){ identifier title description state{name} } }"


def r_fetch_issue(w, rec):
    data = w.gql(FETCH_ISSUE, {"id": w.ident("child")})["issue"]
    nobody = w.gql(FETCH_ISSUE, {"id": w.ident("umbrella")})["issue"]
    assert nobody["description"] is None  # description is nullable
    return {
        "identifier": data["identifier"],
        "title": data["title"],
        "description (nullable)": data["description"],
        "state.name": data["state"]["name"],
    }


def r_list_project(w, rec):
    query = (
        "query($after:String,$project:ID){ issues(first:100, after:$after, orderBy:createdAt, "
        "filter:{project:{id:{eq:$project}}}) { pageInfo{hasNextPage endCursor} nodes{ identifier title "
        "state{name type} labels{nodes{name}} updatedAt } } }"
    )
    project = w.project_id("Relay67")
    with w.env.maker() as s:  # enough issues for a second page of 100
        relay = TeamService(s).get_project_ref("Relay67", team_id=w.env.wea)
        issues = LinearIssueService(s)
        for n in range(100):
            issues.create(relay.id, f"Bulk {n:03d}")
    seen, after, pages = [], None, []
    while True:
        data = w.gql(query, {"after": after, "project": project})["issues"]
        pages.append(data["pageInfo"])
        seen.extend(data["nodes"])
        if not data["pageInfo"]["hasNextPage"]:
            break
        after = data["pageInfo"]["endCursor"]
    assert len(pages) == 2 and pages[0]["hasNextPage"] is True and pages[1]["hasNextPage"] is False
    assert len(seen) == len({n["identifier"] for n in seen}) == 106  # no duplicates, nothing skipped
    assert all(not n["title"].startswith("Umbrella") for n in seen)  # project filter
    return {
        "pageInfo.hasNextPage": [p["hasNextPage"] for p in pages],
        "pageInfo.endCursor": [p["endCursor"] for p in pages],
        "state.type": [n["state"]["type"] for n in seen],
        "state.name": [n["state"]["name"] for n in seen],
        "labels.nodes[].name": [[x["name"] for x in n["labels"]["nodes"]] for n in seen],
    }


COMMENT_RESOLVE = (
    "query($id:String!){ issue(id:$id){ id identifier title state{id name} "
    "team{ id states(first:50){nodes{id name type}} } } }"
)


def r_comment_resolve(w, rec):
    data = w.gql(COMMENT_RESOLVE, {"id": w.ident("child")})["issue"]
    names = {s["name"].lower(): s["id"] for s in data["team"]["states"]["nodes"]}
    assert names["in review"] == data["state"]["id"]
    # Trace line 9: an unknown identifier is an error with code NOT_FOUND and data null.
    missing = w.gql.error(COMMENT_RESOLVE, {"id": "WEA-1"}, "NOT_FOUND")
    assert missing["data"] is None and missing["errors"][0]["path"] == ["issue"]
    return {
        "issue (null => not found)": missing["data"],
        "id": data["id"],
        "state.id": data["state"]["id"],
        "team.states.nodes[].name": list(names),
        "team.states.nodes[].id": list(names.values()),
    }


COMMENT_CREATE = "mutation($input:CommentCreateInput!){ commentCreate(input:$input){ success comment{ id url } } }"


def r_comment_create(w, rec):
    body = rec["inputs"]["input"]["body"]
    data = w.gql(COMMENT_CREATE, {"input": {"issueId": w.uuid("child"), "body": body}})["commentCreate"]
    assert data["success"] is True and data["comment"]["url"].endswith(f"#comment-{data['comment']['id']}")
    reads = {"success": data["success"], "comment.url": data["comment"]["url"]}
    return {k: reads[k] for k in rec["reads"]}


def r_comment_and_move(w, rec):
    query = (
        "mutation($id:String!,$input:IssueUpdateInput!){ issueUpdate(id:$id,input:$input)"
        "{ success issue{ state{name} } } }"
    )
    issue = w.gql(COMMENT_RESOLVE, {"id": w.ident("child")})["issue"]
    w.gql(COMMENT_CREATE, {"input": {"issueId": issue["id"], "body": "moving to Merged"}})
    states = {s["name"]: s["id"] for s in issue["team"]["states"]["nodes"]}
    assert states["Merged"] != issue["state"]["id"]
    data = w.gql(query, {"id": issue["id"], "input": {"stateId": states["Merged"]}})["issueUpdate"]
    assert data == {"success": True, "issue": {"state": {"name": "Merged"}}}
    return {"success": data["success"], "issue.state.name": data["issue"]["state"]["name"]}


ISSUE_COMMENTS_PAGE = (  # INFERRED: line 13 has no recorded GraphQL (it ran through MCP list_comments)
    "query($id:String!,$after:String){ issue(id:$id){ comments(first:2, after:$after)"
    "{ pageInfo{hasNextPage endCursor} nodes{ body createdAt } } } }"
)


def r_continuation_read(w, rec):
    w.gql(COMMENT_CREATE, {"input": {"issueId": w.uuid("umbrella"), "body": "**Continuation prompt: newer**\n\nx"}})
    w.gql(COMMENT_CREATE, {"input": {"issueId": w.uuid("umbrella"), "body": "after the newest prompt"}})
    seen, after = [], None
    while True:
        page = w.gql(ISSUE_COMMENTS_PAGE, {"id": w.uuid("umbrella"), "after": after})["issue"]["comments"]
        seen.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    assert len(seen) == 6  # every comment, across pages
    chronological = list(reversed(seen))
    created = [c["createdAt"] for c in chronological]
    assert created == sorted(created)
    start = max(i for i, c in enumerate(chronological) if c["body"].startswith("**Continuation prompt:"))
    handoff = chronological[start:]
    assert [c["body"].split("\n")[0] for c in handoff] == ["**Continuation prompt: newer**", "after the newest prompt"]
    return {"comments[].body": [c["body"] for c in seen], "comments[].createdAt": created}


def r_create_team(w, rec):
    nodes = w.gql("{ teams(first:20){ nodes{ id key name } } }")["teams"]["nodes"]
    assert [n["key"] for n in nodes] == ["WEA"]
    return {"nodes[].key == WEA": nodes[0]["key"]}


def r_create_states_labels(w, rec):
    query = (
        "query($id:String!){ team(id:$id){ states(first:30){nodes{id name type}} labels(first:100){nodes{id name}} } }"
    )
    data = w.gql(query, {"id": w.team_id()})["team"]
    by_key = w.gql(query, {"id": "WEA"})["team"]  # team(id) also takes the key
    assert by_key == data
    labels = {n["name"].lower(): n["id"] for n in data["labels"]["nodes"]}
    assert "claude-session" in labels
    return {
        "states.nodes[].name": [n["name"] for n in data["states"]["nodes"]],
        "states.nodes[].id": [n["id"] for n in data["states"]["nodes"]],
        "labels.nodes[].name": list(labels),
        "labels.nodes[].id": list(labels.values()),
    }


def r_projects(w, rec):
    nodes = w.gql("{ projects(first:50){ nodes{ id name } } }")["projects"]["nodes"]
    match = [n for n in nodes if n["name"].lower() == "relay67"]
    assert len(match) == 1 and "other" not in {n["name"] for n in nodes}
    return {"nodes[].name (case-insensitive match to Relay67)": match[0]["name"], "nodes[].id": match[0]["id"]}


def r_project_issues_titles(w, rec):
    query = "query($id:String!){ project(id:$id){ issues(first:250){ nodes{ identifier title url } } } }"
    nodes = w.gql(query, {"id": w.project_id()})["project"]["issues"]["nodes"]
    titles = {n["title"] for n in nodes}
    assert "R67-01 Scaffold" in titles and "Umbrella: release 1.0" not in titles
    by_name = w.gql(query, {"id": "Relay67"})["project"]["issues"]["nodes"]  # project(id) also takes the name
    assert by_name == nodes
    return {
        "nodes[].title (exact equality for idempotency)": [n["title"] for n in nodes],
        "identifier": [n["identifier"] for n in nodes],
        "url": [n["url"] for n in nodes],
    }


LABEL_CREATE = (
    "mutation($input:IssueLabelCreateInput!){ issueLabelCreate(input:$input){ success issueLabel{ id name } } }"
)


def r_label_create(w, rec):
    data = w.gql(LABEL_CREATE, {"input": {"teamId": w.team_id(), "name": "new-label"}})["issueLabelCreate"]
    assert data["success"] is True
    issue = w.gql(
        "mutation($input:IssueCreateInput!){ issueCreate(input:$input){ success issue{ id } } }",
        {
            "input": {
                "teamId": w.team_id(),
                "projectId": w.project_id(),
                "title": "uses it",
                "labelIds": [data["issueLabel"]["id"]],
            }
        },
    )
    assert issue["issueCreate"]["success"] is True  # the id is then used in labelIds
    return {"issueLabel.id": data["issueLabel"]["id"], "issueLabel.name": data["issueLabel"]["name"]}


ISSUE_CREATE = (
    "mutation($input:IssueCreateInput!){ issueCreate(input:$input){ success issue{ id identifier url title } } }"
)


def r_issue_create(w, rec):
    base = {"teamId": w.team_id(), "projectId": w.project_id(), "description": "x" * 4000}
    plain = w.gql(
        ISSUE_CREATE,
        {"input": {**base, "title": "R67-10 New", "priority": 3, "labelIds": [w.label_id("claude-session")]}},
    )["issueCreate"]
    assert plain["success"] is True and plain["issue"]["title"] == "R67-10 New"
    state = w.gql("query($id:String!){ issue(id:$id){ state{name} priority } }", {"id": plain["issue"]["id"]})["issue"]
    assert state == {"state": {"name": "Pending"}, "priority": 3}  # default state unless stateId given
    stated = w.gql(
        ISSUE_CREATE, {"input": {**base, "title": "R67-11 Planned", "priority": 0, "stateId": w.state_id("Planned")}}
    )["issueCreate"]
    got = w.gql(
        "query($id:String!){ issue(id:$id){ state{name} priority priorityLabel } }", {"id": stated["issue"]["id"]}
    )
    assert got["issue"] == {"state": {"name": "Planned"}, "priority": 0, "priorityLabel": "No priority"}
    missing_project = w.gql.error(ISSUE_CREATE, {"input": {"teamId": w.team_id(), "title": "no project"}})
    assert missing_project["data"] is None
    return {
        k: v
        for k, v in {
            "success": plain["success"],
            "issue.id": plain["issue"]["id"],
            "issue.identifier": plain["issue"]["identifier"],
            "issue.url": plain["issue"]["url"],
        }.items()
        if k in rec["reads"]
    }


def r_resolve_blocked(w, rec):
    query = "query($id:String!){ issue(id:$id){ id identifier } }"
    data = w.gql(query, {"id": w.ident("r2")})["issue"]
    # Trace line 20: an unknown identifier is an error with code NOT_FOUND and data null.
    missing = w.gql.error(query, {"id": "WEA-424242"}, "NOT_FOUND")
    assert missing["data"] is None
    return {"issue (null => skipped with message)": missing["data"], "id": data["id"], "identifier": data["identifier"]}


def r_relation_blocks(w, rec):
    new = w.gql(
        ISSUE_CREATE, {"input": {"teamId": w.team_id(), "projectId": w.project_id(), "title": "R67-12 Blocker"}}
    )
    blocker = new["issueCreate"]["issue"]
    data = w.gql(
        "mutation($input:IssueRelationCreateInput!){ issueRelationCreate(input:$input){ success } }",
        {"input": {"issueId": blocker["id"], "relatedIssueId": w.uuid("r3"), "type": "blocks"}},
    )
    assert data["issueRelationCreate"]["success"] is True
    inverse = w.gql(
        "query($id:String!){ issue(id:$id){ inverseRelations{nodes{type issue{identifier}}} } }", {"id": w.uuid("r3")}
    )["issue"]["inverseRelations"]["nodes"]
    assert {"type": "blocks", "issue": {"identifier": blocker["identifier"]}} in inverse
    return {"success": data["issueRelationCreate"]["success"]}


def r_bulk_auth(w, rec):
    query = (
        "{ viewer{name} teams(first:50){nodes{id key name issueEstimationType}} "
        "projects(first:100){nodes{id name teams(first:5){nodes{id}}}} }"
    )
    data = w.gql(query)
    team = data["teams"]["nodes"][0]
    relay = next(p for p in data["projects"]["nodes"] if p["name"] == "Relay67")
    assert data["viewer"]["name"] == "weather-app" and relay["teams"]["nodes"] == [{"id": team["id"]}]
    return {
        "viewer.name": data["viewer"]["name"],
        "team.issueEstimationType (notUsed => skip estimates)": team["issueEstimationType"],
        "project.teams.nodes[].id": relay["teams"]["nodes"][0]["id"],
    }


def r_bulk_titles(w, rec):
    query = "query($id:String!){ project(id:$id){ issues(first:250){ nodes{ identifier title } } } }"
    nodes = w.gql(query, {"id": w.project_id()})["project"]["issues"]["nodes"]
    markers = {m.group(0) for n in nodes if (m := re.match(r"^R67-\d+", n["title"]))}
    assert {"R67-01", "R67-02", "R67-03"} <= markers
    return {"title (regex ^R67-\\d+ marker)": sorted(markers)}


def r_bulk_labels(w, rec):
    query = "query($id:String!){ team(id:$id){ labels(first:250){ nodes{ id name } } } }"
    nodes = w.gql(query, {"id": w.team_id()})["team"]["labels"]["nodes"]
    assert len(nodes) == 6
    return {"labels.nodes[].name": [n["name"] for n in nodes], "labels.nodes[].id": [n["id"] for n in nodes]}


def r_bulk_create(w, rec):
    query = "mutation($input:IssueCreateInput!){ issueCreate(input:$input){ success issue{ identifier url title } } }"
    out = []
    for n in range(20, 23):
        out.append(
            w.gql(
                query,
                {
                    "input": {
                        "teamId": w.team_id(),
                        "projectId": w.project_id(),
                        "title": f"R67-{n} Bulk",
                        "description": "body",
                        "priority": 4,
                        "labelIds": [w.label_id("claude-session")],
                        "estimate": 3,  # accepted and ignored
                    }
                },
            )["issueCreate"]
        )
    assert [o["issue"]["identifier"] for o in out] == ["WEA-9013", "WEA-9014", "WEA-9015"]
    return {
        "success": out[0]["success"],
        "identifier": out[0]["issue"]["identifier"],
        "url": out[0]["issue"]["url"],
        "title": out[0]["issue"]["title"],
    }


LINK_DEPS_LIST = (
    '{ issues(first:100, filter:{title:{startsWith:"R67-"}}) { nodes{ id identifier title '
    "relations{ nodes{ type relatedIssue{identifier} } } } } }"
)


def r_link_list(w, rec):
    nodes = w.gql(LINK_DEPS_LIST)["issues"]["nodes"]
    r1 = next(n for n in nodes if n["title"].startswith("R67-01"))
    assert r1["relations"]["nodes"] == [{"type": "blocks", "relatedIssue": {"identifier": w.ident("r2")}}]
    return {
        "relations.nodes[].type": r1["relations"]["nodes"][0]["type"],
        "relations.nodes[].relatedIssue.identifier": r1["relations"]["nodes"][0]["relatedIssue"]["identifier"],
        "title marker": [n["title"][:6] for n in nodes],
    }


def r_link_create(w, rec):
    query = "mutation($input:IssueRelationCreateInput!){ issueRelationCreate(input:$input){ success } }"
    edge = {"input": {"issueId": w.uuid("r2"), "relatedIssueId": w.uuid("r3"), "type": "blocks"}}
    assert w.gql(query, edge)["issueRelationCreate"]["success"] is True
    duplicate = w.gql.error(query, edge)  # a duplicate create is rejected, as Linear does
    assert duplicate["data"] is None
    cycle = w.gql.error(query, {"input": {"issueId": w.uuid("r3"), "relatedIssueId": w.uuid("r1"), "type": "blocks"}})
    assert "cycle" in cycle["errors"][0]["message"]
    return {"success": True}


UNLINK_GET = (
    "query($id:String!){ issue(id:$id){ id identifier title "
    "relations{nodes{id type relatedIssue{id identifier title}}} "
    "inverseRelations{nodes{id type issue{id identifier title}}} } }"
)


def r_unlink_get(w, rec):
    data = w.gql(UNLINK_GET, {"id": w.ident("r1")})["issue"]
    edge = data["relations"]["nodes"][0]
    assert (
        edge["type"] == "blocks" and edge["relatedIssue"]["identifier"] == w.ident("r2") and UUID_RE.match(edge["id"])
    )
    return {
        "relations.nodes[].id (relation id)": edge["id"],
        "relations.nodes[].type": edge["type"],
        "relations.nodes[].relatedIssue.identifier": edge["relatedIssue"]["identifier"],
    }


def r_unlink(w, rec):
    edge = w.gql(UNLINK_GET, {"id": w.ident("r1")})["issue"]["relations"]["nodes"][0]
    data = w.gql("mutation($id:String!){ issueRelationDelete(id:$id){ success } }", {"id": edge["id"]})
    blocked = w.gql(UNLINK_GET, {"id": w.ident("r2")})["issue"]
    assert blocked["inverseRelations"]["nodes"] == []  # the mirrored inverse relation is gone too
    assert w.gql(UNLINK_GET, {"id": w.ident("r1")})["issue"]["relations"]["nodes"] == []
    return {"success (not checked)": data["issueRelationDelete"]["success"]}


NEXT_SESSION = (
    "query($name:String!,$after:String){ projects(filter:{name:{eq:$name}}, first:1){ nodes{ name "
    "issues(first:50, after:$after){ pageInfo{hasNextPage endCursor} nodes{ identifier title sortOrder url "
    "state{name} labels{nodes{name}} inverseRelations{nodes{type issue{identifier title state{name}}}} } } } } }"
)


def _next_session_issues(w) -> tuple[list[dict], list[dict]]:
    seen, pages, after = [], [], None
    while True:
        projects = w.gql(NEXT_SESSION, {"name": "Relay67", "after": after})["projects"]["nodes"]
        assert projects, "projects.nodes[0] (empty => abort)"
        page = projects[0]["issues"]
        pages.append(page["pageInfo"])
        seen.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return seen, pages
        after = page["pageInfo"]["endCursor"]


def r_next_session(w, rec):
    with w.env.maker() as s:  # more than one page of 50
        relay = TeamService(s).get_project_ref("Relay67", team_id=w.env.wea)
        for n in range(50):
            LinearIssueService(s).create(relay.id, f"Filler {n:02d}")
    assert w.gql(NEXT_SESSION, {"name": "relay67", "after": None})["projects"]["nodes"] == []  # exact name
    seen, pages = _next_session_issues(w)
    assert len(pages) == 2 and len(seen) == 56 and len({n["identifier"] for n in seen}) == 56
    queue = sorted(
        (n for n in seen if "claude-session" in [x["name"] for x in n["labels"]["nodes"]]),
        key=lambda n: (n["sortOrder"] is None, n["sortOrder"]),
    )
    assert [n["sortOrder"] for n in queue] == [1, 2, 3]
    for n in queue:
        assert_int(n["sortOrder"])
    blocked = next(n for n in queue if n["identifier"] == w.ident("r2"))
    edge = blocked["inverseRelations"]["nodes"][0]
    return {
        "projects.nodes[0] (empty => abort)": "Relay67",
        "issues.pageInfo.*": pages,
        "sortOrder (nullable)": [n["sortOrder"] for n in queue],
        "state.name": [n["state"]["name"] for n in queue],
        "labels.nodes[].name": [[x["name"] for x in n["labels"]["nodes"]] for n in queue],
        "inverseRelations.nodes[].type": edge["type"],
        "inverseRelations.nodes[].issue.state.name": edge["issue"]["state"]["name"],
    }


def r_next_pick(w, rec):
    """next_session.py's pick rule (trace line 31) on the line 30 data."""
    seen, _ = _next_session_issues(w)
    done = {"Done", "Canceled", "Cancelled", "Duplicate"}
    skip = done | {"Pending", "UAT", "In Review"}
    queue = sorted(
        (n for n in seen if "claude-session" in [x["name"] for x in n["labels"]["nodes"]]),
        key=lambda n: (n["sortOrder"] is None, n["sortOrder"]),
    )

    def blocked(n):
        return any(
            r["type"] == "blocks" and r["issue"]["state"]["name"] not in done for r in n["inverseRelations"]["nodes"]
        )

    pick = next(n for n in queue if n["state"]["name"] not in skip and not blocked(n))
    assert pick["identifier"] == w.ident("r1")
    owner = [n["identifier"] for n in queue if "owner-action" in [x["name"] for x in n["labels"]["nodes"]]]
    assert owner == [w.ident("r3")]
    return {"state.name": pick["state"]["name"], "labels": owner, "inverseRelations": blocked(queue[1])}


def r_pick_body(w, rec):
    data = w.gql("query($id:String!){ issue(id:$id){ description } }", {"id": w.ident("r1")})["issue"]
    assert data["description"] is None  # '(no body)'
    return {"description (nullable => '(no body)')": data["description"]}


def r_initiatives(w, rec):
    query = "{ initiatives(first:50){ nodes{ id name } } }"
    assert w.gql(query)["initiatives"]["nodes"] == []
    created = _initiative(w)
    nodes = w.gql(query)["initiatives"]["nodes"]
    assert nodes == [{"id": created["id"], "name": "Human in the loop"}]
    return {"nodes[].name == <initiative title>": nodes[0]["name"]}


def _initiative(w) -> dict:
    query = "mutation($input:InitiativeCreateInput!){ initiativeCreate(input:$input){ success initiative{ id name } } }"
    data = w.gql(query, {"input": {"name": "Human in the loop", "description": "short"}})["initiativeCreate"]
    assert data["success"] is True
    return data["initiative"]


def r_initiative_create(w, rec):
    created = _initiative(w)
    too_long = w.gql.error(
        "mutation($input:InitiativeCreateInput!){ initiativeCreate(input:$input){ success } }",
        {"input": {"name": "x", "description": "d" * 256}},
    )
    assert "255" in too_long["errors"][0]["message"]  # "Linear caps length"
    return {"initiative.id": created["id"], "initiative.name": created["name"]}


def r_initiative_link(w, rec):
    created = _initiative(w)
    query = "mutation($input:InitiativeToProjectCreateInput!){ initiativeToProjectCreate(input:$input){ success } }"
    link = {"input": {"initiativeId": created["id"], "projectId": w.project_id()}}
    assert w.gql(query, link)["initiativeToProjectCreate"]["success"] is True
    assert w.gql(query, link)["initiativeToProjectCreate"]["success"] is True  # already linked: tolerated
    detail = w.gql("query($i:String!){initiative(id:$i){id name projects{nodes{name}}}}", {"i": created["id"]})
    assert detail["initiative"]["projects"]["nodes"] == [{"name": "Relay67"}]
    return {"success": True}


def r_hil_lookups(w, rec):
    projects = w.gql("{ projects(first:100){ nodes{ id name } } }")["projects"]["nodes"]
    project = next(p for p in projects if p["name"] == "Relay67")
    states = w.gql("query($id:String!){ team(id:$id){ states{nodes{id name}} } }", {"id": w.team_id()})
    labels = w.gql("query($id:String!){ team(id:$id){ labels{nodes{id name}} } }", {"id": w.team_id()})
    return {
        "project by exact name Relay67 (never created)": project["id"],
        "state name->id map": {s["name"]: s["id"] for s in states["team"]["states"]["nodes"]},
        "label name->id map": {s["name"]: s["id"] for s in labels["team"]["labels"]["nodes"]},
    }


def r_hil_label(w, rec):
    query = "mutation($input:IssueLabelCreateInput!){ issueLabelCreate(input:$input){ issueLabel{ id } } }"
    data = w.gql(
        query, {"input": {"name": "hil-queue", "teamId": w.team_id(), "color": "#26b5ce", "description": "queue"}}
    )
    bad_color = w.gql.error(query, {"input": {"name": "c2", "teamId": w.team_id(), "color": "red"}}, "INVALID_INPUT")
    assert bad_color["data"] is None
    return {"issueLabel.id": data["issueLabelCreate"]["issueLabel"]["id"]}


HIL_LIST = (
    "query($id:String!){ project(id:$id){ issues(first:100){ nodes{ id identifier title sortOrder state{name} } } } }"
)


def r_hil_list(w, rec):
    nodes = w.gql(HIL_LIST, {"id": w.project_id()})["project"]["issues"]["nodes"]
    orders = {n["title"]: n["sortOrder"] for n in nodes}
    assert orders["R67-01 Scaffold"] == 1 and orders["R1 Launch: release tracking"] == 0
    for value in orders.values():
        assert_int(value)
    return {
        "title": list(orders),
        "sortOrder (float)": list(orders.values()),
        "identifier": [n["identifier"] for n in nodes],
    }


def r_hil_create(w, rec):
    query = "mutation($input:IssueCreateInput!){ issueCreate(input:$input){ issue{ id identifier title sortOrder } } }"
    data = w.gql(
        query,
        {
            "input": {
                "teamId": w.team_id(),
                "projectId": w.project_id(),
                "title": "Session 1",
                "description": "x" * 6000,
                "priority": 2,
                "stateId": w.state_id("Planned"),
                "labelIds": [w.label_id("claude-session"), w.label_id("bug")],
                "sortOrder": 7.5,
            }
        },
    )["issueCreate"]["issue"]
    assert data["sortOrder"] != 7.5  # sortOrder in the create input is ignored, as Linear does
    return {"identifier": data["identifier"], "id": data["id"]}


def r_hil_sort_update(w, rec):
    query = "mutation($id:String!,$input:IssueUpdateInput!){ issueUpdate(id:$id,input:$input){ success } }"
    for value in (2.5, 3, -1.25):
        assert w.gql(query, {"id": w.uuid("r1"), "input": {"sortOrder": value}})["issueUpdate"]["success"] is True
        back = w.gql(HIL_LIST, {"id": w.project_id()})["project"]["issues"]["nodes"]
        got = next(n["sortOrder"] for n in back if n["identifier"] == w.ident("r1"))
        assert got == value and type(got) is type(value)  # reads back exactly; 3 is 3, not 3.0
    synced = w.gql(query, {"id": w.uuid("r1"), "input": {"description": "--sync-bodies"}})
    assert synced["issueUpdate"]["success"] is True
    return {"success": True}


HIL_RELATIONS = (
    "query($id:String!,$after:String){ project(id:$id){ issues(first:50, after:$after){ "
    "pageInfo{hasNextPage endCursor} nodes{ identifier relations{nodes{type relatedIssue{identifier}}} } } } }"
)


def r_hil_relations(w, rec):
    data = w.gql(HIL_RELATIONS, {"id": w.project_id(), "after": None})["project"]["issues"]
    edges = [
        (n["identifier"], r["type"], r["relatedIssue"]["identifier"])
        for n in data["nodes"]
        for r in n["relations"]["nodes"]
    ]
    assert edges == [(w.ident("r1"), "blocks", w.ident("r2"))]
    return {"relations.nodes[].type": edges[0][1], "relations.nodes[].relatedIssue.identifier": edges[0][2]}


def r_hil_relation_create(w, rec):
    query = "mutation($input:IssueRelationCreateInput!){ issueRelationCreate(input:$input){ success } }"
    data = w.gql(query, {"input": {"issueId": w.uuid("r1"), "relatedIssueId": w.uuid("r3"), "type": "blocks"}})
    return {"success": data["issueRelationCreate"]["success"]}


def r_milestones(w, rec):
    query = "query($project:String!){ project(id:$project){ projectMilestones{ nodes{ name } } } }"
    names = [n["name"] for n in w.gql(query, {"project": w.project_id()})["project"]["projectMilestones"]["nodes"]]
    assert set(names) == {"R1 Launch", "R2 Polish"}
    return {"projectMilestones.nodes[].name": names}


CLOSEOUT = (
    "query($after:String,$project:ID,$milestone:String){ issues(first:100, after:$after, filter:{ "
    "project:{id:{eq:$project}}, projectMilestone:{name:{eq:$milestone}} }){ pageInfo{hasNextPage endCursor} "
    "nodes{ identifier title state{name type} } } }"
)


def _closeout_issues(w, milestone="R1 Launch") -> tuple[list[dict], list[dict]]:
    seen, pages, after = [], [], None
    while True:
        data = w.gql(CLOSEOUT, {"after": after, "project": w.project_id(), "milestone": milestone})["issues"]
        pages.append(data["pageInfo"])
        seen.extend(data["nodes"])
        if not data["pageInfo"]["hasNextPage"]:
            return seen, pages
        after = data["pageInfo"]["endCursor"]


def r_closeout_list(w, rec):
    seen, pages = _closeout_issues(w)
    assert {n["title"] for n in seen} == {"R1 Launch: release tracking", "R67-04 Launch work", "Dropped launch work"}
    assert _closeout_issues(w, "r1 launch")[0] == []  # milestone names are case-sensitive
    return {
        "pageInfo.hasNextPage": pages[-1]["hasNextPage"],
        "pageInfo.endCursor": pages[-1]["endCursor"],
        "title": [n["title"] for n in seen],
        "identifier": [n["identifier"] for n in seen],
        "state.name": [n["state"]["name"] for n in seen],
        "state.type": [n["state"]["type"] for n in seen],
    }


def r_closeout_verdict(w, rec):
    """release_closeout.py's verdict (trace line 45)."""
    seen, _ = _closeout_issues(w)
    tracking = [n for n in seen if n["title"].startswith("R1 Launch:")]
    work = [n for n in seen if n not in tracking]
    assert len(tracking) == 1 and work
    assert all(n["state"]["type"] in ("completed", "canceled", "cancelled", "duplicate") for n in work)  # passes
    return {
        "title prefix": tracking[0]["title"],
        "state.type": [n["state"]["type"] for n in work],
        "state.name": [n["state"]["name"] for n in work],
        "identifier": tracking[0]["identifier"],
    }


def r_fetch_with_comments(w, rec):
    # INFERRED: the --comments variant's GraphQL is not recorded.
    query = (
        "query($id:String!){ issue(id:$id){ identifier description comments(first:50){ nodes{ body createdAt } } } }"
    )
    data = w.gql(query, {"id": w.ident("umbrella")})["issue"]
    assert len(data["comments"]["nodes"]) == 4
    return {"description": data["description"], "comments": data["comments"]["nodes"]}


def r_fetch_out(w, rec):
    # INFERRED: the --out variant's GraphQL is not recorded; it reads bodies like trace line 7.
    bodies = [w.gql(FETCH_ISSUE, {"id": w.ident(n)})["issue"]["description"] for n in ("child", "umbrella")]
    assert bodies[0] and bodies[1] is None
    return {"description": bodies}


def r_release_issue(w, rec):
    # INFERRED: superseded variant naming the tracking issue explicitly; resolved like trace line 7.
    data = w.gql(FETCH_ISSUE, {"id": w.ident("tracking")})["issue"]
    assert data["title"].startswith("R1 Launch:")
    return {"tracking issue": data["identifier"]}


# -- relay67 MCP lines (the Linear MCP tool names, served by the compat tools) -------------------


def _mcp(w):
    """call(tool, **arguments) -> decoded result, through the FastMCP layer."""
    server = mcp_server.build_server(w.env.maker)

    def call(tool, /, **arguments):
        (content,) = asyncio.run(server.call_tool(tool, arguments))
        return json.loads(content.text)

    return call


def mcp_get_issue(w, rec):
    call = _mcp(w)
    out = call("get_issue", id=w.ident("r2"), includeRelations=True, fields=["state", "relations"])
    assert out == {"state": "Planned", "relations": out["relations"]} and out["relations"]["blockedBy"] == [
        w.ident("r1")
    ]
    return {"state": out["state"], "relations": out["relations"]}


def mcp_list_issues(w, rec):
    out = _mcp(w)(
        "list_issues",
        team="WEA",
        project="Relay67",
        query="r67-",
        limit=50,
        fields=["identifier", "title", "state"],
        createdAt="-P7D",
        updatedAt="-P7D",
        includeArchived=False,
    )
    assert {i["identifier"] for i in out["issues"]} == {w.ident(n) for n in ("r1", "r2", "r3", "work_done")}
    return {key: [i[key] for i in out["issues"]] for key in ("identifier", "title", "state")}


def mcp_list_comments(w, rec):
    call = _mcp(w)
    for order in ("createdAt", "updatedAt"):
        first = call("list_comments", issueId=w.ident("umbrella"), limit=3, orderBy=order)
        rest = call("list_comments", issueId=w.ident("umbrella"), limit=3, orderBy=order, cursor=first["nextCursor"])
        comments = first["comments"] + rest["comments"]
        assert len(first["comments"]) == 3 and len(comments) == 4 and rest["nextCursor"] is None
        assert comments[0]["body"] == "[S-dev1-bbbb2222] after the handoff"
    return {"comments[].body": [c["body"] for c in comments], "createdAt": [c["createdAt"] for c in comments]}


def mcp_save_comment(w, rec):
    call = _mcp(w)
    body = "**Continuation prompt: from MCP**\n\n" + "x" * 2000
    created = call("save_comment", issueId=w.ident("child"), body=body)
    assert call("save_comment", id=created["id"], body=body + "\nedited") == created
    newest = call("list_comments", issueId=w.ident("child"), limit=1)["comments"][0]
    assert newest["body"].endswith("edited") and newest["author"] == "mcp"
    return {"id": created["id"], "url": created["url"]}


def mcp_save_issue_update(w, rec):
    call = _mcp(w)
    arguments = {
        "id": w.ident("r2"),
        "state": "In Progress",
        "title": "R67-02 Wire up (started)",
        "relatedTo": [w.ident("r3")],
        "blockedBy": [w.ident("tracking")],
        "removeBlocks": [],
    }
    # The trace also lists `patch`. Its meaning is not captured (ADR 0204 §6): refused, not applied.
    with pytest.raises(ToolError, match="(?i)unsupported argument.*patch"):
        call("save_issue", **arguments, patch="<description patch>")
    assert call("get_issue", id=w.ident("r2"))["state"] == "Planned"
    out = call("save_issue", **arguments)
    # removeBlocks removes an edge the issue is the source of.
    call("save_issue", id=w.ident("r1"), removeBlocks=[w.ident("r2")])
    relations = call("get_issue", id=w.ident("r2"), includeRelations=True)["relations"]
    assert relations["relatedTo"] == [w.ident("r3")] and relations["blockedBy"] == [w.ident("tracking")]
    return {"state": out["state"]}


def mcp_save_issue_create(w, rec):
    out = _mcp(w)(
        "save_issue",
        team="WEA",
        project="Relay67",
        title="R67-05 From MCP",
        description="d" * 4000,
        priority=2,
        state="Planned",
        labels=["claude-session"],
        milestone="R1 Launch",
        relatedTo=[w.ident("r1")],
        blocks=[w.ident("r2")],
    )
    assert out["state"] == "Planned" and out["url"].endswith(f"/i/{out['identifier']}")
    return {"identifier": out["identifier"], "url": out["url"]}


def mcp_list_milestones(w, rec):
    names = [m["name"] for m in _mcp(w)("list_milestones", project="Relay67")]
    assert names == ["R1 Launch", "R2 Polish"]
    return {"milestones[].name": names}


def mcp_save_milestone(w, rec):
    out = _mcp(w)("save_milestone", project="Relay67", name="R3 Theme", description="<text>")
    assert out["name"] == "R3 Theme" and UUID_RE.match(out["id"])
    return {"id": out["id"], "name": out["name"]}


def mcp_orientation(w, rec):
    call = _mcp(w)
    projects = call("list_projects", query="relay", limit=10)
    assert [p["name"] for p in projects] == ["Relay67"]
    # get_initiative and list_release_pipelines are out of scope (ADR 0204 §6): not served.
    for tool in ("get_initiative", "list_release_pipelines"):
        with pytest.raises(ToolError, match="Unknown tool"):
            call(tool)
    return {"projects": projects}


REPLAYS = {
    ("weather-app", 2): wa_get,
    ("weather-app", 3): wa_get_fields,
    ("weather-app", 4): wa_get_probe,
    ("weather-app", 5): wa_comments,
    ("weather-app", 6): wa_comments_limit,
    ("weather-app", 7): wa_comments_json,
    ("weather-app", 8): wa_states,
    ("weather-app", 9): wa_labels,
    ("weather-app", 10): wa_label_create,
    ("weather-app", 11): wa_create_full,
    ("weather-app", 12): wa_create_quiet,
    ("weather-app", 13): wa_create_ac,
    ("weather-app", 14): wa_update_description,
    ("weather-app", 15): wa_update_state("Merged"),
    ("weather-app", 16): wa_update_state("Merged"),
    ("weather-app", 17): wa_update_state("Merged"),
    ("weather-app", 18): wa_update_state("Done"),
    ("weather-app", 19): wa_update_labels_priority,
    ("weather-app", 20): wa_add_label,
    ("weather-app", 21): wa_reparent,
    ("weather-app", 22): wa_title,
    ("weather-app", 23): wa_comment,
    ("weather-app", 24): wa_comment,
    ("weather-app", 25): wa_handoff_read,
    ("weather-app", 27): wa_list_default,
    ("weather-app", 28): wa_list_all,
    ("weather-app", 29): wa_list_label,
    ("weather-app", 30): wa_list_state,
    ("weather-app", 31): wa_list_updated_since,
    ("weather-app", 32): wa_list_parent,
    ("weather-app", 33): wa_list_all_projects,
    ("weather-app", 34): wa_list_urgent,
    ("weather-app", 35): wa_list_json_fields,
    ("weather-app", 37): wa_relation_duplicate,
    ("weather-app", 38): wa_duplicate_close_comment,
    ("weather-app", 39): wa_duplicate_state,
    ("weather-app", 40): wa_relation_delete,
    ("weather-app", 41): wa_upload,
    ("weather-app", 42): wa_attach,
    ("weather-app", 46): wa_in_review_probe,
    ("weather-app", 47): wa_update_state("Merged"),
    ("weather-app", 48): wa_ac_audit,
    ("weather-app", 49): wa_helper_scripts,
    ("relay67", 1): r_transport,
    ("relay67", 2): r_teams,
    ("relay67", 3): r_states_table,
    ("relay67", 4): r_reconcile_list,
    ("relay67", 5): r_reconcile,
    ("relay67", 6): r_update_state,
    ("relay67", 7): r_fetch_issue,
    ("relay67", 8): r_list_project,
    ("relay67", 9): r_comment_resolve,
    ("relay67", 10): r_comment_create,
    ("relay67", 11): r_comment_and_move,
    ("relay67", 12): r_comment_create,
    ("relay67", 13): r_continuation_read,
    ("relay67", 14): r_create_team,
    ("relay67", 15): r_create_states_labels,
    ("relay67", 16): r_projects,
    ("relay67", 17): r_project_issues_titles,
    ("relay67", 18): r_label_create,
    ("relay67", 19): r_issue_create,
    ("relay67", 20): r_resolve_blocked,
    ("relay67", 21): r_relation_blocks,
    ("relay67", 22): r_bulk_auth,
    ("relay67", 23): r_bulk_titles,
    ("relay67", 24): r_bulk_labels,
    ("relay67", 25): r_bulk_create,
    ("relay67", 26): r_link_list,
    ("relay67", 27): r_link_create,
    ("relay67", 28): r_unlink_get,
    ("relay67", 29): r_unlink,
    ("relay67", 30): r_next_session,
    ("relay67", 31): r_next_pick,
    ("relay67", 32): r_pick_body,
    ("relay67", 33): r_initiatives,
    ("relay67", 34): r_initiative_create,
    ("relay67", 35): r_initiative_link,
    ("relay67", 36): r_hil_lookups,
    ("relay67", 37): r_hil_label,
    ("relay67", 38): r_hil_list,
    ("relay67", 39): r_hil_create,
    ("relay67", 40): r_hil_sort_update,
    ("relay67", 41): r_hil_relations,
    ("relay67", 42): r_hil_relation_create,
    ("relay67", 43): r_milestones,
    ("relay67", 44): r_closeout_list,
    ("relay67", 45): r_closeout_verdict,
    ("relay67", 46): r_fetch_with_comments,
    ("relay67", 47): r_fetch_out,
    ("relay67", 48): r_release_issue,
    ("relay67", 49): mcp_get_issue,
    ("relay67", 50): mcp_list_issues,
    ("relay67", 51): mcp_list_comments,
    ("relay67", 52): mcp_save_comment,
    ("relay67", 53): mcp_save_issue_update,
    ("relay67", 54): mcp_save_issue_create,
    ("relay67", 55): mcp_list_milestones,
    ("relay67", 56): mcp_save_milestone,
    ("relay67", 57): mcp_orientation,
}

# Reads of a replayed line that belong to a tool the ADR puts out of scope (§6).
OUT_OF_SCOPE = {("relay67", 57): {"initiative": "get_initiative", "pipelines": "list_release_pipelines"}}

# Lines whose GraphQL text is not in the trace, so the replayed query is inferred.
INFERRED = {("relay67", 13), ("relay67", 46), ("relay67", 47), ("relay67", 48), ("weather-app", 41)}

NOT_API = {
    ("weather-app", 1): "linear.py --help: argparse output only",
    ("weather-app", 26): "argparse error (--body is not a flag); nothing is sent",
    ("weather-app", 36): "non-existent subcommand aliases; argparse rejects them",
    ("weather-app", 43): "records that no Linear MCP calls exist in weather-app transcripts (count 0)",
}

DEFERRED = {
    ("weather-app", 44): "0199: GitHub workflow checks the branch token; no tracker call",
    ("weather-app", 45): "0199: the poller moves issues on push/PR; the read side is replayed by line 46",
}


def test_every_trace_line_is_accounted_for_exactly_once():
    tables = [set(REPLAYS), set(NOT_API), set(DEFERRED)]
    assert set().union(*tables) == set(TRACE), "a trace line has no replay or classification"
    assert sum(len(t) for t in tables) == len(TRACE), "a trace line is classified twice"
    assert INFERRED <= set(REPLAYS)
    assert len([k for k in TRACE if k[0] == "weather-app"]) == 49 and len([k for k in TRACE if k[0] == "relay67"]) == 57


def test_every_distinct_op_and_flow_has_a_replay():
    replayed_ops = {(k[0], TRACE[k]["op"]) for k in REPLAYS}
    replayed_flows = {(k[0], TRACE[k].get("flow")) for k in REPLAYS if TRACE[k].get("flow")}
    deferred = set(DEFERRED) | set(NOT_API)
    for key, record in TRACE.items():
        if key in deferred:
            continue
        assert (key[0], record["op"]) in replayed_ops
        if record.get("flow"):
            assert (key[0], record["flow"]) in replayed_flows


@pytest.mark.parametrize("key", sorted(REPLAYS), ids=lambda k: f"{k[0]}:{k[1]}")
def test_replay(world, key):
    record = TRACE[key]
    reads = REPLAYS[key](world, record)
    skipped = set(OUT_OF_SCOPE.get(key, ()))
    assert not skipped & set(reads)
    expected = set(record["reads"])
    assert set(reads) | skipped == expected, f"replay must cover exactly the trace's reads: {record['reads']}"


def test_comment_normalization_matches_linear_py():
    raw = {
        "id": "1",
        "body": "[S-dev1-abc] x",
        "createdAt": "t",
        "url": "u",
        "user": None,
        "botActor": {"name": "GitHub"},
    }
    assert normalize_comment(raw)["author"] == "GitHub (bot)" and normalize_comment(raw)["sessionTag"] == "S-dev1-abc"
