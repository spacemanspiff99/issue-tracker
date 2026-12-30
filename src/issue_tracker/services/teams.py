"""Teams, workflow states and Linear-mode issues (ADR 0204, issue 0190).

Legacy projects (team_id IS NULL) never pass through this module, and IssueService refuses
issues that belong to a team, so each kind of issue has exactly one writer.
"""

from __future__ import annotations

from uuid import NAMESPACE_URL, uuid5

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
from issue_tracker.services.validation import canonical_uuid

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

# Projects have no uuid column. Their public id is a name-based UUID derived from the row id, so
# it is stable, the same in every environment for the same row, and needs no migration (issue 0197).
# It is predictable, not secret: every lookup compares it within one team (ADR 0204 §4).
_PROJECT_ID_NAMESPACE = uuid5(NAMESPACE_URL, "issue-tracker:project")


def project_public_id(project: Project) -> str:
    return str(uuid5(_PROJECT_ID_NAMESPACE, str(project.id)))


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

    def get_team(self, team_id: int, *, scope: int | None = None) -> Team:
        """A team by row id. With scope (the caller's team), any other team is not found."""
        team = self.session.get(Team, team_id)
        if team is None or (scope is not None and team.id != scope):
            raise DomainError("Team was not found")
        return team

    def get_team_by_key(self, key: str, *, team_id: int | None = None) -> Team:
        """A team by key. With team_id (the caller's team), any other team is not found."""
        needle = (key or "").strip().upper() if isinstance(key, str) else ""
        # NUL or an over-long key matches no stored key; PostgreSQL would raise a driver DataError.
        team = None
        if needle and "\x00" not in needle and len(needle) <= 20:
            team = self.session.scalar(select(Team).where(Team.key == needle))
        if team is None or (team_id is not None and team.id != team_id):
            raise DomainError(f"Team {str(key)[:40]!r} was not found")
        return team

    def get_team_ref(self, ref: str, *, team_id: int | None = None) -> Team:
        """A team by uuid or key (GraphQL team(id)). With team_id, other teams are not found."""
        key = canonical_uuid(ref) if isinstance(ref, str) else None
        if key is not None:
            team = self.session.scalar(select(Team).where(Team.uuid == key))
            if team is None or (team_id is not None and team.id != team_id):
                raise DomainError("Team was not found")
            return team
        return self.get_team_by_key(ref, team_id=team_id)

    def list_teams(self, *, team_id: int | None = None) -> list[Team]:
        stmt = select(Team).order_by(Team.key)
        if team_id is not None:
            stmt = stmt.where(Team.id == team_id)
        return list(self.session.scalars(stmt))

    def list_states(self, team_id: int) -> list[WorkflowState]:
        states = list(self.session.scalars(select(WorkflowState).where(WorkflowState.team_id == team_id)))
        return sorted(states, key=lambda s: (WORKFLOW_STATE_TYPES.index(s.type), s.position, s.id))

    def get_state(self, team_id: int, name_or_uuid: str) -> WorkflowState:
        needle = name_or_uuid.strip()
        for state in self.list_states(team_id):
            if state.uuid == needle or state.name.lower() == needle.lower():
                return state
        raise DomainError(f"Workflow state '{name_or_uuid}' was not found in this team")

    def get_state_by_uuid(self, state_uuid: str, *, team_id: int) -> WorkflowState:
        """A workflow state of this team by uuid; other teams' states are not found."""
        key = canonical_uuid(state_uuid) if isinstance(state_uuid, str) else None
        state = None
        if key is not None:
            state = self.session.scalar(
                select(WorkflowState).where(WorkflowState.uuid == key, WorkflowState.team_id == team_id)
            )
        if state is None:
            raise DomainError("Workflow state was not found in this team")
        return state

    def list_projects(self, team_id: int) -> list[Project]:
        """The team's (Linear-mode) projects, by name."""
        return list(self.session.scalars(select(Project).where(Project.team_id == team_id).order_by(Project.name)))

    def get_project_ref(self, ref: str, *, team_id: int) -> Project:
        """A project of this team by public id (see project_public_id) or exact name.

        An exact (case-sensitive) name wins; otherwise a unique case-insensitive name match is
        accepted. Projects of other teams and legacy projects are never found.
        """
        needle = ref.strip() if isinstance(ref, str) else ""
        if needle and "\x00" not in needle:
            projects = self.list_projects(team_id)
            key = canonical_uuid(needle)
            for project in projects:
                if (key is not None and project_public_id(project) == key) or project.name == needle:
                    return project
            folded = [p for p in projects if p.name.lower() == needle.lower()]
            if len(folded) == 1:
                return folded[0]
        raise DomainError("Project was not found")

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
