#!/usr/bin/env python3
"""Thin shared fail-open client helpers for work ledger channels."""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))

def _env_get(env, key: str) -> str:
    if env is None:
        return str(os.environ.get(key) or "")
    return str(env.get(key) or "")

def env_truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")

def is_disabled(env=None) -> bool:
    return env_truthy(_env_get(env, "ORCA_WORK_LEDGER_DISABLE"))

def is_test_mode(env=None) -> bool:
    if env_truthy(_env_get(env, "ORCA_TEST_MODE")) or env_truthy(_env_get(env, "UNITTEST")):
        return True
    arg = os.path.basename(sys.argv[0] or "")
    if arg.startswith("test_") or arg in ("pytest", "py.test"):
        return True
    return "unittest" in sys.modules or "pytest" in sys.modules

def resolve_orca_root(env=None) -> str:
    root = _env_get(env, "ORCA_ROOT").strip()
    if not root:
        profile = os.path.expanduser(
            _env_get(env, "ORCA_LOCAL_PROFILE").strip() or "~/.orca/local-profile.json")
        try:
            with open(profile, encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict) and isinstance(data.get("orca_root"), str) and data["orca_root"].strip():
                root = data["orca_root"].strip()
        except (OSError, ValueError):
            root = ""
    return os.path.abspath(os.path.expanduser(root or "~/.orca"))

def resolve_db_path(env=None, *, local_state: str | None = None,
                    default_local: str | None = None) -> str | None:
    if is_disabled(env):
        return None
    explicit = _env_get(env, "ORCA_WORK_LEDGER_DB").strip()
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    if is_test_mode(env):
        return None
    if local_state and default_local:
        if os.path.abspath(os.path.expanduser(str(local_state))) != os.path.abspath(os.path.expanduser(str(default_local))):
            return None
    return os.path.abspath(os.path.join(resolve_orca_root(env), "state", "work_ledger.sqlite"))

def resolve_audit_log(env=None, db_path: str | None = None) -> str:
    explicit = _env_get(env, "WORK_LEDGER_AUDIT_LOG").strip()
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    if db_path:
        return os.path.join(os.path.dirname(os.path.abspath(db_path)), "work_ledger_audit.jsonl")
    return os.path.join(resolve_orca_root(env), "state", "work_ledger_audit.jsonl")

def emit_telemetry(component: str, action: str, status: str = "ok", reason: str = "",
                   env=None, **fields) -> None:
    try:
        path = _env_get(env, "OPS_TELEMETRY_PATH")
        if not path:
            return
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rec = {"ts": ts, "component": component, "action": action, "status": status, "reason": reason}
        rec.update(fields)
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    except Exception:
        pass

def load_work_ledger(script_dir: str | None = None):
    try:
        directory = script_dir or _HERE
        if directory not in sys.path:
            sys.path.insert(0, directory)
        import work_ledger
        return work_ledger
    except Exception:
        return None

def _log_quick_error(log_file: str | None, reason: str) -> None:
    if not log_file:
        return
    try:
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(f"[{now}] [work_ledger] ingest-orca quick error: {reason}\n")
    except Exception:
        pass

def run_quick_ingest(db_path: str, *, env=None, script_dir: str | None = None,
                     timeout: int = 20, log_file: str | None = None) -> dict:
    try:
        script = os.path.join(script_dir or _HERE, "work_ledger.py")
        if not os.path.isfile(script):
            _log_quick_error(log_file, "missing_work_ledger_script")
            return {"ok": False, "rc": None, "timeout": False, "reason": "missing_work_ledger_script"}
        run_env = dict(os.environ if env is None else env)
        run_env["ORCA_WORK_LEDGER_DB"] = db_path
        run_env["PYTHONDONTWRITEBYTECODE"] = "1"
        audit_path = resolve_audit_log(run_env, db_path)
        run_env["WORK_LEDGER_AUDIT_LOG"] = audit_path
        if is_test_mode(run_env):
            base = os.path.dirname(os.path.abspath(db_path))
            if not _env_get(run_env, "ORCA_ORCHESTRATION_DB").strip():
                run_env["ORCA_ORCHESTRATION_DB"] = os.path.join(base, ".sandbox-no-orchestration.db")
            if not _env_get(run_env, "ORCA_BOT_ITEMS_DB").strip():
                run_env["ORCA_BOT_ITEMS_DB"] = os.path.join(base, ".sandbox-no-bot-items.sqlite")
        proc = subprocess.run([sys.executable, "-I", "-B", "-S", script, "ingest-orca", "--quick", "--db", db_path,
                               "--audit-log", audit_path],
                              capture_output=True, text=True, timeout=timeout, env=run_env)
        if proc.returncode != 0:
            reason = f"rc={proc.returncode}:{(proc.stderr or proc.stdout or '').strip()[:160]}"
            _log_quick_error(log_file, reason)
            return {"ok": False, "rc": proc.returncode, "timeout": False, "reason": reason}
        return {"ok": True, "rc": 0, "timeout": False, "reason": ""}
    except subprocess.TimeoutExpired:
        reason = f"timeout after {timeout}s"
        _log_quick_error(log_file, reason)
        return {"ok": False, "rc": None, "timeout": True, "reason": reason}
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"[:200]
        _log_quick_error(log_file, reason)
        return {"ok": False, "rc": None, "timeout": False, "reason": reason}
