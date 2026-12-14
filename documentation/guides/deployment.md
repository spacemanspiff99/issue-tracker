# Deployment Guide

Use `deployment/docker-compose.app.yml` when PostgreSQL is external. Provide environment variables through your deployment system or an uncommitted `.env` file.

Required variables:

- `DATABASE_URL`
- `APP_SECRET_KEY`
- `APP_BASE_URL`
- `ADMIN_USERNAME`
- `SESSION_COOKIE_SECURE`
- `MCP_ENABLED`
- `LOG_LEVEL`

Optional pipeline variable: `APP_HEALTHCHECK_URL`. `deployment/scripts/remote-compose-deploy.sh` curls it from the target host after startup. It defaults to `$APP_BASE_URL/health`. The app deploy workflow sets it to `http://<host>:8000/health`, because `APP_BASE_URL` is the public HTTPS proxy hostname, which the target host may not resolve or trust.

Optional first-run variable:

- `ADMIN_INITIAL_PASSWORD`

Apply migrations explicitly before starting or updating the app:

```bash
docker compose -f deployment/docker-compose.app.yml run --rm app alembic upgrade head
docker compose -f deployment/docker-compose.app.yml up -d
```

Verify health after migrations and startup:

```bash
curl -fsS "$APP_BASE_URL/health"
```

The app never auto-drops, recreates, truncates, or silently migrates production databases.

## Release Data Safety Rules

Release updates may run forward-only Alembic migrations, but they must not delete existing tracker data as part of normal deploy. Treat data changes as release-critical:

- Take a PostgreSQL backup before running migrations on UAT or production-like hosts.
- Run only `alembic upgrade head` during deploy. Do not run downgrade, drop, truncate, reset, or recreate commands in a release pipeline.
- If the backup cannot be created or copied to the host backup folder, stop the deployment before migration.
- Verify `/health` after migration and startup.
- Keep backups outside git under the host deployment backup folder.
- Use a reviewed migration for schema/data transforms; do not hide destructive cleanup in app startup.

The local runner pipeline creates a compressed custom-format `pg_dump` before migrations:

```text
<deploy_path>/deploy-backups/<sha>-<timestamp>/pre-migration.dump
```

Restore is intentionally manual. Inspect the target and use PostgreSQL tools such as `pg_restore` from a known-good backup; do not add automatic restore or rollback that could overwrite live data without human approval.

## Local UAT Deploy (No Runners)

UAT deploys run from the dev host itself. No GitHub Actions runner or SSH is involved:

```bash
git fetch origin
sha=$(git rev-parse origin/dev)          # exact pushed commit to deploy
DEPLOY_DRY_RUN=1 deployment/scripts/local-uat-deploy.sh "$sha"   # guards only, no changes
deployment/scripts/local-uat-deploy.sh "$sha"                    # deploy after explicit approval
curl -fsS http://192.168.10.20:8100/health
```

`local-uat-deploy.sh` runs `remote-compose-deploy.sh` with `TARGET_MODE=local`. It refuses any SHA that is short, missing locally, or not on a pushed remote branch. It also refuses when `TARGET_HOST` is not an address of this machine or the hostname is not `dev.it.462111.xyz`, along with all of the co-hosting guards below. The release is built from `git archive <sha>`, so uncommitted changes in the dev checkout are never deployed. It then runs the test suite and ruff, takes a pre-migration UAT backup, runs `alembic upgrade head`, then checks `/health`, runs MCP smoke and browser UAT inside the UAT stack.

## Live Tracker Deploy (Issue 0185)

The live tracker (`http://192.168.10.20:8000`, `dev.it.462111.xyz`) is the backlog that other projects depend on. It runs a SHA-pinned release, not a checkout:

```bash
git fetch origin
sha=$(git rev-parse origin/dev)          # must already be merged into dev through the review gate
DEPLOY_DRY_RUN=1 deployment/scripts/live-deploy.sh "$sha"   # guards only, no changes
deployment/scripts/live-deploy.sh "$sha"                    # deploy after explicit owner approval
curl -fsS http://192.168.10.20:8000/health                  # reports "deployed_sha": "<sha>"
```

