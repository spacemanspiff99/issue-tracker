"""Connection paging shared by the Linear-compatible API (ADR 0204 §4, issue 0197).

Every connection is newest first by its sort field, then by id. A cursor is an opaque url-safe
base64 encoding of ``(sort value, id)``. Cursors are validated here, so garbage, NUL bytes,
over-long strings and out-of-range ids become a DomainError instead of reaching the driver.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from issue_tracker.services.tracker import DomainError
from issue_tracker.services.validation import MAX_INT32

DEFAULT_FIRST = 50
MAX_FIRST = 250
MAX_CURSOR = 512

SortValue = datetime | float | int | str


def page_size(first: int | None) -> int:
    """first defaults to 50 and is capped at 250; a negative value is an error."""
    if first is None:
        return DEFAULT_FIRST
    if isinstance(first, bool) or not isinstance(first, int) or first < 0:
        raise DomainError("first must be zero or a positive integer")
    return min(first, MAX_FIRST)


def as_utc(value: datetime | None) -> datetime | None:
    """Aware UTC datetime. SQLite returns naive values, which are UTC in this app."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def encode_cursor(value: SortValue, row_id: int) -> str:
    if isinstance(value, datetime):
        payload: list[object] = ["t", as_utc(value).isoformat(timespec="microseconds"), row_id]
    elif isinstance(value, int | float) and not isinstance(value, bool):
        payload = ["n", value, row_id]
    else:
        payload = ["s", str(value), row_id]
    raw = json.dumps(payload, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[SortValue, int]:
    """(sort value, id) from a cursor; anything malformed is a DomainError."""
    invalid = DomainError("Cursor is not valid")
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR or not cursor.isascii():
        raise invalid
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        decoded = json.loads(raw.decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError, RecursionError):
        raise invalid from None
    if not isinstance(decoded, list) or len(decoded) != 3:
        raise invalid
    kind, value, row_id = decoded
    if isinstance(row_id, bool) or not isinstance(row_id, int) or not 0 < row_id <= MAX_INT32:
        raise invalid
    if kind == "t" and isinstance(value, str):
        try:
            # Converting to UTC can leave datetime's range (year 1 or 9999 with an offset).
            return as_utc(datetime.fromisoformat(value)), row_id
        except (ValueError, OverflowError):
            raise invalid from None
    if kind == "n" and isinstance(value, int | float) and not isinstance(value, bool):
        if value != value or value in (float("inf"), float("-inf")):
            raise invalid
        return value, row_id
    if kind == "s" and isinstance(value, str) and "\x00" not in value:
        return value, row_id
    raise invalid


@dataclass(frozen=True)
class Page[T]:
    items: list[T]
    cursors: list[str]
    has_next: bool
    has_previous: bool


def paginate[T](
    items: Sequence[T],
    key: Callable[[T], tuple[SortValue, int]],
    first: int | None,
    after: str | None,
    *,
    presorted: bool = False,
) -> Page[T]:
    """Page an in-memory list newest first by key (or in the given order, when presorted).

    The cursor row is located by id; if it has gone, the sort value decides where to resume.
    """
    size = page_size(first)
    ordered = list(items) if presorted else sorted(items, key=lambda item: _sortable(key(item)), reverse=True)
    start = 0
    if after:
        value, row_id = decode_cursor(after)
        ids = [key(item)[1] for item in ordered]
        if row_id in ids:
            start = ids.index(row_id) + 1
        elif presorted:
            raise DomainError("Cursor is not valid")
        else:
            anchor = _sortable((value, row_id))
            start = next((i for i, item in enumerate(ordered) if _sortable(key(item)) < anchor), len(ordered))
    window = ordered[start : start + size]
    cursors = [encode_cursor(*key(item)) for item in window]
    return Page(window, cursors, start + size < len(ordered), start > 0)


def _sortable(pair: tuple[SortValue, int]) -> tuple[object, int]:
    value, row_id = pair
    if isinstance(value, datetime):
        return (as_utc(value).timestamp(), row_id)
    return (value, row_id)
