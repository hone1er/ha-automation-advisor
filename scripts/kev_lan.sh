#!/usr/bin/env bash
# Run a local Kev (jaredpalmer/kev) System-1 server on this Mac (Apple Silicon MLX) so your
# Home Assistant Pi can call POST /v1/systemone over the LAN, only while you want it.
#
#   scripts/kev_lan.sh start [model]    default model: jaredpalmer/kev-4b@v1.0 (or kev-0.8b@v1.0)
#   scripts/kev_lan.sh stop             stop the Kev server
#   scripts/kev_lan.sh status           check if Kev is running and reachable
#
# Requires cloning https://github.com/jaredpalmer/kev into $KEV_DIR (default: $HOME/kev) and
# running `uv sync --extra serve` there once (Python 3.12 or 3.13; do NOT `pip install kev`).
set -euo pipefail

KEV_DIR="${KEV_DIR:-$HOME/kev}"
PORT="${KEV_PORT:-8009}"
MODEL="${2:-${KEV_MODEL:-jaredpalmer/kev-4b@v1.0}}"
PIDFILE="$HOME/.kev-lan.pid"
LOGFILE="$HOME/Library/Logs/kev-lan.log"

listening() { lsof -nP -iTCP:"$PORT" -sTCP:LISTEN 2>/dev/null | tail -n +2; }

case "${1:-}" in
  start)
    if [ ! -d "$KEV_DIR" ]; then
      echo "Kev repo not found at $KEV_DIR." >&2
      echo "Clone it first: git clone https://github.com/jaredpalmer/kev \"$KEV_DIR\" && (cd \"$KEV_DIR\" && uv sync --extra serve)" >&2
      exit 1
    fi
    if [ -n "$(listening)" ]; then
      echo "Something is already listening on port $PORT:"
      listening
      exit 0
    fi
    mkdir -p "$(dirname "$LOGFILE")"
    (
      cd "$KEV_DIR"
      KEV_PREFIX_CACHE="${KEV_PREFIX_CACHE:-8}" \
        nohup uv run --extra serve python -m kev.serve --run "$MODEL" --host 0.0.0.0 --port "$PORT" \
        >>"$LOGFILE" 2>&1 &
      echo $! >"$PIDFILE"
    )
    for _ in $(seq 1 60); do
      [ -n "$(listening)" ] && break
      sleep 1
    done
    if [ -z "$(listening)" ]; then
      echo "Kev did not start on port $PORT yet; check $LOGFILE" >&2
      exit 1
    fi
    echo "Kev ($MODEL) is running and reachable on your network:"
    listening
    echo
    echo "URL for Home Assistant: http://$(scutil --get LocalHostName).local:$PORT"
    echo "            or by IP:  http://$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || echo 127.0.0.1):$PORT"
    echo "Stop it with: $0 stop"
    ;;
  stop)
    if [ -f "$PIDFILE" ]; then
      kill "$(cat "$PIDFILE")" 2>/dev/null || true
      rm -f "$PIDFILE"
    fi
    sleep 1
    if [ -n "$(listening)" ]; then
      echo "Something still listens on $PORT:"; listening
    else
      echo "Kev server stopped."
    fi
    ;;
  status)
    if [ -z "$(listening)" ]; then
      echo "Kev server is not running on port $PORT."
    else
      echo "Kev server is running on port $PORT:"
      listening
    fi
    ;;
  *)
    echo "usage: $0 start [jaredpalmer/kev-4b@v1.0|jaredpalmer/kev-0.8b@v1.0] | stop | status" >&2
    exit 1
    ;;
esac
