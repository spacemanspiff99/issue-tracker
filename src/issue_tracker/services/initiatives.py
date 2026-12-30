"""Minimal initiatives (ADR 0204, issue 0194).

Lookups by uuid take an optional team_id. API callers pass the team of their key, and then an
initiative or project of another team behaves exactly as if it did not exist.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from issue_tracker.domain.models import INITIATIVE_STATUSES, Initiative, InitiativeProject, Team
from issue_tracker.services.milestones import linear_project
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import calendar_date, canonical_uuid, reject_nul

_UNSET = object()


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
        target_date = calendar_date(target_date, "Initiative target date")  # MCP may pass a string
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
        team_id: int | None = None,
    ) -> Initiative:
        initiative = self.get(initiative_uuid, team_id=team_id)
        if name is not _UNSET:
            initiative.name = self._name(str(name or ""))
        if target_date is not _UNSET:
            initiative.target_date = calendar_date(target_date, "Initiative target date")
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

    def get(self, initiative_uuid: str, *, team_id: int | None = None) -> Initiative:
        key = canonical_uuid(initiative_uuid)  # garbage (e.g. NUL bytes) never reaches the driver
        initiative = None
        if key is not None:
            stmt = select(Initiative).where(Initiative.uuid == key)
            if team_id is not None:
                stmt = stmt.where(Initiative.team_id == team_id)
            initiative = self.session.scalar(stmt)
        if initiative is None:
            raise DomainError("Initiative was not found")
        return initiative

    def link_project(self, initiative_uuid: str, project_id: int, *, team_id: int | None = None) -> Initiative:
        """Link a project; linking it again succeeds without change."""
        initiative = self.get(initiative_uuid, team_id=team_id)
        project = linear_project(self.session, project_id, team_id)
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
        reject_nul(name, "Initiative name")
        if len(name) > 160:
            raise DomainError("Initiative name must be 160 characters or fewer")
        return name

    @staticmethod
    def _apply(initiative: Initiative, description: object, content: object, status: object) -> None:
        if description is not None and len(str(description)) > 255:
            raise DomainError("Initiative description must be 255 characters or fewer")
        reject_nul(description, "Initiative description")
        reject_nul(content, "Initiative content")
        if status not in INITIATIVE_STATUSES:
            raise DomainError(f"Initiative status must be one of {', '.join(INITIATIVE_STATUSES)}")
        initiative.description = (str(description) if description else None)
        initiative.content = (str(content) if content else None)
        initiative.status = str(status)
