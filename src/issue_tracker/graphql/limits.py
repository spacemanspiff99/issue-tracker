"""Query depth and worst-case size limits, checked during validation (issue 0197 review, blocker 1).

The type graph has cycles (Issue.team -> Team.projects -> Project.issues -> Issue.team ...), so a
short query can ask for an exponential number of objects. Before anything executes, every
operation in the document is measured. The measuring runs before graphql-core's own validation
rules, and a query it refuses never reaches them.

* tokens: a document of more than MAX_TOKENS tokens (comments included) is not even parsed to the
  end. This bounds the parser and graphql-core's rules, which have budgets of their own.

* depth: the deepest chain of nested fields, fragments expanded. More than MAX_DEPTH is refused.
* response keys: more than MAX_KEYS fields or aliases in one selection set, counted after the
  fragments and inline fragments spread into it are merged, is refused. This stops alias floods
  (``a0:description a1:description ...``) whatever the page size.
* cost: an upper bound on the work and the number of values the query can produce, per object.
  - Every field costs 1 per parent object: a leaf value (scalar, enum, ``__typename``) or an
    object. A connection's ``nodes`` list holds ``first`` objects per connection: the literal or
    variable value clamped to 0..250, 50 when omitted, 250 when not an integer (execution would
    refuse it anyway).
  - A field resolved by its own database query per parent object (root fields, mutations, and the
    connections in PER_PARENT_QUERY) costs ROUND_TRIP more each time. Issue connections (labels,
    comments, relations, children, attachments) are batch-loaded once per request, so they don't.
  - Aliases count separately; a fragment counts each time it is spread.
  More than MAX_COST is refused.
* measuring is bounded for the whole document: every selection examined (field, fragment spread
  or inline fragment) in every operation draws on one budget of MAX_VISITS. Within an operation
  each fragment is measured once per (type, page size) and reused, and costs saturate just past
  MAX_COST, so a fragment doubling chain (F0 { ...F1 ...F1 } F1 { ...F2 ...F2 } ...) is cheap.
  Results are not shared between operations: variable defaults and the root type change the cost.

Why these numbers (measured over all 270 operations the 0202 replay sends):
- The heaviest real query, relay67 set_linear_states.py (trace lines 4-6), costs 46,001:
  issues(first:100) with labels and inverseRelations{issue{state}} left at the default 50, and
  every leaf charged. linear.py list --all (weather-app 28, 33) is next at 28,101. MAX_COST 60,000
  keeps both with about 30% headroom.
- ROUND_TRIP 100 caps a request at 600 per-parent queries, so cyclic nesting
  (Issue.team.projects.issues...) is refused long before it is slow.
- The deepest real query (relay67 next_session.py, lines 30-31) has depth 9; the most keys in one
  real selection set is 9, so MAX_KEYS 64 leaves ample room.
- The largest trace document has 89 tokens; MAX_TOKENS 15,000 is far above any real request, whose
  long texts are one token each.
- Text fields have no length cap, so cost cannot bound bytes. context.MAX_RESPONSE_BYTES stops
  execution of a response that grows past 8 MiB.

A refused query gets one validation error with ``extensions.code`` QUERY_TOO_COMPLEX, and HTTP 200
like every other validation error. Nothing is executed and the database is not touched.
"""

from __future__ import annotations

from typing import Any

from graphql import (
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLError,
    GraphQLList,
    GraphQLObjectType,
    GraphQLSchema,
    InlineFragmentNode,
    IntValueNode,
    OperationDefinitionNode,
    SelectionSetNode,
    VariableNode,
    get_named_type,
    get_nullable_type,
)

from issue_tracker.services.pagination import DEFAULT_FIRST as DEFAULT_PAGE_SIZE
from issue_tracker.services.pagination import MAX_FIRST as MAX_PAGE_SIZE

MAX_DEPTH = 10
MAX_COST = 60_000
ROUND_TRIP = 100
MAX_KEYS = 64  # response keys in one selection set, fragments merged in
MAX_VISITS = 10_000  # selections examined per document, all operations together
MAX_TOKENS = 15_000  # lexical tokens in a document; passed to the parser
CODE = "QUERY_TOO_COMPLEX"
# Connections whose resolver runs a query for each parent object (resolvers.py).
PER_PARENT_QUERY = {
    ("Team", "states"),
    ("Team", "labels"),
    ("Team", "projects"),
    ("Project", "issues"),
    ("Project", "projectMilestones"),
    ("Initiative", "projects"),
}
_SATURATED = MAX_COST + 1  # costs are capped here so a doubling chain stays a small int


class _TooComplex(Exception):
    pass


def _sat(value: int) -> int:
    return min(value, _SATURATED)


def _int(node: IntValueNode) -> int:
    """An integer literal; an absurdly long one counts as a full page (int() would refuse it)."""
    return int(node.value) if len(node.value) < 12 else MAX_PAGE_SIZE


