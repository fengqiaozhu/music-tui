#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if command -v uv >/dev/null 2>&1; then
  echo "Installing music-tui with uv tool..."
  uv tool install --force "$REPO_DIR"
else
  echo "Installing music-tui with pip..."
  python3 -m pip install --user "$REPO_DIR"
fi

echo ""
echo "Installed! Run 'music' to launch."
echo "Configure ~/.config/music-online/config.json (see config.example.json) or set MUSIC_API_URL & MUSIC_API_KEY."
