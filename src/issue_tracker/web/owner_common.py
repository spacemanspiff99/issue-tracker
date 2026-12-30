"""Shared pieces of the owner pages for Linear-mode projects (issue 0188)."""

from __future__ import annotations

from pathlib import Path

from fastapi import Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from issue_tracker.db import get_session
from issue_tracker.domain.linear import PRIORITY_LABELS, stored_to_priority
from issue_tracker.domain.models import Issue, Project, Team
from issue_tracker.services.teams import TeamService, identifier
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import MAX_INT32
from issue_tracker.web.markdown import render_markdown
from issue_tracker.web.security import require_user

templates = Jinja2Templates(directory=str(Path(__file__).with_name("templates")))
templates.env.filters["markdown"] = render_markdown
templates.env.globals.update(
    identifier=identifier,
    priority_number=stored_to_priority,
    priority_labels=PRIORITY_LABELS,
)


def owner(request: Request, session: Session = Depends(get_session)) -> str:
    """The logged-in owner's username; anyone else is sent to /login."""
    return require_user(request, session)


def not_found(what: str) -> HTTPException:
    return HTTPException(status_code=404, detail=f"{what} not found")


def find_row(session: Session, model: type[Project] | type[Issue], row_id: int):
    """A project or issue by row id, or 404."""
    row = session.get(model, row_id) if 0 < row_id <= MAX_INT32 else None
    if row is None:
        raise not_found(model.__name__)
    return row


def linear_issue(session: Session, issue_id: int) -> Issue:
    issue = find_row(session, Issue, issue_id)
    if issue.team_id is None:
        raise not_found("Issue")
    return issue


def linear_project(session: Session, project_id: int) -> Project:
    project = find_row(session, Project, project_id)
    if project.team_id is None:
        raise not_found("Project")
    return project


def team_by_key(session: Session, key: str) -> Team:
    try:
        return TeamService(session).get_team_by_key(key)
    except DomainError:
        raise not_found("Team") from None
