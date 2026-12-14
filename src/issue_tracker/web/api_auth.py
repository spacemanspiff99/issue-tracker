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
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from issue_tracker.config import get_settings
from issue_tracker.db import get_session
from issue_tracker.services.api_keys import ApiKeyService
from issue_tracker.services.validation import cap_actor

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


def require_api_key(request: Request, session: Session = Depends(get_session)) -> ApiContext:
    # Only the Authorization header is read. request.session (the cookie) is deliberately ignored.
    key = ApiKeyService(session, get_settings().app_secret_key).authenticate(request.headers.get("authorization"))
    if key is None:
        raise ApiAuthenticationError()
    return ApiContext(
        key_uuid=key.uuid,
        key_name=key.name,
        team_id=key.team_id,
        actor=cap_actor(f"api-key:{key.name}") or "api-key",
    )


async def _authentication_error(_request: Request, _exc: Exception) -> JSONResponse:
    return JSONResponse(AUTHENTICATION_ERROR_BODY, status_code=401, headers={"WWW-Authenticate": "Bearer"})


def install_api_auth(app: FastAPI) -> None:
    """Register the 401 handler. create_app() calls this; no API route is mounted yet (0197)."""
    app.add_exception_handler(ApiAuthenticationError, _authentication_error)
