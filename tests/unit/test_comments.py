"""Comments on Linear-mode issues (ADR 0204, issue 0192)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError

from issue_tracker.domain.models import Comment, IssueEvent
from issue_tracker.services import comments as comments_module
from issue_tracker.services.comments import CommentService, comment_url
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


def test_long_author_is_truncated_for_comment_and_event(session, issue):
    long_name = "  " + "a" * 200 + "  "
    comment = CommentService(session).create(issue.id, "long author", "user", long_name)

    assert comment.author_name == "a" * 120
    event = session.query(IssueEvent).filter_by(issue_id=issue.id, event_type="comment").one()
    assert event.actor == "a" * 120


def test_long_edit_actor_is_truncated_and_blank_actor_is_none(session, issue):
    service = CommentService(session)
    comment = service.create(issue.id, "v1", "user", "owner")

    service.edit(comment.uuid, "v2", actor="b" * 200)
    service.edit(comment.uuid, "v3", actor="   ")
    service.edit(comment.uuid, "v4")
    events = session.query(IssueEvent).filter_by(event_type="comment_edited").order_by(IssueEvent.id).all()
    assert [e.actor for e in events] == ["b" * 120, None, None]


def test_create_rolls_back_and_reraises_on_database_error(session, issue, monkeypatch):
    def boom(*args, **kwargs):
        raise SQLAlchemyError("simulated failure")

    monkeypatch.setattr(comments_module, "record_event", boom)
    with pytest.raises(SQLAlchemyError):
        CommentService(session).create(issue.id, "lost", "user", "owner")
    monkeypatch.undo()
    # The session is usable again and the failed comment was not kept.
    assert session.query(Comment).count() == 0
    CommentService(session).create(issue.id, "kept", "user", "owner")
    assert [c.body for c in session.query(Comment)] == ["kept"]


def test_edit_rolls_back_and_reraises_on_database_error(session, issue, monkeypatch):
    service = CommentService(session)
    comment = service.create(issue.id, "before", "user", "owner")
    uuid = comment.uuid

    def boom(*args, **kwargs):
        raise SQLAlchemyError("simulated failure")

    monkeypatch.setattr(comments_module, "record_event", boom)
    with pytest.raises(SQLAlchemyError):
        service.edit(uuid, "after", actor="mcp")
    monkeypatch.undo()
    assert service.get(uuid).body == "before"
    assert session.query(IssueEvent).filter_by(event_type="comment_edited").count() == 0


def test_comment_url_uses_issue_identifier_and_base_url(session, issue):
    comment = CommentService(session).create(issue.id, "linked", "user", "owner")

    assert comment_url(comment, "https://tracker.example/") == f"https://tracker.example/i/WEA-9001#comment-{comment.uuid}"
    assert comment_url(comment, "https://tracker.example") == f"https://tracker.example/i/WEA-9001#comment-{comment.uuid}"


def test_comment_url_defaults_to_app_base_url(session, issue, monkeypatch):
    comment = CommentService(session).create(issue.id, "linked", "user", "owner")
    monkeypatch.setattr(
        comments_module, "get_settings", lambda: SimpleNamespace(app_base_url="http://192.0.2.1:8000/")
    )

    assert comment_url(comment) == f"http://192.0.2.1:8000/i/WEA-9001#comment-{comment.uuid}"


@pytest.mark.parametrize("cursor", ["abc\x00def", "a" * 5000, "not-a-uuid", "12345678-1234-1234-1234-12345678901"])
def test_garbage_cursor_is_a_domain_error(session, issue, cursor):
    CommentService(session).create(issue.id, "one", "user", "owner")
    with pytest.raises(DomainError, match="cursor is not valid"):
        CommentService(session).list(issue.id, cursor=cursor)
    # The session stays usable after a refused cursor.
    assert len(CommentService(session).list(issue.id).comments) == 1


def test_uppercase_cursor_still_resolves(session, issue):
    service = CommentService(session)
    for i in range(3):
        service.create(issue.id, f"c{i}", "user", "owner")
    page = service.list(issue.id, limit=1)
    rest = service.list(issue.id, limit=5, cursor=page.next_cursor.upper())
    assert [c.body for c in rest.comments] == ["c1", "c0"]


def test_get_refuses_garbage_ids_as_domain_error(session, issue):
    with pytest.raises(DomainError):
        CommentService(session).get("abc\x00def")
