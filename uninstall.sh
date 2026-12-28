#!/usr/bin/env bash
# Stop Scholar Reviewer and remove its login autostart entry.
set -euo pipefail

if [ "$(uname -s)" = "Darwin" ]; then
  LABEL="com.scholar-reviewer"
  PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
  UID_NUM="$(id -u)"
  launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "Removed macOS LaunchAgent ($PLIST) and stopped Scholar Reviewer."
  exit 0
fi

rm -f "$HOME/.config/autostart/scholar-reviewer.desktop" \
      "$HOME/.local/share/applications/scholar-reviewer.desktop" \
      "$HOME/Desktop/scholar-reviewer.desktop"
echo "Removed Linux autostart and desktop entries."
