#!/usr/bin/env bash
# Creates all secrets once. Existing files stay unchanged.
# Usage: scripts/init-secrets.sh coffee.example.org
set -euo pipefail
cd "$(dirname "$0")/.."
host="${1:?Domain angeben, zum Beispiel coffee.example.org}"
[[ "$host" =~ ^[a-z0-9.-]+$ ]] || { echo "Invalid domain" >&2; exit 1; }
# Only the owner can access the directory. The files themselves must be readable for the
# unprivileged users in the containers, because Compose mounts them directly.
install -d -m 0700 secrets
for name in db_owner_password db_app_password db_backup_password token_pepper; do
  [[ -s "secrets/$name" ]] || (umask 022; openssl rand -hex 32 > "secrets/$name")
done
# Stays empty as long as no Coinbase CDP access is needed (x402 only).
[[ -f secrets/cdp_api_key_secret ]] || (umask 022; : > secrets/cdp_api_key_secret)
[[ -f .env ]] || printf 'SITE_HOST=%s\n' "$host" > .env
docker compose build web
if [[ ! -s secrets/admin_password_hash ]]; then
  if [[ -t 0 ]]; then
    read -rsp "Password for the dashboard (at least 14 characters): " password; echo
  else
    IFS= read -r password
  fi
  hash="$(printf '%s\n' "$password" | docker run --rm -i --network none coffeeshop-web python -m coffeeshop.manage hash-password)"
  (umask 022; printf '%s\n' "$hash" > secrets/admin_password_hash)
fi
echo "Done. Start with: docker compose up -d --build"
