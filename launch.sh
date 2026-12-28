#!/bin/sh
# Start the Scholar reviewer (used by the macOS LaunchAgent, Linux autostart, or manual launch).
#   launch.sh              start if needed and open the page in the browser
#   launch.sh --no-browser start in the background only (login autostart)
cd "$(dirname "$0")" || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if [ -x ./.venv/bin/python ]; then
  PY=./.venv/bin/python
elif [ -x /opt/homebrew/bin/python3 ]; then
  PY=/opt/homebrew/bin/python3
elif [ -x /usr/local/bin/python3 ]; then
  PY=/usr/local/bin/python3
else
  PY=python3
fi
exec "$PY" scholar.py review "$@" >> server.log 2>&1
