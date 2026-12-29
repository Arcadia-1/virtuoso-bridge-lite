#!/bin/bash
# Cleanly stop relay_agent.py on the IC server.
set -euo pipefail

DIR="${VB_RELAY_AGENT_DIR:-$HOME/.virtuoso-bridge/relay}"
PIDFILE="$DIR/agent.pid"
PIDS=""

if [ -f "$PIDFILE" ]; then
  P="$(cat "$PIDFILE" 2>/dev/null || true)"
  [ -n "$P" ] && PIDS="$P"
fi

for P in $(pgrep -u "$USER" -f 'relay_agent\.py' || true); do
  case " $PIDS " in
    *" $P "*) ;;
    *) PIDS="$PIDS $P" ;;
  esac
done

for P in $PIDS; do
  if kill -0 "$P" 2>/dev/null; then
    kill "$P" 2>/dev/null || true
    sleep 0.5
    kill -9 "$P" 2>/dev/null || true
    echo "[relay-agent] stopped pid=$P"
  fi
done
rm -f "$PIDFILE"
