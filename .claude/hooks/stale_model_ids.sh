#!/usr/bin/env bash
# SessionStart hook: warn when guidance names a superseded Claude model as a current choice.
# Adapted from vibecoding weather-app guidance (stale_model_ids.sh). Dependency-free; prints
# nothing and exits 0 when clean. Maintain STALE when the model family moves. Lines that record
# history are skipped when they contain a history marker.
root="${CLAUDE_PROJECT_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)}"
STALE='claude-(opus|sonnet|haiku)-4(-[0-9]+)*|claude-3(-[a-z0-9]+)+'
hits=$(grep -rnE "$STALE" "$root/CLAUDE.md" "$root/AGENTS.md" "$root/.claude/agents" "$root/.claude/skills" \
  "$root/.claude/README.md" "$root/.claude/settings.json" 2>/dev/null \
  | grep -vE 'superseded|predating|written for|history')
if [ -n "$hits" ]; then
  echo "WARNING: guidance names a superseded model; fix via the rule-change skill:"
  echo "$hits" | sed "s#^$root/##"
fi
exit 0
