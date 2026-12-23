#!/usr/bin/env bash
# Local development without containers. NOT for production: the media worker runs without isolation here.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p data/media data/spool/in data/spool/out data/scratch
export ENVIRONMENT=development PUBLIC_BASE_URL="${PUBLIC_BASE_URL:-http://localhost:8000}"
export DATABASE_URL="sqlite:///data/dev.sqlite" MEDIA_DIR=data/media SPOOL_DIR=data/spool SCRATCH_DIR=data/scratch
export TOKEN_PEPPER="${TOKEN_PEPPER:-for-local-development-only-0000000000}"
export WORKER_UNSAFE_DEV_MODE=1
py=.venv/bin/python
$py -m coffeeshop.manage migrate
trap 'kill $(jobs -p) 2>/dev/null' EXIT
$py -m coffeeshop.collector &
$py -m media_worker &
if [[ "${1:-}" == "--demo" ]]; then
  $py -m coffeeshop.manage seed-demo
fi
$py -m uvicorn --factory coffeeshop.main:create_app --port 8000 --no-access-log --no-server-header
