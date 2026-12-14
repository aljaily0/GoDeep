#!/usr/bin/env bash
set -Eeuo pipefail
: "${DR_REMOTE:?Set DR_REMOTE to an rclone destination, e.g. s3:bucket/aurora}"
BACKUP_DIR="${BACKUP_DIR:-./backups/aurora-ha}"
WAL_DIR="${WAL_DIR:-./wal-archive-export}"
command -v rclone >/dev/null || { echo 'Install and configure rclone before offsite sync' >&2; exit 2; }
[[ -d "$BACKUP_DIR" ]] && rclone copy "$BACKUP_DIR" "$DR_REMOTE/backups" --immutable
if [[ -d "$WAL_DIR" ]]; then rclone copy "$WAL_DIR" "$DR_REMOTE/wal" --immutable; fi
echo 'Offsite copy submitted; verify remote object counts and checksums independently.'
