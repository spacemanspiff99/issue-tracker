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


MAX_INT32 = 2**31 - 1  # INTEGER columns; PostgreSQL raises NumericValueOutOfRange above this
MAX_ISSUE_TITLE = 240  # Issue.title is VARCHAR(240)
MAX_ISSUE_LABELS = 100  # labels per issue in one write; bounds the lookups a single mutation makes


def issue_title(value: object) -> str:
    """A stripped, non-empty issue title that fits the column, or DomainError."""
    reject_nul(value, "Issue title")
    title = str(value or "").strip() if value is None or isinstance(value, str) else ""
    if not title:
        raise DomainError("Issue title is required")
    if len(title) > MAX_ISSUE_TITLE:
        raise DomainError(f"Issue title must be {MAX_ISSUE_TITLE} characters or fewer")
    return title


def finite_float(value: object, field: str) -> float:
    """Parse a finite float (bool, NaN, infinity and non-numeric text are refused as DomainError)."""
    if isinstance(value, bool):
        raise DomainError(f"{field} must be a number")
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError) as exc:
        raise DomainError(f"{field} must be a number") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise DomainError(f"{field} must be a finite number")
    return number


def calendar_date(value: object, field: str):
    """A datetime.date from a date or a 'YYYY-MM-DD' string; None stays None; garbage is a DomainError."""
    from datetime import date, datetime

    if value is None or (isinstance(value, date) and not isinstance(value, datetime)):
        return value
    if isinstance(value, str) and len(value.strip()) == 10:
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            pass
    raise DomainError(f"{field} must be a date like 2026-12-31")
