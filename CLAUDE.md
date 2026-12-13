# Claude Code Project Memory

Shared project rules live in `AGENTS.md` and are imported here. This file holds only Claude Code specifics.

@AGENTS.md

## Claude Code Specifics

### Commands (Docker-only)

Normal development runs in Docker/Compose. Do not use host Python, host virtualenvs, host PostgreSQL, or host Alembic.

```bash
DC="docker compose -f deployment/docker-compose.local.yml"
$DC run --rm app python -m pytest tests/                    # test gate
$DC run --rm app python -m pytest tests/unit -q             # fast loop
$DC run --rm app ruff check src tests                       # lint
$DC run --rm app alembic upgrade head                       # explicit migration
$DC run --rm app python -m issue_tracker.mcp.server --smoke # MCP smoke
$DC config                                                  # compose sanity
```

`$DC` is the **dev stack**: compose project `issue_tracker_dev`, port `8001`, its own database. It never touches the live tracker. The **live tracker** (`http://192.168.10.20:8000`; compose project `deployment`, container `issue-tracker-postgres`, volume `deployment_issue_tracker_pgdata`) runs a pinned release under `/home/akun/issue-tracker-live`. Change it only with `deployment/scripts/live-deploy.sh <full-sha>`, for a SHA already merged into `dev` through the gate below. The script backs up first, and `/health` then reports `deployed_sha`. A live deploy changes the runtime that other projects depend on, so state the SHA and ask the owner before running it.

Run browser and Playwright tests inside the image or app container only (see `documentation/guides/local-development.md`).

`tests/conftest.py` runs `drop_all`/`create_all` against `TEST_DATABASE_URL`, which defaults to in-memory SQLite. Never point `TEST_DATABASE_URL` at the dev, UAT, or prod database. For PostgreSQL-backed tests, use a throwaway database or a compose project with a unique `COMPOSE_PROJECT_NAME`.

### Model Mapping

`AGENTS.md` defines the reasoning tiers. In Claude Code:

- `standard`: Sonnet, or Opus at default effort, for routine implementation, tests, docs, and focused route/service changes.
- `deep`: Opus at high effort for schema/migration, auth/secrets, deployment, MCP contracts, UAT/release decisions, difficult debugging, and anything that can corrupt tracker state.
- Subagents: Haiku or Sonnet only for bounded read-only searches or mechanical edits. Use Opus for `deep`-tier subtasks. Parallel subagents must have disjoint write scopes.
- When an issue or prompt names a GPT model, map it to the matching tier above. Do not log it as a model mismatch.

### Advisor Pattern (Sonnet Orchestrator, Opus Advisor)

