"""Behaviour of deployment/scripts/pg-dump-loop.sh (issue 0186), with pg_dump stubbed.

The script runs in the db-backup compose service. These tests run it in ``once`` mode with
fake ``pg_dump``/``pg_restore`` on PATH, so no database is touched.
"""

import os
import subprocess
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "deployment" / "scripts" / "pg-dump-loop.sh"

PG_DUMP_OK = """#!/bin/sh
while [ $# -gt 0 ]; do
  if [ "$1" = "-f" ]; then shift; printf 'PGDMP fake dump' > "$1"; fi
  shift
done
"""
PG_DUMP_FAIL = """#!/bin/sh
while [ $# -gt 0 ]; do
  if [ "$1" = "-f" ]; then shift; printf 'partial' > "$1"; fi
  shift
done
exit 1
"""
PG_RESTORE_OK = "#!/bin/sh\nexit 0\n"
PG_RESTORE_FAIL = "#!/bin/sh\nexit 1\n"


def _run(tmp_path: Path, pg_dump: str, pg_restore: str = PG_RESTORE_OK, **env: str):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (("pg_dump", pg_dump), ("pg_restore", pg_restore)):
        stub = bin_dir / name
        stub.write_text(body)
        stub.chmod(0o755)
    backups = tmp_path / "backups"
    run_env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "BACKUP_DIR": str(backups),
        **env,
    }
    result = subprocess.run(["sh", str(SCRIPT), "once"], env=run_env, capture_output=True, text=True, check=False)
    return result, backups


def _dumps(backups: Path) -> list[Path]:
    return sorted(backups.glob("issue-tracker-*.dump"))


def test_successful_dump_is_kept_and_marked(tmp_path: Path) -> None:
    result, backups = _run(tmp_path, PG_DUMP_OK)

    assert result.returncode == 0, result.stdout + result.stderr
    dumps = _dumps(backups)
    assert len(dumps) == 1
    assert dumps[0].read_text() == "PGDMP fake dump"
    assert (backups / "LAST_SUCCESS").read_text().strip()
    assert not list(backups.glob(".*.partial"))


def test_failed_pg_dump_leaves_no_dump_or_partial(tmp_path: Path) -> None:
    result, backups = _run(tmp_path, PG_DUMP_FAIL)

    assert result.returncode != 0
    assert _dumps(backups) == []
    assert not list(backups.glob(".*.partial"))
    assert not (backups / "LAST_SUCCESS").exists()


def test_unreadable_dump_is_discarded(tmp_path: Path) -> None:
    result, backups = _run(tmp_path, PG_DUMP_OK, PG_RESTORE_FAIL)

    assert result.returncode != 0
    assert _dumps(backups) == []
    assert not list(backups.glob(".*.partial"))


def test_retention_keeps_minimum_count_and_recent_dumps(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    sixty_days_ago = time.time() - 60 * 86400
    # 40 old daily dumps, all past the 35-day retention window.
    for day in range(1, 41):
        old = backups / f"issue-tracker-202601{day:02d}T000000Z.dump" if day <= 31 else (
            backups / f"issue-tracker-202602{day - 31:02d}T000000Z.dump"
        )
        old.write_text("old")
        os.utime(old, (sixty_days_ago, sixty_days_ago))

    result, backups = _run(tmp_path, PG_DUMP_OK, BACKUP_KEEP_MIN="30", BACKUP_RETENTION_DAYS="35")

    assert result.returncode == 0, result.stdout + result.stderr
    remaining = _dumps(backups)
    # The new dump plus the 29 newest old ones survive; the 11 oldest are pruned.
    assert len(remaining) == 30
    assert remaining[0].name == "issue-tracker-20260112T000000Z.dump"
    assert remaining[-1].read_text() == "PGDMP fake dump"


def test_dumps_inside_retention_window_are_never_pruned(tmp_path: Path) -> None:
    backups = tmp_path / "backups"
    backups.mkdir()
    for day in range(1, 6):
        (backups / f"issue-tracker-202601{day:02d}T000000Z.dump").write_text("recent")

    result, backups = _run(tmp_path, PG_DUMP_OK, BACKUP_KEEP_MIN="2", BACKUP_RETENTION_DAYS="35")

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(_dumps(backups)) == 6


def test_uploads_are_mirrored_once_and_never_deleted(tmp_path: Path) -> None:
    """Issue 0196: the uploads volume is copied into the backups directory with each check."""
    src = tmp_path / "uploads"
    src.mkdir()
    (src / "11111111-1111-4111-8111-111111111111").write_bytes(b"one")
    (src / ".22222222-2222-4222-8222-222222222222.abcd.partial").write_bytes(b"in progress")
    dest = tmp_path / "backup-uploads"
    env = {"UPLOAD_SRC": str(src), "UPLOAD_BACKUP_DIR": str(dest)}

    result, _ = _run(tmp_path, PG_DUMP_OK, **env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(p.name for p in dest.iterdir()) == ["11111111-1111-4111-8111-111111111111"]
    assert "uploads mirror ok: 1 new file(s)" in result.stdout

    # A mirrored file is never overwritten or removed; new files are added.
    (src / "11111111-1111-4111-8111-111111111111").write_bytes(b"changed")
    (src / "33333333-3333-4333-8333-333333333333").write_bytes(b"three")
    (dest / "44444444-4444-4444-8444-444444444444").write_bytes(b"gone from source")
    result, _ = _run(tmp_path, PG_DUMP_OK, **env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (dest / "11111111-1111-4111-8111-111111111111").read_bytes() == b"one"
    assert (dest / "33333333-3333-4333-8333-333333333333").read_bytes() == b"three"
    assert (dest / "44444444-4444-4444-8444-444444444444").exists()
    assert not list(dest.glob(".*"))


def test_missing_upload_source_fails_once_mode(tmp_path: Path) -> None:
    result, backups = _run(
        tmp_path, PG_DUMP_OK, UPLOAD_SRC=str(tmp_path / "absent"), UPLOAD_BACKUP_DIR=str(tmp_path / "dest")
    )
    assert result.returncode != 0
    assert "upload source" in result.stdout
    assert len(_dumps(backups)) == 1  # the database dump itself still succeeded


def test_uploads_mirror_is_off_without_configuration(tmp_path: Path) -> None:
    result, _ = _run(tmp_path, PG_DUMP_OK)
    assert result.returncode == 0
    assert "uploads mirror" not in result.stdout
