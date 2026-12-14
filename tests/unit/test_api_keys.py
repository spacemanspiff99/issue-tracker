"""Team-scoped API keys (ADR 0204, issue 0187; IT-5)."""

from __future__ import annotations

import hashlib
import logging

import pytest

from issue_tracker.config import DEFAULT_SECRET_KEY, secret_is_default
from issue_tracker.domain.models import ApiKey, Team
from issue_tracker.services.api_keys import ApiKeyService, parse_authorization
from issue_tracker.services.recovery_bundle import RecoveryBundleService
from issue_tracker.services.teams import WEA_STATES, TeamService
from issue_tracker.services.tracker import DomainError

SECRET = "a-random-test-secret-0123456789abcdef"


@pytest.fixture
def team(session):
    return TeamService(session).create_team("WEA", "Weather", WEA_STATES, "Pending", next_number=9001)


def test_create_returns_plaintext_once_and_stores_only_the_digest(session, team):
    created = ApiKeyService(session, SECRET).create(team.id, "relay67")

    assert created.plaintext.startswith("it_") and len(created.plaintext) > 40
    stored = session.get(ApiKey, created.key.id)
    assert stored.key_hash == hashlib.sha256(created.plaintext.encode()).hexdigest()
    assert stored.prefix == created.plaintext[:8]
    assert created.plaintext not in {str(v) for v in vars(stored).values()}
    assert stored.last_used_at is None and stored.revoked_at is None


@pytest.mark.parametrize(
    "secret", [DEFAULT_SECRET_KEY, "local-dev-change-me", "replace-with-a-long-random-secret", "", None]
)
def test_keys_cannot_be_created_with_the_default_secret(session, team, secret):
    assert secret_is_default(secret)
    with pytest.raises(DomainError):
        ApiKeyService(session, secret).create(team.id, "relay67")
    assert session.query(ApiKey).count() == 0


def test_create_validation(session, team):
    service = ApiKeyService(session, SECRET)
    with pytest.raises(DomainError):
        service.create(team.id, " ")
    with pytest.raises(DomainError):
        service.create(999999, "x")


@pytest.mark.parametrize("header_fmt", ["{}", "Bearer {}", "bearer   {}", "  {}  "])
def test_authenticate_raw_or_bearer_and_records_last_use(session, team, header_fmt):
    service = ApiKeyService(session, SECRET)
    created = service.create(team.id, "weather-app")

    key = service.authenticate(header_fmt.format(created.plaintext))
    assert key is not None and key.id == created.key.id and key.team_id == team.id
    assert key.last_used_at is not None


@pytest.mark.parametrize("header", [None, "", "Bearer ", "it_api_wrong", "Basic abc"])
def test_authenticate_rejects_missing_or_unknown(session, team, header):
    ApiKeyService(session, SECRET).create(team.id, "weather-app")
    assert ApiKeyService(session, SECRET).authenticate(header) is None


def test_revoked_keys_stop_working_and_revoke_is_idempotent(session, team):
    service = ApiKeyService(session, SECRET)
    created = service.create(team.id, "matterhub")
    revoked = service.revoke(team.id, created.key.uuid)
    stamp = revoked.revoked_at

    assert service.authenticate(created.plaintext) is None
    assert service.revoke(team.id, created.key.uuid).revoked_at == stamp
    assert [k.name for k in service.list(team.id)] == ["matterhub"]
    with pytest.raises(DomainError):
        service.revoke(team.id, "missing")


def test_keys_are_unique_per_create(session, team):
    service = ApiKeyService(session, SECRET)
    first, second = service.create(team.id, "a"), service.create(team.id, "b")
    assert first.plaintext != second.plaintext and first.key.key_hash != second.key.key_hash


def test_parse_authorization():
    assert parse_authorization("Bearer abc") == "abc"
    assert parse_authorization("abc") == "abc"
    assert parse_authorization("   ") is None


def test_keys_never_reach_recovery_bundles_or_logs(session, team, tmp_path, caplog):
    project = TeamService(session).create_project(team.id, "weather-app")
    caplog.set_level(logging.DEBUG)
    created = ApiKeyService(session, SECRET).create(team.id, "relay67")
    ApiKeyService(session, SECRET).authenticate(created.plaintext)
    ApiKeyService(session, SECRET).authenticate("Bearer it_api_wrong")

    bundle = RecoveryBundleService(session).export_bundle(project.id, tmp_path / "bundle")
    blob = "".join(p.read_text(errors="ignore") for p in bundle.rglob("*") if p.is_file())
    assert created.plaintext not in blob and created.key.key_hash not in blob and "api_keys" not in blob
    assert created.plaintext not in caplog.text and created.key.key_hash not in caplog.text


