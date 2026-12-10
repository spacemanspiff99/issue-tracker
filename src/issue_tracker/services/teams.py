"""Teams, workflow states and Linear-mode issues (ADR 0204, issue 0190).

Legacy projects (team_id IS NULL) never pass through this module, and IssueService refuses
issues that belong to a team, so each kind of issue has exactly one writer.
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
    valid_team_key,
)
from issue_tracker.domain.models import (
    WORKFLOW_STATE_TYPES,
    Issue,
    IssueRelation,
    Project,
    Team,
    WorkflowState,
)
from issue_tracker.repositories.store import Repository, record_event
from issue_tracker.services.tracker import DomainError, slugify

# The interview state set for the WEA team (sprint 0180, 2026-11-17). Pending is the default.
WEA_STATES: list[tuple[str, str, str]] = [
    ("Pending", "backlog", "#bec2c8"),
    ("Planned", "unstarted", "#e2e2e2"),
    ("In Progress", "started", "#f2c94c"),
    ("In Review", "started", "#5e6ad2"),
    ("Merged", "started", "#26b5ce"),
    ("UAT", "started", "#0f783c"),
    ("Done", "completed", "#5e6ad2"),
    ("Canceled", "canceled", "#95a2b3"),
    ("Duplicate", "duplicate", "#95a2b3"),
]

_UNSET = object()


def identifier(issue: Issue) -> str | None:
    if issue.team is None or issue.number is None:
        return None
    return f"{issue.team.key}-{issue.number}"


class TeamService:
    def __init__(self, session: Session):
        self.session = session
        self.repo = Repository(session)

    def create_team(
        self,
        key: str,
        name: str,
        states: list[tuple[str, str, str]],
        default_state: str,
        next_number: int = 1,
    ) -> Team:
        key = key.strip().upper()
        if not valid_team_key(key):
            raise DomainError("Team key must be 1-20 upper-case letters or digits, starting with a letter")
        if not name.strip():
            raise DomainError("Team name is required")
        if next_number < 1:
            raise DomainError("Team numbering must start at 1 or higher")
        if self.session.scalar(select(Team).where(Team.key == key)) is not None:
            raise DomainError(f"Team {key} already exists")
        if not states:
            raise DomainError("A team needs at least one workflow state")
        team = Team(key=key, name=name.strip(), next_number=next_number)
        self.session.add(team)
        self.session.flush()
        for position, (state_name, state_type, color) in enumerate(states):
            self._add_state(team, state_name, state_type, color, float(position))
        self.session.flush()
        team.default_state = self.get_state(team.id, default_state)
        self._commit("Team violates a database invariant")
        return team

    def get_team(self, team_id: int) -> Team:
        team = self.session.get(Team, team_id)
        if team is None:
            raise DomainError("Team was not found")
        return team

    def get_team_by_key(self, key: str) -> Team:
        team = self.session.scalar(select(Team).where(Team.key == key.strip().upper()))
        if team is None:
            raise DomainError(f"Team {key} was not found")
        return team

    def list_teams(self) -> list[Team]:
        return list(self.session.scalars(select(Team).order_by(Team.key)))

    def list_states(self, team_id: int) -> list[WorkflowState]:
        states = list(self.session.scalars(select(WorkflowState).where(WorkflowState.team_id == team_id)))
        return sorted(states, key=lambda s: (WORKFLOW_STATE_TYPES.index(s.type), s.position, s.id))

    def get_state(self, team_id: int, name_or_uuid: str) -> WorkflowState:
        needle = name_or_uuid.strip()
        for state in self.list_states(team_id):
            if state.uuid == needle or state.name.lower() == needle.lower():
                return state
        raise DomainError(f"Workflow state '{name_or_uuid}' was not found in this team")

    def add_state(self, team_id: int, name: str, state_type: str, color: str = "#95a2b3") -> WorkflowState:
        team = self.get_team(team_id)
        position = float(len(team.states))
        state = self._add_state(team, name, state_type, color, position)
        self._commit("Workflow state violates a database invariant")
        return state

    def create_project(self, team_id: int, name: str, repo_url: str | None = None) -> Project:
        team = self.get_team(team_id)
        if not name.strip():
            raise DomainError("Project name is required")
        project = Project(name=name.strip(), repo_url=repo_url or None, team_id=team.id)
        self.session.add(project)
        self._commit("Project name already exists")
        return project

    def _add_state(self, team: Team, name: str, state_type: str, color: str, position: float) -> WorkflowState:
        if not name.strip():
            raise DomainError("Workflow state name is required")
        if state_type not in WORKFLOW_STATE_TYPES:
            raise DomainError(f"Workflow state type must be one of {', '.join(WORKFLOW_STATE_TYPES)}")
        existing = {s.name.lower() for s in team.states}
        if name.strip().lower() in existing:
            raise DomainError(f"Workflow state '{name}' already exists in team {team.key}")
        state = WorkflowState(team=team, name=name.strip(), type=state_type, color=color, position=position)
        self.session.add(state)
        return state

    def _commit(self, message: str) -> None:
        try:
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            raise DomainError(message) from exc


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
    ) -> Issue:
        project = self.repo.get_project(project_id)
        if project.team_id is None:
            raise DomainError("Project is not in a Linear team; use the legacy issue form")
        if not (title or "").strip():
            raise DomainError("Issue title is required")
        team = self.teams.get_team(project.team_id)
        state = self._state_for(team, state_id)
        if state.type == "duplicate":
            raise DomainError("An issue cannot be created as a duplicate; create it, relate it, then move it")
        stored_priority = self._priority(priority if priority is not None else 0)
        number = self._allocate_number(team.id)
        sequence = self.repo.allocate_sequence(project.id)
        issue = Issue(
            project_id=project.id,
            sequence=sequence,
            slug=slugify(sequence, title),
            title=title.strip(),
            description=description or None,
            acceptance_criteria="",
            priority=stored_priority,
            labels={},
            team_id=team.id,
            number=number,
            state_id=state.id,
            status=status_for_state_type(state.type),
        )
        if parent_id is not None:
            self._set_parent(issue, team.id, parent_id)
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
        actor: str | None = None,
    ) -> Issue:
        issue = self.get(issue_id)
        team = self.teams.get_team(issue.team_id)
        before = (issue.title, issue.description, issue.priority, issue.sort_order, issue.parent_id, issue.state_id)
        if title is not _UNSET:
            if not str(title or "").strip():
                raise DomainError("Issue title is required")
            issue.title = str(title).strip()
        if description is not _UNSET:
            issue.description = description or None
        if priority is not _UNSET:
            issue.priority = self._priority(priority)
        if sort_order is not _UNSET:
            issue.sort_order = float(sort_order)
        if parent_id is not _UNSET:
            if parent_id is None:
                issue.parent_id = None
            else:
                self._set_parent(issue, team.id, int(parent_id))
        if state_id is not _UNSET and state_id != issue.state_id:
            self._transition(issue, team, int(state_id), actor)
        after = (issue.title, issue.description, issue.priority, issue.sort_order, issue.parent_id, issue.state_id)
        if after == before:
            return issue
        record_event(self.session, issue.id, "updated", "Issue fields updated", actor)
        self._commit("Issue update violates a database invariant")
        return issue

    @staticmethod
    def _priority(value: object) -> str:
        try:
            return priority_to_stored(int(value))
        except (TypeError, ValueError) as exc:
            raise DomainError("Priority must be an integer from 0 to 4") from exc

    def get(self, issue_id: int) -> Issue:
        issue = self.repo.get_issue(issue_id)
        if issue.team_id is None:
            raise DomainError("Issue is not in a Linear team")
        return issue

    def get_by_identifier(self, value: str) -> Issue:
        parsed = parse_identifier(value)
        if parsed is None:
            raise DomainError(f"'{value}' is not an issue identifier like WEA-9001")
        key, number = parsed
        team = self.teams.get_team_by_key(key)
        issue = self.session.scalar(select(Issue).where(Issue.team_id == team.id, Issue.number == number))
        if issue is None:
            raise DomainError(f"Issue {key}-{number} was not found")
        return issue

    def _state_for(self, team: Team, state_id: int | None) -> WorkflowState:
        if state_id is None:
            if team.default_state is None:
                raise DomainError(f"Team {team.key} has no default workflow state")
            return team.default_state
        state = self.session.get(WorkflowState, state_id)
        if state is None or state.team_id != team.id:
            raise DomainError("Workflow state was not found in this team")
        return state

    def _transition(self, issue: Issue, team: Team, state_id: int, actor: str | None) -> None:
        old = issue.state
        new = self._state_for(team, state_id)
        if new.type == "duplicate" and not self._has_duplicate_relation(issue):
            raise DomainError("Moving to a duplicate state requires a duplicate relation to the canonical issue")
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

    def _set_parent(self, issue: Issue, team_id: int, parent_id: int) -> None:
        parent = self.session.get(Issue, parent_id)
        if parent is None or parent.team_id != team_id:
            raise DomainError("Parent issue was not found in this team")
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
