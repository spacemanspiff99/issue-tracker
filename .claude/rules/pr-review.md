<!-- Managed by spacemanspiff99/vibecoding baseline v2 (module pr-review). Edit it there and run scripts/baseline_sync.py; a local edit is overwritten. -->
# Pull requests: review and merge them yourself

Whenever you open a pull request into `main`, run the
`pr-merge` skill
(`.claude/skills/pr-merge/SKILL.md`) straight away. It picks the review depth
with `scripts/pr_tier.py`, has the `pr-reviewer` agent review on Sonnet or
Opus, fixes what it finds, waits for green checks and merges. Do not hand the
PR to the owner or ask whether to merge, except for the steps the skill says
wait for the owner.
