"""Project milestones and minimal initiatives (ADR 0204, issue 0194).

Every method takes an optional team_id. API callers pass the team of their key, and then a project,
issue or milestone of another team behaves exactly as if it did not exist. Web and stdio MCP
callers have no team scope and omit it.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from issue_tracker.domain.models import (
    Issue,
    Project,
    ProjectMilestone,
)
from issue_tracker.repositories.store import record_event
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import (
    MAX_INT32,
    calendar_date,
    canonical_uuid,
    cap_actor,
    finite_float,
    reject_nul,
)

__all__ = ["MilestoneService", "linear_project", "reject_nul"]

_UNSET = object()


def linear_project(session: Session, project_id: int, team_id: int | None = None) -> Project:
    project = session.get(Project, project_id) if 0 < project_id <= MAX_INT32 else None
    if project is None or (team_id is not None and project.team_id != team_id):
        raise DomainError("Project was not found")
    if project.team_id is None:
        raise DomainError("Project is not in a Linear team; legacy milestones stay in issue metadata")
    return project


class MilestoneService:
    def __init__(self, session: Session):
        self.session = session

    def create(
        self,
        project_id: int,
        name: str,
        description: str | None = None,
        target_date: date | None = None,
        sort_order: float | None = None,
        *,
        team_id: int | None = None,
    ) -> ProjectMilestone:
        project = linear_project(self.session, project_id, team_id)
        name = self._name(name)
        reject_nul(description, "Milestone description")
        target_date = calendar_date(target_date, "Milestone target date")  # MCP may pass a string
        if sort_order is not None:
            sort_order = finite_float(sort_order, "Milestone sort order")
        if self._find(project.id, name) is not None:
            raise DomainError(f"Milestone '{name}' already exists in this project")
        if sort_order is None:
            sort_order = float(len(self.list(project.id)))
        milestone = ProjectMilestone(
            project_id=project.id,
            name=name,
            description=description or None,
            target_date=target_date,
            sort_order=sort_order,
        )
        self.session.add(milestone)
        self._commit(f"Milestone '{name}' already exists in this project")
        return milestone

    def update(
        self,
        milestone_uuid: str,
        *,
        name: object = _UNSET,
        description: object = _UNSET,
        target_date: object = _UNSET,
        team_id: int | None = None,
    ) -> ProjectMilestone:
        milestone = self.get(milestone_uuid, team_id=team_id)
        if name is not _UNSET:
            new_name = self._name(str(name or ""))
            other = self._find(milestone.project_id, new_name)
            if other is not None and other.id != milestone.id:
                raise DomainError(f"Milestone '{new_name}' already exists in this project")
            milestone.name = new_name
        if description is not _UNSET:
            reject_nul(description, "Milestone description")
            milestone.description = description or None
        if target_date is not _UNSET:
            milestone.target_date = calendar_date(target_date, "Milestone target date")
        self._commit("Milestone name already exists in this project")
        return milestone

    def list(self, project_id: int, *, team_id: int | None = None) -> list[ProjectMilestone]:
        if team_id is not None:
            linear_project(self.session, project_id, team_id)
        return list(
            self.session.scalars(
                select(ProjectMilestone)
                .where(ProjectMilestone.project_id == project_id)
                .order_by(ProjectMilestone.sort_order, ProjectMilestone.id)
            )
        )

    def get(self, milestone_uuid: str, *, team_id: int | None = None) -> ProjectMilestone:
        key = canonical_uuid(milestone_uuid)  # garbage (e.g. NUL bytes) never reaches the driver
        milestone = None
        if key is not None:
            stmt = select(ProjectMilestone).where(ProjectMilestone.uuid == key)
            if team_id is not None:
                stmt = stmt.join(Project, ProjectMilestone.project_id == Project.id).where(Project.team_id == team_id)
            milestone = self.session.scalar(stmt)
        if milestone is None:
            raise DomainError("Milestone was not found")
        return milestone

    def get_by_name(self, project_id: int, name: str, *, team_id: int | None = None) -> ProjectMilestone:
        if team_id is not None:
            linear_project(self.session, project_id, team_id)
        milestone = self._find(project_id, name)
        if milestone is None:
            raise DomainError(f"Milestone '{name}' was not found in this project")
        return milestone

    def assign(
        self, issue_id: int, milestone_uuid: str | None, actor: str | None = None, *, team_id: int | None = None
    ) -> Issue:
        actor = cap_actor(actor)
        issue = self.session.get(Issue, issue_id) if 0 < issue_id <= MAX_INT32 else None
        if issue is None or (team_id is not None and issue.team_id != team_id):
            raise DomainError("Issue was not found")
        if issue.team_id is None:
            raise DomainError("Issue is not in a Linear team")
        old = issue.milestone.name if issue.milestone else None
        if milestone_uuid is None:
            issue.milestone_id = None
            issue.milestone = None
        else:
            milestone = self.get(milestone_uuid, team_id=team_id)
            if milestone.project_id != issue.project_id:
                raise DomainError("Milestone belongs to another project")
            issue.milestone_id = milestone.id
            issue.milestone = milestone
        new = issue.milestone.name if issue.milestone else None
        if new != old:
            message = f"Milestone changed from {old or '-'} to {new or '-'}"
            record_event(self.session, issue.id, "milestone", message, actor)
        self.session.commit()
        return issue

    def issues_in(self, project_id: int, milestone_name: str, *, team_id: int | None = None) -> list[Issue]:
        """Filter by milestone name (projectMilestone.name.eq); exact, case-sensitive."""
        if team_id is not None:
            linear_project(self.session, project_id, team_id)
        if "\x00" in (milestone_name or ""):
            return []  # no stored name contains NUL; PostgreSQL would raise a DataError
        return list(
            self.session.scalars(
                select(Issue)
                .join(ProjectMilestone, Issue.milestone_id == ProjectMilestone.id)
                .where(ProjectMilestone.project_id == project_id, ProjectMilestone.name == milestone_name)
                .order_by(Issue.number)
            )
        )

    def _find(self, project_id: int, name: str) -> ProjectMilestone | None:
        if "\x00" in (name or ""):
            return None  # no stored name contains NUL; PostgreSQL would raise a DataError
        return self.session.scalar(
            select(ProjectMilestone).where(ProjectMilestone.project_id == project_id, ProjectMilestone.name == name)
        )

    @staticmethod
    def _name(name: str) -> str:
        name = (name or "").strip()
        if not name:
            raise DomainError("Milestone name is required")
        reject_nul(name, "Milestone name")
        if len(name) > 160:
            raise DomainError("Milestone name must be 160 characters or fewer")
        return name

    def _commit(self, message: str) -> None:
        try:
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            raise DomainError(message) from exc
