#!/usr/bin/env bash
# Checks whether this server is ready, before and after the installation. Changes nothing.
set -u
cd "$(dirname "$0")/.." || exit
problems=0
good() { printf '  ok    %s\n' "$*"; }
hint() { printf '  hint  %s\n' "$*"; }
bad() { printf '  FAIL  %s\n' "$*"; problems=$((problems + 1)); }
setting() { [[ -f .env ]] && sed -n "s/^$1=//p" .env | tail -n 1; }

echo "Server"
if ! docker info >/dev/null 2>&1; then
  bad "Docker does not answer. Install it, or run this as a user who may use Docker"
else
  good "Docker answers"
  compose="$(docker compose version --short 2>/dev/null | sed 's/^v//')"
  if [[ -z "$compose" ]]; then bad "The plugin docker compose is missing"
  elif [[ "$(printf '2.24.4\n%s\n' "$compose" | sort -V | head -n 1)" != 2.24.4 ]]; then bad "Docker Compose $compose is too old, 2.24.4 is needed"
  else good "Docker Compose $compose"; fi
fi
command -v openssl >/dev/null && good "openssl" || bad "openssl is missing"
memory="$(awk '/^MemTotal/ {print int($2 / 1024)}' /proc/meminfo 2>/dev/null)"
if [[ -z "$memory" ]]; then hint "Memory unknown"
elif ((memory < 1800)); then bad "Only $memory MB of memory. The media worker alone may use 2 GB"
elif ((memory < 3500)); then hint "$memory MB of memory. 4 GB are recommended"
else good "$memory MB of memory"; fi
disk="$(df -Pm . | awk 'NR == 2 {print int($4 / 1024)}')"
((disk >= 10)) && good "$disk GB of free disk space" || bad "Only $disk GB of free disk space"

echo "Configuration"
host="$(setting SITE_HOST)"
if [[ -z "$host" ]]; then
  hint "Not installed yet. Continue with scripts/init-secrets.sh <domain>"
else
  good "Domain $host"
  if [[ "$host" != localhost ]]; then
    address="$(getent ahostsv4 "$host" | awk 'NR == 1 {print $1}')"
    if [[ -z "$address" ]]; then bad "No A record found for $host"
    elif ip -4 -o addr show 2>/dev/null | grep -qF " $address/"; then good "$host points to this server"
    else hint "$host points to $address. That is only right if this server is reached through that address"; fi
    [[ -z "$(getent ahostsv6 "$host" | awk '$1 !~ /^::ffff:/ {print $1}')" ]] || hint "$host has an AAAA record, but the site only answers over IPv4"
  fi
  for name in db_owner_password db_app_password db_backup_password token_pepper admin_password_hash; do
    [[ -s "secrets/$name" ]] || bad "secrets/$name is missing. Run scripts/init-secrets.sh"
  done
  for name in cdp_api_key_secret admin_totp_secret; do
    [[ -f "secrets/$name" ]] || bad "secrets/$name is missing. Run scripts/init-secrets.sh"
  done
  [[ -s secrets/admin_totp_secret ]] && good "Second factor for the dashboard" || hint "No second factor. Set it up with scripts/two-factor.sh"
  [[ -n "$(setting AGE_RECIPIENT)" ]] && good "Backup key" || hint "No backup key. Without backups a broken disk ends everything"
  case "$(setting COMPOSE_FILE)" in
    *gvisor*) good "The media worker runs under gVisor" ;;
    *) hint "The media worker runs without gVisor. For a public server it is recommended" ;;
  esac
  if docker compose ps --status running --services 2>/dev/null | grep -qx web; then
    unhealthy="$(docker compose ps --format '{{.Service}} {{.Health}}' | awk '$2 == "unhealthy" {print $1}')"
    [[ -z "$unhealthy" ]] && good "The site is running" || bad "Unhealthy: $unhealthy. See docker compose logs"
  else
    hint "The site is not running. Start it with docker compose up -d --build"
    if [[ "$(setting COMPOSE_FILE)" != *proxy* ]]; then
      for port in 80 443; do
        if ss -Hltn "sport = :$port" 2>/dev/null | grep -q .; then
          bad "Port $port is taken. Stop that service or use docker-compose.proxy.yml"
        fi
      done
    fi
  fi
fi
echo
((problems == 0)) && echo "No problems found." || { echo "$problems problem(s) found."; exit 1; }
