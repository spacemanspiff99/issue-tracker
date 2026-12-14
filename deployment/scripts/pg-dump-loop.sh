#!/bin/sh
# Scheduled PostgreSQL dumps for the live tracker (issue 0186).
#
# Runs in the db-backup compose service (profile "backup", enabled by live-deploy.sh). Every
# hour it checks for a dump newer than BACKUP_INTERVAL_SECONDS; if there is none it writes
# one with pg_dump -Fc, checks it with pg_restore --list, and only then renames it into place,
# so a partial or unreadable file never looks like a good backup. Then it prunes: the newest
# BACKUP_KEEP_MIN dumps are always kept, and older ones are deleted only once they are older
# than BACKUP_RETENTION_DAYS. Checking for a recent dump (rather than sleeping a fixed day)
# means restarts, deploys, and host reboots neither skip nor pile up dumps.
#
# Connection comes from the standard libpq variables (PGHOST, PGUSER, PGPASSWORD,
# PGDATABASE). The dump directory is on the host, outside any release, for the off-host
# Kopia snapshot to pick up.
#
# Uploads (issue 0196): when UPLOAD_SRC and UPLOAD_BACKUP_DIR are set, every check also mirrors
# the uploads volume into UPLOAD_BACKUP_DIR. Stored uploads are write-once files named by uuid,
# so only new files are copied (through a temporary name, then renamed), nothing is ever
# deleted from the mirror, and in-progress ".partial" files are skipped.
#
#   pg-dump-loop.sh          # loop forever (the service)
#   pg-dump-loop.sh once     # one dump + prune, exit non-zero on failure (manual / tests)
set -u

dir="${BACKUP_DIR:-/backups}"
interval="${BACKUP_INTERVAL_SECONDS:-86400}"
keep_days="${BACKUP_RETENTION_DAYS:-35}"
keep_min="${BACKUP_KEEP_MIN:-30}"
check_every="${BACKUP_CHECK_SECONDS:-3600}"

log() { echo "pg-dump-loop: $*"; }

dump_once() {
  stamp=$(date -u +%Y%m%dT%H%M%SZ) || return 1
  tmp="$dir/.issue-tracker-$stamp.dump.partial"
  out="$dir/issue-tracker-$stamp.dump"
  if ! pg_dump -Fc --no-owner -f "$tmp"; then
    rm -f "$tmp"
    log "ERROR pg_dump failed"
    return 1
  fi
  if [ ! -s "$tmp" ] || ! pg_restore --list "$tmp" >/dev/null; then
    rm -f "$tmp"
    log "ERROR dump is empty or unreadable by pg_restore"
    return 1
  fi
  mv "$tmp" "$out" || return 1
  date -u +%Y-%m-%dT%H:%M:%SZ > "$dir/LAST_SUCCESS"
  log "ok $out $(wc -c < "$out") bytes"
}

prune() {
  # File names sort by UTC timestamp, so reverse name order is newest first.
  ls -1 "$dir"/issue-tracker-*.dump 2>/dev/null | sort -r | tail -n +"$((keep_min + 1))" |
    while read -r old; do
      if [ -n "$(find "$old" -mtime +"$keep_days" 2>/dev/null)" ]; then
        rm -f "$old" && log "pruned $old"
      fi
    done
}

mirror_uploads() {
  src="${UPLOAD_SRC:-}"
  dest="${UPLOAD_BACKUP_DIR:-}"
  [ -n "$src" ] && [ -n "$dest" ] || return 0
  if [ ! -d "$src" ]; then
    log "ERROR upload source $src is missing"
    return 1
  fi
  mkdir -p "$dest" || return 1
  copied=0
  failed=0
  for f in "$src"/*; do
    [ -f "$f" ] || continue
    name=$(basename "$f")
    [ -e "$dest/$name" ] && continue
    if cp "$f" "$dest/.$name.partial" && mv "$dest/.$name.partial" "$dest/$name"; then
      copied=$((copied + 1))
    else
      rm -f "$dest/.$name.partial"
      failed=$((failed + 1))
    fi
  done
  if [ "$failed" -gt 0 ]; then
    log "ERROR uploads mirror: $failed file(s) failed, $copied copied"
    return 1
  fi
  log "uploads mirror ok: $copied new file(s)"
}

recent_dump_exists() {
  [ -n "$(find "$dir" -maxdepth 1 -name 'issue-tracker-*.dump' -mmin -"$((interval / 60))" 2>/dev/null)" ]
}

mkdir -p "$dir" || exit 1

if [ "${1:-}" = "once" ]; then
  dump_once || exit 1
  prune
  mirror_uploads || exit 1
  exit 0
fi

# As PID 1, sh ignores SIGTERM unless trapped, so "docker compose stop" would wait out its
# timeout and SIGKILL. Sleeping in the background and waiting lets the trap fire at once.
trap 'log "stopping"; exit 0' TERM INT

log "started: dir=$dir interval=${interval}s keep_min=$keep_min retention=${keep_days}d"
while true; do
  if ! recent_dump_exists; then
    dump_once || log "will retry in ${check_every}s"
  fi
  prune
  mirror_uploads || log "uploads mirror will retry in ${check_every}s"
  sleep "$check_every" &
  wait $!
done
