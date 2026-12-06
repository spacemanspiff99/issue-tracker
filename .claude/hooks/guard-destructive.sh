#!/usr/bin/env bash
# PreToolUse guard for Bash. Blocks destructive or policy-violating commands that
# prefix-based permission rules miss (compound commands, flags inside docker
# compose run, SQL passed to psql). Exit 2 = block; stderr is shown to Claude.
# Policy source: AGENTS.md "Verification" and "Safety Boundaries".
set -euo pipefail

cmd="$(python3 -c 'import json,sys; print(json.load(sys.stdin).get("tool_input",{}).get("command",""))')"

block() {
  echo "BLOCKED by .claude/hooks/guard-destructive.sh: $1" >&2
  echo "STOP and ask the user. See AGENTS.md Safety Boundaries. Do not work around this guard." >&2
  exit 2
}

shopt -s nocasematch
[[ "$cmd" =~ (^|[[:space:]\;\&\|])sudo[[:space:]] ]] && block "sudo is not allowed from an agent session."
[[ "$cmd" =~ alembic[[:space:]]+downgrade ]] && block "alembic downgrade: migrations are forward-only."
[[ "$cmd" =~ docker[[:space:]]+volume[[:space:]]+(rm|prune) ]] && block "Docker volume removal can destroy tracker data."
[[ "$cmd" =~ docker[[:space:]]+system[[:space:]]+prune ]] && block "Broad docker system prune requires explicit operator approval."
# compose down -v is allowed only for the disposable preflight project (documentation/guides/deployment.md).
if [[ "$cmd" =~ compose.*[[:space:]]down([[:space:]].*)?[[:space:]](-v|--volumes)([[:space:]]|$) ]] \
  && ! [[ "$cmd" =~ COMPOSE_PROJECT_NAME=issue_tracker_preflight[[:space:]] ]]; then
  block "compose down -v removes database volumes (only allowed with COMPOSE_PROJECT_NAME=issue_tracker_preflight)."
fi
[[ "$cmd" =~ (drop[[:space:]]+(database|schema|table)[[:space:]]|truncate[[:space:]]+table[[:space:]]|truncate[[:space:]]+[a-z_.\"]+[[:space:]]*(\;|cascade|restart|,)) ]] && block "Destructive SQL. Use /data-refresh with CONFIRM OVERWRITE <target>."
[[ "$cmd" =~ (dropdb|pg_restore.*(--clean|-c[[:space:]])) ]] && block "Database drop/overwrite. Use /data-refresh with CONFIRM OVERWRITE <target>."
[[ "$cmd" =~ git[[:space:]]+push.*(--force|[[:space:]]-f([[:space:]]|$)) ]] && block "Force-push is not allowed."
[[ "$cmd" =~ git[[:space:]]+reset[[:space:]]+--hard ]] && block "git reset --hard discards work."
[[ "$cmd" =~ git[[:space:]]+clean[[:space:]]+-[a-z]*f ]] && block "git clean -f deletes untracked files."
[[ "$cmd" =~ rm[[:space:]]+-[a-z]*r[a-z]*f|rm[[:space:]]+-[a-z]*f[a-z]*r ]] && block "rm -rf requires explicit user confirmation."
[[ "$cmd" =~ TEST_DATABASE_URL=.*(@postgres[:/]|@issue-tracker(-uat|-dev)?-postgres|192\.168\.10\.2[067]|issue-tracker\.akun|it\.462111\.xyz) ]] && block "TEST_DATABASE_URL points at a real tracker database; tests drop_all."
# PostgreSQL tests are allowed only against a throwaway database whose name ends in _test
# (the postgres-test compose service). tests/conftest.py enforces the same rule.
if [[ "$cmd" =~ TEST_DATABASE_URL=[\"\']?postgres[^[:space:]]*/([A-Za-z0-9_]+) ]] && ! [[ "${BASH_REMATCH[1]}" =~ _test$ ]]; then
  block "TEST_DATABASE_URL must name a throwaway database ending in _test (postgres-test service)."
fi

# Host Playwright installs are banned; inside docker compose run/exec they are allowed.
if [[ "$cmd" =~ playwright[[:space:]]+install ]] && ! [[ "$cmd" =~ docker[[:space:]]+(compose[^\;\&\|]*[[:space:]](run|exec)|exec|build) ]]; then
  block "Host Playwright install. Browser deps belong in the Docker image."
fi

# UAT and live deploys must pin the exact SHA (the scripts also refuse short or unpushed SHAs,
# and the live script refuses SHAs not merged into origin/dev). The command is split into
# segments on ; & | and newlines. A segment that names a deploy script passes only if it
# starts with a read-only tool (cat, grep, git, ...) or is `bash -n`, or if every mention of
# the script is followed by a full 40-hex SHA. Anything else, including unknown wrappers, blocks.
deploy_violation="$(DEPLOY_CMD="$cmd" python3 - <<'PY'
import os, re
cmd = os.environ["DEPLOY_CMD"]
script = re.compile(r"(local-uat-deploy|live-deploy)\.sh")
read_only = {"cat", "less", "more", "head", "tail", "grep", "rg", "sed", "awk", "wc", "ls",
             "diff", "git", "gh", "file", "stat", "shellcheck"}
for seg in re.split(r"&&|\|\||[;&|\n]", cmd):
    if not script.search(seg):
        continue
    words = seg.split()
    while words and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=\S*", words[0]):
        words.pop(0)
    first = words[0] if words else ""
    substituted = "$(" in seg or "`" in seg or "<(" in seg
    if not substituted and (first in read_only or (first in {"bash", "sh"} and len(words) > 1 and words[1] == "-n")):
        continue
    for m in script.finditer(seg):
        arg = seg[m.end():].split(None, 1)
        if not arg or not re.fullmatch(r"[\"']?[0-9a-f]{40}[\"']?", arg[0]):
            print(m.group(0))
            raise SystemExit
PY
)" || deploy_violation="deploy guard check failed (python3 error);"
if [[ -n "$deploy_violation" ]]; then
  block "$deploy_violation needs a full 40-char SHA argument (live: merged into dev, with owner confirmation). Use /uat-deploy for UAT."
fi

# Superseded runner workflow (2026-11-05). Kept: dispatch must still pin the exact SHA.
if [[ "$cmd" =~ gh[[:space:]]+workflow[[:space:]]+run.*local-pipeline ]] && ! [[ "$cmd" =~ expected_deploy_sha=[0-9a-f]{40} ]]; then
  block "local-pipeline dispatch must pass -f expected_deploy_sha=<full 40-char SHA>. Use /uat-deploy."
fi

exit 0
