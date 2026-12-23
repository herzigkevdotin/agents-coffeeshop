#!/bin/sh
# Verschlüsselte Sicherung von Datenbank und Medien.
# Auf dem Server liegt nur der öffentliche Schlüssel. Er kann Sicherungen schreiben, aber nicht lesen.
set -euo pipefail
: "${AGE_RECIPIENT:?AGE_RECIPIENT fehlt (öffentlicher age-Schlüssel)}"
export PGPASSWORD="$(cat "${DB_PASSWORD_FILE:?}")"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
partial="/backups/.partial-$stamp"
trap 'rm -rf "$partial"' EXIT
umask 077
mkdir "$partial"
# Zuerst die Datenbank: Zu jeder Zeile existiert die Datei dann schon.
pg_dump -h "$DB_HOST" -U "$DB_USER" -d "$DB_NAME" -Fc --no-owner | age -r "$AGE_RECIPIENT" -o "$partial/db.age"
tar -C /data/media -cf - . | age -r "$AGE_RECIPIENT" -o "$partial/media.age"
(cd "$partial" && sha256sum db.age media.age > SHA256SUMS)
mv "$partial" "/backups/$stamp"
find /backups -mindepth 1 -maxdepth 1 -type d -name '20*' -mtime "+${KEEP_DAYS:-14}" -exec rm -rf {} +
echo "{\"service\":\"backup\",\"event\":\"done\",\"id\":\"$stamp\"}"
