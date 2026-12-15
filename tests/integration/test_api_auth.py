"""HTTP API-key authentication (ADR 0204 §5 and §7, issue 0187; IT-5).

These tests add a test-only route to the real application that depends on require_api_key, so the
dependency is checked on its own; POST /graphql (issue 0197) uses the same dependency and is covered
by tests/integration/test_graphql_api.py.
"""

from __future__ import annotations

import logging

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from issue_tracker.db import get_session
from issue_tracker.services.api_keys import ApiKeyService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.validation import MAX_ACTOR
from issue_tracker.web.api_auth import AUTHENTICATION_ERROR_BODY, ApiContext, require_api_key
from issue_tracker.web.app import create_app

SECRET = "a-random-test-secret-0123456789abcdef"
ROUTE = "/_test/api-whoami"


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def api(engine):
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    app = create_app()

    def override_session():
        with maker() as session:
            yield session

    def whoami(team_id: int | None = None, context: ApiContext = Depends(require_api_key)) -> dict:
        # team_id in the query string is deliberately ignored: the team comes from the key.
        return {"team_id": context.team_id, "key_name": context.key_name, "actor": context.actor}

    app.add_api_route(ROUTE, whoami, methods=["GET", "POST"])
    app.dependency_overrides[get_session] = override_session
    with maker() as session:
        teams = TeamService(session)
        team = teams.create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)
        other = teams.create_team("OTH", "Other", [("Todo", "unstarted", "#000000")], "Todo")
        created = ApiKeyService(session, SECRET).create(team.id, "weather-app")
        team_id, other_id = team.id, other.id
    return TestClient(app), maker, team_id, other_id, created


@pytest.mark.parametrize("fmt", ["{}", "Bearer {}", "bearer {}"])
def test_raw_or_bearer_key_authenticates_with_the_keys_team(api, fmt):
    client, _, team_id, other_id, created = api
    response = client.get(f"{ROUTE}?team_id={other_id}", headers={"Authorization": fmt.format(created.plaintext)})

    assert response.status_code == 200
    assert response.json() == {"team_id": team_id, "key_name": "weather-app", "actor": "api-key:weather-app"}


@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": ""}, {"Authorization": "Bearer "}, {"Authorization": "it_wrong"}]
)
def test_missing_or_unknown_key_is_401_with_graphql_error_body(api, headers):
    client = api[0]
    response = client.post(ROUTE, headers=headers)

    assert response.status_code == 401
    assert response.json() == {
        "errors": [{"message": "Authentication required", "extensions": {"code": "AUTHENTICATION_ERROR"}}]
    }
    assert response.json() == AUTHENTICATION_ERROR_BODY


def test_revoked_key_is_401(api):
    client, maker, team_id, _, created = api
    with maker() as session:
        ApiKeyService(session, SECRET).revoke(team_id, created.key.uuid)

    response = client.get(ROUTE, headers={"Authorization": f"Bearer {created.plaintext}"})
    assert response.status_code == 401 and response.json() == AUTHENTICATION_ERROR_BODY


def test_session_cookie_does_not_authenticate_the_api(api):
    client = api[0]
    setup = client.post("/setup", data={"username": "admin", "password": "secret"}, follow_redirects=False)
    assert setup.status_code == 303 and "session=" in setup.headers["set-cookie"]
    assert client.get("/", follow_redirects=False).status_code == 200  # the cookie works for the web UI

    response = client.get(ROUTE)
    assert response.status_code == 401 and response.json() == AUTHENTICATION_ERROR_BODY


def test_actor_is_capped_to_the_event_column_width(api):
    client, maker, team_id, _, _ = api
    with maker() as session:
        long_key = ApiKeyService(session, SECRET).create(team_id, "n" * 120)

    actor = client.get(ROUTE, headers={"Authorization": long_key.plaintext}).json()["actor"]
    assert len(actor) == MAX_ACTOR and actor.startswith("api-key:nnn")


def test_key_never_appears_in_logs_after_success_and_failure(api, capsys):
    client, _, _, _, created = api
    handler = _ListHandler()
    root = logging.getLogger()
    root.addHandler(handler)
    old_level = root.level
    root.setLevel(logging.DEBUG)
    wrong = created.plaintext[:-4] + "XXXX"
    try:
        ok = client.post(ROUTE, headers={"Authorization": f"Bearer {created.plaintext}"}, json={"q": "x"})
        bad = client.post(ROUTE, headers={"Authorization": f"Bearer {wrong}"}, json={"q": "x"})
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)
    assert ok.status_code == 200 and bad.status_code == 401

    request_logs = [r for r in handler.records if getattr(r, "event", None) == "http_request"]
    assert len(request_logs) == 2, "the request log must have recorded both requests"
    dumped = "\n".join(f"{r.getMessage()} {r.__dict__!r}" for r in handler.records)
    dumped += capsys.readouterr().err
    for secret in (created.plaintext, wrong, created.key.key_hash, created.plaintext[8:]):
        assert secret not in dumped
