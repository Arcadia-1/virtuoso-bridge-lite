#!/bin/bash
# Restart relay_agent.py locally or remotely (--detached avoids cutting off the active RPC).
set -euo pipefail

DIR="${VB_RELAY_AGENT_DIR:-$HOME/.virtuoso-bridge/relay}"
if [ "${1:-}" = "--detached" ]; then
  nohup setsid bash -c "sleep 1; '$DIR/stop_agent.sh'; '$DIR/start_agent.sh'" </dev/null >>"$DIR/agent.log" 2>&1 &
  echo "[relay-agent] scheduled detached restart"
  exit 0
fi

"$DIR/stop_agent.sh"
"$DIR/start_agent.sh"
sleep 2
tail -n 10 "$DIR/agent.log"
