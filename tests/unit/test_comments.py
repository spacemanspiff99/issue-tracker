"""Comments on Linear-mode issues (ADR 0204, issue 0192)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from issue_tracker.domain.models import Comment, IssueEvent
from issue_tracker.services.comments import CommentService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.tracker import DomainError, IssueService, ProjectService


@pytest.fixture
def issue(session):
    team = TeamService(session).create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)
    project = TeamService(session).create_project(team.id, "weather-app")
    return LinearIssueService(session).create(project.id, "Commented")


def test_create_sets_stable_ids_author_and_timestamps(session, issue):
    comment = CommentService(session).create(issue.id, "First **note**", "api_key", "relay67")

    assert len(comment.uuid) == 36
    assert (comment.author_kind, comment.author_name, comment.body) == ("api_key", "relay67", "First **note**")
    assert comment.created_at == comment.updated_at
    event = session.query(IssueEvent).filter_by(issue_id=issue.id, event_type="comment").one()
    assert event.message == f"Comment {comment.uuid} added" and event.actor == "relay67"


@pytest.mark.parametrize(
    "body,kind,author", [("", "user", "a"), ("  ", "user", "a"), ("x", "robot", "a"), ("x", "bot", " ")]
)
def test_create_validation(session, issue, body, kind, author):
    with pytest.raises(DomainError):
        CommentService(session).create(issue.id, body, kind, author)


def test_edit_keeps_id_and_records_previous_body(session, issue):
    service = CommentService(session)
    comment = service.create(issue.id, "Original text", "user", "owner")
    created = comment.created_at

    edited = service.edit(comment.uuid, "Edited text", actor="mcp")
    assert edited.id == comment.id and edited.uuid == comment.uuid
    assert edited.body == "Edited text" and edited.created_at == created and edited.updated_at >= created
    event = session.query(IssueEvent).filter_by(issue_id=issue.id, event_type="comment_edited").one()
    assert event.message.endswith("Previous body:\nOriginal text")

    service.edit(comment.uuid, "Edited text")  # no-op edit: no event
    assert session.query(IssueEvent).filter_by(event_type="comment_edited").count() == 1
    with pytest.raises(DomainError):
        service.edit("missing", "x")
    with pytest.raises(DomainError):
        service.edit(comment.uuid, "")


def test_service_has_no_delete():
    assert not any(name.startswith(("delete", "remove")) for name in dir(CommentService))


def test_pagination_newest_first_and_chronological(session, issue):
    service = CommentService(session)
    made = [service.create(issue.id, f"c{i}", "user", "owner") for i in range(7)]

    page1 = service.list(issue.id, limit=3)
    page2 = service.list(issue.id, limit=3, cursor=page1.next_cursor)
    page3 = service.list(issue.id, limit=3, cursor=page2.next_cursor)
    assert [c.body for c in page1.comments + page2.comments + page3.comments] == [f"c{i}" for i in range(6, -1, -1)]
    assert page3.next_cursor is None

    oldest = service.list(issue.id, limit=4, newest_first=False)
    rest = service.list(issue.id, limit=4, cursor=oldest.next_cursor, newest_first=False)
    assert [c.id for c in oldest.comments + rest.comments] == [c.id for c in made]


def test_equal_timestamps_order_by_id(session, issue):
    same = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    for body in ("a", "b", "c"):
        session.add(
            Comment(
                issue_id=issue.id, body=body, author_kind="bot", author_name="poller", created_at=same, updated_at=same
            )
        )
    session.commit()
    service = CommentService(session)
    first = service.list(issue.id, limit=2)
    second = service.list(issue.id, limit=2, cursor=first.next_cursor)
    assert [c.body for c in first.comments + second.comments] == ["c", "b", "a"]


def test_cursor_and_limit_validation(session, issue):
    other = LinearIssueService(session).create(issue.project_id, "Other")
    foreign = CommentService(session).create(other.id, "elsewhere", "user", "owner")
    with pytest.raises(DomainError):
        CommentService(session).list(issue.id, cursor=foreign.uuid)
    with pytest.raises(DomainError):
        CommentService(session).list(issue.id, cursor="nope")
    with pytest.raises(DomainError):
        CommentService(session).list(issue.id, limit=51)


def test_legacy_issues_are_refused(session):
    legacy = IssueService(session).create_issue(ProjectService(session).create_project("Tracker").id, "L", "- [ ] ac")
    with pytest.raises(DomainError):
        CommentService(session).create(legacy.id, "x", "user", "owner")
