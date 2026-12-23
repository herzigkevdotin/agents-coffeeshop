#!/usr/bin/env bash
# Checks every dependency group of the lockfile for known vulnerabilities.
set -euo pipefail
cd "$(dirname "$0")/.."
# CVE-2026-137940 (Pillow, no fix yet): crashes only via PIL.ImageMath with TIFF pixels. ImageMath is
# banned by lint (pyproject.toml), TIFF is not accepted, and the decoder runs in a child process
# of the isolated worker. Remove this entry as soon as a fixed version is out.
ignore=(--ignore-vuln CVE-2026-137940)
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
for group in web cashier worker dev; do
  echo "== $group"
  uv export --locked --no-default-groups --group "$group" --no-emit-project -q -o "$work/$group.txt"
  uv run pip-audit --require-hashes --disable-pip "${ignore[@]}" -r "$work/$group.txt"
done
