"""Issue list, board and issue page for Linear-mode projects (issue 0188).

The list, board and page are reached through the existing /projects/{id} and /issues/{id} URLs
(web/app.py branches on the project mode and calls the functions here).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.status import HTTP_303_SEE_OTHER

from issue_tracker.db import get_session
from issue_tracker.domain.models import Issue, Project
from issue_tracker.services.comments import CommentService
from issue_tracker.services.issue_list import IssueListFilter, board_columns, list_issues
from issue_tracker.services.issue_page import (
    IssueEdit,
    StaleIssue,
    add_relation,
    all_comments,
    apply_edit,
    current_edit,
    history,
    relation_rows,
    remove_relation,
    sub_issues,
)
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.milestones import MilestoneService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.teams import TeamService
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.uploads import INLINE_CONTENT_TYPES, AttachmentService, asset_url
from issue_tracker.web.markdown import asset_source
from issue_tracker.web.owner_common import linear_issue, linear_project, not_found, owner, templates

router = APIRouter(default_response_class=HTMLResponse)


def list_response(request: Request, session: Session, project: Project):
    params = request.query_params
    error = None
    filters = IssueListFilter()
    listing = None
    try:
        filters = IssueListFilter(**{key: params.get(key, "") for key in ("state", "label", "priority", "milestone")})
        listing = list_issues(session, project, filters, params.get("after") or None)
    except DomainError as exc:
        error = str(exc)
    path = f"/projects/{project.id}/issues"
    context = {
        "project": project,
        "team": project.team,
        "listing": listing,
        "filters": filters,
        "states": TeamService(session).list_states(project.team_id),
        "labels": LabelService(session).list(project.team_id),
        "milestones": MilestoneService(session).list(project.id),
        "path": path,
        "next_url": filters.url(path, listing.next_cursor) if listing and listing.next_cursor else None,
        "first_url": filters.url(path) if params.get("after") else None,
        "error": error,
    }
    return templates.TemplateResponse(request, "linear_list.html", context, status_code=400 if error else 200)


def board_response(
    request: Request, session: Session, project: Project, error: str | None = None, status_code: int = 200
):
    columns = board_columns(session, project)
    context = {
        "project": project,
        "team": project.team,
        "columns": columns,
        "list_url": lambda state: IssueListFilter(state=state).url(f"/projects/{project.id}/issues"),
        "error": error,
    }
    return templates.TemplateResponse(request, "linear_board.html", context, status_code=status_code)


def issue_response(
    request: Request,
    session: Session,
    issue: Issue,
    error: str | None = None,
    status_code: int = 200,
    form: IssueEdit | None = None,
):
    attachments = []
    for attachment in AttachmentService(session).list(issue.id):
        upload = attachment.upload
        if upload is not None:
            # Relative, so the session cookie goes with it whatever host the owner browses to.
            url = asset_url(upload, "")
            is_image = upload.content_type in INLINE_CONTENT_TYPES and asset_source(url) is not None
        else:
            url = attachment.url if (attachment.url or "").lower().startswith(("http://", "https://")) else None
            is_image = False
        attachments.append({"title": attachment.title, "url": url, "is_image": is_image})
    context = {
        "issue": issue,
        "project": issue.project,
        "team": issue.team,
        "attachments": attachments,
        "relations": relation_rows(session, issue),
        "children": sub_issues(session, issue),
        "comments": all_comments(session, issue),
        "labels": LabelService(session).list(issue.team_id),
        "issue_labels": LabelService(session).issue_labels(issue),
        "milestones": MilestoneService(session).list(issue.project_id),
        "states": TeamService(session).list_states(issue.team_id),
        "events": history(session, issue),
        "form": form or current_edit(issue),
        "edit_open": form is not None,
        "error": error,
    }
    return templates.TemplateResponse(request, "linear_issue.html", context, status_code=status_code)


def _refused(request: Request, session: Session, issue_id: int, error: DomainError, **kwargs):
    session.rollback()
    status_code = 409 if isinstance(error, StaleIssue) else 400
    issue = linear_issue(session, issue_id)
    return issue_response(request, session, issue, error=str(error), status_code=status_code, **kwargs)


def _back_to_issue(issue_id: int) -> RedirectResponse:
    return RedirectResponse(f"/issues/{issue_id}", status_code=HTTP_303_SEE_OTHER)


@router.get("/projects/{project_id}/issues")
def issue_list(request: Request, project_id: int, user: str = Depends(owner), session: Session = Depends(get_session)):
    return list_response(request, session, linear_project(session, project_id))


@router.post("/linear/issues/{issue_id}/edit")
def edit(
    request: Request,
    issue_id: int,
    version: str = Form(""),
    title: str = Form(""),
    description: str = Form(""),
    state: str = Form(""),
    priority: str = Form(""),
    labels: list[str] = Form(default=[]),
    milestone: str = Form(""),
    parent: str = Form(""),
    user: str = Depends(owner),
    session: Session = Depends(get_session),
):
    linear_issue(session, issue_id)
    form = IssueEdit(version, title, description, state, priority, tuple(labels), milestone, parent)
    try:
        apply_edit(session, issue_id, form, actor=user)
    except DomainError as exc:
        return _refused(request, session, issue_id, exc, form=form)
    return _back_to_issue(issue_id)


@router.post("/linear/issues/{issue_id}/state")
def move(
    request: Request,
    issue_id: int,
    state: str = Form(""),
    origin: str = Form("", alias="from"),
    user: str = Depends(owner),
    session: Session = Depends(get_session),
):
    """Move a board card (or change the state from the issue page)."""
    issue = linear_issue(session, issue_id)
    project = issue.project
    try:
        new_state = TeamService(session).get_state_by_uuid(state, team_id=issue.team_id)
        LinearIssueService(session).update(issue.id, state_id=new_state.id, actor=user)
    except DomainError as exc:
        if origin != "board":
            return _refused(request, session, issue_id, exc)
        session.rollback()
        message = f"{issue.team.key}-{issue.number}: {exc}"
        return board_response(request, session, project, error=message, status_code=400)
    if origin == "board":
        return RedirectResponse(f"/projects/{project.id}/board", status_code=HTTP_303_SEE_OTHER)
    return _back_to_issue(issue_id)


@router.post("/linear/issues/{issue_id}/comments")
def comment(
    request: Request,
    issue_id: int,
    body: str = Form(""),
    user: str = Depends(owner),
    session: Session = Depends(get_session),
):
    linear_issue(session, issue_id)
    try:
        CommentService(session).create(issue_id, body.replace("\r\n", "\n"), "user", user)
    except DomainError as exc:
        return _refused(request, session, issue_id, exc)
    return _back_to_issue(issue_id)


@router.post("/linear/issues/{issue_id}/relations")
def relate(
    request: Request,
    issue_id: int,
    type: str = Form(""),  # noqa: A002
    other: str = Form(""),
    user: str = Depends(owner),
    session: Session = Depends(get_session),
):
    issue = linear_issue(session, issue_id)
    try:
        add_relation(session, issue, type, other, actor=user)
    except DomainError as exc:
        return _refused(request, session, issue_id, exc)
    return _back_to_issue(issue_id)


@router.post("/linear/issues/{issue_id}/relations/{relation_uuid}/delete")
def unrelate(
    request: Request,
    issue_id: int,
    relation_uuid: str,
    user: str = Depends(owner),
    session: Session = Depends(get_session),
):
    issue = linear_issue(session, issue_id)
    try:
        relation = RelationService(session).get(relation_uuid, team_id=issue.team_id)
    except DomainError:
        raise not_found("Relation") from None
    if issue.id not in (relation.issue_id, relation.related_issue_id):
        raise not_found("Relation")
    try:
        remove_relation(session, issue, relation_uuid, actor=user)
    except DomainError as exc:  # for example: the issue is in a duplicate state
        return _refused(request, session, issue_id, exc)
    return _back_to_issue(issue_id)
