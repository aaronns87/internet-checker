#!/bin/bash
# Pull this checkout, reinstall dependencies and user units, restart services.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNITS=(internet-checker.service volta-checker.service)

if [[ -z "${XDG_RUNTIME_DIR:-}" && -d "/run/user/$(id -u)" ]]; then
  export XDG_RUNTIME_DIR="/run/user/$(id -u)"
fi

if [[ ! -d .git ]]; then
  echo "refresh.sh: $ROOT is not a git checkout" >&2
  exit 1
fi

if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "refresh.sh: tracked files have local changes; not pulling" >&2
  git status -sb >&2
  exit 1
fi

echo "pull"
git fetch origin
git checkout main
git merge --ff-only origin/main

if [[ ! -x .venv/bin/pip ]]; then
  echo "venv"
  python3 -m venv .venv
fi

echo "deps"
.venv/bin/pip install -r requirements.txt

echo "services"
mkdir -p "$UNIT_DIR"
cp systemd/internet-checker.service systemd/volta-checker.service "$UNIT_DIR/"
systemctl --user daemon-reload
systemctl --user enable "${UNITS[@]}"
systemctl --user restart "${UNITS[@]}"

for unit in "${UNITS[@]}"; do
  printf '%s  %s\n' "$unit" "$(systemctl --user is-active "$unit")"
done
