"""Build the executable schema from the committed SDL and run requests (ADR 0204 §4, issue 0197).

Errors:
* Parse and validation errors, and variables that do not coerce, come back as errors[] with HTTP
  200, like Linear, with ``extensions.code`` GRAPHQL_PARSE_FAILED, GRAPHQL_VALIDATION_FAILED or
  BAD_USER_INPUT. A query past the token, depth or size limits (limits.py) gets one error with
  code QUERY_TOO_COMPLEX, before graphql-core's rules run, and is never executed.
* A response whose escaped keys and values pass MAX_RESPONSE_BYTES is abandoned mid-execution and replaced
  by one error with code RESPONSE_TOO_LARGE and data null. A mutation that already committed
  stays committed; mutation payloads are small, so in practice this only stops reads.
* A DomainError raised by a service becomes an error with code NOT_FOUND (unknown ids, other
  teams' ids) or INVALID_INPUT.
* Any other exception becomes INTERNAL_SERVER_ERROR. Its message is not returned and only its class
  name is logged: driver messages can quote SQL parameters, which would leak request data.
* The query text, variables and headers are never logged.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from json.encoder import encode_basestring
from pathlib import Path
from typing import Any

from graphql import (
    ExecutionResult,
    GraphQLError,
    GraphQLObjectType,
    GraphQLSchema,
    build_schema,
    execute,
    parse,
    validate,
)
from graphql.error import GraphQLSyntaxError

from issue_tracker.graphql.context import MAX_RESPONSE_BYTES, GraphQLContext, ResponseTooLarge
from issue_tracker.graphql.limits import CODE as TOO_COMPLEX
from issue_tracker.graphql.limits import MAX_TOKENS, check_limits
from issue_tracker.graphql.resolvers import RESOLVERS
from issue_tracker.graphql.scalars import install_scalars
from issue_tracker.services.text_loading import defer_large_text
from issue_tracker.services.tracker import DomainError

SDL_PATH = Path(__file__).with_name("schema.graphql")
LOGGER = logging.getLogger("issue_tracker.graphql")
MAX_QUERY_CHARS = 100_000
FIELD_OVERHEAD = 16  # bytes charged per resolved field for quotes and JSON punctuation
SCALAR_SIZE = 32  # bytes charged for a value that is not a string (numbers, booleans, date-times)


def _charge(info, value: Any) -> None:
    """Count what JSONResponse will send for one field: its key and its value, escaped.

    JSONResponse uses ensure_ascii=False, so strings are UTF-8 with quotes, backslashes and control
    characters escaped (up to 6 bytes each). encode_basestring is the same C escaper.
    """
    size = FIELD_OVERHEAD + len(info.path.key)
    if isinstance(value, str):
        size += len(encode_basestring(value).encode("utf-8", "replace"))
    elif value is not None and not isinstance(value, dict | list):
        size += SCALAR_SIZE
    context = info.context
    context.response_bytes += size
    if context.response_bytes > MAX_RESPONSE_BYTES:
        raise ResponseTooLarge


@lru_cache(maxsize=1)
def get_schema() -> GraphQLSchema:
    schema = build_schema(SDL_PATH.read_text(encoding="utf-8"))
    install_scalars(schema)
    for type_name, fields in RESOLVERS.items():
        graphql_type = schema.type_map[type_name]
        assert isinstance(graphql_type, GraphQLObjectType), type_name
        for field_name, resolver in fields.items():
            graphql_type.fields[field_name].resolve = resolver  # KeyError here means SDL drift
    return schema


def _contains_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_contains_nul(v) for v in value.values())
    if isinstance(value, list | tuple):
        return any(_contains_nul(v) for v in value)
    return False


class ErrorMiddleware:
    """Map service errors to GraphQL errors and refuse NUL bytes in any argument, for every field."""

    def resolve(self, next_, root, info, **args):
        if args and _contains_nul(args):
            raise GraphQLError("Arguments must not contain NUL bytes", extensions={"code": "INVALID_INPUT"})
        try:
            value = next_(root, info, **args)
        except GraphQLError:
            _rollback(info)
            raise
        except DomainError as exc:
            _rollback(info)
            message = str(exc)
            code = "NOT_FOUND" if "not found" in message.lower() else "INVALID_INPUT"
            raise GraphQLError(message, extensions={"code": code}) from None
        except Exception as exc:  # noqa: BLE001 - never a raw 500, never the driver's message
            _rollback(info)
            LOGGER.error("graphql resolver failed: %s", type(exc).__name__)
            raise GraphQLError("Internal error", extensions={"code": "INTERNAL_SERVER_ERROR"}) from None
        _charge(info, value)
        return value


def _rollback(info) -> None:
    try:
        info.context.session.rollback()
    except Exception:  # noqa: BLE001
        LOGGER.error("graphql rollback failed")


def _error(message: str, code: str) -> dict:
    return {"message": message, "extensions": {"code": code}}


def _format(error: GraphQLError, default_code: str) -> dict:
    formatted = error.formatted
    extensions = dict(formatted.get("extensions") or {})
    extensions.setdefault("code", default_code)
    formatted["extensions"] = extensions
    return formatted


def execute_request(payload: Any, context: GraphQLContext) -> dict:
    """Run one GraphQL request body ({query, variables, operationName}) and return the response body."""
    if not isinstance(payload, dict):
        return {"errors": [_error("Request body must be a JSON object with a query", "BAD_REQUEST")]}
    query = payload.get("query")
    variables = payload.get("variables")
    operation_name = payload.get("operationName")
    if not isinstance(query, str) or not query.strip():
        return {"errors": [_error("Request body must include a query string", "BAD_REQUEST")]}
    if len(query) > MAX_QUERY_CHARS:
        return {"errors": [_error("Query is too large", "BAD_REQUEST")]}
    if variables is not None and not isinstance(variables, dict):
        return {"errors": [_error("variables must be a JSON object", "BAD_REQUEST")]}
    if operation_name is not None and not isinstance(operation_name, str):
        return {"errors": [_error("operationName must be a string", "BAD_REQUEST")]}
    if _contains_nul(variables) or "\x00" in query or (operation_name and "\x00" in operation_name):
        return {"errors": [_error("Request must not contain NUL bytes", "INVALID_INPUT")]}

    schema = get_schema()
    try:
        document = parse(query, max_tokens=MAX_TOKENS)
    except GraphQLSyntaxError as exc:
        if "Parsing aborted" in exc.message:  # the token limit
            return {"errors": [_error(exc.message.removeprefix("Syntax Error: "), TOO_COMPLEX)]}
        return {"errors": [_format(exc, "GRAPHQL_PARSE_FAILED")]}
    except RecursionError:
        return {"errors": [_error("Query is nested too deeply", "GRAPHQL_PARSE_FAILED")]}
    try:
        # The limits are checked first: they are cheap, and graphql-core's rules never see a
        # document past them.
        limit_error = check_limits(schema, document, variables)
        if limit_error is not None:
            return {"errors": [_format(limit_error, TOO_COMPLEX)]}
        validation_errors = validate(schema, document)
        defer_large_text(context.session)
        if validation_errors:
            return {"errors": [_format(e, "GRAPHQL_VALIDATION_FAILED") for e in validation_errors]}
        result = execute(
            schema,
            document,
            variable_values=variables,
            operation_name=operation_name,
            context_value=context,
            middleware=[ErrorMiddleware()],
        )
    except RecursionError:
        return {"errors": [_error("Query is nested too deeply", "GRAPHQL_VALIDATION_FAILED")]}
    except ResponseTooLarge:
        try:
            context.session.rollback()
        except Exception:  # noqa: BLE001
            LOGGER.error("graphql rollback failed")
        message = f"Response would exceed {MAX_RESPONSE_BYTES // (1024 * 1024)} MiB; select fewer fields or page"
        return {"data": None, "errors": [_error(message, "RESPONSE_TOO_LARGE")]}
    assert isinstance(result, ExecutionResult)  # every resolver is synchronous
    body: dict[str, Any] = {"data": result.data}
    if result.errors:
        body["errors"] = [_format(e, "BAD_USER_INPUT") for e in result.errors]
    return body
