#!/usr/bin/env bash
# PreToolUse guard for Edit|Write|NotebookEdit. Pattern from vibecoding weather-app guard_paths.py.
# - .env files (not .env.example) are never written by an agent.
# - Existing migrations/versions/*.py are immutable (forward-only). New files are fine.
#   Override for one session with ALLOW_MIGRATION_EDIT=1 (e.g. fixing an unmerged migration).
# Exit 2 = block; stderr is shown to Claude. Fails open on malformed input.
path="$(python3 -c 'import json,sys
try:
    d=json.load(sys.stdin).get("tool_input",{})
    print(d.get("file_path") or d.get("notebook_path") or "")
except Exception:
    print("")' 2>/dev/null)" || exit 0
[ -z "$path" ] && exit 0
block() {
  echo "BLOCKED by .claude/hooks/guard-paths.sh: $1" >&2
  echo "STOP and ask the user. See AGENTS.md Safety Boundaries. Do not work around this guard." >&2
  exit 2
}
base="$(basename "$path")"
case "$base" in
  .env.example) ;;
  .env|.env.*|*.env) block "agents must not write env files (secrets)." ;;
esac
if [[ ( "$path" == migrations/versions/*.py || "$path" == */migrations/versions/*.py ) && -e "$path" && "${ALLOW_MIGRATION_EDIT:-}" != "1" ]]; then
  block "existing Alembic migrations are immutable; add a new forward migration (ALLOW_MIGRATION_EDIT=1 to override for an unmerged one)."
fi
exit 0
