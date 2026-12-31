#!/usr/bin/env bash
# Windows-boot offline prune wrapper for Orca agent-session-domain.db.
# Default mode is live (execute); --dry-run runs the core read-only dry-run contract.
# All gates are fail-closed: any gate failure logs a reason and exits 0 without touching Orca.
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ORCA_ROOT="${ORCA_ROOT:-$HOME/.orca}"
STATE_DIR="$ORCA_ROOT/state"
BACKUP_ROOT="$ORCA_ROOT/backups"
DB_FILE="$ORCA_ROOT/agent-session-domain.db"
SNAPSHOT_FILE="${ORCA_BOT_CHATS_SNAPSHOT:-$STATE_DIR/bot-chats-snapshot.json}"
LOG_FILE="${ORCA_PRUNE_LOG_FILE:-$STATE_DIR/win-boot-prune.log}"
LOCK_FILE="${ORCA_PRUNE_LOCK_FILE:-$STATE_DIR/win-boot-prune.lock}"
CORE_SCRIPT="${ORCA_PRUNE_CORE:-$SCRIPT_DIR/offline_prune_session_db.py}"
PYTHON_BIN="${ORCA_PYTHON:-python3}"
MIN_DB_BYTES="${ORCA_PRUNE_MIN_BYTES:-2147483648}"
SNAPSHOT_MAX_AGE_SECONDS="${ORCA_PRUNE_SNAPSHOT_MAX_AGE_SECONDS:-172800}"
CORE_PROCESS_PATTERN='orcad|orcad-server\.js|daemon-entry\.js|journal-sql-(worker|reader)-entry\.js'
PRUNE_DAYS=3
BACKUP_KEEP=2
DRY_RUN=0

if [ "$#" -gt 1 ]; then
  printf 'usage: %s [--dry-run]\n' "$0" >&2
  exit 2
fi
case "${1:-}" in
  --dry-run) DRY_RUN=1 ;;
  "") ;;
  -h|--help) printf 'usage: %s [--dry-run]\n' "$0"; exit 0 ;;
  *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
esac

mkdir -p "$STATE_DIR" 2>/dev/null || {
  printf '[win_boot_prune_session_db] SKIP state_dir_unwritable: %s\n' "$STATE_DIR" >&2
  exit 0
}
mkdir -p "$(dirname "$LOG_FILE")" 2>/dev/null || true
mkdir -p "$(dirname "$LOCK_FILE")" 2>/dev/null || true

log_line() {
  local level="$1"; shift
  local ts
  ts="$(date '+%Y-%m-%d %H:%M:%S%z')"
  printf '[%s] [win_boot_prune_session_db] %s %s\n' "$ts" "$level" "$*" >> "$LOG_FILE" 2>/dev/null || true
  printf '[win_boot_prune_session_db] %s %s\n' "$level" "$*"
}

skip() {
  log_line "SKIP" "$*"
  exit 0
}

if ! command -v flock >/dev/null 2>&1; then
  skip "flock_unavailable"
fi
if ! { exec 9>>"$LOCK_FILE"; } 2>/dev/null; then
  skip "lock_open_failed: $LOCK_FILE"
fi
flock -n 9
lock_rc=$?
if [ "$lock_rc" -ne 0 ]; then
  if [ "$lock_rc" -eq 1 ]; then
    skip "locked: $LOCK_FILE"
  fi
  skip "lock_error: rc=$lock_rc"
fi

if [ ! -f "$DB_FILE" ]; then
  skip "db_missing: $DB_FILE"
fi
db_size="$(stat -c %s "$DB_FILE" 2>/dev/null)" || skip "db_stat_failed: $DB_FILE"
case "$db_size" in ''|*[!0-9]*) skip "db_stat_failed: $DB_FILE" ;; esac
case "$MIN_DB_BYTES" in ''|*[!0-9]*) skip "invalid_min_bytes: $MIN_DB_BYTES" ;; esac
if [ "$db_size" -lt "$MIN_DB_BYTES" ]; then
  skip "db_too_small: bytes=$db_size min=$MIN_DB_BYTES"
fi

if [ ! -f "$SNAPSHOT_FILE" ]; then
  skip "snapshot_missing: $SNAPSHOT_FILE"
fi
snapshot_status="$("$PYTHON_BIN" - "$SNAPSHOT_FILE" "$SNAPSHOT_MAX_AGE_SECONDS" <<'PY'
import json, os, sys, time
path = sys.argv[1]
try:
    max_age = float(sys.argv[2])
except Exception:
    print("invalid_max_age")
    raise SystemExit(2)
try:
    st = os.stat(path)
except OSError as exc:
    print(f"snapshot_stat_failed:{exc}")
    raise SystemExit(1)
