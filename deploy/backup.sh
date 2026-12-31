#!/usr/bin/env bash
# Nightly PostgreSQL backup for smartex_land_audit.
#
# Scheduled by deploy/crontab.txt (installed to /etc/cron.d/smartex) as user
# `smartex`, but safe to run by hand:
#
#   sudo -u smartex /srv/smartex/deploy/backup.sh
#
# Produces a pg_dump *custom-format* archive (compressed, restorable, listable),
# verifies it with pg_restore -l, rotates archives older than KEEP_DAYS, and
# optionally mirrors each archive off-box via BACKUP_SYNC. All logging goes to
# LOG_FILE. See deploy/README.md §6.
set -euo pipefail

DB_NAME="${DB_NAME:-smartex_land_audit}"
DB_USER="${DB_USER:-smartex}"
BACKUP_DIR="${BACKUP_DIR:-/home/smartex/backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"
ENV_FILE="${ENV_FILE:-/srv/smartex/.env}"
LOG_FILE="${LOG_FILE:-/var/log/smartex/backup.log}"
# Optional off-box mirror, e.g. BACKUP_SYNC="ubuntu@bastion:/srv/backups/smartex".
# Requires key-based ssh — password prompts would hang a cron run, so sync
# failures are warnings, never fatal (the local archive is always kept).
BACKUP_SYNC="${BACKUP_SYNC:-}"

STAMP="$(date +%Y-%m-%d_%H%M%S)"
OUT="$BACKUP_DIR/${DB_NAME}_${STAMP}.dump"

log() { printf '%s %s\n' "$(date -Is)" "$*" >>"$LOG_FILE"; }

mkdir -p "$BACKUP_DIR" "$(dirname "$LOG_FILE")"

# Never let an overlapping run pile up (same flock pattern as the scrapers).
exec 9>"$BACKUP_DIR/.backup.lock"
flock -n 9 || { log "another backup is in progress — skipping"; exit 0; }

log "starting dump -> $OUT"

# Preferred: local socket with peer auth (OS user smartex == DB role smartex).
# Fallback: TCP on 127.0.0.1 with the password embedded in DATABASE_URL.
dump_ok=0
if pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc -f "$OUT" 2>>"$LOG_FILE"; then
  dump_ok=1
else
  PASS="$(sed -nE 's#^DATABASE_URL=.*://[^:]+:([^@]+)@.*#\1#p' "$ENV_FILE" | head -n1)"
  if [ -n "$PASS" ] && PGPASSWORD="$PASS" pg_dump -h 127.0.0.1 -U "$DB_USER" -d "$DB_NAME" -Fc -f "$OUT" 2>>"$LOG_FILE"; then
    dump_ok=1
  fi
fi

if [ "$dump_ok" -ne 1 ]; then
  rm -f "$OUT"
  log "ERROR: pg_dump failed for $DB_NAME — check DATABASE_URL / pg_hba.conf"
  exit 1
fi

# Integrity check: a dump we cannot list is a dump we cannot restore.
if ! pg_restore -l "$OUT" >/dev/null 2>>"$LOG_FILE"; then
  rm -f "$OUT"
  log "ERROR: archive failed verification, deleted $OUT"
  exit 1
fi

# Rotate: drop archives older than KEEP_DAYS.
find "$BACKUP_DIR" -name "${DB_NAME}_*.dump" -mtime +"$KEEP_DAYS" -delete 2>>"$LOG_FILE" || true

SIZE="$(du -h "$OUT" | cut -f1)"
COUNT="$(find "$BACKUP_DIR" -name "${DB_NAME}_*.dump" | wc -l)"
log "OK: $OUT ($SIZE) — $COUNT archive(s) kept (rotate after ${KEEP_DAYS}d)"

if [ -n "$BACKUP_SYNC" ]; then
  if scp -q -o BatchMode=yes -o ConnectTimeout=10 "$OUT" "$BACKUP_SYNC" 2>>"$LOG_FILE"; then
    log "synced to $BACKUP_SYNC"
  else
    log "WARN: sync to $BACKUP_SYNC failed — local copy kept at $OUT"
  fi
fi
