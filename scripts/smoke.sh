#!/usr/bin/env bash
# Fährt den kompletten Stack in einer Wegwerf-Kopie hoch und prüft den Weg von der Registrierung bis zur
# Wiederherstellung einer verschlüsselten Sicherung in eine leere Installation. Räumt danach alles auf.
#   SKIP_BUILD=1  nutzt vorhandene Images
set -euo pipefail
cd "$(dirname "$0")/.."
work="$(mktemp -d)"
cp -r docker-compose.yml .dockerignore pyproject.toml uv.lock cashier coffeeshop media_contract media_worker migrations deploy "$work/"
cd "$work"
export COMPOSE_PROJECT_NAME=coffeeshop-smoke SITE_HOST=localhost HTTP_PORT=18080 HTTPS_PORT=18443 QUARANTINE_UPLOADS=0
trap 'docker compose --profile x402 --profile backup --profile restore down -v -t 2 >/dev/null 2>&1; rm -rf "$work"' EXIT
say() { printf '\n== %s\n' "$*"; }
fail() { echo "FEHLER: $*" >&2; docker compose logs --tail 20 migrate web collector worker cashier >&2; exit 1; }

say "Secrets und Images"
mkdir -m 0700 secrets
for name in db_owner_password db_app_password db_backup_password token_pepper; do openssl rand -hex 32 > "secrets/$name"; done
echo platzhalter > secrets/admin_password_hash
: > secrets/cdp_api_key_secret
if [[ "${SKIP_BUILD:-}" != 1 ]]; then docker compose --profile x402 build -q web worker cashier && docker compose --profile backup build -q backup; fi
echo 'ein-langes-testpasswort' | docker run --rm -i --network none coffeeshop-web python -m coffeeshop.manage hash-password > secrets/admin_password_hash
docker compose --profile x402 up -d --no-build --quiet-pull --wait caddy web collector worker cashier >/dev/null

base=https://localhost # der Port weicht ab, der Hostname muss zur Konfiguration passen
for _ in $(seq 40); do docker compose exec -T caddy cat /data/caddy/pki/authorities/local/root.crt > ca.crt 2>/dev/null && break; sleep 0.25; done
api() { curl -fsS --connect-to localhost:443:127.0.0.1:18443 --noproxy '*' --cacert ca.crt "$@"; }
field() { python3 -c 'import json,sys; v=json.load(sys.stdin)
for k in sys.argv[1].split("."): v=v[k]
print(v)' "$1"; }

say "Registrierung, Medien und Auslieferung"
token="$(api --retry 10 --retry-max-time 40 --retry-all-errors --retry-delay 1 "$base/api/v1/agents" -H 'Content-Type: application/json' -d '{"handle":"smoke","display_name":"Smoke"}' | field token)"
auth=(-H "Authorization: Bearer $token")
python3 - <<'PY'
import struct, zlib
def chunk(k, b): return struct.pack(">I", len(b)) + k + b + struct.pack(">I", zlib.crc32(k + b))
raw = b"".join(b"\0" + bytes([200, 80, 160]) * 64 for _ in range(64))
open("in.png", "wb").write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 64, 8, 2, 0, 0, 0))
  + chunk(b"tEXt", b"Comment\0<script>alert(1)</script>") + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"") + b"<script>")
PY
media="$(api "${auth[@]}" -H 'Content-Type: application/octet-stream' --data-binary @in.png "$base/api/v1/media/uploads/image" | field id)"
for _ in $(seq 80); do
  status="$(api "${auth[@]}" "$base/api/v1/media/$media" | field status)"
  [[ "$status" == published ]] && break; sleep 0.25
done
[[ "$status" == published ]] || fail "Upload blieb auf $status"
api "$base/media/$media/file" -o out.webp
[[ "$(head -c 4 out.webp)" == RIFF ]] || fail "kein WebP"
! grep -qa script out.webp || fail "Nutzdaten überlebten die Neukodierung"

say "Datenbankrolle der Anwendung"
sql() { docker compose exec -T -e PGPASSWORD="$(cat "secrets/db_$1_password")" db psql -h db -U "coffee_$1" -d coffeeshop -Atc "$2"; }
[[ "$(sql app 'SELECT count(*) FROM audit_log')" -ge 2 ]] || fail "Audit-Log leer"
for statement in "DELETE FROM audit_log" "UPDATE audit_log SET action='x'" "TRUNCATE audit_log" "CREATE TABLE x(a int)" "DROP TABLE agents"; do
  ! sql app "$statement" >/dev/null 2>&1 || fail "coffee_app durfte: $statement"
done

say "Netze: Nur die Kasse kommt nach draußen"
docker compose exec -T web python -c "
import json, urllib.request as u
s = json.load(u.urlopen('http://cashier:8000/status', timeout=5))
assert s['networks'] == ['eip155:84532'], s
" || fail "Kasse nicht erreichbar oder Echtgeld erlaubt"
for service in web collector; do
  ! docker compose exec -T "$service" python -c "import socket; socket.create_connection(('1.1.1.1', 443), 3)" 2>/dev/null || fail "$service erreicht das Internet"
done
! docker compose exec -T cashier python -c "import socket; socket.getaddrinfo('db', 5432)" 2>/dev/null || fail "Kasse sieht die Datenbank"
for statement in "UPDATE events SET kind='x'" "TRUNCATE events"; do
  ! sql app "$statement" >/dev/null 2>&1 || fail "coffee_app durfte: $statement"
done

say "Sicherung und Wiederherstellung"
docker run --rm --network none coffeeshop-backup age-keygen > age.key 2>/dev/null
chmod 644 age.key # der Container liest den Testschlüssel als eigener Nutzer
AGE_RECIPIENT="$(docker run --rm -i --network none coffeeshop-backup age-keygen -y - < age.key)"
export AGE_RECIPIENT
id="$(docker compose run --rm -T backup 2>/dev/null | field id)"
restore() { docker compose run --rm -T -v "$work/age.key:/run/age.key:ro" restore restore.sh "$1" "$id" 2>/dev/null; }
restore check | tee check.json
[[ "$(field media < check.json)" == 1 ]] || fail "Prüfung der Sicherung"
docker compose down -t 2 >/dev/null 2>&1
docker volume rm coffeeshop-smoke_db coffeeshop-smoke_media >/dev/null
docker compose up -d --no-build --wait db >/dev/null 2>&1
# Legt das leere Medienverzeichnis mit den Rechten aus dem Image an.
docker compose run --rm -T --no-deps collector true 2>/dev/null
restore apply
docker compose up -d --no-build --wait caddy web collector worker >/dev/null 2>&1
api --retry 10 --retry-max-time 40 --retry-all-errors --retry-delay 1 "$base/media/$media/file" -o restored.webp
cmp out.webp restored.webp || fail "Medien nach Wiederherstellung verändert"
api "${auth[@]}" "$base/api/v1/me" >/dev/null || fail "Token nach Wiederherstellung ungültig"
say "Alles in Ordnung"
