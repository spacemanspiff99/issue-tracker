"""Teams, workflow states and Linear-mode issues (ADR 0204, issue 0190).

Legacy projects (team_id IS NULL) never pass through this module, and IssueService refuses
issues that belong to a team, so each kind of issue has exactly one writer.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from issue_tracker.domain.linear import (
    valid_team_key,
)
from issue_tracker.domain.models import (
    WORKFLOW_STATE_TYPES,
    Issue,
    Project,
    Team,
    WorkflowState,
)
from issue_tracker.repositories.store import Repository
from issue_tracker.services.tracker import DomainError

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
