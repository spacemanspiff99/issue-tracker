# ADR 0204: Linear-Compatible Model And GraphQL Subset

Status: proposed, revision 2 (2026-12-08). Sprint `0180`, issue `0204`. Tier: `deep`.

Inputs:

- The trace fixtures `tests/fixtures/linear_traces/weather-app.jsonl` and `relay67.jsonl`.
- The weather-app client `spacemanspiff99/vibecoding:scripts/linear.py`.
- The 2026-11-17 interviews recorded in `documentation/sprints/0180-mvp-linear-replacement.md`.

The GraphQL contract is committed as SDL: [`src/issue_tracker/graphql/schema.graphql`](../../src/issue_tracker/graphql/schema.graphql).

Revision 2 answers the first Opus review (CHANGES REQUIRED, 2026-12-08). The main change is that the existing tracker projects are **not** moved into the new model for the MVP. A mapping table at the end shows each review blocker and how it is resolved.

## Context

weather-app, relay67 and matterhub drive Linear from Python scripts. The scripts send GraphQL to `https://api.linear.app/graphql` with a raw API key in `Authorization`. relay67 sessions also call the claude.ai Linear MCP tools. These repos run on other hosts, so an HTTP API secured by a key is the main interface. The scripts must keep working when only the endpoint and the key change.

The existing tracker model is a different shape:

- Each project has one sequence shared by its issues and sprints (`NNNN`).
- An issue has a `status` enum (`backlog`, `in-progress`, `done`, `cancelled`).
- An issue also has an independent `workflow_state`. It is stored at `labels.custom_fields.workflow_state`, or derived by `issue_workflow_state()`, and its values are limited to `WORKFLOW_STATE_ALIASES`.
- The `issues.labels` JSON metadata bag also holds `items`, `story`, `milestone` and `custom_fields`.
- Comments are `issue_events` rows.
- Dependencies (`issue_dependencies`) are the only kind of relation.

Status and workflow state are two separate dimensions. For example, live data has 4 closed issues whose stored workflow state is `ready-for-codex`, and `closed` covers both done and cancelled. A single Linear state type cannot represent both dimensions without losing data.

## Decision

### 1. Two project modes; legacy projects are untouched

- **Teams.** New table `teams`, with `id`, `uuid`, `key` (unique, upper case), `name`, `next_number` and `default_state_id`.
- **Linear projects.** `projects` gains a nullable `team_id`.
  - A project with a team is a **Linear project**.
  - A project without one (every existing project, and any project created through the current web form or MCP) is a **legacy project**.
- **Legacy projects** keep all current tables, behaviour, invariants and code paths: the shared `NNNN` sequence, required acceptance criteria, immutable close metadata, the JSON metadata bag, `issue_dependencies`, and `issue_events` comments.
  - No legacy data is rewritten or backfilled except two additive columns (`uuid` and `updated_at`, below).
  - Legacy projects are not visible through GraphQL or the compat MCP tools.
  - A later sprint may migrate them, and that migration needs its own ADR.
- **Linear projects** use the new tables below. Their issues are created and updated only through services that check the mode. Legacy-only operations refuse Linear issues, and Linear-only operations refuse legacy issues. Each refusal is a `DomainError` with a clear message. So each dimension has exactly one source of truth.

### 2. Linear-project data

**Issue numbers**
- `issues` gains `team_id` and `number`, both nullable and both set only for Linear issues, with a unique constraint on `(team_id, number)`. Legacy rows keep NULL in both. NULLs never conflict in PostgreSQL or SQLite, so a database with many legacy projects migrates cleanly.
- The identifier is `{team.key}-{number}`. The number is allocated from `teams.next_number` under a row lock (`SELECT … FOR UPDATE` on PostgreSQL).
- `issues.sequence` keeps coming from `project.next_sequence`, which issues and sprints still share. The issue's slug uses it as it does today. It is internal for Linear projects and never shown. That keeps the per-project sequence and slug constraints intact.
- **Reserved range.** Team `WEA` starts at `next_number = 9001`, configured when the team is created (`0188`). Linear's WEA counter is about 3,100. The post-MVP import keeps the original Linear numbers, which are below 9001, so pilot issues never collide with imported ones. The import refuses any Linear number of 9001 or more, and the owner moves the range if Linear gets close to it before cutover.

