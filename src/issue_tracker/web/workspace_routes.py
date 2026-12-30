"""Workspace setup, API keys, labels and initiatives (issue 0188)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session
from starlette.status import HTTP_303_SEE_OTHER

from issue_tracker.config import get_settings, secret_is_default
from issue_tracker.db import get_session
from issue_tracker.services.api_keys import ApiKeyService
from issue_tracker.services.initiatives import InitiativeService
from issue_tracker.services.label_admin import update_label
from issue_tracker.services.labels import LabelService
from issue_tracker.services.owner_setup import PROJECT_NAMES, TEAM_KEY, setup_linear_workspace
from issue_tracker.services.teams import TeamService
from issue_tracker.services.tracker import DomainError
from issue_tracker.web.owner_common import not_found, owner, team_by_key, templates

router = APIRouter(default_response_class=HTMLResponse)


def _workspace(request: Request, session: Session, conflicts=(), error: str | None = None, status_code: int = 200):
    service = TeamService(session)
    teams = [(team, service.list_projects(team.id)) for team in service.list_teams()]
    context = {"teams": teams, "conflicts": conflicts, "error": error, "team_key": TEAM_KEY, "names": PROJECT_NAMES}
    return templates.TemplateResponse(request, "workspace.html", context, status_code=status_code)


@router.get("/linear")
def workspace(request: Request, user: str = Depends(owner), session: Session = Depends(get_session)):
    return _workspace(request, session)


@router.post("/linear/setup")
def setup(request: Request, user: str = Depends(owner), session: Session = Depends(get_session)):
    try:
        result = setup_linear_workspace(session)
    except DomainError as exc:
        return _workspace(request, session, error=str(exc), status_code=400)
    if result.conflicts:
        return _workspace(request, session, conflicts=result.conflicts)
    return RedirectResponse("/linear", status_code=HTTP_303_SEE_OTHER)


def _api_keys(
    request: Request,
    session: Session,
    team_key: str,
    created=None,
    error: str | None = None,
    status_code: int = 200,
):
    team = team_by_key(session, team_key)
    secret = get_settings().app_secret_key
    context = {
        "team": team,
        "keys": ApiKeyService(session, secret).list(team.id),
        "created": created,
        "secret_is_default": secret_is_default(secret),
        "error": error,
    }
    # The page that shows a new key must not be cached, and no other view of it ever has the key.
    return templates.TemplateResponse(
        request, "api_keys.html", context, status_code=status_code, headers={"Cache-Control": "no-store"}
    )


@router.get("/teams/{team_key}/api-keys")
def api_keys(request: Request, team_key: str, user: str = Depends(owner), session: Session = Depends(get_session)):
    return _api_keys(request, session, team_key)


@router.post("/teams/{team_key}/api-keys")
def create_api_key(
    request: Request,
    team_key: str,
    name: str = Form(""),
    user: str = Depends(owner),
    session: Session = Depends(get_session),
):
    """Renders the key directly: a redirect would have to carry it in a URL or a cookie."""
    team = team_by_key(session, team_key)
    try:
        created = ApiKeyService(session, get_settings().app_secret_key).create(team.id, name)
    except DomainError as exc:
        return _api_keys(request, session, team_key, error=str(exc), status_code=400)
    return _api_keys(request, session, team_key, created=created)


@router.post("/teams/{team_key}/api-keys/{key_uuid}/revoke")
def revoke_api_key(
    team_key: str, key_uuid: str, user: str = Depends(owner), session: Session = Depends(get_session)
):
    team = team_by_key(session, team_key)
    try:
        ApiKeyService(session, get_settings().app_secret_key).revoke(team.id, key_uuid)
    except DomainError:
        raise not_found("API key") from None
    return RedirectResponse(f"/teams/{team.key}/api-keys", status_code=HTTP_303_SEE_OTHER)


def _labels(request: Request, session: Session, team_key: str, error: str | None = None, status_code: int = 200):
    team = team_by_key(session, team_key)
    context = {"team": team, "labels": LabelService(session).list(team.id), "error": error}
    return templates.TemplateResponse(request, "labels.html", context, status_code=status_code)


@router.get("/teams/{team_key}/labels")
def labels(request: Request, team_key: str, user: str = Depends(owner), session: Session = Depends(get_session)):
    return _labels(request, session, team_key)


@router.post("/teams/{team_key}/labels")
def create_label(
    request: Request,
    team_key: str,
    name: str = Form(""),
    color: str = Form("#95a2b3"),
    description: str = Form(""),
    user: str = Depends(owner),
    session: Session = Depends(get_session),
):
    team = team_by_key(session, team_key)
    try:
        LabelService(session).create(team.id, name, color, description.strip() or None)
    except DomainError as exc:
        return _labels(request, session, team_key, error=str(exc), status_code=400)
    return RedirectResponse(f"/teams/{team.key}/labels", status_code=HTTP_303_SEE_OTHER)


@router.post("/teams/{team_key}/labels/{label_uuid}")
def edit_label(
    request: Request,
    team_key: str,
    label_uuid: str,
    name: str = Form(""),
    color: str = Form("#95a2b3"),
    description: str = Form(""),
    user: str = Depends(owner),
    session: Session = Depends(get_session),
):
    team = team_by_key(session, team_key)
    try:
        LabelService(session).get_by_uuid(label_uuid, team_id=team.id)
    except DomainError:
        raise not_found("Label") from None
    try:
        update_label(session, team.id, label_uuid, name=name, color=color, description=description)
    except DomainError as exc:
        return _labels(request, session, team_key, error=str(exc), status_code=400)
    return RedirectResponse(f"/teams/{team.key}/labels", status_code=HTTP_303_SEE_OTHER)


@router.get("/initiatives/{initiative_uuid}")
def initiative(
    request: Request, initiative_uuid: str, user: str = Depends(owner), session: Session = Depends(get_session)
):
    """The target of GraphQL's Initiative.url. Read-only."""
    try:
        row = InitiativeService(session).get(initiative_uuid)
    except DomainError:
        raise not_found("Initiative") from None
    return templates.TemplateResponse(request, "initiative.html", {"initiative": row})
