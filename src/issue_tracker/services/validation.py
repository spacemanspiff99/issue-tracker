"""Input normalisation shared by services before values reach the database.

PostgreSQL rejects what SQLite accepts (over-long VARCHAR values, NUL bytes in text), so services
normalise these inputs here rather than relying on the SQLite test gate.
"""

from __future__ import annotations

from uuid import UUID

MAX_ACTOR = 120  # IssueEvent.actor and Comment.author_name are VARCHAR(120)


def cap_actor(name: str | None) -> str | None:
    """Strip and cap an actor or author name to the column width; blank becomes None."""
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