**Workflow states**
- New table `workflow_states`, with `uuid`, `team_id`, `name`, `type`, `position` (float) and `color`. `type` is one of `triage`, `backlog`, `unstarted`, `started`, `completed`, `canceled` or `duplicate`. Names are unique per team regardless of case.
- Linear issues have a non-null `state_id` (the column is nullable at the database level, because legacy rows leave it NULL). The service layer is the only writer of `status` for Linear issues, which it derives from the state type:

  | State type | `status` |
  |---|---|
  | triage, backlog, unstarted | backlog |
  | started | in-progress |
  | completed | done |
  | canceled, duplicate | cancelled |

- `issueCreate` without `stateId` uses `teams.default_state_id`. `issueCreate` without `projectId` is rejected, because every issue belongs to a project.
- **Database checks (IT-1).** A CHECK constraint requires `team_id`, `number` and `state_id` to be either all NULL (legacy) or all set (Linear). The service layer also checks that an issue's team matches its project's team.
- **Legacy views.** Until `0188`, legacy saved views, `next_action` and the existing MCP search exclude Linear projects. Otherwise they would show Linear issues as `needs-processing`, because their acceptance criteria are empty.
- **Database guide.** `0190` updates `documentation/architecture/database.md` so the "close metadata is immutable" and "acceptance criteria are required" invariants apply to legacy projects only.
- Seed for `WEA`, created in `0188`:

  | State | Type |
  |---|---|
  | Pending (default) | backlog |
  | Planned | unstarted |
  | In Progress | started |
  | In Review | started |
  | Merged | started |
  | UAT | started |
  | Done | completed |
  | Canceled | canceled |
  | Duplicate | duplicate |

**State transitions**
- Moving into a `completed`, `canceled` or `duplicate` state sets `closed_at` and `closed_by` (the actor, see §5). GraphQL derives `completedAt` (completed type) and `canceledAt` (canceled or duplicate type) from `closed_at` and the state type, so no extra columns are needed.
- Moving back to a non-terminal state (reopening) is allowed, as in Linear. It clears `closed_at` and `closed_by`.
- Every transition writes an append-only `issue_events` row with the actor, the old state and the new state. That row, not the issue columns, is the immutable close record for Linear issues. The legacy rule that close metadata is immutable still applies to legacy issues.
- `originating_llm` is not required for Linear issues.
- Moving into a `duplicate` state requires an existing `duplicate` relation from that issue. Without one the move is rejected, which matches trace line 39.

**Priority**
- Linear integers map to the stored strings through one domain function: `0=none`, `1=urgent`, `2=high`, `3=normal`, `4=low`.
- `normal` stays the stored spelling, and `priorityLabel` shows `Medium` for it.

**Other new issue columns** (set for Linear issues)
- `description` (markdown).
- `parent_id`: an issue in the same team, with no cycles.
- `sort_order` (float).
- `milestone_id`, added in `0194`.

**Columns added to all issues**
- `uuid`, backfilled with `uuid4` for every row.
- `updated_at`, backfilled from `created_at` and maintained by the service layer for every write.

These two columns are purely additive and don't change legacy behaviour.

**Acceptance criteria and description**
- `acceptance_criteria` stays non-null. Linear issues store `""` there, and their description is the only body.
- These repos keep acceptance criteria inside the description and gate on them themselves (`linear.py`, WEA-2034).

### 3. New tables (all Linear-only, all with a `uuid`)

