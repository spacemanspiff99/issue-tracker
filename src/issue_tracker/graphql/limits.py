"""Query depth and worst-case size limits, checked during validation (issue 0197 review, blocker 1).

The type graph has cycles (Issue.team -> Team.projects -> Project.issues -> Issue.team ...), so a
short query can ask for an exponential number of objects. Before anything executes, every
operation in the document is measured:

* depth: the deepest chain of nested fields, fragments expanded. More than MAX_DEPTH is refused.
* cost: an upper bound on the work the query can cause.
  - Every field that returns an object costs 1 per parent object. A connection's ``nodes`` list
    costs its ``first`` objects per connection: the literal or variable value clamped to 0..250,
    50 when it is omitted, 250 when it is not an integer (execution would refuse it anyway).
  - A field resolved by its own database query per parent object (root fields, mutations, and the
    connections in PER_PARENT_QUERY) costs ROUND_TRIP more each time. Issue connections (labels,
    comments, relations, children, attachments) are batch-loaded once per request, so they don't.
  - Aliases count separately; fragment spreads and inline fragments count where they are spread.
  More than MAX_COST is refused.

Why these numbers (measured over every query the 0202 replay sends):
- The heaviest real query, relay67 set_linear_states.py (trace lines 4-6), costs 20,451:
  issues(first:100) with labels and inverseRelations{issue{state}} left at the default 50.
  linear.py list --all (weather-app 28, 33) is next at 13,551. MAX_COST 25,000 keeps both with
  headroom.
- ROUND_TRIP 50 bounds per-parent queries to 500 per request, so cyclic nesting
  (Issue.team.projects.issues...) is refused long before it is slow.
- The deepest trace query (relay67 next_session.py, lines 30-31) has depth 9.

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
    ValidationContext,
    ValidationRule,
    VariableNode,
    get_named_type,
    get_nullable_type,
)

from issue_tracker.services.pagination import DEFAULT_FIRST as DEFAULT_PAGE_SIZE
from issue_tracker.services.pagination import MAX_FIRST as MAX_PAGE_SIZE

MAX_DEPTH = 10
MAX_COST = 25_000
ROUND_TRIP = 50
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


class _TooComplex(Exception):
    pass


class _Measure:
    def __init__(self, schema, fragments: dict[str, FragmentDefinitionNode], variables: dict, root):
        self.schema, self.fragments, self.variables, self.root = schema, fragments, variables, root
        self.depth = 0
        self.cost = 0

    def page(self, field: FieldNode, defaults: dict[str, Any]) -> int:
        for argument in field.arguments or ():
            if argument.name.value != "first":
                continue
            value = argument.value
            if isinstance(value, IntValueNode):
                number: Any = int(value.value) if len(value.value) < 12 else MAX_PAGE_SIZE
            elif isinstance(value, VariableNode):
                name = value.name.value
                number = self.variables[name] if name in self.variables else defaults.get(name)
                if number is None:
                    number = DEFAULT_PAGE_SIZE
            else:
                number = MAX_PAGE_SIZE
            if isinstance(number, bool) or not isinstance(number, int):
                return MAX_PAGE_SIZE
            return max(0, min(MAX_PAGE_SIZE, number))
        return DEFAULT_PAGE_SIZE

    def walk(
        self,
        selection_set: SelectionSetNode | None,
        parent: GraphQLObjectType,
        multiplier: int,
        depth: int,
        page: int,
        defaults: dict[str, Any],
        seen: frozenset[str],
    ) -> None:
        if selection_set is None:
            return
        for selection in selection_set.selections:
            if isinstance(selection, FieldNode):
                self.field(selection, parent, multiplier, depth + 1, page, defaults, seen)
            elif isinstance(selection, InlineFragmentNode):
                target = parent
                if selection.type_condition is not None:
                    named = self.schema.get_type(selection.type_condition.name.value)
                    target = named if isinstance(named, GraphQLObjectType) else parent
                self.walk(selection.selection_set, target, multiplier, depth, page, defaults, seen)
            elif isinstance(selection, FragmentSpreadNode):
                name = selection.name.value
                fragment = self.fragments.get(name)
                if fragment is None or name in seen:  # unknown or cyclic: other rules report it
                    continue
                named = self.schema.get_type(fragment.type_condition.name.value)
                target = named if isinstance(named, GraphQLObjectType) else parent
                self.walk(fragment.selection_set, target, multiplier, depth, page, defaults, seen | {name})

    def field(self, node, parent, multiplier, depth, page, defaults, seen) -> None:  # noqa: PLR0913
        self.depth = max(self.depth, depth)
        if self.depth > MAX_DEPTH:
            raise _TooComplex(f"Query is nested more than {MAX_DEPTH} levels deep")
        definition = parent.fields.get(node.name.value)
        if definition is None:
            return  # unknown field (or __typename): FieldsOnCorrectTypeRule reports it
        if parent is self.root or (parent.name, node.name.value) in PER_PARENT_QUERY:
            self.cost += multiplier * ROUND_TRIP
        named = get_named_type(definition.type)
        if isinstance(named, GraphQLObjectType):
            is_list = isinstance(get_nullable_type(definition.type), GraphQLList)
            count = multiplier * page if is_list and node.name.value == "nodes" else multiplier
            self.cost += count
        if self.cost > MAX_COST:
            raise _TooComplex(f"Query cost exceeds {MAX_COST}; lower first, select fewer connections or nest less")
        if not isinstance(named, GraphQLObjectType):
            return  # a leaf: nothing below it
        child_page = self.page(node, defaults) if "first" in definition.args else DEFAULT_PAGE_SIZE
        self.walk(node.selection_set, named, count, depth, child_page, defaults, seen)


def measure(schema: GraphQLSchema, document, variables: dict | None) -> list[tuple[str | None, int, int]]:
    """Return (operation name, depth, cost) for each operation; raise _TooComplex past a limit."""
    fragments = {d.name.value: d for d in document.definitions if isinstance(d, FragmentDefinitionNode)}
    results = []
    for operation in document.definitions:
        if not isinstance(operation, OperationDefinitionNode):
            continue
        root = schema.get_root_type(operation.operation)
        if root is None:
            continue
        defaults = {}
        for definition in operation.variable_definitions or ():
            if isinstance(definition.default_value, IntValueNode):
                defaults[definition.variable.name.value] = int(definition.default_value.value)
        m = _Measure(schema, fragments, variables or {}, root)
        m.walk(operation.selection_set, root, 1, 0, DEFAULT_PAGE_SIZE, defaults, frozenset())
        results.append((operation.name.value if operation.name else None, m.depth, m.cost))
    return results


def query_limits_rule(variables: dict | None) -> type[ValidationRule]:
    """A validation rule bound to this request's variables (validation rules do not receive them)."""

    class QueryLimitsRule(ValidationRule):
        def __init__(self, context: ValidationContext):
            super().__init__(context)
            try:
                measure(context.schema, context.document, variables)
            except _TooComplex as exc:
                context.report_error(GraphQLError(str(exc), extensions={"code": CODE}))
            except RecursionError:
                context.report_error(GraphQLError("Query is nested too deeply", extensions={"code": CODE}))

    return QueryLimitsRule
