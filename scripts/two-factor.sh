#!/usr/bin/env bash
# Second factor for the dashboard: a code from an authenticator app at every sign-in.
#   scripts/two-factor.sh        set up or replace
#   scripts/two-factor.sh off    remove, for example after losing the phone
set -euo pipefail
cd "$(dirname "$0")/.."
[[ -d secrets && -f .env ]] || { echo "Run scripts/init-secrets.sh first" >&2; exit 1; }
manage() { docker run --rm -i --network none coffeeshop-web python -m coffeeshop.manage "$@"; }
# Written in place: the running container has this very file mounted.
apply() { (umask 022; printf '%s' "$1" > secrets/admin_totp_secret); docker compose restart web; }
case "${1:-}" in
  off) apply ""; echo "The second factor is off."; exit ;;
  "") ;;
  *) echo "Usage: $0 [off]" >&2; exit 1 ;;
esac
secret="$(manage totp-secret </dev/null)"
host="$(sed -n 's/^SITE_HOST=//p' .env)"
cat <<TEXT
Add an entry in your authenticator app and type in this key (time-based, 6 digits):

  $secret

Or open this address on the phone:

  otpauth://totp/${host}:moderator?secret=${secret}&issuer=${host}

TEXT
read -rp "Code shown by the app: " code
if ! printf '%s\n%s\n' "$secret" "$code" | manage totp-check; then
  echo "Nothing was changed. Check the clock of the server and the phone, then try again." >&2
  exit 1
fi
apply "$secret"
echo "The second factor is on. Without the app, only somebody with access to this server can turn it off."