| Table | Shape and rules |
|---|---|
| `labels`, `issue_label_links` | Team-scoped: `uuid`, `team_id`, `name`, `color`, `description`. Names are unique per team regardless of case, and the service rejects duplicates. The ORM relationship is `Issue.label_links`, because `Issue.labels` remains the JSON column. |
| `comments` | `uuid`, `issue_id`, `body`, `author_kind` (`user`, `api_key` or `bot`), `author_name`, `created_at`, `updated_at`. Order is `(created_at, id)`, newest first by default. Edits come from MCP `save_comment` with an id and are recorded in `issue_events`. There is no delete. **GraphQL author mapping:** `user` and `api_key` authors produce `user{id name displayName email:null}` with `botActor: null`. `bot` authors (for example the GitHub poller) produce `user: null` and `botActor{name}`. |
| `issue_relations` | `uuid`, `issue_id`, `related_issue_id`, `type` (`blocks`, `related` or `duplicate`). Each `(issue_id, related_issue_id, type)` triple is unique, so a second create is an error, as in Linear. Both issues must be in the same team. `relations` lists the edges where the issue is the source; `inverseRelations` lists the edges where it is the target. `issueRelationDelete` removes the edge from both views. The cycle check covers `blocks` only. Legacy `issue_dependencies` and the `issue_add_dependency` MCP tool keep their current contract. |
| `project_milestones` | `uuid`, `project_id`, `name`, `description`, `target_date`, `sort_order`. Names are unique per project and compared case-sensitively. Issues reference them through `milestone_id`. |
| `initiatives`, `initiative_projects` | `uuid`, `team_id`, `name`, `description` (at most 255 characters, as in Linear), `content` (markdown), `status` (Proposed, Planned, Active, Completed or Canceled, matching `linear.py` `_INITIATIVE_STATUSES`), `target_date`. Initiatives are scoped to a team. Linking a project from another team is rejected, and linking a project twice succeeds without change. |
| `uploads`, `attachments` | `uploads`: `uuid`, `team_id`, `filename`, `content_type`, `size`, `status` (pending or stored), `storage_path`, `created_at`. `attachments`: `uuid`, `issue_id`, `title`, and either `upload_uuid` or an external `url`. Asset URLs are built when they are rendered from `APP_BASE_URL`, never stored, so a later change of base URL (`0176`) cannot break them. |
| `api_keys` | `uuid`, `name`, `team_id`, `prefix` (the first 8 characters), `key_hash` (a unique index on the SHA-256 hex digest), `created_at`, `last_used_at`, `revoked_at`. |

### 4. GraphQL at `POST /graphql`

**Library and schema**
- The library is `graphql-core` 3.2, a new runtime dependency installed by the Docker image build.
- The schema is the committed SDL, using Linear's exact type, field, argument, input and variable types. That matters because graphql-core rejects a variable whose type differs from the one declared for its argument.
- Resolvers are plain functions over the service layer. Fields that return lists are batch-loaded per request.

**Scalar output**
- A custom `Float` serializer emits whole-number values as JSON integers. So `priority`, `number`, `position` and `sortOrder` come back as `3` and `9001`, as Linear sends them, never `3.0`. `linear.py` prints `P{priority}`.
- `DateTime` values are ISO 8601 UTC with milliseconds and `Z` (`2026-12-08T06:21:55.123Z`). `linear.py` sorts on the `updatedAt` string.
- `0202` asserts both rules.

**Ordering and pagination**
- Every connection returns newest first by its `orderBy` field (default `createdAt`). `after` continues in that order.
- Cursors are an opaque base64 encoding of `(sort value, id)`.
- `first` defaults to 50 and is capped at 250.

**Filters**
- `IssueFilter` supports exactly the fields declared in the SDL, combined with AND.
- `DateTimeOrDuration` accepts an ISO date or datetime, or a negative ISO-8601 duration such as `-P7D`, as in Linear.

