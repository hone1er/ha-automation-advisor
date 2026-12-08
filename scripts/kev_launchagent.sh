#!/usr/bin/env bash
# Install, uninstall, or inspect a user-level macOS LaunchAgent (no sudo required) that keeps
# Kev (jaredpalmer/kev) running on this Mac across logins, auto-restarts it on crash, and wraps
# it with `caffeinate -is` so macOS does not idle-sleep while Kev is serving your Home Assistant Pi.
#
# Usage:
#   scripts/kev_launchagent.sh install [model]    default: jaredpalmer/kev-4b@v1.0
#   scripts/kev_launchagent.sh uninstall          stop and remove the LaunchAgent
#   scripts/kev_launchagent.sh status             check launchd status and port listener
set -euo pipefail

LABEL="com.automation-advisor.kev"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
KEV_DIR="${KEV_DIR:-$HOME/kev}"
PORT="${KEV_PORT:-8009}"
MODEL="${2:-${KEV_MODEL:-jaredpalmer/kev-4b@v1.0}}"
PREFIX_CACHE="${KEV_PREFIX_CACHE:-8}"
LOGFILE="$HOME/Library/Logs/kev-lan.log"
ERRFILE="$HOME/Library/Logs/kev-lan.err.log"
UID_NUM="$(id -u)"

find_uv() {
  if command -v uv >/dev/null 2>&1; then
    command -v uv
    return 0
  fi
  for p in "$HOME/.local/bin/uv" "/opt/homebrew/bin/uv" "/usr/local/bin/uv"; do
    if [ -x "$p" ]; then
      echo "$p"
      return 0
    fi
  done
  return 1
}

listening() { lsof -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | tail -n +2; }

case "${1:-}" in
  install)
    if [ ! -d "$KEV_DIR" ]; then
      echo "Kev repo not found at $KEV_DIR. Clone it and run 'uv sync --python 3.13 --extra serve' first." >&2
      exit 1
    fi
    UV_BIN="$(find_uv)" || { echo "Could not locate 'uv' binary." >&2; exit 1; }
    mkdir -p "$HOME/Library/LaunchAgents" "$(dirname "$LOGFILE")"

    # Stop any existing manual kev_lan.sh instance on the same port cleanly so launchd owns it.
    if [ -f "$HOME/.kev-lan.pid" ]; then
      kill "$(cat "$HOME/.kev-lan.pid")" 2>/dev/null || true
      rm -f "$HOME/.kev-lan.pid"
      sleep 1
    fi
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true

    cat >"$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${LABEL}</string>
  <key>WorkingDirectory</key>
  <string>${KEV_DIR}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/caffeinate</string>
    <string>-is</string>
    <string>${UV_BIN}</string>
    <string>run</string>
    <string>--extra</string>
    <string>serve</string>
    <string>python</string>
    <string>-m</string>
    <string>kev.serve</string>
    <string>--run</string>
    <string>${MODEL}</string>
    <string>--host</string>
    <string>0.0.0.0</string>
    <string>--port</string>
    <string>${PORT}</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>KEV_PREFIX_CACHE</key>
    <string>${PREFIX_CACHE}</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:${HOME}/.local/bin</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>${LOGFILE}</string>
  <key>StandardErrorPath</key>
  <string>${ERRFILE}</string>
</dict>
</plist>
EOF

    launchctl bootstrap "gui/$UID_NUM" "$PLIST"
    launchctl kickstart -k "gui/$UID_NUM/$LABEL" 2>/dev/null || true

    echo "Installed LaunchAgent: $PLIST"
    for _ in $(seq 1 45); do
      [ -n "$(listening)" ] && break
      sleep 1
    done
    if [ -n "$(listening)" ]; then
      echo "Kev ($MODEL) is listening on port $PORT under launchd:"
      listening
      echo
      echo "HA URL: http://$(scutil --get LocalHostName).local:$PORT"
      echo "    or: http://$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo 127.0.0.1):$PORT"
    else
      echo "LaunchAgent installed, waiting for model load; check $LOGFILE and $ERRFILE"
    fi
    ;;
  uninstall)
    launchctl bootout "gui/$UID_NUM/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Uninstalled LaunchAgent $LABEL."
    ;;
  status)
    echo "Plist: $PLIST ($([ -f "$PLIST" ] && echo "present" || echo "not installed"))"
    launchctl print "gui/$UID_NUM/$LABEL" 2>/dev/null | head -n 20 || echo "launchd job not loaded."
    echo
    if [ -n "$(listening)" ]; then
      echo "Port $PORT listener:"
      listening
    else
      echo "Nothing listening on port $PORT."
    fi
    ;;
  *)
    echo "usage: $0 install [jaredpalmer/kev-4b@v1.0|jaredpalmer/kev-0.8b@v1.0] | uninstall | status" >&2
    exit 1
    ;;
esac
