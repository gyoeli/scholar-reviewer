#!/usr/bin/env bash
# One-time installer: start Scholar Reviewer at login and start it now.
# Supports macOS (launchd LaunchAgent) and Linux (XDG autostart + desktop entry).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT=8766  # not 8765: AnkiConnect uses that
if [ -f "$DIR/config.ini" ]; then
  CFG_PORT="$(awk -F= '/^[[:space:]]*port[[:space:]]*=/{gsub(/[[:space:]]/,"",$2); print $2; exit}' "$DIR/config.ini" || true)"
  [ -n "$CFG_PORT" ] && PORT="$CFG_PORT"
fi

chmod +x "$DIR/launch.sh"

if [ "$(uname -s)" = "Darwin" ]; then
  LABEL="com.scholar-reviewer"
  AGENTS_DIR="$HOME/Library/LaunchAgents"
  PLIST="$AGENTS_DIR/$LABEL.plist"
  mkdir -p "$AGENTS_DIR"

  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/sh</string>
    <string>$DIR/launch.sh</string>
    <string>--no-browser</string>
  </array>
  <key>WorkingDirectory</key>
  <string>$DIR</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>1</integer>
</dict>
</plist>
EOF

  UID_NUM="$(id -u)"
  launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
  launchctl bootstrap "gui/$UID_NUM" "$PLIST"
  launchctl kickstart -k "gui/$UID_NUM/$LABEL" 2>/dev/null || true

  for _ in 1 2 3 4 5 6 7 8 9 10; do
    if curl -fsS "http://127.0.0.1:$PORT/api/config" >/dev/null 2>&1; then
      echo "OK: Scholar Reviewer is running at http://127.0.0.1:$PORT/ and installed as LaunchAgent ($PLIST)."
      exit 0
    fi
    sleep 0.5
  done
  echo "FAILED to start on port $PORT. Last log lines:"
  tail -n 20 "$DIR/server.log" 2>/dev/null || true
  exit 1
fi

# Linux (XDG autostart + desktop entry)
mkdir -p "$HOME/.config/autostart" "$HOME/.local/share/applications"

cat > "$HOME/.config/autostart/scholar-reviewer.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Scholar Reviewer (background)
Comment=Runs the local Google Scholar reviewer and its daily Gmail scan
Exec="$DIR/launch.sh" --no-browser
X-GNOME-Autostart-enabled=true
NoDisplay=true
EOF

cat > "$HOME/.local/share/applications/scholar-reviewer.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Scholar Reviewer
Comment=Review papers from your Google Scholar alerts
Exec="$DIR/launch.sh"
Icon=accessories-dictionary
Terminal=false
Categories=Education;
EOF

DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
if [ -d "$DESKTOP_DIR" ]; then
  cp "$HOME/.local/share/applications/scholar-reviewer.desktop" "$DESKTOP_DIR/scholar-reviewer.desktop"
  chmod +x "$DESKTOP_DIR/scholar-reviewer.desktop"
  gio set "$DESKTOP_DIR/scholar-reviewer.desktop" metadata::trusted true 2>/dev/null || true
fi

if ! (exec 3<>/dev/tcp/127.0.0.1/$PORT) 2>/dev/null; then
  cd "$DIR"
  setsid nohup "$DIR/launch.sh" --no-browser < /dev/null > /dev/null 2>&1 &
  sleep 1
fi

if (exec 3<>/dev/tcp/127.0.0.1/$PORT) 2>/dev/null; then
  echo "OK: Scholar Reviewer is running at http://127.0.0.1:$PORT/ and will start automatically at login."
else
  echo "FAILED to start. Last log lines:"; tail -n 20 "$DIR/server.log"; exit 1
fi