**Identifiers and URLs**
- `issue(id)`, `team(id)` and `project(id)` accept a UUID or a key: `WEA-9001`, `WEA`, or an exact project name for projects.
- An unknown id, or one from another team, is returned as an error with `extensions.code = "NOT_FOUND"` and `data: null`. The scripts handle that: relay67 checks for a null issue, and `linear.py` exits on errors. This is believed to match Linear but has not been checked. `0203` confirms it against Linear, and the `0202` expectations for relay67 trace lines 9 and 20 are written as this error.
- `Issue.url` is `{APP_BASE_URL}/i/{identifier}`. A comment URL is that plus `#comment-{uuid}`. The `/i/{identifier}` web route redirects to the issue page and is added in `0197`. An identifier whose number is past 32 bits, including one with thousands of digits, is `NOT_FOUND` (a 404 on `/i/`). Leading zeros are ignored.
- **Project ids (decided in `0197`).** `projects` has no `uuid` column. A project's GraphQL `id` is `uuid5(uuid5(NAMESPACE_URL, "issue-tracker:project"), str(projects.id))` (`project_public_id` in `services/teams.py`), so no migration is needed. Properties:
  - The id is stable for the life of the row.
  - It is the same in dev, UAT and live for the same row id. A data refresh therefore keeps project ids valid in the target.
  - It is predictable from the row id, and so it is not a secret. That is safe because every lookup is team-scoped: a guessed id from another team is `NOT_FOUND`, the same as an unknown id.
  - If projects ever gain a stored `uuid`, it must be backfilled with this value so that ids held by scripts keep working.

**Authentication**
- The key is sent in `Authorization`, either raw or as `Bearer <key>`.
- A missing, unknown or revoked key returns HTTP 401 with `{"errors":[{"message":"Authentication required","extensions":{"code":"AUTHENTICATION_ERROR"}}]}`.
- Session cookies are not accepted at `/graphql`, so it has no CSRF surface.

**Team scope**
- The key's team comes from the request context and is never taken from arguments. Every resolver and service call is filtered by it: teams (only its own), projects, issues, states, labels, milestones, comments, relations, uploads, attachments and initiatives.
- Cross-team ids return `NOT_FOUND`.
- `viewer` returns the key's name.

**Errors**
- Query and validation errors return HTTP 200 with `errors[]`, like Linear.
- Fields, filters or arguments missing from the SDL fail validation.

**Query limits (added in the `0197` reviews)**
- The type graph has cycles (`Issue.team → Team.projects → Project.issues → Issue.team`), and text fields have no length cap. So `graphql/limits.py` measures every operation before anything executes and before graphql-core's own validation rules run, and refuses the document with `extensions.code = "QUERY_TOO_COMPLEX"` (HTTP 200) when any of these is true:
  - **Depth over 10** nested fields, with fragments expanded.
  - **More than 64 response keys** (fields or aliases) in one selection set, counted after the fragments and inline fragments spread into it are merged. This stops alias floods.
  - **Worst-case cost over 60,000**:
    - Every field costs 1 per parent object, whether it is a leaf value (scalar, enum, `__typename`) or an object.
    - A connection's `nodes` holds its `first` objects per connection: clamped to 0..250, 50 when omitted, 250 when not an integer.
    - A field that runs its own query per parent object costs 100 more each time. That covers root fields, mutations, `Team.states`, `labels`, `projects`, `Project.issues`, `projectMilestones` and `Initiative.projects`. Batch-loaded issue connections do not.
    - Aliases count separately, and a fragment counts each time it is spread.
  - **More than 10,000 selections** (fields, fragment spreads and inline fragments) examined while measuring, counted across all operations of the document.
  - **More than 15,000 tokens** in the document (comments included). The parser stops there. The largest trace document has 89 tokens.
- Measuring is bounded per document: every selection examined draws on the one 10,000 budget, so the work does not grow with the number of operations. Within an operation each fragment is measured once per (type, page size) and reused, and costs saturate just past the ceiling. A fragment doubling chain is refused in milliseconds.
- graphql-core's rules then see only documents within these limits. `OverlappingFieldsCanBeMerged`, the introspection depth rule and fragment reuse have budgets of their own in graphql-core 3.2.15, which is the required minimum (3.2.7 added the introspection rule; earlier 3.2 releases have validation denial-of-service bugs).
- **Why these numbers.** They were measured over all 270 operations the `0202` replay sends:
  - The most expensive real query is relay67 `set_linear_states.py` (lines 4-6), at **46,001**: `issues(first:100)` with `labels` and `inverseRelations{issue{state}}` left at the default 50.
  - Next is `linear.py list --all`, at 28,101.
  - 60,000 keeps the heaviest query with about 30% headroom.
  - The 100-per-query weight caps a request at 600 per-parent queries.
  - The deepest real query (relay67 `next_session.py`) has depth 9. No real selection set has more than 9 keys.