Target session shape, in effect only once the owner applies the keys below: Sonnet 5.5 is the main model (orchestrator and executor, `standard` tier) and Opus 5.5 is the server-side advisor ([advisor docs](https://code.claude.com/docs/en/advisor.md), experimental; pairing rules as of 2026-12 and may change). Owner-applied keys in `.claude/settings.json` (agents cannot edit it; see Enforced Guards): `"model": "claude-sonnet-5-5"` and `"advisorModel": "claude-opus-5-5"`. Full IDs are used for both so neither moves silently. `--advisor claude-opus-5-5` applies for one session only. `/advisor <model>` changes the current session and also saves to `~/.claude/settings.json`, which applies to every project on the machine; once the owner applies the project `advisorModel`, the project key outranks that saved value in this repo.

- `deep` tier stays Opus at high effort. Under this shape the Sonnet orchestrator does not do `deep` work itself: it delegates `deep` subtasks to Opus subagents (existing subagent rule) or the owner switches the main model for one session with `--model claude-opus-5-5` (`/model` also saves a user-level default, which the project `model` key outranks here). The advisor is an extra check on the orchestrator, not a substitute for Opus doing the `deep` work.
- Consult the advisor before committing to an approach on `deep`-tier work, when the same error recurs, and before declaring a task done. Skip it for routine `standard` edits.
- The advisor does not replace the independent `branch-integration-reviewer` and `rule-change-reviewer` agents, which review a diff without the orchestrator's conclusion.
- Subagents inherit the advisor and are pair-checked against their own model. Their model is still set by agent frontmatter or the Agent call.
- Cost: the advisor reads the full transcript on each call. On API billing it bills at Opus rates; on subscription plans it counts toward plan limits. Check `/usage`.
- Availability: needs the Anthropic API (or Anthropic-managed AWS/Google Cloud platforms), not Bedrock, Google Cloud Agent Platform, or Foundry; the managed AWS and Google Cloud options need Claude Code v2.1.300 or later, and the advisor flag is fetched from Anthropic, so telemetry-disabling variables such as `DISABLE_TELEMETRY` can leave it off. A refused pairing or a disabled tool (`CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1`) is silent: the session continues with no advisor calls. If no advisor guidance has appeared on `deep` work, say so and use Opus subagents or `--model claude-opus-5-5` instead.

### Tracker Access

- `.mcp.json` registers the `issue-tracker` stdio MCP server by `docker exec` into the live app container `deployment-app-1`, so it reads and writes the live tracker database. If that container is not running, the MCP server is unavailable. It never starts or recreates containers. Use it to check the active issue or sprint before starting work and to record status and evidence at closeout (see the dual-tracker rules in `AGENTS.md`).
- If the MCP server is unavailable, say so and fall back to the web UI or CLI. Do not skip the tracker check without telling the user.

### Skills

Use these project skills for high-risk or repeated workflows rather than improvising:

- `/uat-deploy`: source-of-truth gate, dry run, and SHA-pinned local UAT deploy on the dev host (`deployment/scripts/local-uat-deploy.sh`). There is no production path until issue `0178` (k3s).
- `/data-refresh`: destructive prod->uat/dev or dev->uat data refresh with the exact `CONFIRM OVERWRITE <target>` gate.
- `/local-uat-preflight`: fresh build, migration, tests, `/health`, browser UAT, and Docker cleanup without disturbing the live tracker.
- `/sprint-closeout`: tracker and markdown reconciliation, AC/IT checklist, evidence, and STOP handoff.
- `/rule-change`: gate for any edit to `CLAUDE.md`, `AGENTS.md`, `.claude/`, `.cursor/rules/`, `.codex/rules/` or `.mcp.json` (review, no-orphan check, Version History row, re-mirror).

| When you are... | Skill |
|---|---|
| Deploying to local UAT | `/uat-deploy` |
| Overwriting uat/dev data | `/data-refresh` |
| Claiming UAT readiness or running browser UAT | `/local-uat-preflight` |
| Finishing or closing an issue or sprint | `/sprint-closeout` |
| Editing guidance, rules, skills, hooks or settings | `/rule-change` |

### Agents, Hooks And Index

[`.claude/README.md`](.claude/README.md) indexes `.claude/` and documents vibecoding mirroring. Two read-only Opus agents back the review rules: `branch-integration-reviewer` (merges into `dev`) and `rule-change-reviewer` (guidance edits). Hooks: `guard-destructive.sh` (Bash; also requires a full SHA argument for the UAT and live deploy scripts), `guard-paths.sh` (blocks writes to env files and existing Alembic migrations), `stale_model_ids.sh` (warns on superseded model IDs at session start).

### Command Batching

Owner rule, 2026-12-08:

- **Batch shell work.** Run each job as one inline command block (`set -euo pipefail` at the top), not a string of one-off commands.
  - Split a job only where a later step depends on reading an earlier result, or where a guard or confirmation gate requires a stop.
  - When inspecting decides what to change, run the inspection as its own block first ("Debug from evidence first", `AGENTS.md`).
- **Keep your own commands visible to the guards.** Write your blocks inline in the Bash command, using a heredoc inside the command if needed. Never write a shell script file and run it by path to batch your own work: `guard-destructive.sh` and the `settings.json` deny and ask rules see only the command string, so they would not see what the script does.
- **Commands for the owner.** When the owner has to run something, give one copy-pasteable block that does the whole job end to end. Do not give a list of separate commands. Wrap the block so a failure cannot close the owner's terminal or SSH session: `bash -euo pipefail <<'EOF'` … `EOF`, or a subshell `( set -euo pipefail; … )`.
- **Guards still apply.** Batching never bypasses the guards below. Destructive steps, live deploys, and `CONFIRM OVERWRITE` gates still stop for confirmation, and each block says what it changes.

### Enforced Guards

`.claude/settings.json` denies or asks before destructive commands, including volume removal, broad prune, `alembic downgrade`, force-push, `git reset --hard`, host Playwright installs, and `sudo`. A denied command is a STOP signal: explain the situation and ask the user. Never work around a guard.

`.claude/settings.json` denies agent edits to itself; propose permission changes in the PR and let the owner apply them.

### Git

- Branch from `dev` and open PRs into `dev`. Promote `dev` to `main` only by PR, and only when asked.
- For work tracked in an active sprint or issue, Claude Code may commit, push its feature/fix branch, and open a PR into `dev` without asking each time (owner standing approval, 2026-11-17).
- Merge a PR into `dev` only after (1) the Docker test gate and `ruff` pass, and (2) an independent Opus review subagent (read-only; use the `branch-integration-reviewer` agent) has reviewed the diff against fresh `origin/dev` and approved. Give the reviewer the diff and the issue's acceptance criteria, not your conclusion. The reviewer checks target freshness and merge base, overlap with other open branches, test evidence for each acceptance criterion, forbidden scope (secrets, data, deploy targets), model attribution, and rendered evidence for UI changes. Fix any FAIL finding and get a re-review. If `dev` moved after the review, review again.
- PR bodies carry `Model: <model> (effort: <level>)`. Merge notes record the reviewer verdict, the reviewed target SHA, the merge base, and the tracker issues carried with their status before and after. This mirrors the weather-app Shared Branch Integration Gate.
- Never force-push (including `--force-with-lease`) to `dev` or `main`, and never resolve conflicts by taking whole-file ours/theirs.
- Outside tracked work, commit or push only when the user asks. Never push to `main`, force-push, or merge `dev` into `main` without an explicit request.
