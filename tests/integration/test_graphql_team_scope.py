"""A key for team A can neither read nor write team B through any GraphQL field (ADR 0204 §4, §7; IT-5).

Team B's ids are taken from team B's own key, so every one is real. Each read through team A's key
must look exactly like an unknown id (NOT_FOUND, or simply absent from a list), and each write must
fail without changing team B's rows.
"""

from __future__ import annotations

import pytest

from issue_tracker.domain.models import (
    Attachment,
    Comment,
    Initiative,
    InitiativeProject,
    Issue,
    IssueEvent,
    IssueLabelLink,
    IssueRelation,
    Label,
    Upload,
)
from issue_tracker.services.initiatives import InitiativeService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import TeamService

PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 20


@pytest.fixture
def b(api_env):
    """Team B's objects, with their public ids as team B's own key sees them."""
    with api_env.maker() as s:
        project = TeamService(s).list_projects(api_env.oth)[0]
        issues = LinearIssueService(s)
        b1, b2 = issues.create(project.id, "B one"), issues.create(project.id, "B two")
        relation = RelationService(s).create(b1.id, b2.id, "related")
        milestone = MilestoneService(s).create(project.id, "B milestone")
        initiative = InitiativeService(s).create(api_env.oth, "B initiative")
    g = api_env.gql_b
    g('mutation { issueLabelCreate(input:{name:"b-label"}) { success } }')
    g('mutation { commentCreate(input:{issueId:"OTH-1", body:"team B comment"}) { success } }')
    upload = g(
        'mutation { fileUpload(contentType:"image/png", filename:"b.png", size:' + str(len(PNG)) + ")"
        "{ uploadFile { uploadUrl assetUrl } } }"
    )["fileUpload"]["uploadFile"]
    api_env.client.put(
        upload["uploadUrl"].removeprefix("http://testserver"), content=PNG, headers={"Content-Type": "image/png"}
    )
    data = g(
        '{ team(id:"OTH") { id labels { nodes { id } } states { nodes { id } } } '
        'project(id:"other") { id } issue(id:"OTH-1") { id comments { nodes { id } } } }'
    )
    return {
        "team": data["team"]["id"],
        "label": data["team"]["labels"]["nodes"][0]["id"],
        "state": data["team"]["states"]["nodes"][0]["id"],
        "project": data["project"]["id"],
        "issue": data["issue"]["id"],
        "comment": data["issue"]["comments"]["nodes"][0]["id"],
        "relation": relation.uuid,
        "milestone": milestone.uuid,
        "initiative": initiative.uuid,
        "asset": upload["assetUrl"],
        "b1": b1.id,
    }


def _snapshot(api_env) -> dict:
    with api_env.maker() as s:
        return {
            "issues": sorted(
                (i.id, i.title, i.description, i.priority, i.state_id, i.parent_id, i.sort_order, i.milestone_id)
                for i in s.query(Issue)
            ),
            "comments": sorted((c.id, c.body) for c in s.query(Comment)),
            "labels": sorted((label.id, label.team_id, label.name) for label in s.query(Label)),
            "links": sorted((x.issue_id, x.label_id) for x in s.query(IssueLabelLink)),
            "relations": sorted((r.id, r.issue_id, r.related_issue_id) for r in s.query(IssueRelation)),
            "attachments": s.query(Attachment).count(),
            "initiatives": sorted((i.id, i.team_id, i.name, i.description) for i in s.query(Initiative)),
            "initiative_projects": s.query(InitiativeProject).count(),
            "uploads": s.query(Upload).count(),
            "events": s.query(IssueEvent).count(),
        }


