#!/usr/bin/env bash
# Generic daemon liveness supervisor template (sanitized).
# Copy to ~/.local/bin/orca-daemons-ensure.sh, adjust paths/ORCA_RELAY_* env, chmod +x.
# Idempotent for `@reboot` + `* * * * *` cron; no private bridges or hosts.
set -uo pipefail

HOME_DIR="${HOME:?HOME is required}"
STATE_DIR="${ORCA_DAEMON_STATE_DIR:-$HOME_DIR/.orca-relay}"
LOCK_FILE="${ORCA_DAEMON_LOCK_FILE:-/tmp/orca-daemons-ensure.lock}"
SAFE_PATH="$HOME_DIR/.local/bin:$HOME_DIR/.orca/cli/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
ORCA_CLI="${ORCA_CLI_COMMAND:-$HOME_DIR/.orca/cli/bin/orca}"
RELAY_DIR="${ORCA_RELAY_DIR:-$HOME_DIR/orca-session-relay}"
RELAY_STATE_DIR="${ORCA_RELAY_STATE_DIR:-$STATE_DIR}"
RELAY_DISABLED_FILE="$RELAY_STATE_DIR/disabled"
PEER_ENV_FILE="${ORCA_RELAY_PEER_ENV_FILE:-$HOME_DIR/.config/orca-relay/peer.env}"
RELAY_SSH_HOST="${ORCA_RELAY_SSH_HOST:-}"  # e.g. '<ssh-user>@<relay-ssh-host>'; empty skips the tunnel
ENSURE_LOG="$RELAY_STATE_DIR/ensure.log"

exec 9>"$LOCK_FILE"; flock -n 9 || exit 0
mkdir -p "$RELAY_STATE_DIR"
log() { printf '%s [orca-daemons-ensure] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >> "$ENSURE_LOG"; }
is_alive() { pgrep -f "$1" >/dev/null 2>&1; }
start_daemon() {
  local name="$1" logfile="$2"; shift 2
  log "starting $name"
  setsid -f env -i HOME="$HOME_DIR" USER="$(id -un)" LANG="${LANG:-C.UTF-8}" TMPDIR="/tmp" \
    PATH="$SAFE_PATH" ORCA_CLI_COMMAND="$ORCA_CLI" ORCA_USER_DATA_PATH="$HOME_DIR/.orca" \
    "$@" >> "$logfile" 2>&1 < /dev/null 9>&-
}

[ -e "$RELAY_DISABLED_FILE" ] && exit 0
relay_py="$RELAY_DIR/orca_relay.py"
[ -f "$relay_py" ] || { log "skip: missing $relay_py"; exit 0; }
PYTHON_BIN="${ORCA_PYTHON_BIN:-$(command -v python3 || true)}"
[ -n "$PYTHON_BIN" ] || { log "ERROR: python3 not found"; exit 0; }

started_tunnel=0
if [ -n "$RELAY_SSH_HOST" ] && ! is_alive 'orca_relay\.py[[:space:]]+tunnel[[:space:]]+run'; then
  start_daemon relay_tunnel "$RELAY_STATE_DIR/tunnel.log" \
    "$PYTHON_BIN" "$relay_py" tunnel run --ssh-host "$RELAY_SSH_HOST" \
    --local-port 18765 --remote-host 127.0.0.1 --remote-port 18765
  started_tunnel=1
fi

if ! is_alive 'orca_relay\.py[[:space:]]+up'; then
  [ "$started_tunnel" -eq 1 ] && sleep 1
  if [ ! -f "$PEER_ENV_FILE" ]; then
    log "skip: relay bridge env file missing ($PEER_ENV_FILE)"
  else
    mode="$(stat -c '%a' "$PEER_ENV_FILE" 2>/dev/null || echo '')"
    if [ "$mode" != "600" ]; then
      log "ERROR: $PEER_ENV_FILE mode is ${mode:-unknown} (expected 600); refusing to start relay bridge"
    else
      token="$(set +u; . "$PEER_ENV_FILE" >/dev/null 2>&1; printf '%s' "${ORCA_RELAY_TOKEN:-}")"
      if [ -z "$token" ]; then
        log "ERROR: ORCA_RELAY_TOKEN is empty in $PEER_ENV_FILE"
      else
        start_daemon relay_bridge "$RELAY_STATE_DIR/bridge.log" \
          env ORCA_RELAY_TOKEN="$token" "$PYTHON_BIN" "$relay_py" up --poll-interval 2.0
        unset token
      fi
    fi
  fi
fi
