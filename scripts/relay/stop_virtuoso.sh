#!/bin/bash
# Stop the Virtuoso session started by start_virtuoso.sh.
set -e

DIR="${VB_RELAY_AGENT_DIR:-$HOME/.virtuoso-bridge/relay}"
PIDFILE="$DIR/virtuoso.pid"
STOPPED=0

if [ -f "$PIDFILE" ]; then
  PG="$(cat "$PIDFILE" 2>/dev/null || true)"
  if [ -n "$PG" ]; then
    if kill -0 "$PG" 2>/dev/null || kill -0 -- -"$PG" 2>/dev/null; then
      kill -- -"$PG" 2>/dev/null || kill "$PG" 2>/dev/null || true
      sleep 1
      kill -9 -- -"$PG" 2>/dev/null || kill -9 "$PG" 2>/dev/null || true
      echo "[virtuoso] stopped managed session pgid=$PG"
      STOPPED=1
    fi
  fi
  rm -f "$PIDFILE"
fi

rm -f "$DIR/virtuoso.state"
if [ "$STOPPED" -eq 0 ]; then
  echo "[virtuoso] no running managed virtuoso pidfile found"
fi
