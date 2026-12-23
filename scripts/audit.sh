#!/usr/bin/env bash
# Prüft jede Abhängigkeitsgruppe des Lockfiles auf bekannte Schwachstellen.
set -euo pipefail
cd "$(dirname "$0")/.."
# CVE-2026-137940 (Pillow, noch ohne Fix): Absturz nur über PIL.ImageMath mit TIFF-Pixeln. ImageMath ist
# per Lint verboten (pyproject.toml), TIFF wird nicht angenommen, und der Decoder läuft im Kindprozess
# des isolierten Workers. Eintrag entfernen, sobald eine korrigierte Version erscheint.
ignore=(--ignore-vuln CVE-2026-137940)
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
for group in web cashier worker dev; do
  echo "== $group"
  uv export --locked --no-default-groups --group "$group" --no-emit-project -q -o "$work/$group.txt"
  uv run pip-audit --require-hashes --disable-pip "${ignore[@]}" -r "$work/$group.txt"
done