if not os.path.isfile(path):
    print("snapshot_not_file")
    raise SystemExit(1)
age = time.time() - st.st_mtime
if age > max_age:
    print(f"snapshot_stale: age={int(max(0, age))}s max={int(max_age)}s")
    raise SystemExit(1)
try:
    with open(path, "r", encoding="utf-8") as fh:
        obj = json.load(fh)
except Exception as exc:
    print(f"snapshot_invalid_json: {exc}")
    raise SystemExit(1)
if not isinstance(obj, dict) or obj.get("ok") is not True:
    print("snapshot_contract_invalid: ok!=true")
    raise SystemExit(1)
result = obj.get("result")
if not isinstance(result, dict) or not isinstance(result.get("chats"), list):
    print("snapshot_contract_invalid: result.chats")
    raise SystemExit(1)
chats = result["chats"]
if not chats:
    print("snapshot_empty_chats")
    raise SystemExit(1)
if not all(isinstance(c, dict) and isinstance(c.get("id"), str) and c["id"] for c in chats):
    print("snapshot_contract_invalid: chat.id")
    raise SystemExit(1)
if not any(c.get("home") is True for c in chats):
    print("snapshot_no_home")
    raise SystemExit(1)
print(f"snapshot_ok: bots={len(result.get('bots') or [])} chats={len(chats)} age={int(max(0, age))}s")
PY
)"
snapshot_rc=$?
if [ "$snapshot_rc" -ne 0 ]; then
  skip "snapshot_gate_failed: ${snapshot_status:-check_failed_rc=$snapshot_rc}"
fi

if ! command -v pgrep >/dev/null 2>&1; then
  skip "process_check_unavailable: pgrep_missing"
fi
matches="$(pgrep -af -- "$CORE_PROCESS_PATTERN" 2>/dev/null)"
pgrep_rc=$?
if [ "$pgrep_rc" -eq 0 ]; then
  matches_one="${matches//$'\n'/; }"
  [ -n "$matches_one" ] || matches_one="process_matched"
  skip "orcad_running: ${matches_one:0:400}"
elif [ "$pgrep_rc" -ne 1 ]; then
  skip "process_check_failed: rc=$pgrep_rc"
fi

need_bytes=$(( db_size * 3 / 2 ))
min_need_bytes=$(( 3 * 1024 * 1024 * 1024 ))
if [ "$need_bytes" -lt "$min_need_bytes" ]; then
  need_bytes="$min_need_bytes"
fi
db_dir="$(dirname "$DB_FILE")"
space_status="$("$PYTHON_BIN" - "$BACKUP_ROOT" "$db_dir" "$need_bytes" <<'PY'
import os, shutil, sys
need = int(sys.argv[3])
def existing_parent(path):
    p = os.path.abspath(path)
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p
for label, raw in (("backup", sys.argv[1]), ("db", sys.argv[2])):
    probe = existing_parent(raw)
    try:
        free = shutil.disk_usage(probe).free
    except OSError as exc:
        print(f"space_check_failed:{label}:{exc}")
        raise SystemExit(1)
    if free < need:
        print(f"insufficient_space:{label}:free={free}:need={need}")
        raise SystemExit(2)
print(f"space_ok: need={need}")
PY
)"
space_rc=$?
if [ "$space_rc" -ne 0 ]; then
  skip "disk_gate_failed: ${space_status:-check_failed_rc=$space_rc}"
fi

if [ ! -f "$CORE_SCRIPT" ]; then
  skip "core_missing: $CORE_SCRIPT"
fi

out_file="$(mktemp "${STATE_DIR}/.win-boot-prune.XXXXXX" 2>/dev/null)" || skip "temp_file_failed: $STATE_DIR"
err_file="${out_file}.err"
cleanup_tmp() {
  rm -f "$out_file" "$err_file"
}
trap cleanup_tmp EXIT

if [ "$DRY_RUN" -eq 1 ]; then
  log_line "INFO" "start mode=dry-run db_bytes=$db_size $snapshot_status"
  "$PYTHON_BIN" "$CORE_SCRIPT" --dry-run --days "$PRUNE_DAYS" --bot-chats-json "$SNAPSHOT_FILE" --json --state-dir "$ORCA_ROOT" >"$out_file" 2>"$err_file"
  core_rc=$?
  dry_status="$("$PYTHON_BIN" - "$out_file" <<'PY'
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        data = json.load(fh)
except Exception as exc:
    print(f"invalid_json:{exc}")
    raise SystemExit(1)
if not isinstance(data, dict) or data.get("ok") is not True:
    errs = data.get("errors") if isinstance(data, dict) else None
    print("ok=false errors=" + json.dumps(errs, ensure_ascii=False)[:300])
    raise SystemExit(1)
summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
print("ok mode=%s days=%s candidates=%s estimatedReclaimBytes=%s estJournalItemsBytes=%s" % (
    data.get("mode"), data.get("days"), summary.get("totalSessions"),
    data.get("estimatedReclaimBytes"), data.get("estJournalItemsBytes")))
PY
)"
  dry_rc=$?
  if [ "$core_rc" -ne 0 ] || [ "$dry_rc" -ne 0 ]; then
    err_snippet="$(tr '\n' ' ' < "$err_file" 2>/dev/null | cut -c1-300)"
    log_line "ERROR" "dry_run_failed rc=$core_rc detail=${dry_status:-unknown} stderr=$err_snippet"
    [ "$core_rc" -ne 0 ] && exit "$core_rc"
    exit 1
  fi
  log_line "INFO" "dry_run_ok $dry_status; no writes, no backup, no cleanup"
  exit 0
fi

ts="$(date '+%Y%m%d-%H%M%S')"
new_backup="$BACKUP_ROOT/session-db-$ts"
log_line "INFO" "start mode=live db_bytes=$db_size $snapshot_status backup=$new_backup"
"$PYTHON_BIN" "$CORE_SCRIPT" --execute --confirm-orcad-stopped --days "$PRUNE_DAYS" --bot-chats-json "$SNAPSHOT_FILE" --backup-dir "$new_backup" --json --state-dir "$ORCA_ROOT" >"$out_file" 2>"$err_file"
core_rc=$?
if [ "$core_rc" -ne 0 ]; then
  err_snippet="$(tr '\n' ' ' < "$err_file" 2>/dev/null | cut -c1-300)"
  out_snippet="$(tr '\n' ' ' < "$out_file" 2>/dev/null | cut -c1-300)"
  log_line "ERROR" "execute_failed rc=$core_rc stderr=$err_snippet stdout=$out_snippet"
  exit "$core_rc"
fi

verdict="$("$PYTHON_BIN" - "$out_file" <<'PY'
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        data = json.load(fh)
except Exception as exc:
    print(f"invalid_json:{exc}")
    raise SystemExit(2)
if not isinstance(data, dict) or data.get("ok") is not True:
    errs = data.get("errors") if isinstance(data, dict) else None
    print("ok=false errors=" + json.dumps(errs, ensure_ascii=False)[:300])
    raise SystemExit(3)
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
print("integrity_ok deletedSessions=%s bytesBefore=%s bytesAfter=%s backupDir=%s" % (
    execute.get("deletedSessions"), execute.get("bytesBefore"), execute.get("bytesAfter"), execute.get("backupDir")))
PY
)"
verdict_rc=$?
if [ "$verdict_rc" -eq 6 ]; then
  log_line "INFO" "execute_ok $verdict; backups not cleaned"
  exit 0
fi
if [ "$verdict_rc" -ne 0 ]; then
  log_line "ERROR" "execute_result_rejected rc=$verdict_rc detail=${verdict:-unknown}; backups not cleaned"
  exit 1
fi
log_line "INFO" "execute_ok $verdict"

cleanup_out="$("$PYTHON_BIN" - "$BACKUP_ROOT" "$new_backup" "$BACKUP_KEEP" <<'PY'
import os, shutil, sys
root, protected, keep_n = sys.argv[1], sys.argv[2], int(sys.argv[3])
entries = []
try:
    for ent in os.scandir(root):
        if not ent.name.startswith("session-db-"):
            continue
        if ent.is_symlink() or not ent.is_dir(follow_symlinks=False):
            continue
        try:
            mtime = ent.stat(follow_symlinks=False).st_mtime
        except OSError:
            continue
        entries.append((mtime, ent.name, ent.path))
except FileNotFoundError:
    pass
except OSError as exc:
    print(f"cleanup_scan_error={exc}")
    raise SystemExit(0)
entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
keep_names = {name for _, name, _ in entries[:max(0, keep_n)]}
keep_names.add(os.path.basename(os.path.normpath(protected)))
kept, removed, errors = [], [], []
for _, name, path in entries:
    if name in keep_names:
        kept.append(name)
        continue
    try:
        shutil.rmtree(path)
        removed.append(name)
    except OSError as exc:
        errors.append(f"{name}:{exc}")
print(f"kept={','.join(kept) or '-'} removed={','.join(removed) or '-'} errors={';'.join(errors) or '-'}")
PY
)"
cleanup_rc=$?
if [ "$cleanup_rc" -ne 0 ]; then
  log_line "WARN" "backup_cleanup_failed rc=$cleanup_rc detail=${cleanup_out:-unknown}"
else
  log_line "INFO" "backup_cleanup $cleanup_out"
fi
exit 0