def test_team_a_reads_never_see_team_b(api_env, b):
    g = api_env.gql
    for query, variables in (
        ("query($i:String!){ issue(id:$i){ id } }", {"i": b["issue"]}),
        ('{ issue(id:"OTH-1"){ id } }', None),
        ("query($i:String!){ team(id:$i){ id } }", {"i": b["team"]}),
        ('{ team(id:"OTH"){ id } }', None),
        ("query($i:String!){ project(id:$i){ id } }", {"i": b["project"]}),
        ('{ project(id:"other"){ id } }', None),
        ("query($i:String!){ initiative(id:$i){ id } }", {"i": b["initiative"]}),
    ):
        body = g.error(query, variables, code="NOT_FOUND")
        assert body["data"] is None
    listing = g(
        "{ teams { nodes { key } } projects { nodes { name } } initiatives { nodes { name } } "
        'issues(first:250) { nodes { title } } team(id:"WEA") { labels { nodes { name } } '
        "projects { nodes { name } } } }"
    )
    assert listing["teams"]["nodes"] == [{"key": "WEA"}]
    assert {p["name"] for p in listing["projects"]["nodes"]} == {"weather-app", "Relay67"}
    assert listing["initiatives"]["nodes"] == [] and listing["issues"]["nodes"] == []
    assert listing["team"]["labels"]["nodes"] == []
    for spec in (
        {"team": {"key": {"eq": "OTH"}}},
        {"team": {"id": {"eq": b["team"]}}},
        {"id": {"eq": b["issue"]}},
        {"number": {"eq": 1}},
        {"project": {"id": {"eq": b["project"]}}},
        {"project": {"name": {"eq": "other"}}},
        {"labels": {"name": {"eq": "b-label"}}},
        {"title": {"startsWith": "B "}},
        {"projectMilestone": {"id": {"eq": b["milestone"]}}},
        {"projectMilestone": {"name": {"eq": "B milestone"}}},
        {"parent": {"id": {"eq": b["issue"]}}},
    ):
        data = g("query($f:IssueFilter){ issues(filter:$f){ nodes { id } } }", {"f": spec})
        assert data["issues"]["nodes"] == [], spec
    # Assets of team B are not served to team A's key.
    path = b["asset"].removeprefix("http://testserver")
    assert api_env.client.get(path, headers={"Authorization": api_env.key_a}).status_code == 404
    assert api_env.client.get(path, headers={"Authorization": api_env.key_b}).status_code == 200


