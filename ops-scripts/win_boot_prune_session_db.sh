#!/usr/bin/env bash
# Windows-boot offline prune wrapper for Orca agent-session-domain.db.
# Default mode is live; --dry-run runs the core read-only contract. Gates fail closed and exit 0.
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ORCA_ROOT="${ORCA_ROOT:-$HOME/.orca}"
STATE_DIR="$ORCA_ROOT/state"
DB_FILE="$ORCA_ROOT/agent-session-domain.db"
BACKUP_ROOT="$ORCA_ROOT/backups"
SNAPSHOT_FILE="${ORCA_BOT_CHATS_SNAPSHOT:-$STATE_DIR/bot-chats-snapshot.json}"
LOG_FILE="${ORCA_PRUNE_LOG_FILE:-$STATE_DIR/win-boot-prune.log}"
LOCK_FILE="${ORCA_PRUNE_LOCK_FILE:-$STATE_DIR/win-boot-prune.lock}"
CORE="${ORCA_PRUNE_CORE:-$SCRIPT_DIR/offline_prune_session_db.py}"
PYTHON_BIN="${ORCA_PYTHON:-python3}"
MIN_DB_BYTES="${ORCA_PRUNE_MIN_BYTES:-2147483648}"
SNAPSHOT_MAX_AGE="${ORCA_PRUNE_SNAPSHOT_MAX_AGE_SECONDS:-172800}"
PROCESS_PATTERN='orcad|orcad-server\.js|daemon-entry\.js|journal-sql-(worker|reader)-entry\.js'

DRY_RUN=0
case "${1:-}" in
  --dry-run) DRY_RUN=1 ;;
  "") ;;
  -h|--help) printf 'usage: %s [--dry-run]\n' "$0"; exit 0 ;;
  *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
esac
[ "$#" -le 1 ] || { printf 'usage: %s [--dry-run]\n' "$0" >&2; exit 2; }

mkdir -p "$STATE_DIR" "$(dirname "$LOG_FILE")" "$(dirname "$LOCK_FILE")" 2>/dev/null || true
log() {
  local ts
  ts="$(date '+%Y-%m-%d %H:%M:%S%z')"
  printf '[%s] [win_boot_prune_session_db] %s %s\n' "$ts" "$1" "$2" >> "$LOG_FILE" 2>/dev/null || true
  printf '[win_boot_prune_session_db] %s %s\n' "$1" "$2"
}
skip() { log "SKIP" "$*"; exit 0; }

if ! command -v flock >/dev/null 2>&1; then skip "flock_unavailable"; fi
if ! { exec 9>>"$LOCK_FILE"; } 2>/dev/null; then skip "lock_open_failed: $LOCK_FILE"; fi
flock -n 9
lock_rc=$?
if [ "$lock_rc" -ne 0 ]; then
  [ "$lock_rc" -eq 1 ] && skip "locked: $LOCK_FILE"
  skip "lock_error: rc=$lock_rc"
fi

[ -f "$DB_FILE" ] || skip "db_missing: $DB_FILE"
db_size="$(stat -c %s "$DB_FILE" 2>/dev/null)" || skip "db_stat_failed: $DB_FILE"
case "$db_size" in ''|*[!0-9]*) skip "db_stat_failed: $DB_FILE" ;; esac
case "$MIN_DB_BYTES" in ''|*[!0-9]*) skip "invalid_min_bytes: $MIN_DB_BYTES" ;; esac
[ "$db_size" -ge "$MIN_DB_BYTES" ] || skip "db_too_small: bytes=$db_size min=$MIN_DB_BYTES"

[ -f "$SNAPSHOT_FILE" ] || skip "snapshot_missing: $SNAPSHOT_FILE"
case "$SNAPSHOT_MAX_AGE" in ''|*[!0-9]*) skip "invalid_snapshot_max_age: $SNAPSHOT_MAX_AGE" ;; esac
snapshot_mtime="$(stat -c %Y "$SNAPSHOT_FILE" 2>/dev/null)" || skip "snapshot_gate_failed: stat_failed"
case "$snapshot_mtime" in ''|*[!0-9]*) skip "snapshot_gate_failed: stat_failed" ;; esac
snapshot_age=$(( $(date +%s) - snapshot_mtime ))
if [ "$snapshot_age" -gt "$SNAPSHOT_MAX_AGE" ]; then
  skip "snapshot_gate_failed: snapshot_stale: age=${snapshot_age}s max=${SNAPSHOT_MAX_AGE}s"
fi
snapshot_status="snapshot_ok: age=${snapshot_age}s"

if ! command -v pgrep >/dev/null 2>&1; then skip "process_check_unavailable: pgrep_missing"; fi
matches="$(pgrep -af -- "$PROCESS_PATTERN" 2>/dev/null)"
pgrep_rc=$?
if [ "$pgrep_rc" -eq 0 ]; then
  matches="${matches//$'\n'/; }"
  skip "orcad_running: ${matches:-process_matched}"
fi
[ "$pgrep_rc" -eq 1 ] || skip "process_check_failed: rc=$pgrep_rc"

