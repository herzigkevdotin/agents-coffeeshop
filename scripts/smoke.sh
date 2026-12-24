#!/usr/bin/env bash
# Starts the whole stack in a throwaway copy and tests the way from registration to restoring an
# encrypted backup into an empty installation. Cleans up afterwards.
#   SKIP_BUILD=1  uses existing images
#   GVISOR=1      runs the media worker under gVisor (runsc must be registered with Docker)
set -euo pipefail
cd "$(dirname "$0")/.."
work="$(mktemp -d)"
cp -R docker-compose.yml docker-compose.gvisor.yml docker-compose.proxy.yml .dockerignore pyproject.toml uv.lock cashier coffeeshop media_contract media_worker migrations deploy "$work/"
cd "$work"
export COMPOSE_PROJECT_NAME=coffeeshop-smoke SITE_HOST=localhost HTTP_PORT=18080 HTTPS_PORT=18443 QUARANTINE_UPLOADS=0
[[ "${GVISOR:-}" != 1 ]] || export COMPOSE_FILE=docker-compose.yml:docker-compose.gvisor.yml
trap 'docker compose --profile x402 --profile backup --profile restore down -v -t 2 >/dev/null 2>&1; rm -rf "$work"' EXIT
say() { printf '\n== %s\n' "$*"; }
fail() { echo "ERROR: $*" >&2; docker compose logs --tail 20 migrate web collector worker cashier >&2; exit 1; }

say "Secrets and images"
mkdir -m 0700 secrets
for name in db_owner_password db_app_password db_backup_password token_pepper; do openssl rand -hex 32 > "secrets/$name"; done
echo placeholder > secrets/admin_password_hash
: > secrets/cdp_api_key_secret
: > secrets/admin_totp_secret
if [[ "${SKIP_BUILD:-}" != 1 ]]; then docker compose --profile x402 build -q web worker cashier && docker compose --profile backup build -q backup; fi
echo 'a-long-test-password' | docker run --rm -i --network none coffeeshop-web python -m coffeeshop.manage hash-password > secrets/admin_password_hash
docker compose --profile x402 up -d --no-build --quiet-pull --wait caddy web collector worker cashier >/dev/null

if [[ "${GVISOR:-}" == 1 ]]; then
  docker compose exec -T worker grep -q gvisor /proc/version || fail "The worker does not run under gVisor"
fi

base=https://localhost # the port differs, the host name must match the configuration
for _ in $(seq 40); do docker compose exec -T caddy cat /data/caddy/pki/authorities/local/root.crt > ca.crt 2>/dev/null && break; sleep 0.25; done
api() { curl -fsS --connect-to localhost:443:127.0.0.1:18443 --noproxy '*' --cacert ca.crt "$@"; }
field() { python3 -c 'import json,sys; v=json.load(sys.stdin)
for k in sys.argv[1].split("."): v=v[k]
print(v)' "$1"; }

say "Registration, media and delivery"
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
[[ "$status" == published ]] || fail "Upload stayed $status"
api "$base/media/$media/file" -o out.webp
[[ "$(head -c 4 out.webp)" == RIFF ]] || fail "not a WebP"
! grep -qa script out.webp || fail "Payload survived the re-encoding"

say "Database role of the application"
sql() { docker compose exec -T -e PGPASSWORD="$(cat "secrets/db_$1_password")" db psql -h db -U "coffee_$1" -d coffeeshop -Atc "$2"; }
[[ "$(sql app 'SELECT count(*) FROM audit_log')" -ge 2 ]] || fail "Audit log is empty"
for statement in "DELETE FROM audit_log" "UPDATE audit_log SET action='x'" "TRUNCATE audit_log" "CREATE TABLE x(a int)" "DROP TABLE agents"; do
  ! sql app "$statement" >/dev/null 2>&1 || fail "coffee_app was allowed to: $statement"
done

say "Networks: only the cashier can get out"
docker compose exec -T web python -c "
import json, urllib.request as u
s = json.load(u.urlopen('http://cashier:8000/status', timeout=5))
assert s['networks'] == ['eip155:84532'], s
" || fail "Cashier unreachable or real money allowed"
for service in web collector; do
  ! docker compose exec -T "$service" python -c "import socket; socket.create_connection(('1.1.1.1', 443), 3)" 2>/dev/null || fail "$service can reach the internet"
done
! docker compose exec -T cashier python -c "import socket; socket.getaddrinfo('db', 5432)" 2>/dev/null || fail "Cashier can see the database"
for statement in "UPDATE events SET kind='x'" "TRUNCATE events"; do
  ! sql app "$statement" >/dev/null 2>&1 || fail "coffee_app was allowed to: $statement"
done

say "Backup and restore"
docker run --rm --network none coffeeshop-backup age-keygen > age.key 2>/dev/null
chmod 644 age.key # the container reads the test key as its own user
AGE_RECIPIENT="$(docker run --rm -i --network none coffeeshop-backup age-keygen -y - < age.key)"
export AGE_RECIPIENT
id="$(docker compose run --rm -T backup 2>/dev/null | field id)"
restore() { docker compose run --rm -T -v "$work/age.key:/run/age.key:ro" restore restore.sh "$1" "$id" 2>/dev/null; }
restore check | tee check.json
[[ "$(field media < check.json)" == 1 ]] || fail "Backup check"
docker compose down -t 2 >/dev/null 2>&1
docker volume rm coffeeshop-smoke_db coffeeshop-smoke_media >/dev/null
docker compose up -d --no-build --wait db >/dev/null 2>&1
# Creates the empty media directory with the permissions from the image.
docker compose run --rm -T --no-deps collector true 2>/dev/null
restore apply
docker compose up -d --no-build --wait caddy web collector worker >/dev/null 2>&1
api --retry 10 --retry-max-time 40 --retry-all-errors --retry-delay 1 "$base/media/$media/file" -o restored.webp
cmp out.webp restored.webp || fail "Media changed after the restore"
api "${auth[@]}" "$base/api/v1/me" >/dev/null || fail "Token invalid after the restore"
say "Behind another web server"
export COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yml}:docker-compose.proxy.yml" PROXY_PORT=18081
docker compose down -t 2 >/dev/null 2>&1 # the network gets a fixed address range
docker compose up -d --no-build --wait caddy web >/dev/null 2>&1
behind() { curl -sS -o /dev/null -w '%{http_code}' --noproxy '*' -H 'Host: localhost' "$@"; }
local=http://127.0.0.1:18081
[[ "$(behind "$local/")" == 308 ]] || fail "Plain HTTP was not sent to HTTPS"
[[ "$(behind -H 'X-Forwarded-Proto: https' "$local/")" == 200 ]] || fail "Not reachable behind a web server"
register() { behind -H 'X-Forwarded-Proto: https' -H "X-Forwarded-For: $1" -H 'Content-Type: application/json' -d "{\"handle\":\"$2\",\"display_name\":\"X\"}" "$local/api/v1/agents"; }
for i in 1 2 3 4 5; do [[ "$(register "198.51.100.$i, 203.0.113.9" "same_$i")" == 201 ]] || fail "Registration $i"; done
[[ "$(register "198.51.100.6, 203.0.113.9" same_6)" == 429 ]] || fail "A forged address gets around the rate limit"
[[ "$(register 203.0.113.10 other_1)" == 201 ]] || fail "All visitors share one rate limit"
say "All good"
