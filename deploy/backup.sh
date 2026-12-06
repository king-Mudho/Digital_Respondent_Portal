#!/usr/bin/env bash
#
# Back up the production PostgreSQL database.
#
#   sudo bash /srv/agribiz-drp/deploy/backup.sh
#
# docs/23_DEPLOYMENT_ARCHITECTURE.md RPO target: <= 4 hours during active
# fieldwork. Two things call this:
#   - systemd/drp-backup.timer, every 4 hours on the clock (this is what
#     actually meets the RPO; installed and enabled 2026-09-13)
#   - deploy.sh, before every migration, aborting the deploy if it fails
#
# Only handles local rotation -- offsite-backup.sh copies the newest backups
# to Google Drive once configure-offsite-backup.sh has been run.
#
# 6 Dec 2026: the server disk filled to 100% and the portal went down (sign-in
# returned 500). Every run had written a full ~850 MB archive of private_data
# (almost all of it uploaded documents, which rarely change) next to each
# 4 MB database dump: six identical archives a day, kept 14 days, 94 GB. Now:
#   - the file archive is written only when something in private_data changed
#     since the newest archive, so nothing is lost and nothing is duplicated;
#   - file archives are kept DRP_FILE_BACKUP_RETENTION_DAYS (default: the same
#     as the database dumps, 14 days), and the newest is never pruned, however
#     old -- with archives written only on change, it may be the only one;
#   - the archive is skipped, and the run fails, if writing it would leave less
#     than DRP_BACKUP_MIN_FREE_GB free -- the database dump is still taken.

set -euo pipefail

DB_NAME="drp_prod"
BACKUP_DIR="${DRP_BACKUP_DIR:-/srv/agribiz-drp/backups}"
PRIVATE_DIR="${DRP_PRIVATE_DIR:-/srv/agribiz-drp/backend/private_data}"
RETENTION_DAYS="${DRP_BACKUP_RETENTION_DAYS:-14}"
FILE_RETENTION_DAYS="${DRP_FILE_BACKUP_RETENTION_DAYS:-$RETENTION_DAYS}"
MIN_FREE_GB="${DRP_BACKUP_MIN_FREE_GB:-15}"

log()  { printf '\n\033[1;34m==>\033[0m %s\n' "$1"; }
die()  { printf '\033[1;31m[error]\033[0m %s\n' "$1" >&2; exit 1; }

mkdir -p "$BACKUP_DIR"

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
OUT_FILE="$BACKUP_DIR/drp-$TIMESTAMP.sql.gz"

log "Backing up '$DB_NAME' to $OUT_FILE"
sudo -u postgres pg_dump "$DB_NAME" | gzip > "$OUT_FILE" || die "pg_dump failed"

SIZE="$(du -h "$OUT_FILE" | cut -f1)"
printf '    Backup written: %s (%s)\n' "$OUT_FILE" "$SIZE"

# The Kobo submission payloads QA reads, and the uploaded documents, live on
# disk, not in the database, so pg_dump alone never covered them (added
# 2026-09-14).
# Newest by the timestamp in the name, not by mtime, which ties or can be
# touched. (|| true: with none yet, ls fails, and set -e plus pipefail would
# end the run.)
newest_files() { { ls -1 "$BACKUP_DIR"/drp-files-*.tar.gz 2>/dev/null || true; } | sort | tail -1; }
FILES_FAILED=0
if [[ -d "$PRIVATE_DIR" ]]; then
    LAST="$(newest_files)"
    if [[ -n "$LAST" ]] && [[ -z "$(find "$PRIVATE_DIR" -newer "$LAST" -print -quit)" ]]; then
        printf '    Files unchanged since %s -- no new archive needed\n' "$(basename "$LAST")"
    else
        NEED_KB=$(( $(du -sk "$PRIVATE_DIR" | cut -f1) + MIN_FREE_GB * 1024 * 1024 ))
        FREE_KB="$(df -Pk "$BACKUP_DIR" | awk 'NR==2 {print $4}')"
        if (( FREE_KB < NEED_KB )); then
            printf '\033[1;31m[error]\033[0m Not enough disk for the file archive: %s GB free, need the files plus %s GB spare. Skipped.\n' \
                "$(( FREE_KB / 1024 / 1024 ))" "$MIN_FREE_GB" >&2
            FILES_FAILED=1
        else
            FILES_OUT="$BACKUP_DIR/drp-files-$TIMESTAMP.tar.gz"
            STARTED="$(date +%s)"
            tar czf "$FILES_OUT" -C "$(dirname "$PRIVATE_DIR")" "$(basename "$PRIVATE_DIR")" || { rm -f "$FILES_OUT"; die "file backup failed"; }
            # Date the archive from when tar started, so a file saved while it
            # ran counts as changed next time rather than as already archived.
            touch -d "@$STARTED" "$FILES_OUT"
            printf '    Files written: %s (%s)\n' "$FILES_OUT" "$(du -h "$FILES_OUT" | cut -f1)"
        fi
    fi
fi

log "Pruning database dumps older than $RETENTION_DAYS days, file archives older than $FILE_RETENTION_DAYS (keeping the newest)"
find "$BACKUP_DIR" -name 'drp-*.sql.gz' -mtime "+$RETENTION_DAYS" -print -delete
KEEP="$(newest_files)"
find "$BACKUP_DIR" -name 'drp-files-*.tar.gz' -mtime "+$FILE_RETENTION_DAYS" ! -path "$KEEP" -print -delete

log "Current backups"
ls -lh "$BACKUP_DIR"/drp-*.sql.gz 2>/dev/null | tail -3 || echo "    (none yet)"
ls -lh "$BACKUP_DIR"/drp-files-*.tar.gz 2>/dev/null || true
df -h "$BACKUP_DIR" | tail -1

# The database dump above is good either way; a skipped file archive still
# fails the run, so it shows in `systemctl --failed` instead of passing quietly.
(( FILES_FAILED == 0 )) || exit 1