[ -f "$CORE" ] || skip "core_missing: $CORE"
out_file="$(mktemp "${STATE_DIR}/.win-boot-prune.XXXXXX" 2>/dev/null)" || skip "temp_file_failed: $STATE_DIR"
err_file="${out_file}.err"
trap 'rm -f "$out_file" "$err_file"' EXIT

if [ "$DRY_RUN" -eq 1 ]; then
  mode="dry"
  new_backup=""
  log "INFO" "start mode=dry-run db_bytes=$db_size $snapshot_status"
  "$PYTHON_BIN" "$CORE" --dry-run --days 3 --bot-chats-json "$SNAPSHOT_FILE" --json --state-dir "$ORCA_ROOT" >"$out_file" 2>"$err_file"
else
  mode="live"
  new_backup="$BACKUP_ROOT/session-db-$(date '+%Y%m%d-%H%M%S')"
  log "INFO" "start mode=live db_bytes=$db_size $snapshot_status backup=$new_backup"
  "$PYTHON_BIN" "$CORE" --execute --confirm-orcad-stopped --days 3 --bot-chats-json "$SNAPSHOT_FILE" --backup-dir "$new_backup" --json --state-dir "$ORCA_ROOT" >"$out_file" 2>"$err_file"
fi
core_rc=$?

verdict="$("$PYTHON_BIN" - "$mode" "$core_rc" "$out_file" "$BACKUP_ROOT" "$new_backup" 2>/dev/null <<'PY'
import json, os, shutil, sys
mode, core_rc, out_path, backup_root, protected = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5]
prechecks = {"insufficient_space", "orcad_running", "backup_dir_exists", "missing_database",
             "bot_chats_unreadable", "bot_chats_ok_false", "bot_chats_malformed", "bot_chats_empty", "bot_chats_no_home"}
try:
    data = json.load(open(out_path, encoding="utf-8"))
except Exception as exc:
    print(f"invalid_json:{exc}")
    raise SystemExit(2)
errors = data.get("errors") if isinstance(data, dict) else None
code = errors[0].get("code") if isinstance(errors, list) and errors and isinstance(errors[0], dict) else ""
if core_rc != 0 or not isinstance(data, dict) or data.get("ok") is not True:
    detail = json.dumps(errors, ensure_ascii=False)[:300] if errors else ""
    if core_rc != 0 and code in prechecks:
        print(f"core_precheck_failed rc={core_rc} code={code} errors={detail}")
        raise SystemExit(10)
    label = "dry_run_failed" if mode == "dry" else "execute_failed"
    print(f"{label} rc={core_rc} code={code} errors={detail}")
    raise SystemExit(3)
if mode == "dry":
    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    print(f"dry_run_ok mode=dry-run candidates={summary.get('totalSessions')}")
    raise SystemExit(0)
execute = data.get("execute")
if not isinstance(execute, dict):
    print("missing_execute")
    raise SystemExit(4)
integrity = execute.get("integrityCheckAfterVacuum")
if integrity != "ok":
    note = str(execute.get("note") or "")
    if integrity is None and "no candidates" in note:
        print("no_candidates note=" + note)
        raise SystemExit(6)
    print("integrity_not_ok=" + str(integrity))
    raise SystemExit(5)
entries = []
try:
    for ent in os.scandir(backup_root):
        if ent.name.startswith("session-db-") and not ent.is_symlink() and ent.is_dir(follow_symlinks=False):
            try: entries.append((ent.stat(follow_symlinks=False).st_mtime, ent.name, ent.path))
            except OSError: pass
except FileNotFoundError:
    pass
entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
keep = {name for _, name, _ in entries[:2]} | {os.path.basename(os.path.normpath(protected))}
kept, removed, rm_errors = [], [], []
for _, name, path in entries:
    if name in keep:
        kept.append(name); continue
    try:
        shutil.rmtree(path); removed.append(name)
    except OSError as exc:
        rm_errors.append(f"{name}:{exc}")
print("execute_ok integrity_ok deletedSessions=%s backupDir=%s backup_cleanup kept=%s removed=%s errors=%s" % (
    execute.get("deletedSessions"), execute.get("backupDir"), ",".join(sorted(kept)) or "-", ",".join(removed) or "-", ";".join(rm_errors) or "-"))
PY
)"
verdict_rc=$?

if [ "$verdict_rc" -eq 10 ]; then
  case "$verdict" in
    *bot_chats_*) skip "snapshot_gate_failed: $verdict" ;;
    *) skip "core_precheck_failed: $verdict" ;;
  esac
fi
if [ "$verdict_rc" -eq 6 ]; then
  log "INFO" "execute_ok $verdict; backups not cleaned"
  exit 0
fi
if [ "$verdict_rc" -ne 0 ]; then
  err_snippet="$(tr '\n' ' ' < "$err_file" 2>/dev/null | cut -c1-300)"
  log "ERROR" "execute_result_rejected verdict_rc=$verdict_rc core_rc=$core_rc detail=${verdict:-unknown} stderr=$err_snippet; backups not cleaned"
  [ "$core_rc" -ne 0 ] && exit "$core_rc"
  exit 1
fi
log "INFO" "$verdict"
exit 0
