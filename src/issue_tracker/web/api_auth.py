"""HTTP API-key authentication for the Linear-compatible API (ADR 0204 §5 and §7, issue 0187).

Usage, for a route such as POST /graphql (issue 0197):

    @app.post("/graphql")
    def graphql(context: ApiContext = Depends(require_api_key), ...): ...

Only the Authorization header authenticates, raw or as "Bearer <key>". Session cookies never do.
The team comes from the key, never from request arguments, and writes record
ApiContext.actor ("api-key:<key name>", capped to the IssueEvent.actor width).

A missing, unknown or revoked key raises ApiAuthenticationError, which the handler installed by
install_api_auth() renders as HTTP 401 with a GraphQL-style error body. Neither the header nor
the key is ever logged.

optional_api_context() is the non-raising variant for routes that also serve web sessions
(GET /assets/...): it returns None instead of raising, and fails closed on any error.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from issue_tracker.config import get_settings
from issue_tracker.db import get_session
from issue_tracker.services.api_keys import ApiKeyService
from issue_tracker.services.validation import cap_actor

LOGGER = logging.getLogger("issue_tracker.web")

AUTHENTICATION_ERROR_BODY = {
    "errors": [{"message": "Authentication required", "extensions": {"code": "AUTHENTICATION_ERROR"}}]
}


@dataclass(frozen=True)
class ApiContext:
    """Who is calling: always derived from the authenticated key."""

    key_uuid: str
    key_name: str
    team_id: int
    actor: str


class ApiAuthenticationError(Exception):
    """Raised by require_api_key; rendered as 401 by install_api_auth()."""


def _context_for(request: Request, session: Session) -> ApiContext | None:
    # Only the Authorization header is read. request.session (the cookie) is deliberately ignored.
    key = ApiKeyService(session, get_settings().app_secret_key).authenticate(request.headers.get("authorization"))
    if key is None:
        return None
    return ApiContext(
        key_uuid=key.uuid,
        key_name=key.name,
        team_id=key.team_id,
        actor=cap_actor(f"api-key:{key.name}") or "api-key",
    )


def require_api_key(request: Request, session: Session = Depends(get_session)) -> ApiContext:
    context = _context_for(request, session)
    if context is None:
        raise ApiAuthenticationError()
    return context


def optional_api_context(request: Request, session: Session) -> ApiContext | None:
    """The API context for a valid key on this request, or None. Never raises; fails closed.

    No Authorization header means None without touching the database, so web-session requests
    are unaffected. Any error (a NUL byte in the header, a database failure) is also None.
    """
    if not request.headers.get("authorization"):
        return None
    try:
        return _context_for(request, session)
    except Exception as exc:  # noqa: BLE001 - fail closed; never log the header
        LOGGER.warning("API key check failed: %s", type(exc).__name__)
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return None


async def _authentication_error(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(AUTHENTICATION_ERROR_BODY, status_code=401, headers={"WWW-Authenticate": "Bearer"})


def install_api_auth(app: FastAPI) -> None:
    """Register the 401 handler. create_app() calls this; POST /graphql depends on require_api_key."""
    app.add_exception_handler(ApiAuthenticationError, _authentication_error)
