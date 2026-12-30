# MCP Guide

The MVP exposes compact stdio MCP tools backed by the same services used by the web routes.

Smoke check:

```bash
docker compose -f deployment/docker-compose.local.yml run --rm app python -m issue_tracker.mcp.server --smoke
```

Tool set:

- `project.list`
- `issue.create`
- `issue.get`
- `issue.search`
- `issue.update_status`
- `issue.add_dependency`
- `sprint.create`
- `sprint.add_issue`
- `sprint.get`
- `category.list`
- `next_action`

## Linear compat tools

These use the Linear MCP tool names and argument keys, so prompts written for the Linear MCP server work unchanged. They cover Linear-mode (team) projects only, call the same services as GraphQL, and record the actor `mcp`. The contract is [ADR 0204 §6](../architecture/0204-linear-compatible-model.md).

| Tool | Arguments |
|---|---|
| `list_teams` | none |
| `list_projects` | `team`, `query`, `limit` (20, at most 100) |
| `list_issues` | `team`, `project`, `query`, `state`, `label`, `priority`, `createdAt`, `updatedAt`, `limit` (20, at most 100), `cursor`, `fields`, `includeArchived` (ignored) |
| `get_issue` | `id`, `includeRelations`, `fields` |
| `save_issue` | `id` (omit to create), `team`, `project`, `title`, `description`, `priority`, `state`, `labels`, `milestone`, `parentId`, `relatedTo`, `blocks`, `blockedBy`, `removeBlocks` |
| `list_comments` | `issueId`, `limit` (10, at most 50), `orderBy` (`createdAt` or `updatedAt`), `cursor` |
| `save_comment` | `body`, with `issueId` (create) or `id` (edit) |
| `list_milestones` | `project` |
| `save_milestone` | `project`, `name`, `description`, `id` |

- Any other argument is refused, not ignored. That includes `save_issue.patch`: send the whole `description`.
- `save_issue` is all or nothing. `labels` replaces the set. Relation arguments add edges; only `removeBlocks` removes one. Adding a relation that already exists is an error.
- There is no way to clear `parentId` or `milestone`.
- With more than one team, `list_issues` needs `team` or `project`.
- `createdAt` and `updatedAt` mean "since": a date, or a duration such as `-P7D`.
- `get_initiative` and `list_release_pipelines` are not provided.

## Output and logging

List and search outputs are bounded and compact by default. Full issue content and acceptance criteria are returned only from `issue.get` when full detail is explicitly requested.

Stdio logs are configured for stderr so protocol output is not polluted.
