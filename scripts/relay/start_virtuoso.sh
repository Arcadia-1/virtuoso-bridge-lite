#!/bin/bash
# Launch Cadence Virtuoso with virtuoso-bridge auto-loaded.
# Defaults to headed GUI on the user's active X11/Xvnc desktop, with automatic
# fallback to headless (-nograph) when no desktop display is available.
# Supports multi-PDK workdir switching under $VB_WORK_ROOT (default: ~/work).
set -e

DIR="${VB_RELAY_AGENT_DIR:-$HOME/.virtuoso-bridge/relay}"
PIDFILE="$DIR/virtuoso.pid"
STATEFILE="$DIR/virtuoso.state"
LOGFILE="$DIR/virtuoso_gui.log"
CDSLOG="$DIR/virtuoso_CDS.log"
WORK_ROOT="${VB_WORK_ROOT:-$HOME/work}"
DEFAULT_PDK="${VB_DEFAULT_PDK:-}"
REMOTE_PORT="${VB_REMOTE_PORT:-65432}"
PORT_HEX="$(printf '%04X' "$REMOTE_PORT")"
SETUP_IL="${VB_SETUP_IL:-}"

MODE="gui"
FORCE_SWITCH=0
TARGET=""

is_port_listening() {
  awk -v p=":$PORT_HEX" 'NR>1 && toupper($2) ~ (p "$") && $4 == "0A" {found=1; exit} END {exit !found}' /proc/net/tcp 2>/dev/null
}

find_setup_il() {
  if [ -n "$SETUP_IL" ] && [ -r "$SETUP_IL" ]; then
    printf '%s' "$SETUP_IL"
    return 0
  fi
  for candidate in \
    "$HOME"/.virtuoso-bridge/virtuoso_bridge_"$USER"/*/virtuoso_bridge/virtuoso_setup.il \
    /tmp/virtuoso_bridge_"$USER"/*/virtuoso_bridge/virtuoso_setup.il; do
    if [ -r "$candidate" ]; then
      printf '%s' "$candidate"
      return 0
    fi
  done
  return 1
}

usage() {
  cat <<'EOF'
Usage: start_virtuoso.sh [OPTIONS] [PDK_NAME_OR_WORKDIR]
Options:
  --pdk <name|path>   PDK directory under $VB_WORK_ROOT (default ~/work) or absolute path
  --gui               Launch headed GUI Virtuoso on desktop X11 (default; auto-fallback headless)
  --headless          Force headless (-nograph) Virtuoso
  --switch, -f        Force stop existing managed Virtuoso and restart
  --setup-il <path>   Explicit path to virtuoso_setup.il (auto-discovered by default)
  --list              List available PDK workdirs containing cds.lib under $VB_WORK_ROOT
  -h, --help          Show this help
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --headless) MODE="headless"; shift ;;
    --gui)      MODE="gui"; shift ;;
    --switch|-f) FORCE_SWITCH=1; shift ;;
    --setup-il)
      shift; SETUP_IL="${1:-}"; shift ;;
    --pdk|--workdir)
      shift
      [ $# -gt 0 ] || { echo "[virtuoso] ERROR: --pdk requires an argument" >&2; exit 2; }
      TARGET="$1"; shift ;;
    --pdk=*)     TARGET="${1#*=}"; shift ;;
    --workdir=*) TARGET="${1#*=}"; shift ;;
    --list)
      echo "Available PDK workdirs under $WORK_ROOT:"
      for d in "$WORK_ROOT"/*; do
        if [ -d "$d" ] && [ -f "$d/cds.lib" ]; then
          b="$(basename "$d")"
          mark=""
          [ -n "$DEFAULT_PDK" ] && [ "$b" = "$DEFAULT_PDK" ] && mark="  [default]"
          echo "  - $b  ($d)$mark"
        fi
      done
      [ -f "$STATEFILE" ] && echo "Current managed state: $(cat "$STATEFILE")"
      exit 0 ;;
    -h|--help) usage; exit 0 ;;
    *) TARGET="$1"; shift ;;
  esac
done

[ -z "$TARGET" ] && TARGET="${DEFAULT_PDK:-$PWD}"

case "$TARGET" in
  /*)  WORKDIR="$TARGET" ;;
  ~/*) WORKDIR="$HOME/${TARGET#~/}" ;;
  *)
    if [ -d "$WORK_ROOT/$TARGET" ]; then
      WORKDIR="$WORK_ROOT/$TARGET"
    elif [ -d "$TARGET" ]; then
      WORKDIR="$(cd "$TARGET" && pwd)"
    else
      echo "[virtuoso] ERROR: PDK/workdir '$TARGET' not found under $WORK_ROOT/" >&2
      exit 1
    fi
    ;;
esac

mkdir -p "$DIR"

if is_port_listening; then
  CUR_STATE="$(cat "$STATEFILE" 2>/dev/null || true)"
  WANT_STATE="${MODE}|${WORKDIR}"
  if [ "$FORCE_SWITCH" -eq 0 ] && [ "$CUR_STATE" = "$WANT_STATE" ]; then
    echo "[virtuoso] already running ($MODE) in $WORKDIR on 127.0.0.1:$REMOTE_PORT"
    exit 0
  fi
  echo "[virtuoso] switching Virtuoso ($CUR_STATE -> $WANT_STATE)..."
  "$DIR/stop_virtuoso.sh"
  for _w in 1 2 3 4 5; do
    is_port_listening || break
    sleep 1
  done
  if is_port_listening; then
    echo "[virtuoso] ERROR: port $REMOTE_PORT is still held by an unmanaged Virtuoso process." >&2
    exit 1
  fi
fi

SETUP_IL="$(find_setup_il || true)"
if [ -z "$SETUP_IL" ] || [ ! -r "$SETUP_IL" ]; then
  echo "[virtuoso] ERROR: virtuoso_setup.il not found (run 'virtuoso-bridge start' on client first)" >&2
  exit 1
fi

DETECTED_DISPLAY=""
DETECTED_XAUTH=""
if [ "$MODE" = "gui" ]; then
  if [ -n "${DISPLAY:-}" ]; then
    DETECTED_DISPLAY="$DISPLAY"
    DETECTED_XAUTH="${XAUTHORITY:-$HOME/.Xauthority}"
  else
    XVNC_LINE="$(ps -u "$USER" -o args= 2>/dev/null | grep -E 'Xvnc[[:space:]]+:[0-9]+' | head -n 1 || true)"
    if [ -n "$XVNC_LINE" ]; then
      DETECTED_DISPLAY="$(printf '%s' "$XVNC_LINE" | sed -n 's/.*Xvnc[[:space:]]\+\(:[0-9]\+\).*/\1/p')"
      DETECTED_XAUTH="$(printf '%s' "$XVNC_LINE" | sed -n 's/.*-auth[[:space:]]\+\([^[:space:]]\+\).*/\1/p')"
    fi
    if [ -z "$DETECTED_DISPLAY" ]; then
      for P in $(pgrep -u "$USER" -f 'gnome-session|mate-session|xfce4-session|gnome-terminal|nxagent' 2>/dev/null | head -n 5); do
        D="$(tr '\0' '\n' < "/proc/$P/environ" 2>/dev/null | sed -n 's/^DISPLAY=//p' | head -n 1 || true)"
        if [ -n "$D" ]; then
          DETECTED_DISPLAY="$D"
          A="$(tr '\0' '\n' < "/proc/$P/environ" 2>/dev/null | sed -n 's/^XAUTHORITY=//p' | head -n 1 || true)"
          [ -n "$A" ] && DETECTED_XAUTH="$A"
          break
        fi
      done
    fi
  fi

  if [ -n "$DETECTED_DISPLAY" ]; then
    DNUM="$(printf '%s' "$DETECTED_DISPLAY" | sed 's/^:\([0-9]*\).*/\1/')"
    if [ ! -S "/tmp/.X11-unix/X$DNUM" ]; then
      echo "[virtuoso] WARN: DISPLAY=$DETECTED_DISPLAY socket missing; falling back to headless"
      MODE="headless"
    fi
  else
    echo "[virtuoso] WARN: no active X11 desktop detected for $USER; falling back to headless"
    MODE="headless"
  fi
