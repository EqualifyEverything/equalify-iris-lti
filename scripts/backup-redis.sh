#!/usr/bin/env bash
# Snapshot the connector's Redis into ./backups and, with BACKUP_S3_BUCKET
# set, upload the copy with the AWS CLI. Run it from cron on the host:
#
#     0 */6 * * * cd /path/to/equalify-iris-canvas && bash scripts/backup-redis.sh
#
# Exits 1 when Redis isn't running or the snapshot doesn't finish in time,
# 2 when the copy out of the container fails, 3 when the upload fails.
#
# Settings, with their defaults:
#   BACKUP_S3_BUCKET=                 such as s3://my-bucket/iris-canvas
#   BACKUP_RETENTION_DAYS=14          local copies older than this are deleted
#   BACKUP_TIMEOUT_SECONDS=300
#   BACKUP_DIR=./backups
#   REDIS_SERVICE=redis

set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-./backups}"
BACKUP_S3_BUCKET="${BACKUP_S3_BUCKET:-}"
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
BACKUP_TIMEOUT_SECONDS="${BACKUP_TIMEOUT_SECONDS:-300}"
REDIS_SERVICE="${REDIS_SERVICE:-redis}"

ts="$(date -u +%Y%m%dT%H%M%SZ)"
out_name="redis-${ts}.rdb"
out_path="${BACKUP_DIR}/${out_name}"

mkdir -p "$BACKUP_DIR"

container_id="$(docker compose ps -q "$REDIS_SERVICE" || true)"
if [[ -z "$container_id" ]]; then
    echo "ERROR: redis service '$REDIS_SERVICE' is not running. Start with 'docker compose up -d redis'." >&2
    exit 1
fi

before_lastsave="$(docker exec "$container_id" redis-cli LASTSAVE | tr -d '\r')"
echo "[$ts] triggering BGSAVE on $container_id (current lastsave: $before_lastsave)"

# BGSAVE errors when a save is already running; either way, wait for LASTSAVE.
bgsave_out="$(docker exec "$container_id" redis-cli BGSAVE 2>&1 || true)"
echo "  BGSAVE: $bgsave_out"

elapsed=0
while [[ "$elapsed" -lt "$BACKUP_TIMEOUT_SECONDS" ]]; do
    current="$(docker exec "$container_id" redis-cli LASTSAVE | tr -d '\r')"
    if [[ "$current" -gt "$before_lastsave" ]]; then
        echo "  BGSAVE completed at lastsave=$current (after ${elapsed}s)"
        break
    fi
    sleep 2
    elapsed=$((elapsed + 2))
done

if [[ "$elapsed" -ge "$BACKUP_TIMEOUT_SECONDS" ]]; then
    echo "ERROR: BGSAVE did not complete within ${BACKUP_TIMEOUT_SECONDS}s" >&2
    exit 1
fi

if ! docker cp "$container_id":/data/dump.rdb "$out_path"; then
    echo "ERROR: docker cp failed for $out_path" >&2
    exit 2
fi
size="$(stat -c '%s' "$out_path" 2>/dev/null || stat -f '%z' "$out_path")"
echo "  wrote $out_path ($size bytes)"

if [[ -n "$BACKUP_S3_BUCKET" ]]; then
    if ! command -v aws >/dev/null 2>&1; then
        echo "WARNING: BACKUP_S3_BUCKET set but 'aws' CLI not on PATH; local-only backup." >&2
    else
        s3_dest="${BACKUP_S3_BUCKET%/}/${out_name}"
        echo "  uploading to $s3_dest"
        if ! aws s3 cp "$out_path" "$s3_dest"; then
            echo "ERROR: S3 upload failed" >&2
            exit 3
        fi
    fi
fi

# The bucket's own lifecycle rules handle remote copies.
pruned=0
while IFS= read -r old; do
    rm -f "$old" && pruned=$((pruned + 1))
done < <(find "$BACKUP_DIR" -maxdepth 1 -name 'redis-*.rdb' -type f -mtime "+${BACKUP_RETENTION_DAYS}" 2>/dev/null || true)

if [[ "$pruned" -gt 0 ]]; then
    echo "  pruned $pruned local backup(s) older than ${BACKUP_RETENTION_DAYS} days"
fi

echo "[$ts] backup complete"
