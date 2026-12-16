# Claude Code guidance

Core memory is [`../CLAUDE.md`](../CLAUDE.md) (imports [`../AGENTS.md`](../AGENTS.md)). This file indexes everything under `.claude/` and says how it reaches the vibecoding mirror. Layout adapted from vibecoding weather-app guidance.

| Layer | Where | Loads |
|---|---|---|
| Core | `CLAUDE.md` + `AGENTS.md` | every session |
| Skills | [`skills/`](skills/): `uat-deploy`, `data-refresh`, `local-uat-preflight`, `sprint-closeout`, `rule-change` | when their trigger appears (table in `CLAUDE.md`) |
| Agents | [`agents/`](agents/): `branch-integration-reviewer`, `rule-change-reviewer` (both read-only Opus) | when dispatched |
| Hooks | [`hooks/`](hooks/): `guard-destructive.sh` and `guard-paths.sh` (PreToolUse), `stale_model_ids.sh` (SessionStart) | on tool use / session start |
| Settings | [`settings.json`](settings.json) (committed permissions and hook wiring) | every session |

`settings.json` denies agent Edit/Write to itself, so an agent cannot quietly widen the committed permissions. The owner changes it by hand (or lifts the deny for one session). `settings.local.json` is per-machine and is not covered by that deny; the owner should treat changes to it as a permission grant too.

The target session shape (Sonnet main model, Opus advisor; the owner applies the `model` and `advisorModel` settings keys) is described under "Advisor Pattern" in [`../CLAUDE.md`](../CLAUDE.md).

Edits to anything here go through the `rule-change` skill.

## Mirroring to vibecoding

This repo is the source; `spacemanspiff99/vibecoding` `projects/issue-tracker/` is a read-only mirror. Do not hand-edit the mirror.

The old `.github/workflows/mirror-rules.yml` needed a `VIBECODING_MIRROR_TOKEN` secret this repo never had and failed on every push to `main`; it has been removed and vibecoding treats that path as legacy. Method (vibecoding `documentation/guides/NEW_ENVIRONMENT_PROJECT_SETUP.md` section 6 to 9, no secrets):

1. Pick the source ref (normally `main`; record the real branch and SHA in the provenance file).
2. In a vibecoding checkout, branch `codex/mirror-issue-tracker-<date>` from fresh `origin/main`.
3. Read source files without touching this working tree: `git archive <ref> <paths> | tar -x -C <scratch>`.
4. Copy into `projects/issue-tracker/`: `.cursor/rules` to `cursor-rules/`, `.cursor/skills` to `cursor-skills/`, `AGENTS.md` and `.codex/rules` to `codex-guidance/`, `CLAUDE.md`, `.claude/`, `.mcp.json` to `claude-guidance/`.
5. Write `.mirror-source.json` in each folder (`source_repo`, `source_branch`, `source_sha`, `synced_at`, `sync_method: local-gh-auth`) and update `projects/issue-tracker/README.md`.
6. Run `python3 scripts/rules_sync/audit.py --target issue-tracker` and `--all` before and after; put both in the PR.
7. Open a PR from vibecoding. Never merge, never push to its `main`.

Re-mirror after any merge that changes `CLAUDE.md`, `AGENTS.md`, `.claude/**`, `.cursor/**`, `.codex/**` or `.mcp.json`.
