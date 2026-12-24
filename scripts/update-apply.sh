#!/usr/bin/env bash
# Second half of scripts/update.sh. Runs from the new code. Can be repeated after a failure.
set -euo pipefail
cd "$(dirname "$0")/.."
before="${1:-}"
echo "== Secrets that this version needs for the first time"
scripts/init-secrets.sh </dev/null >/dev/null
echo "== Images"
docker compose build -q web worker
if [[ -n "$(docker compose --profile x402 ps -q cashier)" ]]; then
  docker compose --profile x402 build -q cashier
  profile=(--profile x402)
fi
echo "== Migration and restart"
# Recreate everything: Compose does not notice when only the content of a mounted file such as the Caddyfile changed.
docker compose ${profile[@]+"${profile[@]}"} up -d --wait --remove-orphans --force-recreate
echo "Updated${before:+ from $before} to $(git rev-parse --short HEAD)."
