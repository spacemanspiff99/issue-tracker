"""Scalar serialisation for the Linear-compatible schema (ADR 0204 §4).

* Float: whole numbers serialize as JSON integers (priority 3, number 9001, sortOrder 2), as
  Linear sends them; other values stay floats. Input coercion is graphql-core's own.
* DateTime: ISO 8601 UTC with milliseconds and Z (2026-12-08T06:21:55.123Z).
* TimelessDate: YYYY-MM-DD, both ways.
* DateTimeOrDuration (input only): an ISO date, an ISO datetime, or an ISO 8601 duration such as
  -P7D or P2W, relative to now. Each becomes an aware UTC datetime.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from math import isfinite
from typing import Any

from graphql import GraphQLError, GraphQLScalarType, StringValueNode, ValueNode
from graphql.type.scalars import GraphQLFloat

from issue_tracker.services.pagination import as_utc

_DURATION = re.compile(
    r"^(?P<sign>[-+])?P(?:(?P<years>\d+)Y)?(?:(?P<months>\d+)M)?(?:(?P<weeks>\d+)W)?(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$"
)
_MAX_INPUT = 64


def serialize_float(value: Any) -> int | float:
    number = GraphQLFloat.serialize(value)
    if isinstance(number, float) and isfinite(number) and number.is_integer() and abs(number) < 2**53:
        return int(number)
    return number


class _SchemaFloat(GraphQLScalarType):
    """A Float scalar private to this schema.

    graphql-core registers the standard scalars as reserved and refuses a second type named Float
    in __new__. Mutating the shared GraphQLFloat instead would change Float for every schema in
    the process, so this subclass skips only that registry check; parsing is graphql-core's own.
    """

    def __new__(cls, *_args, **_kwargs):
        return object.__new__(cls)


LinearFloat = _SchemaFloat(
    name="Float",
    description=GraphQLFloat.description,
    serialize=serialize_float,
    parse_value=GraphQLFloat.parse_value,
    parse_literal=GraphQLFloat.parse_literal,
    specified_by_url=GraphQLFloat.specified_by_url,
)


def serialize_datetime(value: Any) -> str:
    if not isinstance(value, datetime):
        raise GraphQLError("DateTime cannot represent a non-datetime value")
    value = as_utc(value)
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + f"{value.microsecond // 1000:03d}Z"


def serialize_date(value: Any) -> str:
    if isinstance(value, datetime):
        value = as_utc(value).date()
    if not isinstance(value, date):
        raise GraphQLError("TimelessDate cannot represent a non-date value")
    return value.isoformat()


def parse_date(value: Any) -> date:
    if isinstance(value, str) and len(value) == 10:
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise GraphQLError("TimelessDate must be a date like 2026-12-31")


def parse_datetime_or_duration(value: Any, now: datetime | None = None) -> datetime:
    """An aware UTC datetime from an ISO date, datetime or (usually negative) ISO 8601 duration."""
    error = GraphQLError("DateTimeOrDuration must be an ISO 8601 date, datetime or duration such as -P7D")
    if not isinstance(value, str) or not value or len(value) > _MAX_INPUT or not value.isascii():
        raise error
    text = value.strip()
    match = _DURATION.match(text.upper())
    if match and any(match.group(g) for g in ("years", "months", "weeks", "days", "hours", "minutes", "seconds")):
        parts = {k: int(v) for k, v in match.groupdict().items() if k != "sign" and v}
        try:
            delta = timedelta(
                days=parts.get("years", 0) * 365
                + parts.get("months", 0) * 30
                + parts.get("weeks", 0) * 7
                + parts.get("days", 0),
                hours=parts.get("hours", 0),
                minutes=parts.get("minutes", 0),
                seconds=parts.get("seconds", 0),
            )
            reference = now or datetime.now(UTC)
            return reference - delta if match.group("sign") == "-" else reference + delta
        except (OverflowError, ValueError):
            raise error from None
    try:
        if len(text) == 10:
            return datetime.combine(date.fromisoformat(text), datetime.min.time(), tzinfo=UTC)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise error from None
    return as_utc(parsed)


def _literal(parse):
    def parse_literal(node: ValueNode, _variables: Any = None):
        if not isinstance(node, StringValueNode):
            raise GraphQLError("Expected a string value")
        return parse(node.value)

    return parse_literal


def install_scalars(schema) -> None:
    """Give the SDL's custom scalars their behaviour, and swap Float for LinearFloat everywhere."""
    datetime_type = schema.type_map["DateTime"]
    datetime_type.serialize = serialize_datetime
    datetime_type.parse_value = parse_datetime_or_duration
    datetime_type.parse_literal = _literal(parse_datetime_or_duration)

    timeless = schema.type_map["TimelessDate"]
    timeless.serialize = serialize_date
    timeless.parse_value = parse_date
    timeless.parse_literal = _literal(parse_date)

    duration = schema.type_map["DateTimeOrDuration"]
    duration.serialize = serialize_datetime
    duration.parse_value = parse_datetime_or_duration
    duration.parse_literal = _literal(parse_datetime_or_duration)

    _replace_float(schema)


def _swap(type_):
    """Return type_ with GraphQLFloat replaced by LinearFloat inside NonNull/List wrappers."""
    from graphql import GraphQLList, GraphQLNonNull

    if type_ is GraphQLFloat:
        return LinearFloat
    if isinstance(type_, GraphQLNonNull):
        inner = _swap(type_.of_type)
        return type_ if inner is type_.of_type else GraphQLNonNull(inner)
    if isinstance(type_, GraphQLList):
        inner = _swap(type_.of_type)
        return type_ if inner is type_.of_type else GraphQLList(inner)
    return type_


def _replace_float(schema) -> None:
    """graphql-core always builds the standard Float, a process-wide singleton. Mutating it would
    change every schema in the process, so this schema's references are pointed at LinearFloat."""
    from graphql import GraphQLInputObjectType, GraphQLInterfaceType, GraphQLObjectType

    for named in list(schema.type_map.values()):
        if isinstance(named, GraphQLObjectType | GraphQLInterfaceType):
            for field in named.fields.values():
                field.type = _swap(field.type)
                for arg in field.args.values():
                    arg.type = _swap(arg.type)
        elif isinstance(named, GraphQLInputObjectType):
            for field in named.fields.values():
                field.type = _swap(field.type)
    schema.type_map["Float"] = LinearFloat
