#!/usr/bin/env bash
set -euo pipefail
DRY_RUN=0
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=1
REPO_ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd -P)"
run() { if [[ "$DRY_RUN" -eq 1 ]]; then printf "[dry-run] %s\n" "$*"; else "$@"; fi; }
run uv tool install --force -e "$REPO_ROOT"
if [[ -d "$REPO_ROOT/systemd/user" ]]; then
  run mkdir -p "$HOME/.config/systemd/user"
  for f in "$REPO_ROOT/systemd/user/"*.service "$REPO_ROOT/systemd/user/"*.timer; do
    [[ -f "$f" ]] && run ln -sfn "$f" "$HOME/.config/systemd/user/$(basename "$f")"
  done
fi
if command -v systemctl >/dev/null 2>&1; then
  run systemctl --user daemon-reload || true
fi
echo "echoprofile bootstrap complete."
