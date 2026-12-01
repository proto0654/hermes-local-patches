#!/usr/bin/env bash
# Install voice-duck: the CLI and the systemd user service that runs the watcher.
set -euo pipefail
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

install -Dm755 "$repo/voice_duck.py" "$HOME/.local/bin/voice-duck"
install -Dm644 "$repo/voice-duck.service" "$HOME/.config/systemd/user/voice-duck.service"
systemctl --user daemon-reload
systemctl --user enable --now voice-duck.service
systemctl --user --no-pager status voice-duck.service | head -12
