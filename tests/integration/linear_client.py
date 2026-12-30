"""The GraphQL that the consuming scripts send, for the 0202 trace replay.

LinearPy reproduces, verbatim, the query strings and the request sequence of
spacemanspiff99/vibecoding scripts/linear.py at commit 514156683f6fdba4f78ca4e1ce5facafae2d5bad
(the weather-app trace's client), with its routing set to "sole team in workspace + project
weather-app by name". Only the transport is replaced: each request goes to POST /graphql on the
test app with the raw key in Authorization, as linear.py sends it. Client-side logic that decides
what to send (label resolution, --add-label merging, the updated-since conversion, the open-state
default filter) is reproduced too, so the server sees exactly what it would see in production.

If linear.py changes a query, update the string here in the same PR as the client change.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

ROUTING_QUERY = """
query {
  teams(first: 50) {
    nodes {
      id
      key
      name
      projects(first: 100) { nodes { id name state } }
    }
  }
}
"""

PRIORITY_NAMES = {0: "None", 1: "Urgent", 2: "High", 3: "Medium", 4: "Low"}
_IDENTIFIER_RE = re.compile(r"^([A-Za-z]+)-(\d+)$")
_SESSION_TAG_RE = re.compile(r"^\s*\[(S-[A-Za-z0-9][A-Za-z0-9._-]*)\]")


class LinearPy:
    def __init__(self, gql, project_name: str = "weather-app"):
        self.gql = gql
        self.project_name = project_name
        self._routing: dict | None = None

    # -- routing and resolution (linear.py _routing, resolve_issue, resolve_state_id, ...) --------

    def routing(self) -> dict:
        if self._routing is None:
            teams = self.gql(ROUTING_QUERY)["teams"]["nodes"]
            assert len(teams) == 1, "a key sees exactly its own team (linear.py: sole team in workspace)"
            team = teams[0]
            match = [p for p in team["projects"]["nodes"] if p["name"].lower() == self.project_name.lower()]
            assert match, f"no project named {self.project_name}"
            self._routing = {"team_id": team["id"], "team_key": team["key"], "project_id": match[0]["id"]}
        return self._routing

    def resolve_issue(self, identifier: str, extra_fields: str = "") -> dict:
        m = _IDENTIFIER_RE.match(identifier.strip())
        team, num = m.group(1).upper(), int(m.group(2))
        fields = "id identifier title url priority state{name} " + extra_fields
        query = '{issues(filter:{team:{key:{eq:"%s"}},number:{eq:%d}}){nodes{%s}}}' % (team, num, fields)  # noqa: UP031
        nodes = self.gql(query)["issues"]["nodes"]
        assert nodes, f"issue {identifier} not found"
        return nodes[0]

    def resolve_state_id(self, name: str) -> str:
        query = "query($t:String!){team(id:$t){states{nodes{id name}}}}"
        nodes = self.gql(query, {"t": self.routing()["team_id"]})["team"]["states"]["nodes"]
        for node in nodes:
            if node["name"].lower() == name.lower():
                return node["id"]
        raise AssertionError(f"state {name} not found")

    def fetch_labels(self) -> list:
        query = "query($t:String!){team(id:$t){labels{nodes{id name}}}}"
        return self.gql(query, {"t": self.routing()["team_id"]})["team"]["labels"]["nodes"]

    def resolve_label_ids(self, names: list[str]) -> list[str]:
        nodes = self.fetch_labels()
        ids: list[str] = []
        for raw in names:
            for name in [n.strip() for n in raw.split(",") if n.strip()]:
                match = [n["id"] for n in nodes if n["name"].lower() == name.lower()]
                assert match, f"label {name} not found"
                if match[0] not in ids:
                    ids.append(match[0])
        return ids

    def resolve_parent_id(self, value: str) -> str | None:
        if value.strip().lower() in ("none", "null", ""):
            return None
        return self.resolve_issue(value)["id"]

    # -- subcommands -------------------------------------------------------------------------

    def get(self, identifier: str, fields: str | None = None) -> dict:
        issue = self.resolve_issue(identifier, "description")
        issue["state"] = issue.get("state", {}).get("name")
        if fields:
            issue = {k: issue.get(k) for k in [f.strip() for f in fields.split(",")]}
        return issue

    def comments(self, identifier: str, limit: int = 50) -> dict:
        issue = self.resolve_issue(
            identifier,
            "comments(first:%d){nodes{id body createdAt url user{name displayName email} botActor{name}}}"  # noqa: UP031
            % limit,
        )
        nodes = ((issue.get("comments") or {}).get("nodes")) or []
        return {"identifier": issue.get("identifier"), "comments": [normalize_comment(n) for n in nodes]}

    def states(self) -> list[dict]:
        query = "query($t:String!){team(id:$t){states{nodes{name type}}}}"
        return self.gql(query, {"t": self.routing()["team_id"]})["team"]["states"]["nodes"]

    def labels(self) -> list[str]:
        return [n["name"] for n in sorted(self.fetch_labels(), key=lambda n: n["name"].lower())]

    def label_create(self, name: str, color: str | None = None, description: str | None = None) -> dict:
        for node in self.fetch_labels():
            if node["name"].lower() == name.lower():
                return {"refused": node["name"]}
        label_input = {"teamId": self.routing()["team_id"], "name": name}
        if color:
            label_input["color"] = color
        if description:
            label_input["description"] = description
        query = "mutation($input:IssueLabelCreateInput!){issueLabelCreate(input:$input){success issueLabel{id name}}}"
        result = self.gql(query, {"input": label_input})["issueLabelCreate"]
        assert result["success"] is True
        return result["issueLabel"]

    def create(self, title, description=None, priority=None, state=None, label=None, parent=None) -> dict:
        issue_input = {"teamId": self.routing()["team_id"], "projectId": self.routing()["project_id"], "title": title}
        if description:
            issue_input["description"] = description
        if priority is not None:
            issue_input["priority"] = priority
        if state:
            issue_input["stateId"] = self.resolve_state_id(state)
        if label:
            issue_input["labelIds"] = self.resolve_label_ids(label)
        if parent:
            issue_input["parentId"] = self.resolve_parent_id(parent)
        query = "mutation($input:IssueCreateInput!){issueCreate(input:$input){success issue{identifier url}}}"
        result = self.gql(query, {"input": issue_input})["issueCreate"]
        assert result["success"] is True
        return result["issue"]

    def update(
        self,
        identifier,
        *,
        state=None,
        title=None,
        description=None,
        priority=None,
        label=None,
        add_label=None,
        parent=None,
        override_comment=None,
    ) -> dict:
        issue = self.resolve_issue(
            identifier, extra_fields="labels{nodes{id name}} description children{nodes{identifier}}"
        )
        update_input: dict = {}
        if label:
            update_input["labelIds"] = self.resolve_label_ids(label)
        elif add_label:
            merged = [n["id"] for n in issue.get("labels", {}).get("nodes", [])]
            for label_id in self.resolve_label_ids(add_label):
                if label_id not in merged:
                    merged.append(label_id)
            update_input["labelIds"] = merged
        if state:
            update_input["stateId"] = self.resolve_state_id(state)
        if title:
            update_input["title"] = title
        if description is not None:
            update_input["description"] = description
        if priority is not None:
            update_input["priority"] = priority
        if parent is not None:
            update_input["parentId"] = self.resolve_parent_id(parent)
        comment_query = "mutation($input:CommentCreateInput!){commentCreate(input:$input){success}}"
        if override_comment:
            self.gql(comment_query, {"input": {"issueId": issue["id"], "body": override_comment}})
        query = (
            "mutation($id:String!,$input:IssueUpdateInput!)"
            "{issueUpdate(id:$id,input:$input)"
            "{success issue{identifier state{name} parent{identifier} "
            "labels{nodes{name}}}}}"
        )
        result = self.gql(query, {"id": issue["id"], "input": update_input})["issueUpdate"]
        assert result["success"] is True
        return result["issue"]

    def comment(self, identifier: str, message: str) -> dict:
        issue = self.resolve_issue(identifier)
        query = "mutation($input:CommentCreateInput!){commentCreate(input:$input){success comment{id url}}}"
        result = self.gql(query, {"input": {"issueId": issue["id"], "body": message}})["commentCreate"]
        assert result["success"] is True
        return result["comment"]

    def list(
        self,
        *,
        all_=False,
        limit=50,
        label=None,
        state=None,
        parent=None,
        updated_since=None,
        all_projects=False,
        priorities=None,
        now=None,
    ) -> list[dict]:
        states = [s.strip() for raw in (state or []) for s in raw.split(",") if s.strip()] or None
        labels = [s.strip() for s in label.split(",") if s.strip()] if label else None
        parent_id = self.resolve_issue(parent)["id"] if parent else None
        since = None
        if updated_since:
            days = re.match(r"^(\d+)d$", updated_since)
            if days:
                since = ((now or datetime.now(UTC)) - timedelta(days=int(days.group(1)))).strftime("%Y-%m-%dT%H:%M:%SZ")
            else:
                since = updated_since
        issue_filter: dict = {"team": {"key": {"eq": self.routing()["team_key"]}}}
        if not all_projects:
            issue_filter["project"] = {"id": {"eq": self.routing()["project_id"]}}
        if priorities:
            issue_filter["priority"] = {"in": priorities}
        if states:
            issue_filter["state"] = {"name": {"in": states}}
        elif not (all_ or states):
            issue_filter["state"] = {"type": {"nin": ["completed", "canceled"]}}
        if labels:
            issue_filter["labels"] = {"name": {"in": labels}}
        if parent_id:
            issue_filter["parent"] = {"id": {"eq": parent_id}}
        if since:
            issue_filter["updatedAt"] = {"gte": since}
        query = (
            "query($filter:IssueFilter,$first:Int!){"
            "issues(filter:$filter,first:$first,orderBy:updatedAt){"
            "nodes{identifier title priority state{name type} updatedAt url "
            "labels{nodes{name}} parent{identifier}}}}"
        )
        nodes = self.gql(query, {"filter": issue_filter, "first": limit})["issues"]["nodes"]
        return [normalize_issue(n) for n in nodes]


def normalize_issue(raw: dict) -> dict:
    state = raw.get("state") or {}
    parent = raw.get("parent") or {}
    return {
        "identifier": raw.get("identifier"),
        "title": raw.get("title"),
        "priority": raw.get("priority"),
        "priorityName": PRIORITY_NAMES.get(raw.get("priority"), str(raw.get("priority"))),
        "state": state.get("name"),
        "stateType": state.get("type"),
        "labels": [n.get("name") for n in ((raw.get("labels") or {}).get("nodes") or []) if n.get("name")],
        "updatedAt": raw.get("updatedAt"),
        "url": raw.get("url"),
        "parent": parent.get("identifier"),
    }


def comment_author(raw: dict) -> str | None:
    user = raw.get("user") or {}
    for key in ("displayName", "name", "email"):
        if user.get(key):
            return str(user[key])
    bot = raw.get("botActor") or {}
    if bot.get("name"):
        return f"{bot['name']} (bot)"
    return None


def normalize_comment(raw: dict) -> dict:
    body = raw.get("body") or ""
    match = _SESSION_TAG_RE.match(body)
    return {
        "id": raw.get("id"),
        "createdAt": raw.get("createdAt"),
        "author": comment_author(raw),
        "sessionTag": match.group(1) if match else None,
        "url": raw.get("url"),
        "body": body,
    }
