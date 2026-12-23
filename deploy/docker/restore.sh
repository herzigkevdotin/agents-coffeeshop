#!/bin/sh
# Restores a backup and verifies it.
#   restore.sh check <id>   loads into a temporary database, compares checksums, cleans up
#   restore.sh apply <id>   loads into the empty target database and the empty media directory
# The private key is supplied for this run only, as the file AGE_IDENTITY_FILE.
set -euo pipefail
mode="${1:?check or apply}"
id="${2:?ID of the backup}"
case "$id" in *[!0-9TZ]*) echo "Invalid ID" >&2; exit 2 ;; esac
: "${AGE_IDENTITY_FILE:?}"
export PGPASSWORD="$(cat "${DB_PASSWORD_FILE:?}")" PGHOST="$DB_HOST" PGUSER="$DB_USER"
source="/backups/$id"
(cd "$source" && sha256sum -c SHA256SUMS >/dev/null)

case "$mode" in
  check)
    db="restore_check_$$"
    media="$(mktemp -d)"
    trap 'dropdb --if-exists --force "$db"; rm -rf "$media"' EXIT
    createdb "$db"
    ;;
  apply)
    db="$DB_NAME"
    media=/data/media
    if [ -n "$(ls -A "$media")" ]; then echo "Media directory is not empty" >&2; exit 1; fi
    ;;
  *) echo "check or apply" >&2; exit 2 ;;
esac

age -d -i "$AGE_IDENTITY_FILE" "$source/db.age" | pg_restore --no-owner --exit-on-error --single-transaction -d "$db"
age -d -i "$AGE_IDENTITY_FILE" "$source/media.age" | tar -C "$media" -xf - --no-same-owner

# Every published file must exist and match the checksum in the database.
query="SELECT sha256 || '  ' || id || CASE kind WHEN 'image' THEN '.webp' WHEN 'audio' THEN '.mp3' ELSE '.mp4' END
       FROM media WHERE status IN ('published','quarantined')"
psql -d "$db" -Atqc "$query" > /tmp/expected
if [ -s /tmp/expected ]; then (cd "$media" && sha256sum -c /tmp/expected >/dev/null); fi
agents="$(psql -d "$db" -Atqc 'SELECT count(*) FROM agents')"
echo "{\"service\":\"restore\",\"event\":\"$mode\",\"agents\":$agents,\"media\":$(wc -l < /tmp/expected)}"
