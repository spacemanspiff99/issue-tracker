#!/usr/bin/env bash
# Deploy an exact pushed commit as the LIVE tracker on this host (192.168.10.20:8000,
# dev.it.462111.xyz). Issue 0185.
#
# Usage:
#   deployment/scripts/live-deploy.sh <full-commit-sha>              # deploy
#   DEPLOY_DRY_RUN=1 deployment/scripts/live-deploy.sh <sha>         # guards only, no changes
#
# The source is `git archive <sha>` unpacked under /home/akun/issue-tracker-live/releases/, so
# the dev checkout (and its uncommitted changes) never affects the live tracker. The stack
# keeps compose project "deployment", so the existing postgres container and the volume
# deployment_issue_tracker_pgdata are reused: no data moves. Every deploy takes a pg_dump
# first (under /home/akun/issue-tracker-live/deploy-backups/<release>/), runs forward migrations,
# and /health then reports the deployed SHA. Tests and ruff run before the backup and
# migration. The SHA must already be merged into origin/dev.
#
# Optional config: /home/akun/issue-tracker-live/live.env (outside any checkout, never
# committed) is sourced when present, for example APP_SECRET_KEY and SESSION_COOKIE_SECURE.
# Do not set POSTGRES_USER, POSTGRES_PASSWORD, POSTGRES_DB or DATABASE_URL there unless they
# match the existing volume: postgres applies them only when it first creates the database.
#
# Pre-deploy dumps go to /home/akun/issue-tracker-live/deploy-backups/<release>/, which the
# app container does not mount. Rollback: deploy the previous SHA (see deployment guide).
set -euo pipefail

sha="${1:?usage: live-deploy.sh <full-commit-sha>}"
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo_root"
git fetch --quiet origin
if ! git merge-base --is-ancestor "$sha" origin/dev 2>/dev/null; then
  echo "Refusing live deploy: $sha is not merged into origin/dev (merge through the review gate first)" >&2
  exit 2
fi
if ! git cat-file -e "$sha:deployment/scripts/live-deploy.sh" 2>/dev/null; then
  echo "Refusing live deploy: $sha predates the pinned live layout (0185); it cannot report deployed_sha" >&2
  exit 2
fi

live_path=/home/akun/issue-tracker-live
live_env="$live_path/live.env"

export TARGET_MODE=local
export DEPLOY_ENVIRONMENT=live
export APP_ENVIRONMENT=dev
export EXPECTED_DEPLOY_SHA="$sha"
export TARGET_HOST=192.168.10.20
export EXPECTED_TARGET_HOST=192.168.10.20
export EXPECTED_TARGET_HOSTNAME=dev.it.462111.xyz
export TARGET_USER="${USER:-akun}"
export DEPLOY_PATH="$live_path"
# Same project, container and port as the original live stack, so the data volume is reused.
export COMPOSE_PROJECT_NAME=deployment
export POSTGRES_CONTAINER_NAME=issue-tracker-postgres
export APP_HTTP_PORT=8000
export APP_BASE_URL="${APP_BASE_URL:-http://192.168.10.20:8000}"
export APP_HEALTHCHECK_URL=http://192.168.10.20:8000/health
# Unit and integration tests use in-memory SQLite (tests/conftest.py), never the live database.
export RUN_TESTS=1
export RUN_RUFF=1
export RUN_BROWSER_UAT=0
export SKIP_DB_BACKUP=0
if [ -f "$live_env" ]; then
  export REMOTE_ENV_FILE="$live_env"
else
  echo "Note: $live_env not found; using compose defaults (default APP_SECRET_KEY)." >&2
fi

exec bash deployment/scripts/remote-compose-deploy.sh
