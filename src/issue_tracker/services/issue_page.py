"""Reads and form writes behind the owner's issue page (issue 0188).

Writes go through the same services as GraphQL; this module only turns form fields into their
arguments and passes on the fields the owner actually changed.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from issue_tracker.domain.linear import stored_to_priority
from issue_tracker.domain.models import Comment, Issue, IssueEvent, IssueRelation
from issue_tracker.services.comments import MAX_PAGE, CommentService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.pagination import as_utc
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import TeamService
from issue_tracker.services.tracker import DomainError

# Form choice -> (stored relation type, whether the other issue is the source).
RELATION_CHOICES = {
    "blocks": ("blocks", False),
    "blocked_by": ("blocks", True),
    "duplicate": ("duplicate", False),
    "related": ("related", False),
}
_OUTGOING = {"blocks": "Blocks", "duplicate": "Duplicate of", "related": "Related"}
_INCOMING = {"blocks": "Blocked by", "duplicate": "Duplicated by", "related": "Related"}


class StaleIssue(DomainError):
    """The issue changed after the edit form was rendered."""


@dataclass(frozen=True)
class IssueEdit:
    """The edit form, as submitted: public ids and text."""

    version: str
    title: str
    description: str
    state: str
    priority: str
    labels: tuple[str, ...]
    milestone: str
    parent: str


@dataclass(frozen=True)
class RelationRow:
    label: str
    other: Issue
    uuid: str


def issue_version(issue: Issue) -> str:
    return as_utc(issue.updated_at).isoformat()


def current_edit(issue: Issue) -> IssueEdit:
    """The edit form's values for the stored issue."""
    return IssueEdit(
        version=issue_version(issue),
        title=issue.title,
        description=issue.description or "",
        state=issue.state.uuid,
        priority=str(stored_to_priority(issue.priority)),
        labels=tuple(link.label.uuid for link in issue.label_links),
        milestone=issue.milestone.uuid if issue.milestone else "",
        parent=f"{issue.parent.team.key}-{issue.parent.number}" if issue.parent else "",
    )


def apply_edit(session: Session, issue_id: int, form: IssueEdit, actor: str) -> Issue:
    service = LinearIssueService(session)
    issue = service.get(issue_id)
    session.refresh(issue)
    if form.version != issue_version(issue):
        raise StaleIssue(
            "This issue changed since you opened it, so nothing was saved. "
            "Copy what you need from the form, then reload the page."
        )
    team_id = issue.team_id
    changes: dict[str, object] = {}
    if form.title.strip() != issue.title:
        changes["title"] = form.title
    description = _newlines(form.description)
    if description != _newlines(issue.description or ""):
        changes["description"] = description
    if form.priority != str(stored_to_priority(issue.priority)):
        changes["priority"] = form.priority
    state = TeamService(session).get_state_by_uuid(form.state, team_id=team_id)
    if state.id != issue.state_id:
        changes["state_id"] = state.id
    labels = LabelService(session)
    label_ids = {labels.get_by_uuid(value, team_id=team_id).id for value in form.labels}
    if label_ids != {link.label_id for link in issue.label_links}:
        changes["label_ids"] = sorted(label_ids)
    milestone_id = None
    if form.milestone:
        milestone_id = MilestoneService(session).get(form.milestone, team_id=team_id).id
    if milestone_id != issue.milestone_id:
        changes["milestone_id"] = milestone_id
    parent_id = None
    if form.parent.strip():
        parent_id = service.get_by_identifier(form.parent.strip(), team_id=team_id).id
    if parent_id != issue.parent_id:
        changes["parent_id"] = parent_id
    if not changes:
        return issue
    return service.update(issue.id, actor=actor, team_id=team_id, **changes)


def _newlines(value: str) -> str:
    """Browsers submit textarea line breaks as CRLF."""
    return value.replace("\r\n", "\n")


def add_relation(session: Session, issue: Issue, choice: str, other: str, actor: str) -> IssueRelation:
    if choice not in RELATION_CHOICES:
        raise DomainError("Choose a relation type")
    type_, inverted = RELATION_CHOICES[choice]
    target = LinearIssueService(session).get_by_identifier(other.strip(), team_id=issue.team_id)
    source_id, target_id = (target.id, issue.id) if inverted else (issue.id, target.id)
    return RelationService(session).create(source_id, target_id, type_, actor=actor, team_id=issue.team_id)


def remove_relation(session: Session, issue: Issue, relation_uuid: str, actor: str) -> None:
    """Remove a relation of this issue, from either end. Anything else is not found."""
    service = RelationService(session)
    relation = service.get(relation_uuid, team_id=issue.team_id)
    if issue.id not in (relation.issue_id, relation.related_issue_id):
        raise DomainError("Relation was not found")
    service.delete(relation.uuid, actor=actor, team_id=issue.team_id)


def relation_rows(session: Session, issue: Issue) -> list[RelationRow]:
    service = RelationService(session)
    rows = [RelationRow(_OUTGOING[r.type], r.related_issue, r.uuid) for r in service.relations(issue.id)]
    rows += [RelationRow(_INCOMING[r.type], r.issue, r.uuid) for r in service.inverse_relations(issue.id)]
    return rows


def all_comments(session: Session, issue: Issue) -> list[Comment]:
    """Every comment, oldest first."""
    service = CommentService(session)
    page = service.list(issue.id, limit=MAX_PAGE, newest_first=False)
    comments = list(page.comments)
    while page.next_cursor:
        page = service.list(issue.id, limit=MAX_PAGE, cursor=page.next_cursor, newest_first=False)
        comments += page.comments
    return comments


def sub_issues(session: Session, issue: Issue) -> list[Issue]:
    return list(
        session.scalars(
            select(Issue)
            .options(defer(Issue.description), defer(Issue.acceptance_criteria))
            .where(Issue.parent_id == issue.id, Issue.team_id == issue.team_id)
            .order_by(Issue.number)
        )
    )


def history(session: Session, issue: Issue) -> list[IssueEvent]:
    return list(
        session.scalars(
            select(IssueEvent).where(IssueEvent.issue_id == issue.id).order_by(IssueEvent.created_at, IssueEvent.id)
        )
    )
