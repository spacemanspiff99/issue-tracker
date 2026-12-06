---
name: rule-change
description: Use before editing agent guidance - CLAUDE.md, AGENTS.md, anything under .claude/ (skills, agents, hooks, settings.json, README), .cursor/rules/, .codex/rules/ or .mcp.json. Covers the review gate, the no-orphan rule, the core.mdc Version History row, and the vibecoding re-mirror.
---

# Rule Change

Source of truth: `AGENTS.md` (Project Shape, Harness And Model Guidance, Safety Boundaries). Peer pattern: vibecoding `rule-change` skill (weather-app, legal-project-management).

## Gate

1. **Draft first.** Write the intended text before editing. Keep each harness's guidance in its own files (`AGENTS.md` shared, `CLAUDE.md` and `.claude/` Claude-only, `.cursor/rules/` Cursor-only, `.codex/rules/` Codex command policy).
2. **No orphans.** Anything new must be linked from `AGENTS.md`, `CLAUDE.md`, `.claude/README.md` or `.cursor/rules/core.mdc`.
3. **Verify citations mechanically.** For every skill, rule, hook or file the new text names, `grep` that the target exists and says what you claim.
4. **Review.** Dispatch the read-only `rule-change-reviewer` agent with the diff. Fix any FAIL and re-review.
5. **Owner sign-off for `.claude/settings.json`.** `settings.json` denies agent Edit/Write to itself so committed permissions cannot be widened by an agent (`settings.local.json` is not covered; do not use it to grant permissions). Propose the change in the PR and ask the owner to apply it, or to lift the deny for one session.
6. **Record.** Add a row to the `core.mdc` Version History: date, change, peer sources consulted (vibecoding SHA), what was skipped and why.
7. **Re-mirror.** Guidance changes reach vibecoding by a local `gh`-authenticated copy and a PR from the vibecoding repo (see `.claude/README.md`, "Mirroring"). Never hand-edit `projects/issue-tracker/` there.

## Verification

- `python3 -m json.tool .claude/settings.json`
- `bash .claude/hooks/stale_model_ids.sh` prints nothing.
- `docker compose -f deployment/docker-compose.local.yml config` still parses.

## STOP

Report changed files, the reviewer verdict, and whether a re-mirror is pending. Do not merge.
