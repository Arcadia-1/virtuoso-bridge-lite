#!/bin/bash
# Idempotent background starter for virtuoso-bridge relay_agent.py (CentOS 7+, non-root).
# Recommended crontab:
#   @reboot    ~/.virtuoso-bridge/relay/start_agent.sh >/dev/null 2>&1
#   */5 * * * * ~/.virtuoso-bridge/relay/start_agent.sh >/dev/null 2>&1
set -euo pipefail

DIR="${VB_RELAY_AGENT_DIR:-$HOME/.virtuoso-bridge/relay}"
CONFIG="${VB_RELAY_AGENT_CONFIG:-$DIR/agent.json}"
PIDFILE="$DIR/agent.pid"
LOGFILE="$DIR/agent.log"
mkdir -p "$DIR"

if [ -f "$PIDFILE" ]; then
  OLD_PID="$(cat "$PIDFILE" 2>/dev/null || true)"
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    if grep -q "relay_agent.py" "/proc/$OLD_PID/cmdline" 2>/dev/null; then
      echo "[relay-agent] already running (pid=$OLD_PID)"
      exit 0
    fi
  fi
fi

LIVE_PID="$(pgrep -u "$USER" -f 'relay_agent\.py' | head -n 1 || true)"
if [ -n "$LIVE_PID" ]; then
  echo "$LIVE_PID" > "$PIDFILE"
  echo "[relay-agent] already running (pid=$LIVE_PID)"
  exit 0
fi

if [ ! -r "$CONFIG" ]; then
  echo "[relay-agent] ERROR: config not found: $CONFIG" >&2
  exit 1
fi

PY="${VB_RELAY_PYTHON:-$(command -v python3 || command -v python || echo /bin/python)}"
cd "$DIR"
nohup "$PY" "$DIR/relay_agent.py" --config "$CONFIG" </dev/null >>"$LOGFILE" 2>&1 &
NEW_PID=$!
echo "$NEW_PID" > "$PIDFILE"
sleep 2
if kill -0 "$NEW_PID" 2>/dev/null; then
  echo "[relay-agent] started (pid=$NEW_PID)"
else
  echo "[relay-agent] FAILED to start; see $LOGFILE" >&2
  tail -n 20 "$LOGFILE" >&2 || true
  exit 1
fi
