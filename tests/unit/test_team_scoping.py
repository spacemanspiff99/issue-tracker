"""Team scoping for API callers (ADR 0204 §7, issue 0187; IT-5).

An API context only ever carries the team of its key. With team_id given, every uuid or id of
another team must behave exactly as if it did not exist, for reads and for writes.
"""

from __future__ import annotations

import pytest

from issue_tracker.domain.models import (
    Comment,
    Initiative,
    InitiativeProject,
    IssueEvent,
    IssueRelation,
    ProjectMilestone,
)
from issue_tracker.services.comments import CommentService
from issue_tracker.services.initiatives import InitiativeService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.tracker import DomainError


@pytest.fixture
def world(session):
    teams = TeamService(session)
    a = teams.create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)
    b = teams.create_team("OTH", "Other", [("Todo", "unstarted", "#000000")], "Todo")
    pa = teams.create_project(a.id, "weather-app")
    pb = teams.create_project(b.id, "other")
    issues = LinearIssueService(session)
    a1, a2 = issues.create(pa.id, "A1"), issues.create(pa.id, "A2")
    b1, b2 = issues.create(pb.id, "B1"), issues.create(pb.id, "B2")
    return a, b, pa, pb, a1, a2, b1, b2


def _not_found(call):
    with pytest.raises(DomainError, match="not found"):
        call()


def test_comments_are_scoped_to_the_team(session, world):
    a, b, _, _, a1, _, b1, _ = world
    svc = CommentService(session)
    theirs = svc.create(b1.id, "Team B secret", "user", "owner")
    mine = svc.create(a1.id, "Team A note", "api_key", "api-key:a", team_id=a.id)

    _not_found(lambda: svc.create(b1.id, "intrusion", "api_key", "api-key:a", team_id=a.id))
    _not_found(lambda: svc.get(theirs.uuid, team_id=a.id))
    _not_found(lambda: svc.edit(theirs.uuid, "overwritten", "api-key:a", team_id=a.id))
    _not_found(lambda: svc.list(b1.id, team_id=a.id))

    session.refresh(theirs)
    assert theirs.body == "Team B secret"
    assert session.query(Comment).filter_by(issue_id=b1.id).count() == 1
    assert svc.get(mine.uuid, team_id=a.id).id == mine.id
    assert [c.id for c in svc.list(a1.id, team_id=a.id).comments] == [mine.id]
    assert svc.edit(mine.uuid, "edited", "api-key:a", team_id=a.id).body == "edited"
    # No team scope (web, stdio MCP): unchanged behaviour.
    assert svc.get(theirs.uuid).id == theirs.id and svc.get(theirs.uuid, team_id=b.id).id == theirs.id


def test_relations_are_scoped_to_the_team(session, world):
    a, b, _, _, a1, a2, b1, b2 = world
    svc = RelationService(session)
    theirs = svc.create(b1.id, b2.id, "blocks")

    _not_found(lambda: svc.create(b1.id, b2.id, "related", "api-key:a", team_id=a.id))
    _not_found(lambda: svc.create(a1.id, b1.id, "related", "api-key:a", team_id=a.id))
    _not_found(lambda: svc.get(theirs.uuid, team_id=a.id))
    _not_found(lambda: svc.delete(theirs.uuid, "api-key:a", team_id=a.id))
    _not_found(lambda: svc.relations(b1.id, team_id=a.id))
    _not_found(lambda: svc.inverse_relations(b2.id, team_id=a.id))

    assert session.get(IssueRelation, theirs.id) is not None
    mine = svc.create(a1.id, a2.id, "related", "api-key:a", team_id=a.id)
    assert [r.id for r in svc.relations(a1.id, team_id=a.id)] == [mine.id]
    assert [r.id for r in svc.inverse_relations(a2.id, team_id=a.id)] == [mine.id]
    svc.delete(mine.uuid, "api-key:a", team_id=a.id)
    assert svc.get(theirs.uuid).id == theirs.id and svc.get(theirs.uuid, team_id=b.id).id == theirs.id


