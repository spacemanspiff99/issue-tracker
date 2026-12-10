"""Project milestones and minimal initiatives (ADR 0204, issue 0194)."""

from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from issue_tracker.domain.models import (
    INITIATIVE_STATUSES,
    Initiative,
    InitiativeProject,
    Issue,
    Project,
    ProjectMilestone,
    Team,
)
from issue_tracker.repositories.store import record_event
from issue_tracker.services.tracker import DomainError

_UNSET = object()


def _linear_project(session: Session, project_id: int) -> Project:
    project = session.get(Project, project_id)
    if project is None:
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
    ) -> ProjectMilestone:
        project = _linear_project(self.session, project_id)
        name = self._name(name)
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
    ) -> ProjectMilestone:
        milestone = self.get(milestone_uuid)
        if name is not _UNSET:
            new_name = self._name(str(name or ""))
            other = self._find(milestone.project_id, new_name)
            if other is not None and other.id != milestone.id:
                raise DomainError(f"Milestone '{new_name}' already exists in this project")
            milestone.name = new_name
        if description is not _UNSET:
            milestone.description = description or None
        if target_date is not _UNSET:
            milestone.target_date = target_date
        self._commit("Milestone name already exists in this project")
        return milestone

    def list(self, project_id: int) -> list[ProjectMilestone]:
        return list(
            self.session.scalars(
                select(ProjectMilestone)
                .where(ProjectMilestone.project_id == project_id)
                .order_by(ProjectMilestone.sort_order, ProjectMilestone.id)
            )
        )

    def get(self, milestone_uuid: str) -> ProjectMilestone:
        milestone = self.session.scalar(
            select(ProjectMilestone).where(ProjectMilestone.uuid == (milestone_uuid or "").strip())
        )
        if milestone is None:
            raise DomainError("Milestone was not found")
        return milestone

    def get_by_name(self, project_id: int, name: str) -> ProjectMilestone:
        milestone = self._find(project_id, name)
        if milestone is None:
            raise DomainError(f"Milestone '{name}' was not found in this project")
        return milestone

    def assign(self, issue_id: int, milestone_uuid: str | None, actor: str | None = None) -> Issue:
        issue = self.session.get(Issue, issue_id)
        if issue is None:
            raise DomainError("Issue was not found")
        if issue.team_id is None:
            raise DomainError("Issue is not in a Linear team")
        old = issue.milestone.name if issue.milestone else None
        if milestone_uuid is None:
            issue.milestone_id = None
            issue.milestone = None
        else:
            milestone = self.get(milestone_uuid)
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

    def issues_in(self, project_id: int, milestone_name: str) -> list[Issue]:
        """Filter by milestone name (projectMilestone.name.eq); exact, case-sensitive."""
        return list(
            self.session.scalars(
                select(Issue)
                .join(ProjectMilestone, Issue.milestone_id == ProjectMilestone.id)
                .where(ProjectMilestone.project_id == project_id, ProjectMilestone.name == milestone_name)
                .order_by(Issue.number)
            )
        )

    def _find(self, project_id: int, name: str) -> ProjectMilestone | None:
        return self.session.scalar(
            select(ProjectMilestone).where(ProjectMilestone.project_id == project_id, ProjectMilestone.name == name)
        )

    @staticmethod
    def _name(name: str) -> str:
        name = (name or "").strip()
        if not name:
            raise DomainError("Milestone name is required")
        if len(name) > 160:
            raise DomainError("Milestone name must be 160 characters or fewer")
        return name

    def _commit(self, message: str) -> None:
        try:
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            raise DomainError(message) from exc


class InitiativeService:
    def __init__(self, session: Session):
        self.session = session

    def create(
        self,
        team_id: int,
        name: str,
        description: str | None = None,
        content: str | None = None,
        status: str = "Planned",
        target_date: date | None = None,
    ) -> Initiative:
        if self.session.get(Team, team_id) is None:
            raise DomainError("Team was not found")
        initiative = Initiative(team_id=team_id, name=self._name(name), target_date=target_date)
        self._apply(initiative, description, content, status)
        self.session.add(initiative)
        self.session.commit()
        return initiative

    def update(
        self,
        initiative_uuid: str,
        *,
        name: object = _UNSET,
        description: object = _UNSET,
        content: object = _UNSET,
        status: object = _UNSET,
        target_date: object = _UNSET,
    ) -> Initiative:
        initiative = self.get(initiative_uuid)
        if name is not _UNSET:
            initiative.name = self._name(str(name or ""))
        if target_date is not _UNSET:
            initiative.target_date = target_date
        self._apply(
            initiative,
            initiative.description if description is _UNSET else description,
            initiative.content if content is _UNSET else content,
            initiative.status if status is _UNSET else status,
        )
        self.session.commit()
        return initiative

    def list(self, team_id: int) -> list[Initiative]:
        stmt = select(Initiative).where(Initiative.team_id == team_id).order_by(Initiative.id)
        return list(self.session.scalars(stmt))

    def get(self, initiative_uuid: str) -> Initiative:
        initiative = self.session.scalar(select(Initiative).where(Initiative.uuid == (initiative_uuid or "").strip()))
        if initiative is None:
            raise DomainError("Initiative was not found")
        return initiative

    def link_project(self, initiative_uuid: str, project_id: int) -> Initiative:
        """Link a project; linking it again succeeds without change."""
        initiative = self.get(initiative_uuid)
        project = _linear_project(self.session, project_id)
        if project.team_id != initiative.team_id:
            raise DomainError("Project belongs to another team")
        exists = self.session.get(InitiativeProject, (initiative.id, project.id))
        if exists is None:
            self.session.add(InitiativeProject(initiative_id=initiative.id, project_id=project.id))
            self.session.commit()
            self.session.refresh(initiative)
        return initiative

    @staticmethod
    def _name(name: str) -> str:
        name = (name or "").strip()
        if not name:
            raise DomainError("Initiative name is required")
        if len(name) > 160:
            raise DomainError("Initiative name must be 160 characters or fewer")
        return name

    @staticmethod
    def _apply(initiative: Initiative, description: object, content: object, status: object) -> None:
        if description is not None and len(str(description)) > 255:
            raise DomainError("Initiative description must be 255 characters or fewer")
        if status not in INITIATIVE_STATUSES:
            raise DomainError(f"Initiative status must be one of {', '.join(INITIATIVE_STATUSES)}")
        initiative.description = (str(description) if description else None)
        initiative.content = (str(content) if content else None)
        initiative.status = str(status)
