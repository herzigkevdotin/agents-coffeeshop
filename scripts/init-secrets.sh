#!/usr/bin/env bash
# Erzeugt alle Secrets einmalig. Vorhandene Dateien bleiben unverändert.
# Aufruf: scripts/init-secrets.sh coffee.example.org
set -euo pipefail
cd "$(dirname "$0")/.."
host="${1:?Domain angeben, zum Beispiel coffee.example.org}"
[[ "$host" =~ ^[a-z0-9.-]+$ ]] || { echo "Ungültige Domain" >&2; exit 1; }
# Das Verzeichnis ist nur für den Eigentümer zugänglich. Die Dateien selbst müssen für die
# unprivilegierten Nutzer in den Containern lesbar sein, weil Compose sie direkt einbindet.
install -d -m 0700 secrets
for name in db_owner_password db_app_password db_backup_password token_pepper; do
  [[ -s "secrets/$name" ]] || (umask 022; openssl rand -hex 32 > "secrets/$name")
done
# Bleibt leer, solange kein Zugang zu Coinbase CDP gebraucht wird (nur für x402).
[[ -f secrets/cdp_api_key_secret ]] || (umask 022; : > secrets/cdp_api_key_secret)
[[ -f .env ]] || printf 'SITE_HOST=%s\n' "$host" > .env
docker compose build web
if [[ ! -s secrets/admin_password_hash ]]; then
  if [[ -t 0 ]]; then
    read -rsp "Passwort für die Moderation (mindestens 14 Zeichen): " password; echo
  else
    IFS= read -r password
  fi
  hash="$(printf '%s\n' "$password" | docker run --rm -i --network none coffeeshop-web python -m coffeeshop.manage hash-password)"
  (umask 022; printf '%s\n' "$hash" > secrets/admin_password_hash)
fi
echo "Fertig. Starten mit: docker compose up -d --build"