def test_milestones_are_scoped_to_the_team(session, world):
    a, b, pa, pb, a1, _, b1, _ = world
    svc = MilestoneService(session)
    theirs = svc.create(pb.id, "B-GA")
    mine = svc.create(pa.id, "A-GA", team_id=a.id)

    _not_found(lambda: svc.create(pb.id, "intrusion", team_id=a.id))
    _not_found(lambda: svc.get(theirs.uuid, team_id=a.id))
    _not_found(lambda: svc.update(theirs.uuid, name="renamed", team_id=a.id))
    _not_found(lambda: svc.list(pb.id, team_id=a.id))
    _not_found(lambda: svc.get_by_name(pb.id, "B-GA", team_id=a.id))
    _not_found(lambda: svc.issues_in(pb.id, "B-GA", team_id=a.id))
    _not_found(lambda: svc.assign(b1.id, theirs.uuid, "api-key:a", team_id=a.id))
    _not_found(lambda: svc.assign(b1.id, None, "api-key:a", team_id=a.id))
    _not_found(lambda: svc.assign(a1.id, theirs.uuid, "api-key:a", team_id=a.id))

    session.refresh(theirs)
    assert theirs.name == "B-GA" and session.query(ProjectMilestone).filter_by(project_id=pb.id).count() == 1
    assert svc.assign(a1.id, mine.uuid, "api-key:a", team_id=a.id).milestone_id == mine.id
    assert [m.id for m in svc.list(pa.id, team_id=a.id)] == [mine.id]
    assert [i.id for i in svc.issues_in(pa.id, "A-GA", team_id=a.id)] == [a1.id]
    assert svc.update(mine.uuid, name="A-1.0", team_id=a.id).name == "A-1.0"
    assert svc.get(theirs.uuid).id == theirs.id and svc.get(theirs.uuid, team_id=b.id).id == theirs.id


def test_initiatives_are_scoped_to_the_team(session, world):
    a, b, pa, pb, *_ = world
    svc = InitiativeService(session)
    theirs = svc.create(b.id, "B plan")
    mine = svc.create(a.id, "A plan")

    _not_found(lambda: svc.get(theirs.uuid, team_id=a.id))
    _not_found(lambda: svc.update(theirs.uuid, name="renamed", team_id=a.id))
    _not_found(lambda: svc.link_project(theirs.uuid, pb.id, team_id=a.id))
    _not_found(lambda: svc.link_project(mine.uuid, pb.id, team_id=a.id))

    session.refresh(theirs)
    assert theirs.name == "B plan"
    assert session.query(InitiativeProject).count() == 0
    assert session.query(Initiative).filter_by(name="renamed").count() == 0
    assert svc.update(mine.uuid, name="A plan 2", team_id=a.id).name == "A plan 2"
    assert svc.link_project(mine.uuid, pa.id, team_id=a.id).id == mine.id
    assert svc.get(theirs.uuid).id == theirs.id and svc.get(theirs.uuid, team_id=b.id).id == theirs.id


def test_scoped_writes_leave_no_events_on_the_other_team(session, world):
    a, _, _, _, _, _, b1, b2 = world
    before = session.query(IssueEvent).filter(IssueEvent.issue_id.in_([b1.id, b2.id])).count()
    for call in (
        lambda: CommentService(session).create(b1.id, "x", "api_key", "k", team_id=a.id),
        lambda: RelationService(session).create(b1.id, b2.id, "related", "k", team_id=a.id),
        lambda: MilestoneService(session).assign(b1.id, None, "k", team_id=a.id),
    ):
        _not_found(call)
    session.rollback()
    assert session.query(IssueEvent).filter(IssueEvent.issue_id.in_([b1.id, b2.id])).count() == before


@pytest.mark.parametrize("value", ["\x00", "abc\x00", "x" * 500, "not-a-uuid", "", None])
def test_scoped_uuid_lookups_refuse_garbage_as_not_found(session, world, value):
    """NUL bytes and garbage never reach the driver, with or without a team scope."""
    a = world[0]
    for get in (
        CommentService(session).get,
        RelationService(session).get,
        MilestoneService(session).get,
        InitiativeService(session).get,
    ):
        _not_found(lambda get=get: get(value, team_id=a.id))
        _not_found(lambda get=get: get(value))
