#!/usr/bin/env bash
# Creates all secrets once. Existing files stay unchanged, so running it again is safe.
# Usage: scripts/init-secrets.sh coffee.example.org   (the domain is only needed the first time)
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ ! -f .env ]]; then
  host="${1:?Give a domain, for example coffee.example.org}"
  [[ "$host" =~ ^[a-z0-9.-]+$ ]] || { echo "Invalid domain" >&2; exit 1; }
  printf 'SITE_HOST=%s\n' "$host" > .env
elif [[ -n "${1:-}" ]] && ! grep -qxF "SITE_HOST=$1" .env; then
  echo "The file .env already exists with a different domain. Change SITE_HOST there." >&2
  exit 1
fi
# Only the owner can access the directory. The files themselves must be readable for the
# unprivileged users in the containers, because Compose mounts them directly.
install -d -m 0700 secrets
for name in db_owner_password db_app_password db_backup_password token_pepper; do
  [[ -s "secrets/$name" ]] || (umask 022; openssl rand -hex 32 > "secrets/$name")
done
# Optional ones stay empty: Coinbase CDP (x402 only) and the second factor (scripts/two-factor.sh).
for name in cdp_api_key_secret admin_totp_secret; do
  [[ -f "secrets/$name" ]] || (umask 022; : > "secrets/$name")
done
if [[ ! -s secrets/admin_password_hash ]]; then
  docker compose build web
  if [[ -t 0 ]]; then
    read -rsp "Password for the dashboard (at least 14 characters): " password; echo
  else
    IFS= read -r password || { echo "The dashboard has no password yet. Run scripts/init-secrets.sh" >&2; exit 1; }
  fi
  hash="$(printf '%s\n' "$password" | docker run --rm -i --network none coffeeshop-web python -m coffeeshop.manage hash-password)"
  (umask 022; printf '%s\n' "$hash" > secrets/admin_password_hash)
fi
echo "Done. Start with: docker compose up -d --build"