class _Measure:
    """Costs per one parent object, computed bottom-up; each fragment once per (type, page).

    One instance per operation. ``budget`` is shared by every instance of a document.
    """

    def __init__(
        self, schema, fragments, variables: dict, defaults: dict, root: GraphQLObjectType, budget: list[int]
    ):
        self.schema, self.fragments, self.variables, self.defaults, self.root = (
            schema,
            fragments,
            variables,
            defaults,
            root,
        )
        self.memo: dict[tuple[str, str, int], tuple[int, int, frozenset[str]]] = {}
        self.budget = budget  # [selections still allowed]

    def visit(self) -> None:
        self.budget[0] -= 1
        if self.budget[0] < 0:
            raise _TooComplex(f"Query has more than {MAX_VISITS} selections across its operations and fragments")

    def page(self, field: FieldNode) -> int:
        for argument in field.arguments or ():
            if argument.name.value != "first":
                continue
            value = argument.value
            if isinstance(value, IntValueNode):
                number: Any = _int(value)
            elif isinstance(value, VariableNode):
                name = value.name.value
                number = self.variables[name] if name in self.variables else self.defaults.get(name)
                if number is None:
                    number = DEFAULT_PAGE_SIZE
            else:
                number = MAX_PAGE_SIZE
            if isinstance(number, bool) or not isinstance(number, int):
                return MAX_PAGE_SIZE
            return max(0, min(MAX_PAGE_SIZE, number))
        return DEFAULT_PAGE_SIZE

    def _type(self, type_condition, parent: GraphQLObjectType) -> GraphQLObjectType:
        if type_condition is None:
            return parent
        named = self.schema.get_type(type_condition.name.value)
        return named if isinstance(named, GraphQLObjectType) else parent

    def selection(
        self, selection_set: SelectionSetNode | None, parent: GraphQLObjectType, page: int, stack: frozenset[str]
    ) -> tuple[int, int, frozenset[str]]:
        """(cost, depth, response keys) of a selection set for one parent object."""
        cost, depth, keys = 0, 0, set()
        for selection in selection_set.selections if selection_set else ():
            self.visit()
            if isinstance(selection, FieldNode):
                keys.add((selection.alias or selection.name).value)
                field_cost, field_depth = self.field(selection, parent, page, stack)
                part = (field_cost, field_depth, frozenset())
            elif isinstance(selection, InlineFragmentNode):
                target = self._type(selection.type_condition, parent)
                part = self.selection(selection.selection_set, target, page, stack)
            elif isinstance(selection, FragmentSpreadNode):
                name = selection.name.value
                fragment = self.fragments.get(name)
                if fragment is None or name in stack:  # unknown or cyclic: other rules report it
                    continue
                target = self._type(fragment.type_condition, parent)
                memo_key = (name, target.name, page)
                if memo_key not in self.memo:
                    self.memo[memo_key] = self.selection(fragment.selection_set, target, page, stack | {name})
                part = self.memo[memo_key]
            else:
                continue
            cost = _sat(cost + part[0])
            depth = max(depth, part[1])
            keys |= part[2]
            if len(keys) > MAX_KEYS:
                raise _TooComplex(f"A selection set has more than {MAX_KEYS} fields or aliases")
        if depth > MAX_DEPTH:
            raise _TooComplex(f"Query is nested more than {MAX_DEPTH} levels deep")
        return cost, depth, frozenset(keys)

    def field(self, node: FieldNode, parent, page: int, stack: frozenset[str]) -> tuple[int, int]:
        """(cost, depth) of one field for one parent object."""
        definition = parent.fields.get(node.name.value)
        if definition is None:
            return 1, 1  # __typename (or an unknown field, which FieldsOnCorrectTypeRule reports)
        extra = ROUND_TRIP if parent is self.root or (parent.name, node.name.value) in PER_PARENT_QUERY else 0
        named = get_named_type(definition.type)
        if not isinstance(named, GraphQLObjectType):
            return _sat(extra + 1), 1  # a leaf value: 1 per parent object
        is_list = isinstance(get_nullable_type(definition.type), GraphQLList)
        objects = page if is_list and node.name.value == "nodes" else 1
        child_page = self.page(node) if "first" in definition.args else DEFAULT_PAGE_SIZE
        child_cost, child_depth, _ = self.selection(node.selection_set, named, child_page, stack)
        return _sat(extra + objects * (1 + child_cost)), child_depth + 1


def measure(schema: GraphQLSchema, document, variables: dict | None) -> list[tuple[str | None, int, int]]:
    """Return (operation name, depth, cost) for each operation; raise _TooComplex past a limit."""
    fragments = {d.name.value: d for d in document.definitions if isinstance(d, FragmentDefinitionNode)}
    results = []
    budget = [MAX_VISITS]
    for operation in document.definitions:
        if not isinstance(operation, OperationDefinitionNode):
            continue
        root = schema.get_root_type(operation.operation)
        if root is None:
            continue
        defaults = {}
        for definition in operation.variable_definitions or ():
            if isinstance(definition.default_value, IntValueNode):
                defaults[definition.variable.name.value] = _int(definition.default_value)
        m = _Measure(schema, fragments, variables or {}, defaults, root, budget)
        cost, depth, _ = m.selection(operation.selection_set, root, DEFAULT_PAGE_SIZE, frozenset())
        if cost > MAX_COST:
            raise _TooComplex(f"Query cost exceeds {MAX_COST}; lower first, select fewer fields or nest less")
        results.append((operation.name.value if operation.name else None, depth, cost))
    return results


def check_limits(schema: GraphQLSchema, document, variables: dict | None) -> GraphQLError | None:
    """The error for a document past a limit, or None. Runs before graphql-core's rules."""
    try:
        measure(schema, document, variables)
    except _TooComplex as exc:
        return GraphQLError(str(exc), extensions={"code": CODE})
    except RecursionError:
        return GraphQLError("Query is nested too deeply", extensions={"code": CODE})
    return None
