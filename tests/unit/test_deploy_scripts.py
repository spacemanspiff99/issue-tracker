"""Static checks on the deploy shell scripts.

remote-compose-deploy.sh passes each remote step to ``target_run`` as one double-quoted
string. An unescaped ``"`` inside that string ends it early, and the rest is parsed by the
local shell (a 2026-12-07 live deploy failed on ``<default>`` being read as a redirect).
"""

import shlex
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "deployment" / "scripts" / "remote-compose-deploy.sh"


def _target_run_calls(text: str) -> list[str]:
    """Return the source of each multi-line ``target_run \\`` call."""
    lines = text.splitlines()
    calls = []
    i = 0
    while i < len(lines):
        if lines[i].strip() == "target_run \\":
            block = [lines[i]]
            i += 1
            # The quoted script runs until a line that ends the double-quoted string.
            while i < len(lines):
                block.append(lines[i])
                end = lines[i].rstrip()
                if len(block) > 2 and end.endswith('"') and not end.endswith('\\"'):
                    break
                i += 1
            calls.append("\n".join(block))
        i += 1
    return calls


def test_remote_steps_are_found() -> None:
    assert _target_run_calls(SCRIPT.read_text()), "expected multi-line target_run calls"


def test_each_remote_step_is_a_single_shell_word() -> None:
    for call in _target_run_calls(SCRIPT.read_text()):
        try:
            words = shlex.split(call.replace("\\\n", " "), posix=True)
        except ValueError as exc:  # unbalanced quotes
            raise AssertionError(f"target_run call does not parse as shell words: {exc}") from exc
        assert len(words) == 2, (
            "target_run must get exactly one quoted argument; an unescaped quote split it into "
            f"{len(words)} words starting at: {words[2] if len(words) > 2 else ''!r}"
        )
