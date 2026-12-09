#!/usr/bin/env python3
# Managed by spacemanspiff99/vibecoding baseline v2 (pr-review). Edit it there.
"""Decide how much review a pull request needs, from the files it changes.

Usage:
    python3 scripts/pr_tier.py <PR number>      # reads `gh pr diff --name-only`
    python3 scripts/pr_tier.py --files a b c    # classify a list of paths

Prints one line, `TIER: <trivial|normal|risky> -- <what to do>`, then the
files that set the tier. Exit code is 0 unless the diff or config cannot be read.

The patterns live in `.github/pr-tier.json`, which belongs to this repo:
    {"risky": [regex, ...], "trivial": [regex, ...], "normal_review_model": "sonnet"}

Tiers (pr-merge skill):
    trivial  docs, rules, prompts, config text; no runtime code -> CI only
    normal   runtime code outside the risky paths -> one reviewer on the
             configured model (sonnet unless the repo says otherwise)
    risky    anything matching a risky pattern -> one `opus` reviewer at `medium`

A risky match wins over a trivial one. When unsure the tier goes up, never down.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

CONFIG = Path(__file__).resolve().parent.parent / ".github" / "pr-tier.json"

# Always risky, whatever the repo config says: these change what CI, the agents
# or the deploy are allowed to do.
BUILTIN_RISKY = (
    r"^\.github/workflows/",
    r"^\.claude/settings",
    r"^\.claude/hooks/",
    r"(^|/)\.env",
    r"^\.github/pr-tier\.json$",
    r"^scripts/pr_tier\.py$",
)


def load_config(path: Path = CONFIG) -> dict:
    data = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must hold a JSON object")
    return data


def _compile(patterns) -> tuple[re.Pattern, ...]:
    return tuple(re.compile(p, re.I) for p in patterns)


def classify(paths: list[str], config: dict | None = None) -> tuple[str, list[str]]:
    """Return (tier, the paths that decided it)."""
    config = load_config() if config is None else config
    risky_res = _compile(BUILTIN_RISKY + tuple(config.get("risky", ())))
    trivial_res = _compile(config.get("trivial", ()))
    paths = [p.strip() for p in paths if p.strip()]
    if not paths:
        return "risky", ["(no files found: treating an unreadable diff as risky)"]
    risky = [p for p in paths if any(r.search(p) for r in risky_res)]
    if risky:
        return "risky", risky
    normal = [p for p in paths if not any(r.search(p) for r in trivial_res)]
    if normal:
        return "normal", normal
    return "trivial", paths


def action(tier: str, config: dict) -> str:
    model = config.get("normal_review_model", "sonnet")
    return {
        "trivial": "CI only. No reviewer agent. Merge when checks are green.",
        "normal": (
            f"One `pr-reviewer` on `{model}`. Fix findings, then merge when it "
            "approves and checks are green."
        ),
        "risky": (
            "One `pr-reviewer` on `opus` at `medium` effort, plus the checks "
            "CLAUDE.md lists for the touched area. Merge only when it approves "
            "and checks are green. Production promotion, tags and deploys still "
            "wait for the owner."
        ),
    }[tier]


def changed_files(pr: str) -> list[str]:
    out = subprocess.run(
        ["gh", "pr", "diff", pr, "--name-only"],
        capture_output=True, text=True, check=False,
    )
    if out.returncode != 0:
        print(f"could not read PR {pr}: {out.stderr.strip()}", file=sys.stderr)
        sys.exit(2)
    return out.stdout.splitlines()


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[0] == "--files":
        paths = argv[1:]
    elif len(argv) == 1 and argv[0].isdigit():
        paths = changed_files(argv[0])
    else:
        print(__doc__)
        return 2
    try:
        config = load_config()
    except (OSError, ValueError) as exc:
        print(f"could not read {CONFIG}: {exc}", file=sys.stderr)
        return 2
    tier, deciding = classify(paths, config)
    print(f"TIER: {tier} -- {action(tier, config)}")
    for p in deciding[:15]:
        print(f"  {p}")
    if len(deciding) > 15:
        print(f"  ... and {len(deciding) - 15} more")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
