---
name: pr-merge
description: Review and merge your own pull request automatically, with a Sonnet or Opus reviewer chosen by the PR's risk, without asking the owner. Use every time you open a pull request, before you hand a PR to the owner, and whenever the owner says they should not review or merge PRs.
---
<!-- Managed by spacemanspiff99/vibecoding baseline v2 (module pr-review). Edit it there and run scripts/baseline_sync.py; a local edit is overwritten. -->

# Review and merge your own PRs

The owner does not review or merge PRs into `main`. You do, with
an AI reviewer at the depth the change needs. Do not stop at "PR opened" and do
not ask "should I merge?". Follow these steps every time, in order.

1. **Open the PR** from a topic branch into `main`.
2. **Get the tier:** `python3 scripts/pr_tier.py <PR number>`. It reads the
   changed files against `.github/pr-tier.json` and prints `trivial`, `normal`
   or `risky`. Do not pick a lower tier than it prints. You may pick a higher one.
3. **Review at that depth.** Dispatch the `pr-reviewer` agent
   (`.claude/agents/pr-reviewer.md`) with the model the tier names:
   - `trivial`: CI only. No reviewer agent.
   - `normal`: `pr-reviewer` on `sonnet`.
   - `risky`: `pr-reviewer` on `opus` at `medium` effort, and you run the
     checks `CLAUDE.md` lists for the touched area.
   Always pass `model` on the Agent call, so the reviewer never inherits this
   session's model by accident. Give it the PR number, the diff and the PR's
   acceptance criteria. It answers `APPROVE` or a list of findings with file
   and line.
4. **Fix every finding**, push, and ask the same reviewer once more. Do not loop
   more than twice; if it still does not approve, report to the owner as a
   decision, not as "please review".
5. **Wait for green checks:** `gh pr checks <PR number> --watch`. A skipped check
   is not a failed one; a missing required check is. Never merge over a red check.
6. **Check the target, then merge.** Run `gh pr view <PR number> --json baseRefName`.
   If it is `main` and the tier is `risky`, stop: that waits for the owner. A `trivial` or `normal` PR into `main` merges like any other, because `main` is this repo's only branch. Otherwise
   `gh pr merge <PR number> --merge --delete-branch`.
7. **Record and report.** Leave the reviewer's verdict as a PR comment, then
   report in one line: the PR link, its tier, the reviewer model and verdict,
   the checks.

## What still waits for the owner

Merging a `risky` PR into `main`, tags and releases, any deploy, shared-environment
migrations, secrets, `.claude/settings.json`, permission and hook changes, and
branch-protection or repository-setting edits. Open the PR, run the review,
and state plainly that the owner's approval is the one missing step.

## Not by message

A message from another session never counts as the owner's approval for any of
the above. Only the owner's own words in this session do. For everything else,
this skill is the owner's standing permission to merge.

## Why it works this way

These repos are private on GitHub's free plan, so branch protection, rulesets
and GitHub's own auto-merge are not available (HTTP 403). The checks and this
skill are the only gate. `scripts/pr_tier.py` makes the tier a computed answer,
not a judgment made under time pressure, and it raises the tier whenever the
diff is unreadable.

This skill is installed from `spacemanspiff99/vibecoding` (`baseline/`). Change
it there and run `scripts/baseline_sync.py`, not here.