Agents must pass the literal 40-character SHA; the guard hook blocks `"$sha"` and `$(...)` arguments.

`live-deploy.sh` unpacks `git archive <sha>` under `/home/akun/issue-tracker-live/releases/` and points `current` at it. It refuses a SHA that is not an ancestor of `origin/dev`. The stack keeps compose project `deployment`, so the existing `issue-tracker-postgres` container and the `deployment_issue_tracker_pgdata` volume are reused and no data moves. It runs the tests and ruff (on SQLite, never the live database), takes a `pg_dump` into `/home/akun/issue-tracker-live/deploy-backups/<release>/` (not mounted into the app container), runs forward migrations, restarts the app, and fails unless `/health` reports the deployed SHA. Browser UAT never runs against live, because it writes test data. Exports and backups live in `/home/akun/issue-tracker-live/{exports,backups}`, outside the release, so they survive redeploys. Optional config such as a real `APP_SECRET_KEY` goes in `/home/akun/issue-tracker-live/live.env`, which is outside any checkout and never committed.

Rollback: redeploy the previous SHA. Migrations are forward-only, so a release that added a migration rolls back by a new forward fix, or by restoring the pre-deploy dump through `/data-refresh`.

Never pass only `-p deployment` to compose by hand. Without `POSTGRES_CONTAINER_NAME=issue-tracker-postgres APP_HTTP_PORT=8000` as well, compose would resolve the dev defaults (port 8001, `issue-tracker-dev-postgres`) inside the live project.

### Scheduled backups (issue 0186)

The live stack runs a `db-backup` service (compose profile `backup`). `remote-compose-deploy.sh` enables that profile only when `DEPLOY_ENVIRONMENT=live`, so UAT and the dev stack never start it. The service runs `deployment/scripts/pg-dump-loop.sh` in `postgres:16-alpine` as uid 1000:
- Every hour it checks whether a dump newer than 24 hours exists (`BACKUP_INTERVAL_SECONDS`). If none does, it writes `pg_dump -Fc` to `/home/akun/issue-tracker-live/backups/db/issue-tracker-<UTC stamp>.dump`.
- It checks each dump with `pg_restore --list` before renaming it into place, then updates `backups/db/LAST_SUCCESS`.
- A failed dump leaves no file behind and is retried an hour later.
- Retention always keeps the 30 newest dumps (`BACKUP_KEEP_MIN`). Older dumps are deleted only once they are more than 35 days old (`BACKUP_RETENTION_DAYS`).

This is in addition to the pre-migration dump that every deploy writes to `deploy-backups/<release>/`.

Check it: `docker logs deployment-db-backup-1 --tail 5` and `cat /home/akun/issue-tracker-live/backups/db/LAST_SUCCESS`.

Off-host copy: the owner's Kopia server snapshots `/home/akun/issue-tracker-live/backups/` and `deploy-backups/`. That is tracked outside this repo as WEA-3067. Until a Kopia restore has been proven, these dumps are local only.

Restore drill, into a throwaway container and never into the live database:

```bash
docker run -d --rm --name it-restore-drill -e POSTGRES_PASSWORD=drill -e POSTGRES_USER=drill -e POSTGRES_DB=drill_test \
  -v /home/akun/issue-tracker-live/backups/db:/backups:ro postgres:16-alpine
docker exec it-restore-drill pg_restore --no-owner -U drill -d drill_test /backups/<dump file>
# compare row counts for projects, issues, sprints, sprint_issues, issue_events against live, then:
docker stop it-restore-drill
```

#### Uploads (issue 0196)

Uploaded files (ADR 0204 §4) are stored under `UPLOAD_DIR=/app/data/uploads`, on the named volume `issue_tracker_uploads`. Compose prefixes it with the project name, so the live volume is `deployment_issue_tracker_uploads` and is separate from dev and UAT. The live volume is created empty by the first owner-approved live deploy that includes `0196`. No existing live volume or data changes before then.