- **Response size.** Cost bounds the number of values, not their size, because descriptions and comment bodies are unbounded. Execution therefore counts what will be sent: each value as escaped JSON, plus its response key. It stops a response that passes 8 MiB, which then returns `data: null` and one error with code `RESPONSE_TOO_LARGE`. A mutation that already committed stays committed; mutation payloads are small.
- **Large text is read only on request.** `services/text_loading.py` leaves descriptions, comment bodies and the other unbounded text columns out of every SELECT of a `/graphql` request. A connection reads the columns its query selects with one query for the page, after checking their total size in SQL, so text that cannot fit in the response is not read. Single objects (`issue(id)`, mutation payloads) load them one at a time. Web pages, stdio MCP and the CLI are unchanged.
- The request body is read with a streaming 2 MiB cap: a larger declared `Content-Length`, or a chunked body that passes 2 MiB, gets a 413 without the whole body being buffered. `labelIds` may name at most 100 labels per mutation.

**Ignored inputs**
- `estimate` is accepted and ignored, and `issueEstimationType` is `notUsed`.
- `sortOrder` is ignored on create and honoured on update.

**Uploads**
- `fileUpload` checks the declared `contentType` against an allowlist: `image/png`, `image/jpeg`, `image/gif`, `image/webp` and `application/pdf`. SVG is excluded. It also checks `size` against a 25 MB limit.
- It records a pending upload with the key's `team_id` and returns:
  - `uploadUrl = {APP_BASE_URL}/uploads/{uuid}?exp=…&sig=…`
  - `headers = [{key:"Content-Type", value:<contentType>}]`
  - `assetUrl = {APP_BASE_URL}/assets/{uuid}/{filename}`
- `sig` is an HMAC-SHA256 over `uuid|exp|content_type|size`, using a key derived from `APP_SECRET_KEY` with the purpose label `upload-url-v1`. Links expire after 15 minutes.
- The `PUT` does all of the following:
  - Verifies the signature and expiry.
  - Requires the signed `Content-Type`.
  - Streams to disk while enforcing the signed size, and rejects the upload on any mismatch.
  - Rejects an upload whose status is no longer `pending`, so each URL works once.
- `attachmentCreate` with one of this tracker's own asset URLs checks that the upload's team matches the issue's team. External URLs are stored as given.
- Files go under `UPLOAD_DIR`, a path on a named volume that the backups include (`0186`/`0196`).
- `GET /assets/…` requires a web session or an API key from the upload's team. Responses carry `X-Content-Type-Options: nosniff` and `Content-Security-Policy: default-src 'none'`. Images are served inline; PDFs are served with `Content-Disposition: attachment`.
- The uvicorn access log stays off (`--no-access-log`, `deployment/Dockerfile`). The request log records the route template, never the query string, so `sig` values are not logged.

### 5. Actors

- Writes through GraphQL record the actor `api-key:<key name>`.
- Writes through the compat MCP tools record `mcp`.
- Writes through the GitHub poller (`0199`) record `bot:github`, and those comments render as `botActor`.

### 6. MCP compat tools (`0200`)

These tools are registered next to the existing tools and use Linear MCP names and argument keys. They call the same services as GraphQL. stdio MCP runs with full access and has no team scope: it is reachable only through `docker exec` on the dev host, which is already full trust.

| Tool | Arguments | Default output (compact) |
|---|---|---|
| `list_teams` | — | `[{id,key,name}]` |
| `list_projects` | `team?`, `query?`, `limit=20` | `[{id,name,team}]` |
| `list_issues` | `team?`, `project?`, `query?` (title substring), `state?`, `label?`, `priority?`, `createdAt?`/`updatedAt?` (ISO duration such as `-P7D`, or a date), `limit=20` (at most 100), `cursor?` | `{issues:[{identifier,title,state,priority,url}], nextCursor}`. No descriptions. |
| `get_issue` | `id` (identifier or uuid), `includeRelations=false` | Full description; relations only when requested; never comments. |
| `save_issue` | `id?` (absent means create); `team`, `project`, `title`, `description`, `priority`, `state` (by name), `labels` (names), `milestone` (name), `parentId`; `relatedTo`, `blocks`, `blockedBy`, `removeBlocks` (identifiers) | `{identifier,url,state}` |
| `list_comments` | `issueId`, `limit=10` (at most 50), `orderBy=createdAt`, `cursor?` | `{comments:[{id,createdAt,author,body}], nextCursor}`, newest first. Bodies are complete, because continuation prompts depend on them; the token cost is bounded by `limit`. |
| `save_comment` | `issueId` + `body` (create), or `id` + `body` (edit) | `{id,url}` |
| `list_milestones` | `project` | `[{id,name,targetDate}]` |
| `save_milestone` | `project`, `name`, `description?`, `id?` | `{id,name}` |