fi

cd "$WORKDIR"
export WORK_DIR="$WORKDIR"
set +e
if [ -r "$WORKDIR/bashrc" ]; then
  . "$WORKDIR/bashrc" >/dev/null 2>&1
elif [ -n "${VB_CADENCE_ENV_SCRIPT:-}" ] && [ -r "$VB_CADENCE_ENV_SCRIPT" ]; then
  . "$VB_CADENCE_ENV_SCRIPT" >/dev/null 2>&1
fi
set -e

if ! command -v virtuoso >/dev/null 2>&1; then
  echo "[virtuoso] ERROR: 'virtuoso' not found on PATH after sourcing workdir environment" >&2
  exit 1
fi

rm -f "$CDSLOG" "$CDSLOG.cdslck"

if [ "$MODE" = "gui" ]; then
  export DISPLAY="$DETECTED_DISPLAY"
  if [ -n "$DETECTED_XAUTH" ] && [ -r "$DETECTED_XAUTH" ]; then
    export XAUTHORITY="$DETECTED_XAUTH"
  elif [ -r "$HOME/.Xauthority" ]; then
    export XAUTHORITY="$HOME/.Xauthority"
  fi
  echo "[virtuoso] launching HEADED GUI on DISPLAY=$DISPLAY | WORKDIR=$WORKDIR"
  nohup setsid virtuoso -restore "$SETUP_IL" -log "$CDSLOG" </dev/null >"$LOGFILE" 2>&1 &
  WRAP_PID=$!
else
  LOGFILE="$DIR/virtuoso_headless.log"
  echo "[virtuoso] launching HEADLESS (-nograph) | WORKDIR=$WORKDIR"
  nohup setsid bash -c "tail -f /dev/null | virtuoso -nograph -restore '$SETUP_IL' -log '$CDSLOG'" </dev/null >"$LOGFILE" 2>&1 &
  WRAP_PID=$!
fi

echo "$WRAP_PID" > "$PIDFILE"
echo "${MODE}|${WORKDIR}" > "$STATEFILE"

for i in $(seq 1 45); do
  if is_port_listening; then
    sleep 1
    echo "[virtuoso] READY ($MODE, DISPLAY=${DISPLAY:-none}, WORKDIR=$WORKDIR)! Listening on 127.0.0.1:$REMOTE_PORT (after ${i}s, pid=$WRAP_PID)"
    exit 0
  fi
  if ! kill -0 "$WRAP_PID" 2>/dev/null; then
    echo "[virtuoso] ERROR: launcher exited early; log tail:" >&2
    tail -n 30 "$LOGFILE" "$CDSLOG" 2>/dev/null >&2 || true
    exit 1
  fi
  sleep 1
done

echo "[virtuoso] ERROR: timed out waiting for 127.0.0.1:$REMOTE_PORT" >&2
tail -n 30 "$LOGFILE" "$CDSLOG" 2>/dev/null >&2 || true
exit 1
