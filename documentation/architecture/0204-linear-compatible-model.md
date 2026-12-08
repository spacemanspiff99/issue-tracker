# ADR 0204: Linear-Compatible Model And GraphQL Subset

Status: proposed (2026-12-08). Sprint `0180`, issue `0204`. Tier: `deep`.

Inputs: the trace fixtures `tests/fixtures/linear_traces/weather-app.jsonl` and `relay67.jsonl`, the weather-app client `spacemanspiff99/vibecoding:scripts/linear.py`, and the 2026-11-17 interviews recorded in `documentation/sprints/0180-mvp-linear-replacement.md`.

## Context

weather-app, relay67 and matterhub drive Linear from Python scripts. The scripts POST GraphQL to `https://api.linear.app/graphql` with a raw API key in `Authorization`. relay67 sessions also call the claude.ai Linear MCP tools. These repos run on several hosts, so an HTTP API protected by a key is the main interface. For this tracker to replace Linear, those scripts must keep working once only the endpoint and the key change.

Today the tracker is shaped differently:

- Each project numbers its issues and sprints with one shared sequence.
- Status is a fixed four-value enum, plus a free-text `workflow_state` stored in the `issues.labels` JSON.
- Priority is a string.
- Comments are `issue_events` rows.
- Dependencies are the only kind of relation.
- There are no teams, real labels, milestones, attachments or API keys.

## Decision

### 1. Teams own states, labels and numbering

- **Teams.** New table `teams`, with `uuid`, `key` (unique and upper case, e.g. `WEA`), `name`, `next_number`, and `mode`. `mode` is either `linear` or `legacy`.
- **Projects** gain a non-null `team_id`.
- **Migration backfill.** It creates team `IT` ("Issue Tracker", mode `legacy`) and assigns every existing project to it.
- **Projects for the consuming repos** go in team `WEA` (mode `linear`): weather-app, relay67 and matterhub. They are created by a service operation in `0188`, not by the migration.
- **Issue numbers.** Issues gain `team_id` and `number`, unique per `(team_id, number)`. The display identifier is `{team.key}-{number}`.
  - In `linear` teams, `number` comes from `teams.next_number`. `issues.sequence` is set equal to `number` so that the existing per-project constraints still hold. After each issue, `project.next_sequence` is advanced past it.
  - In the `legacy` team, `number = sequence`. The web UI and MCP keep the `NNNN` display for legacy projects. GraphQL shows those issues as `IT-185`.
- **Workflow states.** New table `workflow_states`, with `uuid`, `team_id`, `name`, `type`, `position` (float) and `color`. `type` is one of `triage`, `backlog`, `unstarted`, `started`, `completed`, `canceled` or `duplicate`. Names are unique per team, compared without regard to case.
- **Issue state.** Issues gain a non-null `state_id`.
  - The legacy enum `issues.status` stays. The service layer derives it from the state type, and that is the only place that writes it:

    | State type | Legacy status |
    |---|---|
    | triage, backlog, unstarted | backlog |
    | started | in-progress |
    | completed | done |
    | canceled, duplicate | cancelled |

  - The legacy team is seeded with one state for each existing workflow-state value. Each issue's `state_id` is backfilled from its stored `workflow_state`, falling back to its `status`. That keeps every saved view, board and MCP output unchanged.
  - The `WEA` team is seeded with the interview state set:

    | State | Type |
    |---|---|
    | Pending | backlog |
    | Planned | unstarted |
    | In Progress | started |
    | In Review | started |
    | Merged | started |
    | UAT | started |
    | Done | completed |
    | Canceled | canceled |
    | Duplicate | duplicate |

- **Priority.** No schema change. One domain function maps Linear integers to the stored strings: `0=none`, `1=urgent`, `2=high`, `3=medium`, `4=low`. It treats the existing `normal` as `medium`. GraphQL and the compat tools read and write integers through that function.
- **Columns added to `issues`:**
  - `uuid`.
  - `description` (markdown, nullable).
  - `parent_id` (an issue in the same team, no cycles).
  - `sort_order` (float).
  - `updated_at`, maintained by the service layer and backfilled from `created_at`.
  - `milestone_id`.
- **Description in GraphQL.** It returns `description` when set. Otherwise it returns the legacy fields joined in this order: summary, then `## Proposed approach`, then `## Acceptance Criteria`.
- **Acceptance criteria invariant.** It is kept for `legacy` teams. It is relaxed for `linear` teams, where `issueCreate` needs only a title. Those repos keep acceptance criteria in the description and run their own Merged gate (`linear.py`, WEA-2034). `acceptance_criteria` stays non-null and defaults to `""`.