- **`save_issue.patch`.** The meaning of the Linear MCP `patch` argument is not recorded in the traces, so `0200` first captures the exact Linear MCP tool schemas from a relay67 session. That is listed as an owner/session step. Until then, `patch` returns an "unsupported argument" error and is never applied loosely.
- `get_issue` and `list_issues` accept `fields`, which narrows the output to the listed keys. `list_issues` accepts `includeArchived` and ignores it, since nothing is archived. Prompts that pass either argument keep working (relay67 trace lines 49 and 50).
- **Out of scope:** `get_initiative` and `list_release_pipelines`, each used once.
- `save_milestone` uses `MilestoneService.create` and `update`. GraphQL has no milestone mutation because no trace uses one.

### 7. Secrets and transport (IT-5)

**Live `APP_SECRET_KEY`**
- The live tracker currently runs with the committed default `APP_SECRET_KEY`, so session cookies can be forged today. Before the first live deploy that includes `0187` or `0196`, the owner sets a random secret in `/home/akun/issue-tracker-live/live.env`. Changing it logs everyone out once.
- The app refuses to create API keys or upload URLs while the secret is the default, and logs a warning at startup. `/health` stays unauthenticated and does not report the secret's state.
- This is filed now as an urgent owner item. It does not wait for step 6, because session cookies can be forged today.
- The signing key for uploads is derived from the secret, never used directly.

**HTTPS**
- Keys from other hosts would cross the LAN in clear text over HTTP. `0198` (pointing the repos at this tracker) and `0203` (live acceptance) therefore depend on `0176` (HTTPS), unless the owner records explicit acceptance of LAN HTTP for the pilot.

**Key handling**
- Keys are shown once, when created.
- Only the SHA-256 hash is stored, and lookup uses the unique hash index.
- `last_used_at` is updated at most once a minute.
- Neither the request log nor GraphQL error handling ever logs headers, variables or query text. A test asserts that a key does not appear in the captured logs after both a successful and a failing request.
- `api_keys` is excluded from recovery bundles and JSON exports.

### 8. One service layer

New modules in `src/issue_tracker/services/`: `teams.py` (teams, states, numbering, state transitions), `linear_issues.py`, `labels.py`, `comments.py`, `relations.py`, `milestones.py`, `initiatives.py`, `uploads.py` and `api_keys.py`.

GraphQL (`src/issue_tracker/graphql/`), the MCP compat tools (`mcp/linear_compat.py`) and the web routes call only these services. A test asserts that the GraphQL and MCP modules never import `sqlalchemy`, `issue_tracker.repositories` or `issue_tracker.domain.models` for writes.

### 9. Out of scope for MVP

- Migrating legacy projects into teams.
- Networked MCP.
- Webhooks, subscriptions, cycles, estimates, assignees, due dates and SLA.
- Archive and trash.
- Comment delete.
- Enforcing a complexity limit.
- The Linear data import, which is the next sprint.

## Migrations

| Issue | Migration (forward-only, additive) |
|---|---|
| `0190` | `teams`, `workflow_states`, `projects.team_id`, and the `issues` columns `uuid` (backfilled), `updated_at` (backfilled), `team_id`, `number`, `state_id`, `description`, `parent_id`, `sort_order` |
| `0191` | `labels`, `issue_label_links` |
| `0192` | `comments` |
| `0193` | `issue_relations` |
| `0194` | `project_milestones`, `issues.milestone_id`, `initiatives`, `initiative_projects` |
| `0196` | `uploads`, `attachments` |
| `0187` | `api_keys` |