- Files are named by upload uuid only. The database row (`uploads`) holds the team, the sanitised filename, the content type and the size, so a file restore must be paired with the dump from the same day.
- `db-backup` mounts the volume read-only and, on every hourly check, copies new files into `/home/akun/issue-tracker-live/backups/uploads/`. That directory is under the Kopia-snapshotted `backups/`. Stored uploads are write-once, so the mirror only adds files and never deletes or overwrites them. Look for `uploads mirror ok` in `docker logs deployment-db-backup-1`.
- Restore drill: copy the mirrored files into a throwaway volume (`docker run --rm -v <scratch volume>:/u -v /home/akun/issue-tracker-live/backups/uploads:/b:ro alpine cp -a /b/. /u/`), never into the live volume.

Restoring a dump into the live database is a destructive data operation: use `/data-refresh` with its `CONFIRM OVERWRITE` gate. Recorded drills: [`documentation/uat/2026-12-08-0186-restore-drill.md`](../uat/2026-12-08-0186-restore-drill.md).

### First cutover from the checkout (one time)

Until the first `live-deploy.sh` run, the live tracker still runs from the original checkout `/home/akun/issue-tracker` (project `deployment`, bind-mounted `src/`, exports and backups under the checkout). Run the first live deploy promptly after merging 0185:

1. Record `curl -fsS http://192.168.10.20:8000/health` and row counts for projects, issues, and sprints.
2. Copy the existing app data so the live app still sees it: `mkdir -p /home/akun/issue-tracker-live && cp -a /home/akun/issue-tracker/exports /home/akun/issue-tracker/backups /home/akun/issue-tracker-live/`.
3. Dry run, then deploy the merged SHA (owner confirmation). The script takes the pre-deploy dump before it touches anything.
4. Verify `/health` reports `deployed_sha`, the row counts match, and the MCP server (`docker exec -i deployment-app-1 ...`) answers.

Rollback for the first cutover, if step 3 or 4 fails: from `/home/akun/issue-tracker` on a pre-0185 commit (for example `0565698`), run `COMPOSE_PROJECT_NAME=deployment POSTGRES_CONTAINER_NAME=issue-tracker-postgres APP_HTTP_PORT=8000 docker compose -f deployment/docker-compose.local.yml up -d app`. That recreates the checkout-bound app on the same container and volume. The release does not change data unless it adds a migration; 0185 adds none.

Production is moving to k3s with a shared PostgreSQL. See `documentation/issues/0178-prod-k3s-shared-postgres.md`. Until that lands, there is no supported production deploy path.

## Superseded: Local Runner UAT -> Production Pipeline

As of 2026-11-05 the self-hosted runner pipeline below is not used (owner decision: no runners). It is kept for reference until issue `0178` retires it. Do not dispatch it.

Use `.github/workflows/local-pipeline.yml` for the local network pipeline:

1. Deploy the checked-out source tree to UAT at `akun@dev.it.462111.xyz` / `192.168.10.20`. This is the dev host, so UAT runs as an isolated compose stack next to the live tracker (see "UAT co-hosted on the dev host" below).
2. Verify UAT with Docker build, pre-migration backup, Alembic, tests, ruff, `/health`, MCP smoke, and browser UAT.
3. Optionally deploy the same revision to production at `akun@app-prod` / `192.168.10.27` after UAT passes.
4. Verify production with pre-migration backup, Alembic, `/health`, and MCP smoke.

UAT source-of-truth rule:

- "Deploy to UAT" means deploy the intended current dev code after it has been committed and pushed.
- Before dispatching the workflow, check the dev checkout with `git status --short`, identify the current branch and `HEAD` SHA, and compare that SHA with the remote ref that GitHub Actions will check out.
- If local product, UI, schema, deployment, or documentation changes are uncommitted, do not deploy yet unless the operator explicitly chooses to deploy a named older SHA.
- Record the exact branch and SHA in the deployment notes or PR comment.
- Code deployment preserves the existing UAT database by default. It must not reset UAT volumes, drop/recreate the UAT database, or overwrite UAT data with dev data.
- Code deployment does not copy the dev database. If UAT should contain dev data, run a separate backup-first data restore plan and record that data movement explicitly.
- A plan, sprint, or checklist that describes a UAT refresh is not approval to execute it. Before overwriting UAT, stop and require the operator to reply with `CONFIRM OVERWRITE uat`.

Production data rules:

- Production deploys preserve the existing production database by default.
- Production deploys run only reviewed forward Alembic migrations after a successful pre-migration backup.
- Production deploys must not reset volumes, drop/recreate databases, truncate tables, downgrade migrations, or restore data unless the user explicitly requests a production restore from a named backup.
- Never copy dev or UAT data upward into production.

Production-to-lower-environment refresh:

- Copying production data down to UAT or dev for realistic testing is useful, but it is a separate data refresh operation, not a deploy.
- A refresh must name source `prod` and target `uat` or `dev`, and must explicitly confirm that the target database will be overwritten.
- Required confirmation phrase before overwrite: `CONFIRM OVERWRITE <target>`, where `<target>` is `uat` or `dev`.
- Generic continuation messages such as `ok`, `continue`, `ssh key setup`, `credentials ready`, or `try again` only resolve the immediate blocker. They do not authorize a later restore, deploy, workflow dispatch, volume reset, or other target mutation.
- Before overwriting the target, take a target backup and record the source backup or dump identity used for the refresh.
- Production remains read-only for the refresh except for taking a dump or backup.
- Document secret, password-hash, session, token, and environment-value handling before refresh. Do not copy production `.env` files or secrets to UAT/dev.
- After restore, run Alembic, `/health`, MCP smoke, and route/browser checks against the target.

The workflow runs on the issue-tracker self-hosted runner labeled `issue-tracker` and `local-dev`. The runner is container `113`, hostname `github-runner`. It acts as an orchestrator and SSHes into the UAT and production app hosts; Docker does not need to be installed inside the runner LXC.

Runner-local SSH prerequisites:

- The runner's existing `github` user SSH configuration can connect non-interactively to `akun@192.168.10.20` (UAT) and `akun@192.168.10.27` (production).
- Do not write issue-tracker-specific keys or config into `/home/github/.ssh/config`; that user is shared by other local repo runners.

Target host prerequisites:

- UAT host is the dev host, hostname `dev.it.462111.xyz`, IP `192.168.10.20`. (Until 2026-11 UAT ran on VM `114` / `app-uat` / `192.168.10.26`; that host no longer has an issue-tracker install.)
- Production host is VM `119`, hostname `app-prod`, IP `192.168.10.27`.
- Docker and Docker Compose plugin installed.
- `akun` can run Docker commands.
- SSH accepts the key stored in `LOCAL_DEPLOY_SSH_KEY`.
- Production port `8000` and UAT port `8100` are reachable from the runner and from the browser used for smoke checks.
- `/home/akun/issue-tracker` (production) or `/home/akun/issue-tracker-uat` (UAT) is writable by `akun`; the script creates `releases/` under it.

Production configuration prerequisite:

- Production must provide a separate uncommitted env file on `app-prod`, defaulting to `/home/akun/issue-tracker/prod.env`.
- The prod env file must provide production values for `APP_SECRET_KEY`, `DATABASE_URL`, and `POSTGRES_PASSWORD`; set `POSTGRES_DB` and `POSTGRES_USER` there too if production does not use the defaults.
- Do not copy the UAT env file to prod. Do not commit prod env values to Git.

The workflow copies the checked-out source tree over SSH using `deployment/scripts/remote-compose-deploy.sh`. It excludes `.git`, local caches, `exports/`, and `backups/`; no local database dumps, generated backups, `.env` files, or credentials are copied. Each deployment lands under:

```text
/home/akun/issue-tracker/releases/<sha>-<timestamp>/
/home/akun/issue-tracker/current -> releases/<sha>-<timestamp>/
```

Pre-migration database dumps are written on the target host under:

```text
<deploy_path>/deploy-backups/<sha>-<timestamp>/pre-migration.dump
```

Run it from GitHub Actions with:

- `uat_host`: `192.168.10.20`
- `prod_host`: `192.168.10.27`
- `deploy_user`: `akun`
- `deploy_path`: `/home/akun/issue-tracker` (production)
- `uat_deploy_path`: `/home/akun/issue-tracker-uat`
- `prod_env_file`: `/home/akun/issue-tracker/prod.env`
- `deploy_prod`: `false` for UAT-only, `true` to deploy production after UAT passes
- `expected_deploy_sha`: the exact committed SHA the operator intends to deploy

Dispatch example for a UAT-only deployment:

```bash
git status --short --branch
git rev-parse HEAD
git rev-parse @{u}
gh workflow run local-pipeline.yml --ref <branch-or-sha> \
  -f expected_deploy_sha=<exact-committed-sha> \
  -f uat_host=192.168.10.20 \
  -f prod_host=192.168.10.27 \
  -f deploy_user=akun \
  -f deploy_path=/home/akun/issue-tracker \
  -f uat_deploy_path=/home/akun/issue-tracker-uat \
  -f prod_env_file=/home/akun/issue-tracker/prod.env \
  -f deploy_prod=false
```

The workflow prints `GITHUB_REF` and `GITHUB_SHA` and refuses to deploy unless `GITHUB_SHA` exactly matches `expected_deploy_sha`. This protects against accidentally dispatching a branch tip other than the commit that was reviewed locally. It does not make uncommitted files available to GitHub Actions; uncommitted local changes still block "deploy current dev" until they are committed and pushed, unless the operator explicitly chooses an older SHA.

The deploy script enforces environment-specific host checks:

- UAT refuses to deploy unless `TARGET_HOST` is `192.168.10.20` and the remote hostname is `dev.it.462111.xyz`.
- UAT also refuses unless `COMPOSE_PROJECT_NAME` is set and is not `deployment` or `issue_tracker_dev`, `POSTGRES_CONTAINER_NAME` is set and is not `issue-tracker-postgres` or `issue-tracker-dev-postgres`, `DEPLOY_PATH` ends in `issue-tracker-uat`, and `APP_HTTP_PORT` is not `8000`, `8001` or `8443`. These checks keep a UAT deploy from reusing the live tracker's or dev stack's project, volume, container, checkout, or port.
- Live (`DEPLOY_ENVIRONMENT=live`) refuses unless `TARGET_MODE=local`, `COMPOSE_PROJECT_NAME=deployment`, `POSTGRES_CONTAINER_NAME=issue-tracker-postgres`, `DEPLOY_PATH` ends in `issue-tracker-live`, and `APP_HTTP_PORT=8000`. It also refuses `SKIP_DB_BACKUP=1` and `RUN_BROWSER_UAT=1`.
- Production refuses to deploy unless `TARGET_HOST` is `192.168.10.27`, the remote hostname is `app-prod`, `REMOTE_ENV_FILE` exists, and `APP_SECRET_KEY`, `DATABASE_URL`, and `POSTGRES_PASSWORD` are provided by that file.
- Production refuses `SKIP_DB_BACKUP=1`.

The remote app URLs are:

```text
http://192.168.10.20:8100   UAT (direct; public name https://uat.it.462111.xyz once DNS/proxy exist)
http://192.168.10.27:8000   production (direct; public name https://it.462111.xyz once DNS/proxy exist)
```

`dev.it.462111.xyz` is reserved for the live tracker on `192.168.10.20:8000` (HTTPS is issue 0176). As of 2026-11-05 none of these names resolve, and no reverse proxy is configured. `APP_BASE_URL` is informational today (only `config.py` reads it), and health checks use the direct `APP_HEALTHCHECK_URL`, so deploys do not depend on DNS.

### UAT co-hosted on the dev host

| | Live tracker | Dev stack | UAT |
|---|---|---|---|
| Checkout / deploy path | `/home/akun/issue-tracker-live/current` | `/home/akun/issue-tracker` (any checkout) | `/home/akun/issue-tracker-uat/current` |
| Compose project | `deployment` | `issue_tracker_dev` (default) | `issue_tracker_uat` |
| Postgres container | `issue-tracker-postgres` | `issue-tracker-dev-postgres` | `issue-tracker-uat-postgres` |
| Data volume | `deployment_issue_tracker_pgdata` | `issue_tracker_dev_issue_tracker_pgdata` | `issue_tracker_uat_issue_tracker_pgdata` |
| App port | `8000` | `8001` (`8443` HTTPS profile) | `8100` |

