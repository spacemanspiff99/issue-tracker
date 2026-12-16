"""NUL bytes and over-long actors on write paths (issue 0187 follow-up; IT-1, IT-3).

PostgreSQL raises a driver DataError for NUL bytes in text and for values wider than a VARCHAR
column (IssueEvent.actor, Comment.author_name and Issue.closed_by are 120). SQLite accepts both,
so the services must refuse NUL bytes as a DomainError and cap actors themselves.
"""

from __future__ import annotations

import pytest

from issue_tracker.domain.models import Comment, IssueEvent, IssueRelation
from issue_tracker.services.comments import CommentService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import MAX_ACTOR, cap_actor, reject_nul

LONG_ACTOR = "api-key:" + "k" * 300


@pytest.fixture
def world(session):
    team = TeamService(session).create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)
    project = TeamService(session).create_project(team.id, "weather-app")
    issues = LinearIssueService(session)
    return team, project, issues.create(project.id, "A"), issues.create(project.id, "B")


def test_cap_actor_and_reject_nul():
    assert cap_actor(LONG_ACTOR) == LONG_ACTOR[:MAX_ACTOR] and cap_actor("  ") is None
    with pytest.raises(DomainError):
        cap_actor("api-key:\x00")
    with pytest.raises(DomainError):
        reject_nul("a\x00b", "Field")
    reject_nul(None, "Field")
    reject_nul(object(), "Field")


@pytest.mark.parametrize("bad", ["\x00", "body\x00tail"])
def test_comment_body_and_author_refuse_nul(session, world, bad):
    _, _, a, _ = world
    svc = CommentService(session)
    with pytest.raises(DomainError):
        svc.create(a.id, bad, "user", "owner")
    with pytest.raises(DomainError):
        svc.create(a.id, "fine", "user", bad + "x")
    comment = svc.create(a.id, "fine", "user", "owner")
    with pytest.raises(DomainError):
        svc.edit(comment.uuid, bad)
    with pytest.raises(DomainError):
        svc.edit(comment.uuid, "new body", actor=bad + "x")
    session.rollback()
    assert [c.body for c in session.query(Comment).all()] == ["fine"]


def test_actor_nul_is_refused_before_any_write(session, world):
    team, project, a, b = world
    label = LabelService(session).create(team.id, "bug")
    milestone = MilestoneService(session).create(project.id, "GA")
    relation = RelationService(session).create(a.id, b.id, "related")
    events = session.query(IssueEvent).count()

    for call in (
        lambda: RelationService(session).create(a.id, b.id, "blocks", actor="x\x00"),
        lambda: RelationService(session).delete(relation.uuid, actor="x\x00"),
        lambda: MilestoneService(session).assign(a.id, milestone.uuid, actor="x\x00"),
        lambda: LabelService(session).set_issue_labels(a.id, [label.id], actor="x\x00"),
        lambda: LabelService(session).add_issue_labels(a.id, [label.id], actor="x\x00"),
        lambda: LabelService(session).remove_issue_labels(a.id, [label.id], actor="x\x00"),
        lambda: LinearIssueService(session).create(project.id, "C", actor="x\x00"),
        lambda: LinearIssueService(session).create(project.id, "C\x00"),
        lambda: LinearIssueService(session).create(project.id, "C", description="d\x00"),
        lambda: LinearIssueService(session).update(a.id, title="t\x00"),
        lambda: LinearIssueService(session).update(a.id, description="d\x00"),
        lambda: LinearIssueService(session).update(a.id, title="ok", actor="x\x00"),
    ):
        with pytest.raises(DomainError):
            call()
        session.rollback()
    assert session.query(IssueEvent).count() == events
    assert session.get(IssueRelation, relation.id) is not None


def test_long_actors_are_capped_on_every_event_write(session, world):
    """On PostgreSQL an uncapped actor overflows VARCHAR(120); here we assert the stored width."""
    team, project, a, b = world
    label = LabelService(session).create(team.id, "bug")
    milestone = MilestoneService(session).create(project.id, "GA")
    issues = LinearIssueService(session)

    created = issues.create(project.id, "C", actor=LONG_ACTOR)
    issues.update(created.id, title="C2", actor=LONG_ACTOR)
    LabelService(session).set_issue_labels(a.id, [label.id], actor=LONG_ACTOR)
    MilestoneService(session).assign(a.id, milestone.uuid, actor=LONG_ACTOR)
    rel = RelationService(session).create(a.id, b.id, "related", actor=LONG_ACTOR)
    RelationService(session).delete(rel.uuid, actor=LONG_ACTOR)
    comment = CommentService(session).create(a.id, "x", "api_key", LONG_ACTOR)
    CommentService(session).edit(comment.uuid, "y", actor=LONG_ACTOR)

    actors = [e.actor for e in session.query(IssueEvent).all() if e.actor]
    assert actors and all(len(x) <= MAX_ACTOR for x in actors)
    assert LONG_ACTOR[:MAX_ACTOR] in actors


@pytest.mark.parametrize(
    "name,description", [("a\x00b", None), ("\x00", None), ("ok1", "d\x00"), ("ok2", "\x00")]
)
def test_label_create_refuses_nul_in_name_or_description(session, world, name, description):
    team = world[0]
    with pytest.raises(DomainError, match="NUL"):
        LabelService(session).create(team.id, name, description=description)
    session.rollback()
    assert LabelService(session).list(team.id) == []


@pytest.mark.parametrize("needle", ["x\x00", "\x00", "bug\x00"])
def test_label_get_with_nul_needle_is_not_found(session, world, needle):
    team = world[0]
    LabelService(session).create(team.id, "bug")
    with pytest.raises(DomainError, match="not found"):
        LabelService(session).get(team.id, needle)
    assert LabelService(session).get(team.id, "BUG").name == "bug"


@pytest.mark.parametrize("value", ["WEA-99999999999", "WEA-2147483648", "WEA-1\x00", "\x00", "", None])
def test_issue_identifier_garbage_is_a_domain_error(session, world, value):
    """Issue.number is INTEGER: an over-large number would raise a driver DataError on PostgreSQL."""
    with pytest.raises(DomainError):
        LinearIssueService(session).get_by_identifier(value)
    assert LinearIssueService(session).get_by_identifier("WEA-9001").title == "A"
