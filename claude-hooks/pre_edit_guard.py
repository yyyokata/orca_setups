#!/usr/bin/env python3
"""PreToolUse(Edit|Write) hook: block Bot/Coordinator code edits (shadow/enforce)."""
import json, os, sys, time

CODE_EXT = {".py",".pyw",".pyi",".js",".mjs",".cjs",".ts",".tsx",".jsx",".sh",".bash",".zsh",".cpp",".cc",".cxx",".h",".hpp",".hh",".hxx",".cu",".cuh",".c",".go",".rs",".java",".rb",".pl",".lua",".sql"}
DEFAULT_MODE = "enforce"
REASON = "禁止 Bot/Coordinator 直接编辑代码文件：请派 fast-model:max A2 Worker 执行代码改动（--model provider-primary/fast-model[1m] --effort max）；紧急止损可设 ORCA_ALLOW_BOT_EDIT=1。"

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

def _is_worker(path):
    try:
        with open(path, "rb") as f: head = f.read(32768).decode("utf-8", "replace")
    except Exception: return None
    for line in head.splitlines():
        try: d = json.loads(line)
        except Exception: continue
        c = (d.get("message") or {}).get("content") if isinstance(d, dict) and d.get("type") == "user" else None
        if isinstance(c, list): c = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
        if isinstance(c, str) and c.strip():
            c = c[:1000]
            return "dispatched worker" in c or ("Your coordinator's Orca session ID is:" in c and "Your task ID is:" in c)
    return None

def _decide(payload):
    ti = payload.get("tool_input"); tool = payload.get("tool_name"); fp = ti.get("file_path") if isinstance(ti, dict) else None
    if tool not in ("Edit", "Write") or not isinstance(fp, str) or not fp: return None
    m = os.environ.get("ORCA_EDIT_GUARD_MODE", DEFAULT_MODE).strip().lower(); mode = m if m in ("shadow", "enforce") else DEFAULT_MODE
    ext = os.path.splitext(fp)[1].lower()
    if ext not in CODE_EXT: _tel("pass", mode=mode, tool=tool, ext=ext); return None
    bots = os.path.realpath(os.path.expanduser("~/.orca/bots")); cwd = os.path.realpath(payload.get("cwd") or os.getcwd())
    if not (cwd == bots + "/bot" or cwd.startswith(bots + "/bot/") or cwd.startswith(bots + "/bot-")): _tel("pass", mode=mode, tool=tool, ext=ext); return None
    tp = payload.get("transcript_path")
    if (_is_worker(tp) if isinstance(tp, str) and tp else None) is not False: _tel("pass", mode=mode, tool=tool, ext=ext); return None
    if os.environ.get("ORCA_ALLOW_BOT_EDIT") == "1": _tel("bypass", mode=mode, tool=tool, ext=ext); return None
    if mode == "shadow": _tel("shadow_hit", mode="shadow", tool=tool, ext=ext); return None
    _tel("deny", mode="enforce", tool=tool, ext=ext)
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": REASON}}

def main():
    try:
        payload = json.loads(sys.stdin.read())
        out = _decide(payload) if isinstance(payload, dict) else None
    except Exception: out = None
    print(json.dumps(out or {}, ensure_ascii=False)); return 0

if __name__ == "__main__":
    sys.exit(main())
