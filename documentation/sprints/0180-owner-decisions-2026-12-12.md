# Sprint 0180: Owner Decisions Needed (2026-12-12)

Status: open. Parent plan: [`0180-mvp-linear-replacement.md`](0180-mvp-linear-replacement.md). Tracker sprint `0180`.

Prepared by Claude Sonnet 5.5 (orchestrator) with Opus 5.5 reviewers. Each decision below states the options, a recommendation, and what happens if it is left open. A decision is not made until the owner replies; where a decision names a deferral it is a deferral only after the owner accepts it (`AGENTS.md`, large sprint STOP rule).

## Owner outcomes (recorded 2026-12-13)

| Decision | Outcome |
|---|---|
| D1 | Accepted: full model IDs, via a PR into `dev` (#57). #55 closed as superseded. The owner still applies the two `settings.json` keys. **Now superseded 2026-12-30: the Claude Code advisor is deprecated, so do not apply `advisorModel`; the current rule is "Session Model" in [`CLAUDE.md`](../../CLAUDE.md), which uses aliases instead of full IDs.** |
| D2 | Accepted: redeployed `d657cc31836e67beffd619362fad31ffd145f08f` live. `/health` reports that SHA and the real `APP_SECRET_KEY` is in effect. Users log in again. |
| D3 | Open. Caddy is already set up; the HTTPS change (Caddy site, AdGuard rewrite, certificate) runs in the `infra-orchestrator` session and waits for its operator's approval. Then set `SESSION_COOKIE_SECURE=true` and `APP_BASE_URL` in `live.env` and redeploy with an owner-confirmed SHA. |
| D4 | Accepted: `0186` stays open until Kopia works. |
| D5 | Defer `0165` until after the MVP gate. Owner delegated the call (2026-12-13); reversible. |
| D6 | Comments bump `updatedAt`. Owner delegated the call (2026-12-13); reversible. Record in `0197` acceptance criteria. |
| Web create/revoke for API keys | Lives in `0188` (owner UI). |

The D5 and D6 sections below hold the original text and recommendation; the table above supersedes them.

## Where the sprint stands

- `dev` was `54fe688` when this was written; it is now `e1049c9`. Merged: `0191` (#52), `0192` (#56), `0193` (#58), `0194` (#59) and `0187` service layer only (#60, partial, issue stays open).
- The live tracker still runs `d657cc3` (at migration `0004`). The next live deploy will run migrations `0005`–`0010`. A check against a restored copy of the live dump passed with all existing data unchanged.
- Not started: `0196`, `0197`, `0200`, `0202` (Linear-compatible API), `0188` with `0144`/`0145`/`0152` (UI), and the acceptance phase `0198`, `0203`, `0199`, `0189`.

## Decisions

### D1. Model pin and advisor for Claude Code sessions

**Question.** How do we configure Sonnet as orchestrator with Opus as advisor, given PR #55 already exists?

| | PR #55 | Branch from this session |
|---|---|---|
| Keys | `"model": "sonnet"`, `"advisorModel": "opus"` (aliases) | `"model": "claude-sonnet-5-5"`, `"advisorModel": "claude-opus-5-5"` (full IDs) |
| Base | `main` | `dev` |
| Documents the pattern | No (two settings lines only) | Yes: `CLAUDE.md` "Advisor Pattern", `.claude/README.md` pointer, `core.mdc` row |
| Files | `.claude/settings.json` | `CLAUDE.md`, `.claude/README.md`, `.cursor/rules/core.mdc` (uncommitted, on `feat/0186-scheduled-dumps`) |

Facts that matter:
- Sonnet 5.5 accepts Fable, Opus 5 or later, or Sonnet 5.5 as advisor. Opus 4.x would be refused, and a refused pairing is silent (no error, no advisor calls). An alias such as `opus` resolves to the current Opus, so it would keep working, but it can also move without notice.
- Project settings outrank the user's saved `/advisor` choice in this repo, and a saved `/advisor` choice applies to every project on the machine.
- `.claude/settings.json` denies agent edits to itself, so the owner applies the keys either way.
- #55 is based on `main`, which has a different `.claude/` layout than `dev` (it carries a `pr-reviewer` agent and rule files `dev` does not have). Merging it as is would not match the project rule that PRs go into `dev`.
- On subscription plans the advisor counts toward plan limits. On API billing it bills at Opus rates and reads the whole transcript each call.

**Recommendation.** Full IDs, applied through a PR into `dev`. Close #55 as superseded once that PR exists. Reason: the pair is validated against a specific table, aliases can change what the pair resolves to, and the guidance and the setting should land together.

**Needed from owner.** (a) Pick aliases or full IDs. (b) Say whether the guidance edits move to a `chore/advisor-pattern` branch off `dev` and a PR (I recommend yes, one behavior change per PR). (c) Apply the two keys in `.claude/settings.json` yourself.

**If left open.** Sessions keep running on whatever `model` is set locally with no advisor. Nothing else is blocked.

### D2. Live deploy for `0205` (forgeable sessions)

**Question.** Which SHA do we deploy live first?

- The live tracker uses a placeholder `APP_SECRET_KEY`, so sessions are forgeable. `live.env` with a random secret already exists (mode 600) but only takes effect on the next live deploy. The earlier attempt was refused by the host check that #53 has since fixed.
- **Option A, recommended: redeploy `d657cc31836e67beffd619362fad31ffd145f08f` now.** Same code the live tracker runs today, so no new migration, and the secret takes effect. Needs a current `dev` checkout to run the script from (a worktree at `origin/dev`), then `deployment/scripts/live-deploy.sh <full-sha>`. The script backs up first and `/health` then reports `deployed_sha`.
- **Option B: wait and deploy the whole stack** (migrations through `0010`) after `0187`. Fewer deploys, but sessions stay forgeable for the whole wait, and the first deploy would run five migrations at once.
- The migrations were checked on a restore of the 2026-12-08 live dump (counts and labels hash unchanged through `0010`). That check predates the `0192` fix and has not been rerun on `0007` as merged.

**Needed from owner.** Pick A or B, and reply with the exact SHA to deploy. I will not run a live deploy without that SHA from you.

**If left open.** `0205` stays in progress and sessions stay forgeable.

### D3. `0176` HTTPS for `dev.it.462111.xyz`

**Question.** Do the HTTPS work (Caddy plus AdGuard on 192.168.10.10), or accept LAN HTTP for the MVP?

- The plan's AC needs `https://dev.it.462111.xyz/health` working from a LAN client with `SESSION_COOKIE_SECURE=true` and a matching `APP_BASE_URL`.
- The consuming repos run on other hosts, so tokens will cross the LAN. With HTTP, those API keys and session cookies travel in clear text on the LAN.
- This depends on a host I have no access to (192.168.10.10), so I cannot do it from this session.

**Recommendation (a lean, not evidence).** Do HTTPS before `0203` (live acceptance in each repo) because that is when keys start crossing hosts. Until then LAN HTTP is tolerable for owner-only testing. If you would rather defer it, say so and name it, so it is recorded as an explicit deferral rather than a gap.

**Needed from owner.** Do it (and when), or defer it by name.

### D4. `0186` off-host backup and restore drill

**Question.** Does `0186` close with the Kopia copy still open?

- Local scheduled dumps are merged (#46) and the local restore drill passed on 2026-12-08. The owner decision of 2026-11-18 dropped B2 in favour of a Kopia snapshot of `backups/`, tracked as Linear WEA-3067, which is blocked on docker-host4 and credentials on 192.168.10.20.
- The issue title still says "B2 off-host copy".

**Recommendation.** Retitle `0186` to match the Kopia decision, keep it open until WEA-3067 shows a dry run and a restore check, and keep at least 30 daily dumps locally meanwhile. If you want the sprint to close without it, accept it as a named deferral.

**Needed from owner.** Keep `0186` open until Kopia works, or defer the off-host copy by name.

### D5. Voice and intake backlog (`0165`)

`0165` (category consolidation and workflow backfill) is the only open item matching the intake sweep ("To process", `voice-feedback`, `audio`, `intake`, `clarify`). It is not on the MVP path.

**Recommendation.** Defer to after the MVP gate. Needs your acceptance to count as a deferral.

### D6. Do comments bump the issue's `updatedAt`?

Labels do (fixed in 0191). Comments currently do not (`CommentService` does not touch `issues.updated_at`). I do not know what Linear does, and I have not verified it. The `0201` operation traces from real project sessions would show it.

**Recommendation.** Decide after `0201` traces exist. Until then keep the current behavior and record it in `0197`'s acceptance criteria so the `/graphql` subset does not silently choose.

## Owner actions that are not decisions

| Item | What is needed |
|---|---|
| `0199` | GitHub token for the branch-token poller |
| `0201` | matterhub operation traces |
| `0200` | Linear MCP schema capture |
| Cleanup | Throwaway `it_*` volumes and images from gates and reviews (several created this session, for example `it_review_0192_issue_tracker_pgdata`), and the untracked `deployment/docker-compose.local.yml.bak-wea2644-*` in the main checkout |

## Carried into `0197` (recorded so they are not lost)

- Team-scope every uuid lookup for comments, relations, milestones, initiatives and keys before `/graphql` is exposed. Today the services take no team argument.
- Add the `/i/{identifier}` route that `comment_url()` points at, and guard against a missing issue number.
- Wrap the raw uuid cursor in an opaque cursor as the ADR requires for GraphQL.
- Refuse NUL bytes in comment bodies and author names as a domain error on the write paths.

## STOP

This document records decisions; it changes no code. The sprint is not complete and is not blocked on the owner for the stack merges: `0193`, `0194`, `0187` and the Linear-compatible API phase proceed without any answer above. It is blocked on the owner for the live deploy (D2), HTTPS (D3), the Kopia copy (D4), and the tokens and traces listed above. It closes only when every issue is done or the owner names the deferrals.
