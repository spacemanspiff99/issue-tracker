# Database Architecture

The MVP uses one central Alembic migration tree in `migrations/` and SQLAlchemy 2.x mappings in `src/issue_tracker/domain/models.py`.

Core invariants:

- Projects allocate one shared local sequence for issues and sprints. For legacy projects, display IDs are four-digit values such as `0001`.
- Categories are project-scoped records. Peer project taxonomy names are never application constants.
- Dependencies reject self-edges in the database and cycles in the service layer.
- Migrations are explicit. App startup does not drop, recreate, truncate, or silently migrate a database.

Two project modes ([ADR 0204](0204-linear-compatible-model.md)):

- **Legacy projects** (`projects.team_id IS NULL`, every project created before 0190):
  - Issues require acceptance criteria before creation.
  - Closing an issue stores immutable close metadata: closed timestamp, originating LLM, actor and close note.
  - Status and workflow state are separate dimensions.
- **Linear-mode projects** (`projects.team_id` set):
  - Issues are numbered per team (`WEA-9001`) from `teams.next_number`. They still take a `sequence` from the project's shared counter, which keeps the per-project constraints intact.
  - `state_id` points at a team workflow state, and the service layer derives `status` from the state type.
  - Reopening clears `closed_at` and `closed_by`. Append-only `issue_events` rows are the close history.
  - Acceptance criteria are not required: the description carries them.
- **Enforcement.** A CHECK constraint (`ck_issues_linear_fields`) keeps `team_id`, `number` and `state_id` all NULL or all set. `IssueService` refuses Linear-mode issues, and `LinearIssueService` (`services/teams.py`) refuses legacy ones, so each mode has one writer.

Validation:

```bash
docker compose -f deployment/docker-compose.local.yml run --rm app alembic upgrade head
docker compose -f deployment/docker-compose.local.yml run --rm app python -m pytest tests/unit tests/integration
```
