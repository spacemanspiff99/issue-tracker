"""Scalars, cursors and paging used by /graphql (ADR 0204 §4, issue 0197)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from graphql import GraphQLError, GraphQLFloat

from issue_tracker.graphql.scalars import (
    parse_date,
    parse_datetime_or_duration,
    serialize_date,
    serialize_datetime,
    serialize_float,
)
from issue_tracker.graphql.schema import get_schema
from issue_tracker.services.pagination import decode_cursor, encode_cursor, page_size, paginate
from issue_tracker.services.tracker import DomainError

NOW = datetime(2026, 12, 8, 6, 21, 55, 123456, tzinfo=UTC)


def test_whole_floats_serialize_as_ints_without_touching_the_shared_float():
    assert serialize_float(3.0) == 3 and type(serialize_float(3.0)) is int
    assert serialize_float(9001) == 9001 and type(serialize_float(9001)) is int
    assert serialize_float(2.5) == 2.5 and serialize_float(-0.0) == 0
    assert type(serialize_float(2.0**60)) is float  # beyond 2**53 an int would claim false precision
    assert GraphQLFloat.serialize(3.0) == 3.0 and type(GraphQLFloat.serialize(3.0)) is float
    assert get_schema().type_map["Float"] is not GraphQLFloat
    with pytest.raises(GraphQLError):
        serialize_float(float("nan"))


def test_datetime_is_utc_with_milliseconds_and_z():
    assert serialize_datetime(NOW) == "2026-12-08T06:21:55.123Z"
    assert serialize_datetime(NOW.replace(tzinfo=None)) == "2026-12-08T06:21:55.123Z"  # SQLite: naive UTC
    plus_two = NOW.astimezone(timezone(timedelta(hours=2)))
    assert serialize_datetime(plus_two) == "2026-12-08T06:21:55.123Z"
    assert serialize_datetime(NOW.replace(microsecond=0)) == "2026-12-08T06:21:55.000Z"


def test_timeless_date():
    assert serialize_date(date(2027, 1, 31)) == "2027-01-31"
    assert parse_date("2027-01-31") == date(2027, 1, 31)
    for bad in ("2027-02-30", "2027-1-31", "", None, 20270131):
        with pytest.raises(GraphQLError):
            parse_date(bad)


@pytest.mark.parametrize(
    "value, expected",
    [
        ("-P7D", NOW - timedelta(days=7)),
        ("-p7d", NOW - timedelta(days=7)),
        ("P2W", NOW + timedelta(weeks=2)),
        ("-PT12H", NOW - timedelta(hours=12)),
        ("-P1DT1H30M5S", NOW - timedelta(days=1, hours=1, minutes=30, seconds=5)),
        ("-P1Y", NOW - timedelta(days=365)),
        ("-P1M", NOW - timedelta(days=30)),
        ("2026-12-01", datetime(2026, 12, 1, tzinfo=UTC)),
        ("2026-12-01T10:00:00Z", datetime(2026, 12, 1, 10, tzinfo=UTC)),
        ("2026-12-01T12:00:00+02:00", datetime(2026, 12, 1, 10, tzinfo=UTC)),
        ("2026-12-01T10:00:00", datetime(2026, 12, 1, 10, tzinfo=UTC)),
    ],
)
def test_datetime_or_duration(value, expected):
    assert parse_datetime_or_duration(value, now=NOW) == expected


@pytest.mark.parametrize(
    "value",
    ["", "P", "-P", "PT", "7d", "-P7", "P-7D", "x" * 65, "P99999999999D", 7, None, "2026-13-01", "-P1.5D", "١٢"],
)
def test_datetime_or_duration_rejects_garbage(value):
    with pytest.raises(GraphQLError):
        parse_datetime_or_duration(value, now=NOW)


def test_cursor_round_trip_and_rejection():
    cursor = encode_cursor(NOW, 42)
    assert decode_cursor(cursor) == (NOW, 42)
    assert decode_cursor(encode_cursor(2.5, 7)) == (2.5, 7)
    assert decode_cursor(encode_cursor("name", 7)) == ("name", 7)
    import base64
    import json

    def raw(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode()

    overflow = [raw(["t", "0001-01-01T00:00:00+05:00", 1]), raw(["t", "9999-12-31T23:59:59-05:00", 1])]
    for bad in ("", "!!", "a" * 600, encode_cursor(NOW, 0), encode_cursor(NOW, 2**31), "é", *overflow):
        with pytest.raises(DomainError):
            decode_cursor(bad)


def test_page_size():
    assert page_size(None) == 50 and page_size(0) == 0 and page_size(250) == 250 and page_size(10_000) == 250
    for bad in (-1, True, 1.5, "5"):
        with pytest.raises(DomainError):
            page_size(bad)


class Row:
    def __init__(self, id_, created):
        self.id, self.created_at = id_, created


def test_in_memory_paging_newest_first_and_resume_after_a_deleted_row():
    rows = [Row(i, NOW + timedelta(seconds=i // 2)) for i in range(1, 8)]
    key = lambda r: (r.created_at, r.id)  # noqa: E731
    first = paginate(rows, key, 3, None)
    assert [r.id for r in first.items] == [7, 6, 5] and first.has_next and not first.has_previous
    second = paginate(rows, key, 3, first.cursors[-1])
    assert [r.id for r in second.items] == [4, 3, 2] and second.has_previous
    without_four = [r for r in rows if r.id != 4]
    resumed = paginate(without_four, key, 3, second.cursors[0])  # cursor row 4 is gone
    assert [r.id for r in resumed.items] == [3, 2, 1]
    with pytest.raises(DomainError):
        paginate(rows, key, 3, encode_cursor(NOW, 99), presorted=True)
