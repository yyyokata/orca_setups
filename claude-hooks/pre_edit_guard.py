#!/usr/bin/env python3
"""PreToolUse(Edit|Write) hook: block Bot/Coordinator code edits (shadow/enforce)."""
import json, os, sys, time

CODE_EXT = {".py",".pyw",".pyi",".js",".mjs",".cjs",".ts",".tsx",".jsx",".sh",".bash",".zsh",".cpp",".cc",".cxx",".h",".hpp",".hh",".hxx",".cu",".cuh",".c",".go",".rs",".java",".rb",".pl",".lua",".sql"}
DEFAULT_MODE = "enforce"
REASON = "禁止 Bot/Coordinator 直接编辑代码文件：请派 fast-model:max A2 Worker 执行代码改动（--model provider-primary/fast-model[1m] --effort max）；紧急止损可设 ORCA_ALLOW_BOT_EDIT=1。"
VALID_ROLES = ("worker", "bot_coordinator", "unknown")
_ROLE_CACHE = {}
_CACHE_DEFAULT_TTL = 30.0
_DB_DEFAULT_TIMEOUT = 0.2

def _tel(action, **kw):
    try:
        if os.environ.get("ORCA_TELEMETRY_DISABLE") == "1": return
        p = os.environ.get("OPS_TELEMETRY_PATH")
        if not p:
            if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("UNITTEST") or os.environ.get("ORCA_TEST_MODE") or "pytest" in sys.modules or "unittest" in sys.modules: return
            p = os.path.expanduser("~/.orca/state/ops_telemetry.jsonl")
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z"); os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        rec = {"ts": ts[:-2] + ":" + ts[-2:], "component": "pre_edit_guard", "action": action, "bytes_saved": 0, "exit": 0, "rule": "bot_code_edit", **kw}
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception: pass

def _cache_clear():
    _ROLE_CACHE.clear()

def _cache_ttl():
    try:
        return max(0.0, float(os.environ.get("ORCA_EDIT_GUARD_CACHE_TTL", _CACHE_DEFAULT_TTL)))
    except Exception:
        return _CACHE_DEFAULT_TTL

def _db_timeout():
    try:
        return max(0.01, min(2.0, float(os.environ.get("ORCA_EDIT_GUARD_DB_TIMEOUT", _DB_DEFAULT_TIMEOUT))))
    except Exception:
        return _DB_DEFAULT_TIMEOUT

def _query_role(db_path, sid, timeout):
    """Native read-only role lookup. Returns worker/bot_coordinator/unknown; raises on I/O errors."""
    import sqlite3
    uri = "file:" + os.path.abspath(db_path) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    try:
        conn.execute("PRAGMA query_only=ON")
        row = conn.execute(
            "SELECT 1 FROM dispatch_contexts WHERE assignee_orca_session_id=? LIMIT 1", (sid,)
        ).fetchone()
        if row:
            return "worker"
        row = conn.execute(
            "SELECT 1 FROM runs WHERE coordinator_orca_session_id=? LIMIT 1", (sid,)
        ).fetchone()
        if row:
            return "bot_coordinator"
        row = conn.execute(
            "SELECT 1 FROM dispatch_contexts WHERE creator_orca_session_id=? LIMIT 1", (sid,)
        ).fetchone()
        if row:
            return "bot_coordinator"
        return "unknown"
    finally:
        conn.close()

def _role_for_session(db_path, sid):
    if not sid or not db_path:
        return "unknown"
    now = time.monotonic()
    key = (os.path.abspath(db_path), sid)
    ttl = _cache_ttl()
    hit = _ROLE_CACHE.get(key)
    if hit is not None and ttl > 0 and (now - hit[0]) < ttl:
        return hit[1]
    if not os.path.isfile(db_path):
        return "unknown"
    try:
        role = _query_role(db_path, sid, _db_timeout())
    except Exception:
        return "unknown"
    if role not in VALID_ROLES:
        role = "unknown"
    _ROLE_CACHE[key] = (now, role)
    return role

def _resolve_role(payload):
    db_path = os.environ.get("ORCA_ORCHESTRATION_DB") or os.path.expanduser("~/.orca/orchestration.db")
    candidates = []
    for raw in (payload.get("session_id") if isinstance(payload, dict) else None,
                os.environ.get("ORCA_AGENT_SESSION_ID")):
        if isinstance(raw, str) and raw.strip():
            sid = raw.strip()
            if sid.startswith("orca_session_id:"):
                sid = sid[len("orca_session_id:"):].strip()
            if sid and sid not in candidates:
                candidates.append(sid)
    role = "unknown"
    for sid in candidates:
        role = _role_for_session(db_path, sid)
        if role != "unknown":
            break
    return role

def _decide(payload):
    ti = payload.get("tool_input"); tool = payload.get("tool_name"); fp = ti.get("file_path") if isinstance(ti, dict) else None
    if tool not in ("Edit", "Write") or not isinstance(fp, str) or not fp: return None
    m = os.environ.get("ORCA_EDIT_GUARD_MODE", DEFAULT_MODE).strip().lower(); mode = m if m in ("shadow", "enforce") else DEFAULT_MODE
    ext = os.path.splitext(fp)[1].lower()
    if ext not in CODE_EXT: _tel("pass", mode=mode, tool=tool, ext=ext); return None
    bots = os.path.realpath(os.path.expanduser("~/.orca/bots")); cwd = os.path.realpath(payload.get("cwd") or os.getcwd())
    if not (cwd == bots + "/bot" or cwd.startswith(bots + "/bot/") or cwd.startswith(bots + "/bot-")): _tel("pass", mode=mode, tool=tool, ext=ext); return None
    role = _resolve_role(payload)
    if role == "worker": _tel("pass", mode=mode, tool=tool, ext=ext, role=role); return None
    if os.environ.get("ORCA_ALLOW_BOT_EDIT") == "1": _tel("bypass", mode=mode, tool=tool, ext=ext, role=role); return None
    if mode == "shadow": _tel("shadow_hit", mode="shadow", tool=tool, ext=ext, role=role); return None
    _tel("deny", mode="enforce", tool=tool, ext=ext, role=role)
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": REASON}}

def main():
    try:
        payload = json.loads(sys.stdin.read())
        out = _decide(payload) if isinstance(payload, dict) else None
    except Exception: out = None
    print(json.dumps(out or {}, ensure_ascii=False)); return 0

if __name__ == "__main__":
    sys.exit(main())
