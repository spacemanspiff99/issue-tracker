"""Shared fixtures for the Linear-compatible API tests (issues 0197 and 0202)."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from issue_tracker.config import get_settings
from issue_tracker.db import get_session
from issue_tracker.services.api_keys import ApiKeyService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.web.app import create_app

SECRET = "a-random-test-secret-0123456789abcdef"
BASE = "http://testserver"


class Gql:
    """POST /graphql with one API key. ok=True asserts HTTP 200 and no errors and returns data."""

    def __init__(self, client: TestClient, key: str):
        self.client = client
        self.key = key
        self.requests = 0

    def raw(self, query: str, variables: dict | None = None, headers: dict | None = None):
        self.requests += 1
        sent = {"Authorization": self.key} if headers is None else headers
        return self.client.post("/graphql", json={"query": query, "variables": variables or {}}, headers=sent)

    def __call__(self, query: str, variables: dict | None = None) -> dict:
        response = self.raw(query, variables)
        assert response.status_code == 200, response.text
        body = response.json()
        assert "errors" not in body, body
        return body["data"]

    def error(self, query: str, variables: dict | None = None, code: str | None = None) -> dict:
        """The response body of a request that must fail with errors[] (HTTP 200, never a 500)."""
        response = self.raw(query, variables)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body.get("errors"), body
        codes = [e.get("extensions", {}).get("code") for e in body["errors"]]
        assert "INTERNAL_SERVER_ERROR" not in codes, body
        if code is not None:
            assert code in codes, body
        return body


@dataclass
class ApiEnv:
    client: TestClient
    maker: sessionmaker
    wea: int
    oth: int
    key_a: str
    key_b: str
    gql: Gql  # team WEA's key
    gql_b: Gql  # team OTH's key
    upload_dir: object


@pytest.fixture
def api_env(engine, tmp_path, monkeypatch) -> ApiEnv:
    """An app on the test database with two teams (WEA from 9001, OTH) and one key for each."""
    upload_dir = tmp_path / "uploads"
    monkeypatch.setenv("APP_SECRET_KEY", SECRET)
    monkeypatch.setenv("UPLOAD_DIR", str(upload_dir))
    monkeypatch.setenv("APP_BASE_URL", BASE)
    get_settings.cache_clear()
    maker = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    app = create_app()

    def override_session():
        with maker() as session:
            yield session

    app.dependency_overrides[get_session] = override_session
    client = TestClient(app)
    with maker() as session:
        teams = TeamService(session)
        wea = teams.create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)
        oth = teams.create_team(
            "OTH", "Other", [("Todo", "unstarted", "#000000"), ("Done", "completed", "#000000")], "Todo"
        )
        teams.create_project(wea.id, "weather-app")
        teams.create_project(wea.id, "Relay67")
        teams.create_project(oth.id, "other")
        key_a = ApiKeyService(session, SECRET).create(wea.id, "weather-app").plaintext
        key_b = ApiKeyService(session, SECRET).create(oth.id, "other-team").plaintext
        wea_id, oth_id = wea.id, oth.id
    yield ApiEnv(client, maker, wea_id, oth_id, key_a, key_b, Gql(client, key_a), Gql(client, key_b), upload_dir)
    get_settings.cache_clear()
