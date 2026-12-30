"""Create and update issues in Linear-mode projects (ADR 0204, issue 0190).

Every lookup and write takes an optional keyword-only team_id. API callers (GraphQL, issue 0197)
pass the team of their key, and then an issue, project, state, label, parent or milestone of
another team behaves exactly as if it did not exist. Web and stdio MCP callers have no team scope
and omit it.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from issue_tracker.domain.linear import (
    TERMINAL_STATE_TYPES,
    parse_identifier,
    priority_to_stored,
    status_for_state_type,
)
from issue_tracker.domain.models import (
    Issue,
    IssueLabelLink,
    IssueRelation,
    Label,
    Project,
    ProjectMilestone,
    Team,
    WorkflowState,
)
from issue_tracker.repositories.store import Repository, record_event
from issue_tracker.services.teams import TeamService
from issue_tracker.services.tracker import DomainError, slugify
from issue_tracker.services.validation import (
    MAX_INT32,
    MAX_ISSUE_LABELS,
    canonical_uuid,
    cap_actor,
    finite_float,
    issue_title,
    reject_nul,
)

_UNSET = object()


class LinearIssueService:
    """Create and update issues in Linear-mode projects."""

    def __init__(self, session: Session):
        self.session = session
        self.repo = Repository(session)
        self.teams = TeamService(session)

    def create(
        self,
        project_id: int,
        title: str,
        description: str | None = None,
        priority: int | None = None,
        state_id: int | None = None,
        parent_id: int | None = None,
        actor: str | None = None,
        *,
        label_ids: list[int] | None = None,
        milestone_id: int | None = None,
        team_id: int | None = None,
    ) -> Issue:
        """Create a Linear issue. Labels and milestone are set in the same transaction."""
        actor = cap_actor(actor)  # capped to IssueEvent.actor and closed_by; NUL bytes refused
        title = issue_title(title)  # VARCHAR(240); NUL bytes refused
        reject_nul(description, "Issue description")
        project = self._project(project_id, team_id)
        team = self.teams.get_team(project.team_id)
        state = self._state_for(team, state_id)
        if state.type == "duplicate":
            raise DomainError("An issue cannot be created as a duplicate; create it, relate it, then move it")
        stored_priority = self._priority(priority if priority is not None else 0)
        labels = self._team_labels(team.id, label_ids or [])
        milestone = self._milestone(project.id, milestone_id) if milestone_id is not None else None
        parent = self._parent(team.id, parent_id) if parent_id is not None else None
        # Every reference is validated above, before the counters are taken under lock.
        number = self._allocate_number(team.id)
        sequence = self.repo.allocate_sequence(project.id)
        issue = Issue(
            project_id=project.id,
            sequence=sequence,
            slug=slugify(sequence, title),
            title=title,
            description=description or None,
            acceptance_criteria="",
            priority=stored_priority,
            labels={},
            team_id=team.id,
            number=number,
            state_id=state.id,
            status=status_for_state_type(state.type),
        )
        if parent is not None:
            issue.parent_id = parent.id
            issue.parent = parent
        if milestone is not None:
            issue.milestone_id = milestone.id
            issue.milestone = milestone
        issue.label_links = [IssueLabelLink(label=label) for label in labels]
        self._apply_close_fields(issue, state, actor)
        self.session.add(issue)
        try:
            self.session.flush()
        except IntegrityError as exc:
            self.session.rollback()
            raise DomainError("Issue violates a database invariant") from exc
        record_event(self.session, issue.id, "created", f"Issue {team.key}-{number} created", actor)
        self._commit("Issue violates a database invariant")
        return issue

    def update(
        self,
        issue_id: int,
        *,
        title: object = _UNSET,
        description: object = _UNSET,
        priority: object = _UNSET,
        state_id: object = _UNSET,
        parent_id: object = _UNSET,
        sort_order: object = _UNSET,
        label_ids: object = _UNSET,
        milestone_id: object = _UNSET,
        actor: str | None = None,
        team_id: int | None = None,
    ) -> Issue:
        """Update a Linear issue. label_ids replaces the label set; milestone_id None clears it.

        Every input is validated before anything changes, and all changes commit together.
        """
        actor = cap_actor(actor)  # capped to IssueEvent.actor and closed_by; NUL bytes refused
        reject_nul(description, "Issue description")
        new_title = issue_title(title) if title is not _UNSET else _UNSET
        new_sort = finite_float(sort_order, "sortOrder") if sort_order is not _UNSET else _UNSET
        new_priority = self._priority(priority) if priority is not _UNSET else _UNSET
        issue = self.get(issue_id, team_id=team_id)
        team = self.teams.get_team(issue.team_id)
        labels = None
        if label_ids is not _UNSET:
            labels = self._team_labels(team.id, list(label_ids or []))  # type: ignore[call-overload]
        milestone = _UNSET
        if milestone_id is not _UNSET:
            milestone = None if milestone_id is None else self._milestone(issue.project_id, int(milestone_id))
        new_state = None
        if state_id is not _UNSET and state_id != issue.state_id:
            new_state = self._state_for(team, int(state_id))
            if new_state.type == "duplicate" and not self._has_duplicate_relation(issue):
                raise DomainError("Moving to a duplicate state requires a duplicate relation to the canonical issue")
        before = (issue.title, issue.description, issue.priority, issue.sort_order, issue.parent_id, issue.state_id)
        before_labels = sorted(link.label.name for link in issue.label_links)
        before_milestone = issue.milestone.name if issue.milestone else None
        if parent_id is not _UNSET:
            if parent_id is None:
                issue.parent_id = None
                issue.parent = None
            else:
                self._set_parent(issue, team.id, int(parent_id))
        if new_title is not _UNSET:
            issue.title = new_title
        if description is not _UNSET:
            issue.description = description or None
        if new_priority is not _UNSET:
            issue.priority = new_priority
        if new_sort is not _UNSET:
            issue.sort_order = new_sort
        if new_state is not None:
            self._transition(issue, team, new_state, actor)
        changed = False
        if labels is not None and {label.id for label in labels} != {link.label_id for link in issue.label_links}:
            issue.label_links = [IssueLabelLink(label=label) for label in labels]
            after_labels = sorted(label.name for label in labels)
            if after_labels != before_labels:
                changed = True
                message = f"Labels changed from [{', '.join(before_labels)}] to [{', '.join(after_labels)}]"
                record_event(self.session, issue.id, "labels", message, actor)
        if milestone is not _UNSET:
            issue.milestone_id = milestone.id if milestone is not None else None
            issue.milestone = milestone
            after_milestone = milestone.name if milestone is not None else None
            if after_milestone != before_milestone:
                changed = True
                message = f"Milestone changed from {before_milestone or '-'} to {after_milestone or '-'}"
                record_event(self.session, issue.id, "milestone", message, actor)
        after = (issue.title, issue.description, issue.priority, issue.sort_order, issue.parent_id, issue.state_id)
        if after != before:
            changed = True
            record_event(self.session, issue.id, "updated", "Issue fields updated", actor)
        if not changed:
            return issue
        # Link and milestone changes alone do not touch the issues row, so bump updated_at here.
        issue.updated_at = datetime.now(UTC)
        self._commit("Issue update violates a database invariant")
        return issue

    @staticmethod
    def _priority(value: object) -> str:
        try:
            return priority_to_stored(int(value))
        except (TypeError, ValueError) as exc:
            raise DomainError("Priority must be an integer from 0 to 4") from exc

    def get(self, issue_id: int, *, team_id: int | None = None) -> Issue:
        issue = self.session.get(Issue, issue_id) if isinstance(issue_id, int) and 0 < issue_id <= MAX_INT32 else None
        if issue is None or (team_id is not None and issue.team_id != team_id):
            raise DomainError("Issue was not found")
        if issue.team_id is None:
            raise DomainError("Issue is not in a Linear team")
        return issue

    def get_by_identifier(self, value: str, *, team_id: int | None = None) -> Issue:
        parsed = parse_identifier(value) if isinstance(value, str) and "\x00" not in value else None
        if parsed is None:
            raise DomainError(f"'{str(value)[:40]}' is not an issue identifier like WEA-9001")
        key, number = parsed
        if number > MAX_INT32:  # Issue.number is INTEGER; PostgreSQL would raise a driver DataError
            raise DomainError(f"Issue '{value.strip()[:40]}' was not found")
        try:
            team = self.teams.get_team_by_key(key, team_id=team_id)
        except DomainError as exc:
            raise DomainError(f"Issue {key}-{number} was not found") from exc
        issue = self.session.scalar(select(Issue).where(Issue.team_id == team.id, Issue.number == number))
        if issue is None:
            raise DomainError(f"Issue {key}-{number} was not found")
        return issue

    def get_by_uuid(self, value: str, *, team_id: int | None = None) -> Issue:
        key = canonical_uuid(value) if isinstance(value, str) else None
        issue = None if key is None else self.session.scalar(select(Issue).where(Issue.uuid == key))
        if issue is None or issue.team_id is None or (team_id is not None and issue.team_id != team_id):
            raise DomainError("Issue was not found")
        return issue

    def resolve(self, ref: str, *, team_id: int | None = None) -> Issue:
        """An issue by uuid or identifier (WEA-9001), as Linear's issue(id) accepts both."""
        if isinstance(ref, str) and canonical_uuid(ref) is not None:
            return self.get_by_uuid(ref, team_id=team_id)
        try:
            return self.get_by_identifier(ref, team_id=team_id)
        except DomainError as exc:
            raise DomainError("Issue was not found") from exc

    def children_for(self, issue_ids: list[int], *, team_id: int) -> dict[int, list[Issue]]:
        """Sub-issues of each issue (batch load for GraphQL), within the team only."""
        result: dict[int, list[Issue]] = {issue_id: [] for issue_id in issue_ids}
        if not issue_ids:
            return result
        rows = self.session.scalars(
            select(Issue).where(Issue.parent_id.in_(issue_ids), Issue.team_id == team_id).order_by(Issue.id)
        )
        for row in rows:
            result[row.parent_id].append(row)
        return result

    def _state_for(self, team: Team, state_id: int | None) -> WorkflowState:
        if state_id is None:
            if team.default_state is None:
                raise DomainError(f"Team {team.key} has no default workflow state")
            return team.default_state
        state = self.session.get(WorkflowState, state_id) if 0 < state_id <= MAX_INT32 else None
        if state is None or state.team_id != team.id:
            raise DomainError("Workflow state was not found in this team")
        return state

    def _transition(self, issue: Issue, team: Team, new: WorkflowState, actor: str | None) -> None:
        old = issue.state
        issue.state_id = new.id
        issue.state = new
        issue.status = status_for_state_type(new.type)
        self._apply_close_fields(issue, new, actor)
        record_event(
            self.session,
            issue.id,
            "state",
            f"State changed from {old.name if old else '-'} to {new.name}",
            actor,
        )

    def _apply_close_fields(self, issue: Issue, state: WorkflowState, actor: str | None) -> None:
        if state.type in TERMINAL_STATE_TYPES:
            issue.closed_at = datetime.now(UTC)
            issue.closed_by = actor or "unknown"
        else:
            # Reopening is allowed for Linear issues; the issue_events rows keep the history.
            issue.closed_at = None
            issue.closed_by = None

    def _has_duplicate_relation(self, issue: Issue) -> bool:
        """True when this issue is recorded as a duplicate of another (it is the relation source)."""
        return (
            self.session.scalar(
                select(IssueRelation.id).where(IssueRelation.issue_id == issue.id, IssueRelation.type == "duplicate")
            )
            is not None
        )

    def _project(self, project_id: int, team_id: int | None) -> Project:
        project = self.session.get(Project, project_id) if 0 < project_id <= MAX_INT32 else None
        if project is None or (team_id is not None and project.team_id != team_id):
            raise DomainError("Project was not found")
        if project.team_id is None:
            raise DomainError("Project is not in a Linear team; use the legacy issue form")
        return project

    def _team_labels(self, team_id: int, label_ids: list[int]) -> list[Label]:
        unique = list(dict.fromkeys(label_ids))
        if len(unique) > MAX_ISSUE_LABELS:
            raise DomainError(f"An issue can have at most {MAX_ISSUE_LABELS} labels")
        labels = []
        for label_id in unique:
            label = self.session.get(Label, label_id) if 0 < label_id <= MAX_INT32 else None
            if label is None or label.team_id != team_id:
                raise DomainError("Label was not found in this issue's team")
            labels.append(label)
        return labels

    def _milestone(self, project_id: int, milestone_id: int) -> ProjectMilestone:
        milestone = self.session.get(ProjectMilestone, milestone_id) if 0 < milestone_id <= MAX_INT32 else None
        if milestone is None:
            raise DomainError("Milestone was not found")
        if milestone.project_id != project_id:
            raise DomainError("Milestone belongs to another project")
        return milestone

    def _parent(self, team_id: int, parent_id: int) -> Issue:
        parent = self.session.get(Issue, parent_id) if 0 < parent_id <= MAX_INT32 else None
        if parent is None or parent.team_id != team_id:
            raise DomainError("Parent issue was not found in this team")
        return parent

    def _set_parent(self, issue: Issue, team_id: int, parent_id: int) -> None:
        parent = self._parent(team_id, parent_id)
        if issue.id is not None:
            node: Issue | None = parent
            while node is not None:
                if node.id == issue.id:
                    raise DomainError("An issue cannot be its own ancestor")
                node = node.parent
        issue.parent_id = parent.id
        issue.parent = parent

    def _allocate_number(self, team_id: int) -> int:
        # populate_existing: the Team is already in the session; without it a transaction that
        # waited on the lock would read the stale next_number (review of PR #51, B1).
        team = self.session.scalar(
            select(Team).where(Team.id == team_id).with_for_update().execution_options(populate_existing=True)
        )
        number = team.next_number
        team.next_number = number + 1
        return number

    def _commit(self, message: str) -> None:
        try:
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            raise DomainError(message) from exc