### 2. Labels, comments, relations, milestones, attachments, keys

Every Linear-facing row has a `uuid` (a string of 36 characters). GraphQL `id` values are those UUIDs, never the integer primary keys.

| Table | Shape | Notes |
|---|---|---|
| `labels`, `issue_labels` | team-scoped: `uuid`, `name`, `color`, `description` | Names are unique per team regardless of case; the service rejects duplicates (Linear allows them, and `linear.py` guards against them). The legacy `labels.items` metadata is copied into the `IT` team's labels in `0191`. The JSON bag stays as issue metadata. |
| `comments` | `uuid`, `issue_id`, `body`, `author_kind` (`user`, `api_key` or `bot`), `author_name`, `created_at`, `updated_at` | Ordering is `(created_at, id)`, so it stays stable when timestamps tie. Edits come only from `save_comment` with an id. There is no delete. `url` is `{APP_BASE_URL}/i/{identifier}#comment-{uuid}`. Existing `issue_events` comment rows stay where they are as history. |
| `issue_relations` | `uuid`, `issue_id`, `related_issue_id`, `type` (`blocks`, `related` or `duplicate`) | Each `(issue_id, related_issue_id, type)` triple is unique, so creating it twice is an error, as in Linear. `relations` lists the edges where the issue is the source. `inverseRelations` lists the edges where it is the target. The 16 `issue_dependencies` rows move to `blocks` relations in the same `0193` migration, the dependency service is rebuilt on relations, and the old table is dropped. The cycle check covers `blocks` only. |
| `project_milestones` | `uuid`, `project_id`, `name`, `description`, `target_date`, `sort_order` | Names are unique per project and compared case-sensitively (relay67 matches exact names). |
| `initiatives`, `initiative_projects` | `uuid`, `name`, `description`, `status` | Minimal. Linking a project twice is tolerated. |
| `uploads`, `attachments` | `uploads`: `uuid`, `filename`, `content_type`, `size`, `storage_path`, `created_at`. `attachments`: `uuid`, `issue_id`, `url`, `title`. | Files are kept under `UPLOAD_DIR`, a path on a named volume, and the backups include it (`0186`). The size limit is 25 MB. Only image types and PDF are allowed. |
| `api_keys` | `uuid`, `name`, `team_id`, `prefix`, `key_hash`, `created_at`, `last_used_at`, `revoked_at` | A key is `itk_` plus 40 random characters in URL-safe base64. Only its SHA-256 hash is stored (the key has high entropy, so no KDF is needed). The full key is shown once, when it is created in the web UI by the admin. |

### 3. GraphQL at `POST /graphql`

- **Library.** `graphql-core` 3.2, a new runtime dependency installed by the Docker image build. The schema is written in SDL, using Linear's own type, field, input and argument names, but only for the subset in the fixtures. Resolvers are plain functions that call the service layer. Field resolvers that return lists batch-load per request to avoid N+1 queries.
- **Authentication.** Every request needs a valid key in `Authorization`, either raw or as `Bearer <key>`.
  - A missing, unknown or revoked key returns HTTP 401 with `{"errors":[{"message":"Authentication required","extensions":{"code":"AUTHENTICATION_ERROR"}}]}`.
  - Web session cookies are not accepted at `/graphql`. That avoids CSRF and keeps the endpoint to keys only.
- **Scope.** A key sees only its team: teams, projects, issues, states, labels, milestones, comments and attachments.
  - An ID from another team resolves to `null` for `issue(id:)`, or to a "not found" error for mutations. It never leaks data.
  - Every resolver takes the team scope from the request context, not from arguments.
- **Errors.** Query and validation errors return HTTP 200 with `errors[]`, like Linear. `linear.py` and the relay67 scripts both check `errors`.
  - Unsupported fields, filters or arguments fail validation with an error message. They are never silently ignored.
- **Supported root fields:**
  - `viewer{name}`, `teams`, `team(id)`, `projects(filter:{name:{eq}})`, `project(id)`
  - `issues(filter, first, after, orderBy)`, `issue(id)`, `initiatives`
  - Mutations: `issueCreate`, `issueUpdate`, `commentCreate`, `issueLabelCreate`, `issueRelationCreate`, `issueRelationDelete`, `fileUpload`, `attachmentCreate`, `initiativeCreate`, `initiativeToProjectCreate`
  - `team(id)` and `issue(id)` accept a UUID or a key/identifier (`WEA`, `WEA-12`).
- **`IssueFilter`.** It supports these fields, combined with AND:
  - `team.key.eq`, `number.eq`, `project.id.eq`
  - `priority.in`, `state.name.in`, `state.type.in`, `state.type.nin`
  - `labels.name.in`, `parent.id.eq`, `updatedAt.gte`
  - `title.startsWith`, `projectMilestone.name.eq`
