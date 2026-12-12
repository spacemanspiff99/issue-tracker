"""Issue comments for Linear-mode issues (ADR 0204, issue 0192).

Comments are append-only: there is no delete. An edit replaces the body and writes the
previous body to issue_events, so no comment text is ever lost (IT-1).
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from issue_tracker.config import get_settings
from issue_tracker.domain.models import COMMENT_AUTHOR_KINDS, Comment, Issue, utc_now
from issue_tracker.repositories.store import record_event
from issue_tracker.services.teams import identifier
from issue_tracker.services.tracker import DomainError

MAX_PAGE = 50
# Comment.author_name and IssueEvent.actor are both VARCHAR(120).
MAX_ACTOR = 120


def comment_url(comment: Comment, base_url: str | None = None) -> str:
    """ADR 0204: {APP_BASE_URL}/i/{identifier}#comment-{uuid}, built at render time.

    The /i/{identifier} route itself is added by issue 0197.
    """
    base = (base_url if base_url is not None else get_settings().app_base_url).rstrip("/")
    return f"{base}/i/{identifier(comment.issue)}#comment-{comment.uuid}"


@dataclass(frozen=True)
class CommentPage:
    comments: list[Comment]
    next_cursor: str | None


class CommentService:
    def __init__(self, session: Session):
        self.session = session

    def create(self, issue_id: int, body: str, author_kind: str, author_name: str) -> Comment:
        issue = self._linear_issue(issue_id)
        body = self._body(body)
        if author_kind not in COMMENT_AUTHOR_KINDS:
            raise DomainError(f"Comment author kind must be one of {', '.join(COMMENT_AUTHOR_KINDS)}")
        author = _actor(author_name)
        if author is None:
            raise DomainError("Comment author is required")
        now = utc_now()
        comment = Comment(
            issue_id=issue.id,
            body=body,
            author_kind=author_kind,
            author_name=author,
            created_at=now,
            updated_at=now,
        )
        try:
            self.session.add(comment)
            self.session.flush()
            record_event(self.session, issue.id, "comment", f"Comment {comment.uuid} added", author)
            self.session.commit()
        except SQLAlchemyError:
            self.session.rollback()
            raise
        return comment

    def edit(self, comment_uuid: str, body: str, actor: str | None = None) -> Comment:
        comment = self.get(comment_uuid)
        body = self._body(body)
        if body == comment.body:
            return comment
        previous = comment.body
        try:
            comment.body = body
            comment.updated_at = utc_now()
            record_event(
                self.session,
                comment.issue_id,
                "comment_edited",
                f"Comment {comment.uuid} edited. Previous body:\n{previous}",
                _actor(actor),
            )
            self.session.commit()
        except SQLAlchemyError:
            self.session.rollback()
            raise
        return comment

    def get(self, comment_uuid: str) -> Comment:
        key = _canonical_uuid((comment_uuid or "").strip())
        comment = None if key is None else self.session.scalar(select(Comment).where(Comment.uuid == key))
        if comment is None:
            raise DomainError("Comment was not found")
        return comment

    def list(
        self, issue_id: int, limit: int = 10, cursor: str | None = None, newest_first: bool = True
    ) -> CommentPage:
        """Keyset page over (created_at, id). The cursor is the uuid of the last comment returned."""
        issue = self._linear_issue(issue_id)
        if not 1 <= limit <= MAX_PAGE:
            raise DomainError(f"Comment page size must be between 1 and {MAX_PAGE}")
        order = (Comment.created_at.desc(), Comment.id.desc()) if newest_first else (
            Comment.created_at.asc(),
            Comment.id.asc(),
        )
        stmt = select(Comment).where(Comment.issue_id == issue.id)
        if cursor:
            key = _canonical_uuid(cursor)
            after = None if key is None else self.session.scalar(select(Comment).where(Comment.uuid == key))
            if after is None or after.issue_id != issue.id:
                raise DomainError("Comment cursor is not valid for this issue")
            if newest_first:
                beyond = or_(
                    Comment.created_at < after.created_at,
                    and_(Comment.created_at == after.created_at, Comment.id < after.id),
                )
            else:
                beyond = or_(
                    Comment.created_at > after.created_at,
                    and_(Comment.created_at == after.created_at, Comment.id > after.id),
                )
            stmt = stmt.where(beyond)
        rows = list(self.session.scalars(stmt.order_by(*order).limit(limit + 1)))
        page = rows[:limit]
        return CommentPage(page, page[-1].uuid if len(rows) > limit else None)

    def _linear_issue(self, issue_id: int) -> Issue:
        issue = self.session.get(Issue, issue_id)
        if issue is None:
            raise DomainError("Issue was not found")
        if issue.team_id is None:
            raise DomainError("Issue is not in a Linear team; legacy comments stay in the issue log")
        return issue

    @staticmethod
    def _body(body: str) -> str:
        if not (body or "").strip():
            raise DomainError("Comment body is required")
        return body


def _actor(name: str | None) -> str | None:
    """Strip and cap an author or actor name to the column width; blank becomes None."""
    cleaned = (name or "").strip()[:MAX_ACTOR].strip()
    return cleaned or None


def _canonical_uuid(value: str) -> str | None:
    """Comment uuids are stored as str(uuid4()). Anything that does not parse is refused
    before it reaches the database (a NUL byte would otherwise raise a driver DataError)."""
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return None
