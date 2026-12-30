"""Per-request GraphQL context and batch loading (ADR 0204 §4, issue 0197).

The team always comes from the authenticated API key (``team_id``), never from arguments.

List fields are batch-loaded per request: when a connection returns a page of issues, their ids
are primed, and the first child list a resolver asks for (labels, comments, relations, ...) is
loaded for every primed issue in one service call, not once per issue.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from issue_tracker.services.comments import CommentService
from issue_tracker.services.labels import LabelService
from issue_tracker.services.linear_issues import LinearIssueService
from issue_tracker.services.relations import RelationService
from issue_tracker.services.uploads import AttachmentService

MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class ResponseTooLarge(BaseException):  # noqa: N818
    """Aborts execution once the response would pass MAX_RESPONSE_BYTES.

    A BaseException, because graphql-core turns every Exception raised by a resolver into a
    per-field error and carries on; this must stop the whole request instead.
    """


@dataclass
class BatchLoader:
    session: object
    team_id: int
    base_url: str
    primed: dict[int, None] = field(default_factory=dict)
    cache: dict[str, dict[int, list]] = field(default_factory=dict)
    calls: dict[str, int] = field(default_factory=dict)  # service calls per kind (tests assert batching)

    def prime(self, issue_ids) -> None:
        for issue_id in issue_ids:
            self.primed.setdefault(issue_id, None)

    def get(self, kind: str, issue_id: int) -> list:
        cache = self.cache.setdefault(kind, {})
        if issue_id not in cache:
            self.prime([issue_id])
            wanted = [i for i in self.primed if i not in cache]
            cache.update(self._load(kind, wanted))
            self.calls[kind] = self.calls.get(kind, 0) + 1
        return cache.get(issue_id, [])

    def loaded(self, kind: str) -> list[list]:
        """The lists loaded so far for one kind, one per primed issue."""
        return list(self.cache.get(kind, {}).values())

    def _load(self, kind: str, ids: list[int]) -> dict[int, list]:
        session, team = self.session, self.team_id
        if kind == "labels":
            return LabelService(session).labels_for_issues(ids, team_id=team)
        if kind == "comments":
            return CommentService(session).for_issues(ids, team_id=team)
        if kind == "relations":
            return RelationService(session).for_issues(ids, team_id=team)
        if kind == "inverseRelations":
            return RelationService(session).for_issues(ids, team_id=team, inverse=True)
        if kind == "children":
            return LinearIssueService(session).children_for(ids, team_id=team)
        if kind == "attachments":
            return AttachmentService(session, self.base_url).for_issues(ids, team_id=team)
        raise KeyError(kind)


@dataclass
class GraphQLContext:
    session: object
    team_id: int
    key_uuid: str
    key_name: str
    actor: str
    base_url: str
    app_secret_key: str | None
    upload_dir: str
    loader: BatchLoader
    response_bytes: int = 0  # running size of resolved values (ResponseTooLarge)
    preloaded: set = field(default_factory=set)  # connection fields already preloaded in bulk
    read_ahead: int = 0  # bytes of text read for parents before their page was resolved