- **Pagination.** `orderBy` accepts `createdAt` or `updatedAt`, both newest first as in Linear. Connections return `nodes` and `pageInfo{hasNextPage endCursor}`. A cursor is an opaque base64 encoding of `(sort value, id)`. `first` defaults to 50 and is capped at 250.
- **Nested connections** (`team.states`, `team.labels`, `issue.comments`, `issue.children`, `project.issues`, `project.projectMilestones`) accept `first` and `after` and use the same shape.
- **Uploads.**
  - `fileUpload(contentType, filename, size)` returns `uploadFile{uploadUrl assetUrl headers{key value}}`.
  - `uploadUrl` is a `PUT {APP_BASE_URL}/uploads/{uuid}?sig=…` URL. It is signed with `APP_SECRET_KEY` and valid for 15 minutes.
  - `assetUrl` is `{APP_BASE_URL}/assets/{uuid}/{filename}`. It can be fetched with a web session or an API key from the same team.
- **Ignored inputs.** `estimate` and `issueEstimationType` are accepted but do nothing: teams report `notUsed`. `sortOrder` is ignored in `issueCreate` and honoured in `issueUpdate`, matching the traces.

### 4. One service layer for every surface

New services in `src/issue_tracker/services/`: `teams.py` (teams, states, the numbering helper), `labels.py`, `comments.py`, `relations.py`, `milestones.py`, `attachments.py` and `api_keys.py`. `IssueService` gains `create_linear_issue` and `update_linear_issue` for the Linear fields, and both write through the same state, status and `updated_at` code.

GraphQL (`src/issue_tracker/graphql/`), the MCP compat tools (`mcp/linear_compat.py`, `0200`) and the web routes call only these services. A test asserts that the GraphQL and MCP modules never import `sqlalchemy` or the repository layer directly.

### 5. Out of scope for MVP

- Networked MCP: the compat tools stay stdio, so they only reach sessions on the dev host.
- Webhooks, subscriptions, cycles, estimates, assignees, due dates and SLA.
- Archive and trash.
- Comment delete.
- Linear data import: that is the next sprint.
- Enforcing a complexity limit.

## Consequences

- One schema migration per layer: `0190` teams and states, `0191` labels and parent, `0192` comments, `0193` relations, `0194` milestones and initiatives, `0196` uploads, `0187` keys. Each is forward-only and backfills data. Each is tested with `alembic upgrade head` on an empty database and on a copy of the live data, taken by `pg_dump` and restored into a throwaway `_test` database.
- Legacy behaviour (the web UI, the existing MCP tools, the `NNNN` display) must stay the same. The whole existing suite must pass after every migration.
- Workflow state moves from the JSON bag to `state_id`. `IssueService.workflow_state` and `update_workflow_state` read and write states. The JSON key is migrated out and no longer written (IT-1).
- A new GraphQL dependency enlarges the image slightly.
- An API key is a long-lived bearer credential. It is hashed at rest, can be revoked, and its `last_used_at` is updated. It never appears in logs, because the request-logging middleware redacts `Authorization` (IT-5).

## Execution Plan (sprint 0180, remaining)

| Step | Issues | Depends on | Can run in parallel |
|---|---|---|---|
| 1 | `0204` ADR review and merge | — | `0186` local dumps, `0195` |
| 2 | `0190` schema: teams, states, number, uuid, description, parent, sort order, `updated_at` | 1 | — |
| 3 | `0187` keys, `0191` labels and parent, `0192` comments, `0193` relations, `0194` milestones and initiatives, `0196` uploads | 2 | Yes. Each has its own migration file and service module, but migrations are merged one after another to keep a linear Alembic chain. |
| 4 | `0197` `/graphql` | 3 | `0200` MCP compat |
| 5 | `0202` trace replay harness | 4 | `0188` web UI parity, `0144`, `0145`, `0152` |
| 6 | Live deploy (owner confirms the SHA) | 5 | — |
| 7 | `0198` endpoint overrides, `0203` live acceptance in each repo, `0199` GitHub poller | 6 | Per repo, run in that repo's session |
| 8 | `0189` pilot and MVP decision | 7 | — |

Steps that need the owner:

- `0176` needs Caddy and AdGuard changes on 192.168.10.10.
- `0186` needs the off-host Kopia copy (WEA-3067).
- `0199` needs a GitHub token on the dev host.
- `0201` and `0203` need the matterhub trace and each repo's session.
- `0189` needs one real sprint and the owner's decision.
- Every live deploy needs the owner to confirm the SHA.
