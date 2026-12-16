"""Input normalisation shared by services before values reach the database.

PostgreSQL rejects what SQLite accepts (over-long VARCHAR values, NUL bytes in text), so services
normalise these inputs here rather than relying on the SQLite test gate.
"""

from __future__ import annotations

from uuid import UUID

from issue_tracker.services.tracker import DomainError

MAX_ACTOR = 120  # IssueEvent.actor and Comment.author_name are VARCHAR(120)


def reject_nul(value: object, field: str) -> None:
    """PostgreSQL text columns refuse NUL bytes with a driver DataError; refuse them as a DomainError."""
    if isinstance(value, str) and "\x00" in value:
        raise DomainError(f"{field} must not contain NUL bytes")


def cap_actor(name: str | None) -> str | None:
    """Strip and cap an actor or author name to the column width; blank becomes None.

    NUL bytes are refused as a DomainError, because PostgreSQL would raise a driver DataError.
    """
    reject_nul(name, "Actor")
    cleaned = (name or "").strip()[:MAX_ACTOR].strip()
    return cleaned or None


def canonical_uuid(value: str | None) -> str | None:
    """Return the canonical str(uuid4()) form of a public uuid, or None if it does not parse.

    Refusing garbage here keeps NUL bytes and over-long strings away from the driver, which would
    otherwise raise a DataError on PostgreSQL. Surrounding whitespace and uppercase are accepted.
    """
    try:
        return str(UUID((value or "").strip()))
    except (ValueError, TypeError, AttributeError):
        return None
