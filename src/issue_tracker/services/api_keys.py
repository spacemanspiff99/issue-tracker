"""Team-scoped API keys (ADR 0204, issue 0187; IT-5).

The plaintext key is returned exactly once, by create(). Only its SHA-256 hex digest is stored.
Keys are accepted raw or as "Bearer <key>". Keys cannot be created while APP_SECRET_KEY is the
committed default, because the deployment is not yet hardened (ADR 0204 §7).

A key belongs to one team. Callers take the team from the authenticated key, never from request
arguments, and revoke() only finds keys within the given team.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from issue_tracker.config import secret_is_default
from issue_tracker.domain.models import ApiKey, Team
from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import canonical_uuid

KEY_PREFIX = "it_"
# last_used_at is written at most once per minute per key (ADR 0204 §7), not on every request.
LAST_USED_RESOLUTION = timedelta(minutes=1)


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def parse_authorization(header: str | None) -> str | None:
    """Return the key from an Authorization header value (raw or Bearer), or None."""
    value = (header or "").strip()
    if value[:7].lower() == "bearer ":
        value = value[7:].strip()
    return value or None


@dataclass(frozen=True)
class CreatedKey:
    key: ApiKey
    plaintext: str


class ApiKeyService:
    def __init__(self, session: Session, app_secret_key: str | None):
        self.session = session
        self.app_secret_key = app_secret_key

    def create(self, team_id: int, name: str) -> CreatedKey:
        if secret_is_default(self.app_secret_key):
            raise DomainError("Set a random APP_SECRET_KEY before creating API keys")
        if self.session.get(Team, team_id) is None:
            raise DomainError("Team was not found")
        name = (name or "").strip()
        if not name:
            raise DomainError("API key name is required")
        if "\x00" in name:  # PostgreSQL would raise a driver DataError
            raise DomainError("API key name must not contain NUL bytes")
        if len(name) > 120:
            raise DomainError("API key name must be 120 characters or fewer")
        plaintext = KEY_PREFIX + secrets.token_urlsafe(32)
        key = ApiKey(name=name, team_id=team_id, prefix=plaintext[:8], key_hash=hash_key(plaintext))
        self.session.add(key)
        self.session.commit()
        return CreatedKey(key, plaintext)

    def authenticate(self, authorization: str | None) -> ApiKey | None:
        """The active key for this header, or None. Records last_used_at on success.

        This never commits (or flushes) the caller's session: last_used_at is written through a
        separate short-lived session on the same engine, so work the caller has pending is neither
        committed nor rolled back here.

        Caveat: the isolation relies on the engine handing the side session its own connection, as
        PostgreSQL (and any pooled engine) does. Under in-memory SQLite with StaticPool, both sessions
        share one DBAPI connection, so the side commit also commits anything the caller has already
        flushed (unflushed pending objects are still safe). Production runs on PostgreSQL.
        """
        plaintext = parse_authorization(authorization)
        if plaintext is None:
            return None
        key = self.session.scalar(select(ApiKey).where(ApiKey.key_hash == hash_key(plaintext)))
        if key is None or key.revoked_at is not None:
            return None
        now = datetime.now(UTC)
        last = key.last_used_at
        if last is not None and last.tzinfo is None:  # SQLite returns naive UTC values
            last = last.replace(tzinfo=UTC)
        if last is None or now - last >= LAST_USED_RESOLUTION:
            with Session(bind=self.session.get_bind()) as side:
                side.execute(update(ApiKey).where(ApiKey.id == key.id).values(last_used_at=now))
                side.commit()
            set_committed_value(key, "last_used_at", now)  # not dirty in the caller's session
        return key

    def list(self, team_id: int) -> list[ApiKey]:
        return list(self.session.scalars(select(ApiKey).where(ApiKey.team_id == team_id).order_by(ApiKey.id)))

    def revoke(self, team_id: int, key_uuid: str) -> ApiKey:
        """Revoke a key of this team. A key of another team is reported as not found."""
        key_uuid = canonical_uuid(key_uuid)  # garbage (e.g. NUL bytes) never reaches the driver
        key = None
        if key_uuid is not None:
            key = self.session.scalar(select(ApiKey).where(ApiKey.uuid == key_uuid, ApiKey.team_id == team_id))
        if key is None:
            raise DomainError("API key was not found")
        if key.revoked_at is None:
            key.revoked_at = datetime.now(UTC)
            self.session.commit()
        return key
