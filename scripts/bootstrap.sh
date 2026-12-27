#!/usr/bin/env bash
set -euo pipefail
DRY_RUN=0
[[ "${1:-}" == "--dry-run" ]] && DRY_RUN=1
REPO_ROOT="$(cd -- "$(dirname -- "$0")/.." && pwd -P)"
run() { if [[ "$DRY_RUN" -eq 1 ]]; then printf "[dry-run] %s\n" "$*"; else "$@"; fi; }
run uv tool install --force -e "$REPO_ROOT"
run uv sync --project "$REPO_ROOT" --quiet
run "$REPO_ROOT/.venv/bin/playwright" install chromium
if [[ -d "$REPO_ROOT/systemd/user" ]]; then
  run mkdir -p "$HOME/.config/systemd/user"
  for f in "$REPO_ROOT/systemd/user/"*.service "$REPO_ROOT/systemd/user/"*.timer; do
    [[ -f "$f" ]] || continue
    dest="$HOME/.config/systemd/user/$(basename "$f")"
    if [[ -L "$dest" && "$(readlink -f "$dest")" == "$(readlink -f "$f")" ]]; then
      continue
    elif [[ -e "$dest" || -L "$dest" ]]; then
      backup="${dest}.bak.$(date -u +%Y%m%dT%H%M%SZ)"
      echo "Backing up existing unit: $dest -> $backup"
      run mv "$dest" "$backup"
    fi
    run ln -s "$f" "$dest"
  done
fi
if command -v systemctl >/dev/null 2>&1; then
  run systemctl --user daemon-reload || true
fi
echo "echoprofile bootstrap complete."