- No migration rewrites, drops or renames an existing column or table. Each one asserts that the row counts of `projects`, `issues`, `sprints` and `issue_dependencies` are unchanged.
- Each is tested twice:
  - with `alembic upgrade head` on an empty database;
  - against a restored copy of the live dump in the throwaway `postgres-test` service, or an isolated compose project with a unique name. The test checks that every existing issue's `status` and `issue_workflow_state()` are identical before and after. The dump stays out of git.
- Migrations merge one at a time, so the Alembic chain stays linear.

## Execution Plan (sprint 0180, remaining)

| Step | Issues | Depends on | Parallel with |
|---|---|---|---|
| 1 | `0204` ADR re-review and merge | — | `0186` PR, `0195` |
| 2 | `0190` teams, states and issue columns | 1 | — |
| 3 | `0191` labels, `0192` comments, `0193` relations, `0194` milestones and initiatives, `0196` uploads, `0187` keys | 2 | Yes, as separate modules. Migrations merge one at a time. |
| 4 | `0197` `/graphql` together with `0202` trace replay (the replay is its acceptance test) | 3 | `0200` MCP compat |
| 5 | `0188` web UI: WEA team, the three projects, states, the reserved range, key management, Linear issue pages; then `0144`, `0145`, `0152` | 3 (keys and states) | 4 |
| 6 | **Owner:** set the live `APP_SECRET_KEY`; confirm the live deploy SHA | 4, 5 | — |
| 7 | Live deploy, then the first scheduled dump is recorded (`0186`) | 6 | — |
| 8 | **Owner:** `0176` HTTPS, or recorded acceptance of LAN HTTP; GitHub token for `0199`; matterhub traces (`0201`) | 7 | — |
| 9 | `0198` endpoint overrides, `0203` live acceptance (each repo's session), `0199` GitHub poller | 8 | Per repo |
| 10 | `0189` relay67 pilot sprint and the owner's MVP decision. Before it, `0202` is re-run with the matterhub traces, or the owner waives matterhub. | 9 | — |

Owner-blocked steps:

- Step 6: the live secret and the deploy SHA.
- Step 8: Caddy and AdGuard (`0176`), or accepting LAN HTTP; the GitHub token; the matterhub traces.
- `0186`: the Kopia off-host copy (WEA-3067).
- `0200`: the Linear MCP tool schema capture.
- `0189`: one real sprint and the decision.

## Review Resolution (revision 1 to revision 2)

| Review blocker | Resolution |
|---|---|
| A workflow_state backfill would corrupt closed issues; `closed` covers two statuses | Legacy issues are not moved onto states (§1). There is no backfill, and status and workflow state stay as they are. Each migration asserts they are unchanged. |
| `(team_id, number)` uniqueness fails with more than one legacy project | Legacy rows keep a NULL team and number (§2). |
| The shared NNNN sequence breaks in Linear teams | `sequence` still comes from the project sequence it shares with sprints. `number` is separate (§2). |
| WEA numbers would collide on import | Reserved range starting at 9001, plus an import rule (§2). |
| Close metadata and reopen are undefined | Transition rules, an append-only event record, and reopen allowed for Linear issues only (§2). |
| `items` and `milestone` would have two sources of truth | Legacy keeps the JSON bag, and Linear issues use only the new tables. Mode checks reject crossing over (§1). |
| GraphQL surface gaps (initiatives, `Team.projects`, `Project.state` and `teams`, comment author, ordering, url, team, variable types, default state) | Committed SDL, ordering rule, author mapping, URL route, `default_state_id` (§2–4). |
| Default live secret; derived signing key; HTTPS before keys leave the host | §7 and execution-plan steps 6 and 8. |
| Uploads without a team; initiatives without scope; signing, MIME and serving rules | `uploads.team_id`, team-scoped initiatives, full upload rules (§3–4). |
| MCP compact output and the tool contract | §6. |
| Plan inconsistencies for `parent_id`, `milestone_id`, `0176`, the secret and `0201` | Migration table and execution plan above. |
