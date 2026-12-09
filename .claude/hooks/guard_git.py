#!/usr/bin/env python3
# Managed by spacemanspiff99/vibecoding baseline v2 (guard-hook). Edit it there.
"""PreToolUse guard for Bash: a backstop for the git rules in CLAUDE.md.

- deny: force-push (-f, clusters such as -uf, --force*, +refspec), --mirror,
  or a remote delete (-d/--delete, :ref) that targets or may target a shared
  branch;
- deny: a direct push to the production branch, where it is separate from the
  working branch (DENY_PROD_PUSH);
- ask (owner at the keyboard): `gh pr merge` on a PR whose base is the
  production branch, or with --admin; `gh pr merge` whose base cannot be read
  within the time budget. Where the production branch is also the only working
  branch (AUTO_MERGE_PROD), a merge into it asks only when
  `scripts/pr_tier.py` does not say `trivial` or `normal`.

The rules themselves still apply to anything this parser cannot recognise.
Prints nothing and exits 0 when the command is fine. Fails open on malformed
input or an internal error, because a broken guard must not stop all work.
"""
from __future__ import annotations

import fnmatch
import json
import re
import shlex
import subprocess
import sys

PROD_BRANCH = "main"
SHARED_BRANCHES = ['main']
AUTO_MERGE_PROD = False
DENY_PROD_PUSH = False

SEPARATORS = {";", "&&", "||", "|", "&"}


def is_shared(ref: str) -> bool:
    ref = ref.removeprefix("refs/heads/").removeprefix("origin/")
    return any(fnmatch.fnmatchcase(ref, pat) for pat in SHARED_BRANCHES)


def segments(command: str) -> list[list[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    out, cur = [], []
    for tok in lexer:
        if tok in SEPARATORS:
            if cur:
                out.append(cur)
            cur = []
        else:
            cur.append(tok)
    if cur:
        out.append(cur)
    # unwrap `bash -c "..."` / `sh -c "..."` / `eval "..."`
    expanded = []
    for seg in out:
        if len(seg) >= 3 and seg[0] in {"bash", "sh", "zsh"} and seg[1] == "-c":
            expanded.extend(segments(seg[2]))
        elif len(seg) >= 2 and seg[0] == "eval":
            expanded.extend(segments(" ".join(seg[1:])))
        else:
            expanded.append(seg)
    return expanded


def check_push(args: list[str]) -> tuple[str, str] | None:
    flags = [a for a in args if a.startswith("-")]
    positional = [a for a in args if not a.startswith("-")]
    refspecs = positional[1:]  # first positional is the remote
    force = any(
        a in {"--force", "--force-with-lease", "--force-if-includes"}
        or a.startswith("--force-with-lease=")
        or (re.fullmatch(r"-[a-zA-Z]+", a) and "f" in a)
        for a in flags
    ) or any(r.startswith("+") for r in refspecs)
    delete = (
        "--delete" in flags
        or any(re.fullmatch(r"-[a-zA-Z]*d[a-zA-Z]*", a) for a in flags)
        or any(r.startswith(":") for r in refspecs)
    )
    if "--mirror" in flags:
        return "deny", "git push --mirror rewrites every shared branch"
    targets = [r.lstrip("+").split(":")[-1] for r in refspecs]
    if force or delete:
        what = "force-push" if force else "remote delete"
        if not targets:
            return "deny", f"{what} with no explicit branch may hit a shared branch"
        hit = [t for t in targets if is_shared(t) or t in {"HEAD", "@"}]
        if hit:
            return "deny", f"{what} of shared branch {', '.join(hit)}"
    if DENY_PROD_PUSH and any(
        t.removeprefix("refs/heads/") == PROD_BRANCH for t in targets
    ):
        return "deny", (
            f"direct push to {PROD_BRANCH}; production changes go through a PR "
            "the owner approves"
        )
    return None


def pr_base(number: str) -> str | None:
    try:
        out = subprocess.run(
            ["gh", "pr", "view", number, "--json", "baseRefName", "-q", ".baseRefName"],
            capture_output=True, text=True, timeout=3.5, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def pr_tier(number: str) -> str | None:
    try:
        out = subprocess.run(
            [sys.executable, "scripts/pr_tier.py", number],
            capture_output=True, text=True, timeout=4, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.match(r"TIER: (\w+)", out.stdout)
    return m.group(1) if out.returncode == 0 and m else None


def check_gh_merge(args: list[str]) -> tuple[str, str] | None:
    if "--admin" in args:
        return "ask", "gh pr merge --admin bypasses checks"
    numbers = [a for a in args if re.fullmatch(r"\d+", a)]
    if not numbers:
        return "ask", "gh pr merge without a PR number: cannot check its base branch"
    for n in numbers:
        base = pr_base(n)
        if base is None:
            return "ask", f"could not read the base branch of PR {n}"
        if base == PROD_BRANCH:
            if AUTO_MERGE_PROD and pr_tier(n) in {"trivial", "normal"}:
                continue
            return "ask", f"PR {n} merges into {PROD_BRANCH}; that waits for the owner"
    return None


def decide(command: str) -> tuple[str, str] | None:
    results = []
    for seg in segments(command):
        # drop leading env assignments and `git -C dir` style options
        while seg and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", seg[0]):
            seg = seg[1:]
        if len(seg) >= 2 and seg[0] == "git":
            rest = seg[1:]
            while rest and rest[0].startswith("-"):
                rest = rest[2:] if rest[0] in {"-C", "-c"} else rest[1:]
            if rest and rest[0] == "push":
                results.append(check_push(rest[1:]))
        elif len(seg) >= 3 and seg[0] == "gh" and seg[1] == "pr" and seg[2] == "merge":
            results.append(check_gh_merge(seg[3:]))
    results = [r for r in results if r]
    if not results:
        return None
    decision = "deny" if any(r[0] == "deny" for r in results) else "ask"
    return decision, "; ".join(r[1] for r in results)


def main() -> int:
    try:
        data = json.load(sys.stdin)
        command = data.get("tool_input", {}).get("command", "")
        verdict = decide(command) if isinstance(command, str) else None
    except Exception:  # fail open
        return 0
    if verdict:
        decision, reason = verdict
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": f"guard_git: {reason}",
        }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
