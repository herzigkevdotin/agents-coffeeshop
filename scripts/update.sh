#!/usr/bin/env bash
# Updates an installation: backup, new code, new images, database migration, restart.
#   SKIP_BACKUP=1   continues without a backup
set -euo pipefail
cd "$(dirname "$0")/.."
[[ -f .env ]] || { echo "No installation here: .env is missing" >&2; exit 1; }
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "There are changed files. Commit or undo them first:" >&2
  git status --short --untracked-files=no >&2
  exit 1
fi
if [[ "${SKIP_BACKUP:-}" == 1 ]]; then
  echo "== Skipping the backup"
elif grep -Eq '^AGE_RECIPIENT=.+' .env; then
  echo "== Backup"
  docker compose --profile backup build -q backup
  docker compose run --rm -T backup
else
  echo "No backup key is set (AGE_RECIPIENT in .env). Migrations cannot be undone without a backup." >&2
  echo "Set one up as described in the README, or run again with SKIP_BACKUP=1." >&2
  exit 1
fi
before="$(git rev-parse --short HEAD)"
echo "== New code"
git pull --ff-only
# The rest comes from the new version of this file.
exec bash scripts/update-apply.sh "$before"