Never run UAT compose commands without `COMPOSE_PROJECT_NAME=issue_tracker_uat POSTGRES_CONTAINER_NAME=issue-tracker-uat-postgres APP_HTTP_PORT=8100`. Without them, compose falls back to the dev stack project and volume. Never run compose commands against the live project `deployment` by hand; use `live-deploy.sh`. The first UAT deploy on this host creates an empty UAT database. Seeding it from dev is a separate destructive refresh (`/data-refresh`, `CONFIRM OVERWRITE uat`).

Observability follow-up:

- Application containers emit structured stderr logs with stable `app`, `service`, `source`, and
  `environment` fields. `APP_ENVIRONMENT` must be set to `dev`, `uat`, or `production` in the
  relevant environment file before those logs are used for dashboards.
- Uvicorn access logging is disabled in container startup; use the application `http_request`
  summary logs instead so query strings, request bodies, cookies, and raw IDs are not collected.
- Container log shipping gaps are tracked in `documentation/issues/0013-container-logging-loki-labels.md`.
- Do not treat UAT or production logging as complete until Loki queries from the monitoring host show issue-tracker `app` and `postgres` streams for dev, UAT, and production with stable environment labels.

## Local Docker Preflight Isolation

When running checks from a temporary worktree on the dev host, do not use the default Compose identity. The live tracker (project `deployment`, port 8000) and the dev stack (default project `issue_tracker_dev`, port 8001) may already own those project names, container names, host ports, and volumes.

Before building, check host and Docker capacity:

```bash
df -h / /tmp
docker system df
```

Playwright browser dependencies are container dependencies. The app image may install Chromium and required Linux libraries during `docker compose build`; do not install Playwright browser dependencies on the dev host from an agent session. If browser UAT cannot run because dependencies are missing, rebuild the app image or run the test inside the app container.

Use a distinct project name, PostgreSQL container name, and host port for isolated preflight:

```bash
COMPOSE_PROJECT_NAME=issue_tracker_preflight \
POSTGRES_CONTAINER_NAME=issue-tracker-preflight-postgres \
APP_HTTP_PORT=18000 \
docker compose -f deployment/docker-compose.local.yml config

COMPOSE_PROJECT_NAME=issue_tracker_preflight \
POSTGRES_CONTAINER_NAME=issue-tracker-preflight-postgres \
APP_HTTP_PORT=18000 \
docker compose -f deployment/docker-compose.local.yml run --rm app python -m pytest tests/
```

Before and after preflight on the dev host, confirm the live tracker remains healthy:

```bash
curl -fsS http://192.168.10.20:8000/health
```

Do not run `docker compose up`, `down`, or `rm` against the default project from a temporary worktree unless the user explicitly asks to restart dev.

After isolated preflight, clean up temporary resources before closeout:

```bash
COMPOSE_PROJECT_NAME=issue_tracker_preflight \
POSTGRES_CONTAINER_NAME=issue-tracker-preflight-postgres \
APP_HTTP_PORT=18000 \
docker compose -f deployment/docker-compose.local.yml down -v

docker image rm issue_tracker_preflight-app
docker builder prune
docker system df
```

The `down -v` command is only for the disposable preflight project named above. Do not remove the default dev project, production or UAT containers, or any named volume that may contain tracker data unless that exact target is explicitly confirmed. Prefer targeted image removal and builder-cache cleanup before broad Docker pruning.

## Production-To-UAT Or Dev Data Refresh

Data refresh is separate from deployment. It is destructive to the target environment and non-destructive to production.

Required plan before execution:

- Source must be `prod`.
- Target must be either `uat` or `dev`; never target production.
- The user must explicitly confirm the target overwrite with `CONFIRM OVERWRITE <target>`.
- Production may only be read for `pg_dump` or an equivalent backup operation.
- Take and verify a target backup before overwrite.
- Record the production dump identity, target backup path, target host, target database name, operator, date, and post-restore commit SHA.
- Do not copy production `.env`, secrets, tokens, runtime config, SSH keys, or certificates to lower environments.
- Treat sessions, password hashes, API tokens, and remembered login state as sensitive. Until the app has an automated sanitizer, expire sessions and perform target-only admin setup or password reset after restore.
- After restore, run `alembic upgrade head`, `/health`, MCP smoke, route checks, and browser or manual UAT against the target.

Never copy dev or UAT data upward into production. Production restores require a separate explicit request naming the production backup to restore.