def test_every_committed_placeholder_secret_counts_as_default():
    """The compose default is what an unconfigured deploy runs with, so it must be refused too."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    compose = (root / "deployment/docker-compose.local.yml").read_text()
    defaults = set(re.findall(r"APP_SECRET_KEY:\s*\$\{APP_SECRET_KEY:-([^}]+)\}", compose))
    example = re.findall(r"^APP_SECRET_KEY=(.+)$", (root / ".env.example").read_text(), re.M)
    assert defaults and example
    for value in defaults | set(example):
        assert secret_is_default(value), value
    assert not secret_is_default(SECRET)


def test_last_used_is_written_at_most_once_a_minute(session, team):
    from datetime import UTC, datetime, timedelta

    service = ApiKeyService(session, SECRET)
    created = service.create(team.id, "relay67")
    first = service.authenticate(created.plaintext).last_used_at
    assert service.authenticate(created.plaintext).last_used_at == first

    created.key.last_used_at = datetime.now(UTC) - timedelta(minutes=2)
    session.commit()
    service.authenticate(created.plaintext)
    session.refresh(created.key)
    stamp = created.key.last_used_at
    stamp = stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)
    assert datetime.now(UTC) - stamp < timedelta(seconds=30)


@pytest.mark.parametrize("secret,warns", [("local-dev-change-me", True), (SECRET, False)])
def test_startup_warns_when_secret_is_a_placeholder(monkeypatch, secret, warns):
    from issue_tracker.config import get_settings
    from issue_tracker.web import app as web_app

    seen: list[str] = []
    monkeypatch.setenv("APP_SECRET_KEY", secret)
    get_settings.cache_clear()
    try:
        monkeypatch.setattr(web_app.LOGGER, "warning", lambda msg, *a, **k: seen.append(msg))
        web_app.create_app()
    finally:
        get_settings.cache_clear()
    assert any("APP_SECRET_KEY" in m for m in seen) is warns


@pytest.mark.parametrize("value", ["\x00", "abc\x00def", "x" * 500, "not-a-uuid", "", None])
def test_revoke_refuses_garbage_uuids_as_domain_error(session, team, value):
    """PostgreSQL raises a driver DataError on NUL bytes; garbage must be a clean DomainError."""
    with pytest.raises(DomainError):
        ApiKeyService(session, SECRET).revoke(team.id, value)


def test_revoke_accepts_uppercase_or_padded_uuid(session, team):
    service = ApiKeyService(session, SECRET)
    created = service.create(team.id, "relay67")
    assert service.revoke(team.id, f"  {created.key.uuid.upper()} ").revoked_at is not None


@pytest.mark.parametrize("name", ["a\x00b", "\x00"])
def test_create_refuses_nul_bytes_in_name(session, team, name):
    with pytest.raises(DomainError):
        ApiKeyService(session, SECRET).create(team.id, name)
    assert session.query(ApiKey).count() == 0


def test_create_name_length_is_counted_in_characters(session, team):
    service = ApiKeyService(session, SECRET)
    assert len(service.create(team.id, "é" * 120).key.name) == 120
    with pytest.raises(DomainError):
        service.create(team.id, "é" * 121)


@pytest.mark.parametrize(
    "header", ["\x00", "Bearer \x00", "x" * 100_000, "\xff\xfe", "Bearer", "Bearer\tabc", "it_\x00" * 50]
)
def test_authenticate_garbage_headers_return_none(session, team, header):
    ApiKeyService(session, SECRET).create(team.id, "weather-app")
    assert ApiKeyService(session, SECRET).authenticate(header) is None


def test_revoke_is_scoped_to_the_team(session, team):
    """A key can only be revoked within its own team; another team's key is not found."""
    other = TeamService(session).create_team("OTH", "Other", [("Todo", "unstarted", "#000000")], "Todo")
    service = ApiKeyService(session, SECRET)
    theirs = service.create(other.id, "other-key")

    with pytest.raises(DomainError, match="not found"):
        service.revoke(team.id, theirs.key.uuid)
    session.refresh(theirs.key)
    assert theirs.key.revoked_at is None
    assert service.authenticate(theirs.plaintext) is not None
    assert service.revoke(other.id, theirs.key.uuid).revoked_at is not None


def test_authenticate_never_commits_the_callers_pending_work(session, team):
    """last_used_at is written on a side session, so the caller's pending objects stay uncommitted."""
    created = ApiKeyService(session, SECRET).create(team.id, "relay67")
    session.add(Team(key="PEND", name="Pending work"))

    key = ApiKeyService(session, SECRET).authenticate(created.plaintext)
    assert key is not None and key.last_used_at is not None
    assert key not in session.dirty
    session.rollback()

    assert session.query(Team).filter_by(key="PEND").count() == 0
    session.refresh(created.key)
    assert created.key.last_used_at is not None  # the side write itself was committed