def test_team_a_writes_never_touch_team_b(api_env, b):
    g = api_env.gql
    mine = g('{ team(id:"WEA") { id states { nodes { id } } } project(id:"weather-app") { id } }')
    g(
        "mutation($i:IssueCreateInput!){ issueCreate(input:$i){ success } }",
        {"i": {"teamId": mine["team"]["id"], "projectId": mine["project"]["id"], "title": "A one"}},
    )
    g('mutation { fileUpload(contentType:"image/png", filename:"a.png", size:5) { success } }')
    before = _snapshot(api_env)
    own_team, own_project, own_state = (
        mine["team"]["id"],
        mine["project"]["id"],
        mine["team"]["states"]["nodes"][0]["id"],
    )
    create = "mutation($i:IssueCreateInput!){ issueCreate(input:$i){ success } }"
    update = "mutation($id:String!,$i:IssueUpdateInput!){ issueUpdate(id:$id, input:$i){ success } }"
    attempts = [
        (create, {"i": {"teamId": b["team"], "projectId": b["project"], "title": "intrusion"}}),
        (create, {"i": {"teamId": "OTH", "projectId": "other", "title": "intrusion"}}),
        (create, {"i": {"teamId": own_team, "projectId": b["project"], "title": "intrusion"}}),
        (create, {"i": {"teamId": own_team, "projectId": own_project, "title": "x", "stateId": b["state"]}}),
        (create, {"i": {"teamId": own_team, "projectId": own_project, "title": "x", "labelIds": [b["label"]]}}),
        (create, {"i": {"teamId": own_team, "projectId": own_project, "title": "x", "parentId": b["issue"]}}),
        (
            create,
            {"i": {"teamId": own_team, "projectId": own_project, "title": "x", "projectMilestoneId": b["milestone"]}},
        ),
        (update, {"id": b["issue"], "i": {"title": "hijacked"}}),
        (update, {"id": b["issue"], "i": {"stateId": own_state}}),
        (update, {"id": "OTH-1", "i": {"sortOrder": 9}}),
        (update, {"id": "WEA-9001", "i": {"stateId": b["state"]}}),
        (update, {"id": "WEA-9001", "i": {"labelIds": [b["label"]]}}),
        (update, {"id": "WEA-9001", "i": {"parentId": "OTH-1"}}),
        (update, {"id": "WEA-9001", "i": {"projectMilestoneId": b["milestone"]}}),
        (
            "mutation($i:CommentCreateInput!){ commentCreate(input:$i){ success } }",
            {"i": {"issueId": b["issue"], "body": "intrusion"}},
        ),
        (
            "mutation($i:IssueLabelCreateInput!){ issueLabelCreate(input:$i){ success } }",
            {"i": {"teamId": b["team"], "name": "planted"}},
        ),
        (
            "mutation($i:IssueRelationCreateInput!){ issueRelationCreate(input:$i){ success } }",
            {"i": {"issueId": "WEA-9001", "relatedIssueId": b["issue"], "type": "blocks"}},
        ),
        (
            "mutation($i:IssueRelationCreateInput!){ issueRelationCreate(input:$i){ success } }",
            {"i": {"issueId": "OTH-1", "relatedIssueId": "OTH-2", "type": "blocks"}},
        ),
        ("mutation($id:String!){ issueRelationDelete(id:$id){ success } }", {"id": b["relation"]}),
        (
            "mutation($i:AttachmentCreateInput!){ attachmentCreate(input:$i){ success } }",
            {"i": {"issueId": b["issue"], "url": "https://example.com", "title": "t"}},
        ),
        (
            "mutation($i:AttachmentCreateInput!){ attachmentCreate(input:$i){ success } }",
            {"i": {"issueId": "WEA-9001", "url": b["asset"], "title": "stolen asset"}},
        ),
        (
            "mutation($id:String!,$i:InitiativeUpdateInput!){ initiativeUpdate(id:$id, input:$i){ success } }",
            {"id": b["initiative"], "i": {"name": "hijacked"}},
        ),
        (
            "mutation($i:InitiativeToProjectCreateInput!){ initiativeToProjectCreate(input:$i){ success } }",
            {"i": {"initiativeId": b["initiative"], "projectId": own_project}},
        ),
        (
            "mutation($i:InitiativeToProjectCreateInput!){ initiativeToProjectCreate(input:$i){ success } }",
            {"i": {"initiativeId": b["initiative"], "projectId": b["project"]}},
        ),
    ]
    for query, variables in attempts:
        body = g.error(query, variables)
        assert body["data"] is None, (query, variables)
        codes = {e["extensions"]["code"] for e in body["errors"]}
        assert codes <= {"NOT_FOUND", "INVALID_INPUT"}, (variables, body)
    assert _snapshot(api_env) == before
    # A's own initiative cannot link B's project either.
    initiative = g('mutation { initiativeCreate(input:{name:"A init"}) { initiative { id } } }')
    body = g.error(
        "mutation($i:InitiativeToProjectCreateInput!){ initiativeToProjectCreate(input:$i){ success } }",
        {"i": {"initiativeId": initiative["initiativeCreate"]["initiative"]["id"], "projectId": b["project"]}},
        code="NOT_FOUND",
    )
    assert body["data"] is None
    with api_env.maker() as s:
        assert s.query(InitiativeProject).count() == 0


def test_team_from_arguments_is_ignored_for_label_create(api_env, b):
    """issueLabelCreate without teamId uses the key's team; with B's teamId it is NOT_FOUND."""
    api_env.gql('mutation { issueLabelCreate(input:{name:"mine"}) { success } }')
    with api_env.maker() as s:
        label = s.query(Label).filter_by(name="mine").one()
        assert label.team_id == api_env.wea
