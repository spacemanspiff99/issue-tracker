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


def _run_hostname_check(tmp_path, short: str, fqdn: str, expected: str):
    import re
    import subprocess
    from pathlib import Path

    script = Path(__file__).resolve().parents[2] / "deployment/scripts/remote-compose-deploy.sh"
    block = re.search(r"# BEGIN hostname-check.*?# END hostname-check", script.read_text(), re.S).group(0)
    stub = tmp_path / "hostname"
    stub.write_text(f'#!/bin/sh\nif [ "$1" = "-f" ]; then echo {fqdn}; else echo {short}; fi\n')
    stub.chmod(0o755)
    harness = (
        f'set -euo pipefail\nexport PATH="{tmp_path}:$PATH"\ntarget_run() {{ bash -c "$1"; }}\n'
        f'expected_target_hostname="{expected}"\ndeploy_environment=live\n{block}\necho PASSED\n'
    )
    return subprocess.run(["bash", "-c", harness], capture_output=True, text=True)


def test_hostname_check_accepts_short_or_fully_qualified_name(tmp_path):
    for short, fqdn in [("dev", "dev.it.462111.xyz"), ("dev.it.462111.xyz", "dev.it.462111.xyz")]:
        result = _run_hostname_check(tmp_path, short, fqdn, "dev.it.462111.xyz")
        assert result.returncode == 0 and "PASSED" in result.stdout, result.stderr


def test_hostname_check_still_refuses_another_host(tmp_path):
    for short, fqdn in [("uat", "uat.it.462111.xyz"), ("dev", "dev.example.com"), ("dev", "")]:
        result = _run_hostname_check(tmp_path, short, fqdn, "dev.it.462111.xyz")
        assert result.returncode == 2 and "Refusing live deploy" in result.stderr
