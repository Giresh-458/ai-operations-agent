#!/bin/sh
# Periodic logical backups of the application database in pg_dump custom format.
# Connection settings come from the standard PGHOST/PGUSER/PGPASSWORD/PGDATABASE
# variables. Old backups are deleted only after a new backup succeeds, so a
# failing database never causes the last good backups to be removed.
set -eu

interval_hours="${BACKUP_INTERVAL_HOURS:-24}"
retention_days="${BACKUP_RETENTION_DAYS:-14}"
case "$interval_hours$retention_days" in
  *[!0-9]*) echo "BACKUP_INTERVAL_HOURS and BACKUP_RETENTION_DAYS must be whole numbers" >&2; exit 1 ;;
esac
if [ "$interval_hours" -lt 1 ] || [ "$retention_days" -lt 1 ]; then
  echo "BACKUP_INTERVAL_HOURS and BACKUP_RETENTION_DAYS must be at least 1" >&2
  exit 1
fi

# Stop promptly and cleanly on "docker compose stop" (a dump in progress is
# abandoned; its .partial file is never mistaken for a backup).
sleep_pid=""
trap 'if [ -n "$sleep_pid" ]; then kill "$sleep_pid" 2>/dev/null; fi; exit 0' TERM INT

mkdir -p /backups
while true; do
  target="/backups/${PGDATABASE}-$(date -u +%Y%m%dT%H%M%SZ).dump"
  if pg_dump --format=custom --file="${target}.partial"; then
    mv "${target}.partial" "${target}"
    echo "$(date -u +%FT%TZ) backup written: ${target} ($(du -h "${target}" | cut -f1))"
    # -mtime +N matches files at least N+1 whole days old.
    find /backups -maxdepth 1 -type f -name '*.dump' -mtime +"$((retention_days - 1))" -print -delete
  else
    rm -f "${target}.partial"
    echo "$(date -u +%FT%TZ) backup FAILED; keeping existing backups" >&2
  fi
  # Sleep in the background so the TERM trap runs immediately.
  sleep "$((interval_hours * 3600))" &
  sleep_pid=$!
  wait "$sleep_pid"
  sleep_pid=""
done
