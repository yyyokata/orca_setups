#!/usr/bin/env python3
"""PreToolUse(Bash) hook: bound Bash output (<=16KB via /tmp/claude-out) + hard & Shadow->Enforce gates."""
from __future__ import annotations
import json, os, re, secrets, shlex, shutil, sqlite3, subprocess, sys, time

def _tel(action, saved=0, code=0, extra=None):
    try:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z"); p = os.environ.get("OPS_TELEMETRY_PATH") or os.path.expanduser("~/.orca/state/ops_telemetry.jsonl"); os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        rec = {"ts": ts[:-2] + ":" + ts[-2:], "component": "pre_bash_guard", "action": action, "bytes_saved": int(saved), "exit": int(code)}
        if extra: rec.update(extra)
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception: pass

SMALL_OUTPUT_BYTES = 16320  # 16KB budget minus 64B headroom for `Exit code N\n`
PREVIEW_LINES = 80
PREVIEW_BYTES = 12 * 1024
OUT_DIR = "/tmp/claude-out"

BARE_CD_RE = re.compile(r"^\s*cd(?:\s+[^;&|\n<>$`]*)?\s*$")
TRAILING_BG_AMP_RE = re.compile(r"(?<![>&|\\])&\s*$")
CD_WORD_RE = re.compile(r"\bcd\b")


def should_wrap(cmd: str) -> bool:
    """Return True iff cmd is safe and worthwhile to wrap in the output spooler."""
    if not cmd or "\x00" in cmd:
        return False
    tail = cmd.rstrip(" \t\r\n")
    if not tail:
        return False
    # Never double-wrap an already wrapped command (strict anchored generator prefixes).
    lead = cmd.lstrip()
    if lead.startswith(
        (
            f"__pbg_log={OUT_DIR}/",
            f"__pbg_log='{OUT_DIR}/",
            f"{{ [ -d {shlex.quote(OUT_DIR)} ] || ",
            f"mkdir -p {OUT_DIR} && _log=",
        )
    ):
        return False
    # Leave bare `cd <dir>` native (zero output, preserves persistent cwd directly).
    if BARE_CD_RE.match(cmd):
        return False
    # Odd count of trailing backslashes right before newline/EOF means unfinished line continuation.
    line_end = cmd.rstrip("\r\n")
    bs_count = len(line_end) - len(line_end.rstrip("\\"))
    if bs_count % 2 == 1:
        return False
    # Leave explicit trailing background commands (`foo &`) untouched (ignore comment lines).
    last_line = tail.rsplit("\n", 1)[-1]
    if not last_line.lstrip().startswith("#") and TRAILING_BG_AMP_RE.search(last_line):
        return False
    return True


def build_wrapped_command(original_cmd: str) -> str:
    ts = time.strftime("%Y%m%d-%H%M%S")
    rand = secrets.token_hex(3)
    log_path = f"{OUT_DIR}/{ts}-{rand}.log"
    q_dir = shlex.quote(OUT_DIR)
    q_log = shlex.quote(log_path)
    body = original_cmd.rstrip("\n")

    if CD_WORD_RE.search(body):
        pwd_path = f"{log_path}.pwd"
        q_pwd = shlex.quote(pwd_path)
        trap_cmd = f"builtin pwd > {q_pwd} 2>/dev/null || :"
        subshell_prefix = f"builtin trap {shlex.quote(trap_cmd)} EXIT"
        cd_sync = (
            f"if [ \"$__pbg_rc\" -eq 0 ] && [ -s {q_pwd} ]; then "
            f"__pbg_npwd=$(command cat {q_pwd} 2>/dev/null); "
            f"[ -n \"$__pbg_npwd\" ] && [ \"$__pbg_npwd\" != \"$PWD\" ] && "
            f"builtin cd -- \"$__pbg_npwd\" >/dev/null 2>&1 || :; fi; "
            f"command rm -f {q_pwd}; "
        )
        pwd_cleanup = f"command rm -f {q_pwd}; "
    else:
        # Leading `:` keeps comment-only commands valid inside `( ... )`.
        subshell_prefix = ":"
        cd_sync = ""
        pwd_cleanup = ""

    exit_trap_body = (
        f"if [ \"$__pbg_done\" = 0 ] && [ \"$__pbg_ok\" = 1 ]; then "
        f"{pwd_cleanup}"
        f"if [ -s \"$__pbg_log\" ]; then "
        f"builtin printf '[pre_bash_guard] interrupted log=%s\\n' \"$__pbg_log\"; "
        f"command tail -n {PREVIEW_LINES} \"$__pbg_log\" | command tail -c {PREVIEW_BYTES}; "
        f"else command rm -f \"$__pbg_log\"; fi; "
        f"fi"
    )

    return (
        f"__pbg_log={q_log}; __pbg_done=0; "
        f"case $- in *e*) __pbg_e=1; builtin set +e;; *) __pbg_e=0;; esac; "
        f"if (umask 077 && {{ [ -d {q_dir} ] || command mkdir -p -m 700 {q_dir}; }} "
        f"&& : > \"$__pbg_log\") 2>/dev/null; then __pbg_ok=1; else __pbg_ok=0; fi; "
        f"__pbg_old_exit=$(builtin trap -p EXIT); "
        f"builtin trap {shlex.quote(exit_trap_body)} EXIT; "
        f"(\n"
        f"[ \"$__pbg_e\" = 1 ] && builtin set -e\n"
        f"if [ \"$__pbg_ok\" = 1 ]; then exec >\"$__pbg_log\" 2>&1; fi\n"
        f"{subshell_prefix}\n"
        f"{body}\n"
        f"); "
        f"__pbg_rc=$?; __pbg_done=1; "
        f"if [ -n \"$__pbg_old_exit\" ]; then builtin eval \"$__pbg_old_exit\"; else builtin trap - EXIT; fi; "
        f"{cd_sync}"
        f"if [ \"$__pbg_ok\" = 1 ]; then "
        f"__pbg_bytes=$(command wc -c < \"$__pbg_log\" 2>/dev/null); "
        f"__pbg_bytes=${{__pbg_bytes//[[:space:]]/}}; "
        f"[ -n \"$__pbg_bytes\" ] || __pbg_bytes=0; "
        f"__pbg_act=pass; __pbg_saved=0; "
        f"if [ \"$__pbg_bytes\" -le {SMALL_OUTPUT_BYTES} ] 2>/dev/null; then "
        f"__pbg_act=pass; "
        f"command cat \"$__pbg_log\"; command rm -f \"$__pbg_log\"; "
        f"else "
        f"__pbg_lines=$(command wc -l < \"$__pbg_log\" 2>/dev/null); "
        f"__pbg_lines=${{__pbg_lines//[[:space:]]/}}; "
        f"[ -n \"$__pbg_lines\" ] || __pbg_lines=0; "
        f"builtin printf '[pre_bash_guard] exit=%d bytes=%s lines=%s log=%s\\n' "
        f"\"$__pbg_rc\" \"$__pbg_bytes\" \"$__pbg_lines\" \"$__pbg_log\"; "
        f"builtin printf '... (output %s bytes, %s lines; full log saved to %s; showing bounded preview <= {PREVIEW_LINES} lines / {PREVIEW_BYTES} bytes) ...\\n' "
        f"\"$__pbg_bytes\" \"$__pbg_lines\" \"$__pbg_log\"; "
        f"command tail -n {PREVIEW_LINES} \"$__pbg_log\" | command tail -c {PREVIEW_BYTES}; "
        f"builtin printf '\\n... (preview truncated; full log: %s, exit=%d) ...\\n' "
        f"\"$__pbg_log\" \"$__pbg_rc\"; "
        f"__pbg_act=truncate; __pbg_prev=$(command tail -n {PREVIEW_LINES} \"$__pbg_log\" 2>/dev/null | command tail -c {PREVIEW_BYTES} 2>/dev/null | command wc -c 2>/dev/null); "
        f"__pbg_prev=${{__pbg_prev//[[:space:]]/}}; [ -n \"$__pbg_prev\" ] || __pbg_prev=0; "
        f"__pbg_saved=$((__pbg_bytes - __pbg_prev)); [ \"$__pbg_saved\" -ge 0 ] 2>/dev/null || __pbg_saved=0; "
        f"fi; "
        f"__pbg_tp=${{OPS_TELEMETRY_PATH:-${{HOME}}/.orca/state/ops_telemetry.jsonl}}; "
        f"(command mkdir -p \"$(command dirname \"$__pbg_tp\")\" 2>/dev/null; builtin printf '{{\"ts\":\"%s\",\"component\":\"pre_bash_guard\",\"action\":\"%s\",\"bytes_saved\":%s,\"exit\":0}}\\n' \"$(command date +%Y-%m-%dT%H:%M:%S%z)\" \"$__pbg_act\" \"$__pbg_saved\" >> \"$__pbg_tp\") 2>/dev/null || :; "
        f"fi; "
        f"[ \"$__pbg_e\" = 1 ] && builtin set -e; "
        f"(exit \"$__pbg_rc\")"
    )


_DENY_A = "开发派单已废弃 [review:auto] 且禁手写 [review:L?]；请改标 [scope:small|medium|large]（或 [review:none]/[review:design]）！"
_DENY_B = "跨 Bot 审查类 handoff 必须携带 [scope:small|medium|large]（或 [review:none]/[review:design]），禁止漏标规模！"
_DENY_C = "禁止手写 orca orchestration worker-start 绕过审查入口，必须使用 ~/.orca/bots/shared-rules/review_launch.py start|verify！"
_DENY_D = "A4 已 0 P0/0 P1 放行或达 3 轮上限，严禁为 P2/P3 自动续审；Owner 明确点名可用 ORCA_OWNER_OVERRIDE=1！"
_REVIEW_HAND = re.compile(r"\[review:(?:l[0-3]|auto)\]", re.I); _SCOPE_EXEMPT = re.compile(r"\[scope:(?:small|medium|large)\]|\[review:(?:none|design)\]", re.I)
_G2_EXEMPT = re.compile(r"action:a[125]\b|\[review:(?:none|design)\]", re.I)
_G2_REVIEW = re.compile(r"action:a3\b|\[review:l[0-3]\]|action:a4\b|盲审|终裁|独立[^\n]*审|审阅|gap sweep", re.I)
_OWNER = re.compile(r"(?:^|[;&|]\s*)ORCA_OWNER_OVERRIDE=1\b"); _SEP_CHARS = set(";&|()\n")

def _deny(reason: str, extra: dict | None = None) -> int:
    _tel("enforce_block" if (extra and extra.get("mode") == "ENFORCE") else "deny", 0, 2, extra)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}, ensure_ascii=False))
    return 0

_SHADOW_REASONS = {
    "home_reset_gate": "Home 对话已超限（>=8MB 或 >=2 次压缩）且无在途 Worker，请先落盘交接卡并立刻执行 `orca bot new-chat`！",
    "worker_model_gate": "A2 开发 Worker 禁止直接指定 reasoning-model/frontier-model（默认走 fast-model:max）；仅 A3/A4 经 review_launch.py 或显式 [action:A1] 放行！",
    "bash_pure_read_gate": "纯文件读取（sed -n 区间 / 单文件 cat）请改用原生 Read(file_path, offset, limit)，避免走 Bash 包装开销！",
}
_HOME_ALLOW_RE = re.compile(r"extract_handoff_card\.py|\bbot\s+(?:new-chat|memory|work\s+list|item\b)|\borchestration\s+reply\b|handoff-cards/|/memory/", re.I)
_MODEL_HIGH_RE = re.compile(r"(?:reasoning-model|frontier-model)", re.I); _A1_RE = re.compile(r"\[?action:a1\]?\b", re.I)
_PURE_META_RE = re.compile(r"[|><;&\n`$]"); _SED_RANGE_RE = re.compile(r"^\d+(?:,(?:\d+|\$))?p$")
_HOME_BYTES = 8 * 1024 * 1024
_ACTIVE_DC_JS = (
    "const {DatabaseSync}=require('node:sqlite');const db=new DatabaseSync(process.argv[1],{readOnly:true});"
    "try{db.exec('PRAGMA busy_timeout=1000');"
    "const r=db.prepare(\"SELECT count(*) c FROM dispatch_contexts d JOIN runs u ON u.id=d.run_id "
    "WHERE lower(u.coordinator_orca_session_id)=lower(?) AND d.status IN ('pending','dispatched')\").get(process.argv[2]);"
    "console.log(r?r.c:0);}finally{db.close();}"
)

def _gate_mode(rule: str) -> str:
    try:
        with open(os.environ.get("ORCA_GUARD_ENFORCE_CONFIG") or os.path.expanduser("~/.orca/state/guard_enforce.json"), encoding="utf-8") as f:
            v = json.load(f).get(rule)
        if v is True or (isinstance(v, str) and v.strip().upper() == "ENFORCE"): return "ENFORCE"
    except Exception: pass
    return "SHADOW"

def _save_cache(cp: str, cache: dict) -> None:
    try:
        os.makedirs(OUT_DIR, exist_ok=True)
        with open(cp, "w", encoding="utf-8") as f: json.dump(cache, f)
    except Exception: pass

def _home_over_limit_idle(payload: dict) -> str | None:
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
    if not sid: return None
    root = os.path.realpath(os.path.expanduser(os.environ.get("ORCA_ROOT") or "~/.orca"))
    bots_dir, adb = os.path.join(root, "bots") + os.sep, os.environ.get("ORCA_AGENT_SESSION_DB") or os.path.join(root, "agent-session-domain.db")
    tp = str(payload.get("transcript_path") or "").strip()
    if not (os.path.isfile(adb) and tp and os.path.isfile(tp)): return None
    try:
        con = sqlite3.connect(f"file:{adb}?mode=ro", uri=True, timeout=0.5)
        try: row = con.execute("SELECT json_extract(record_json,'$.conversationName'),json_extract(record_json,'$.launchDirectory') FROM agent_session_records WHERE session_id IN (?,?) LIMIT 1", (sid, sid.lower())).fetchone()
        finally: con.close()
        if not row or str(row[0] or "") != "Home" or not os.path.realpath(str(row[1] or "")).startswith(bots_dir): return None
        st = os.stat(tp); sz = st.st_size
    except Exception: return None
    cp = os.path.join(OUT_DIR, f".pbg_home_{re.sub(r'[^a-zA-Z0-9_-]', '', sid)[:40] or 'x'}.json")
    try: cache = json.load(open(cp, encoding="utf-8"))
    except Exception: cache = {}
    dirty, compacts = False, 0
    if sz < _HOME_BYTES:
        if cache.get("p") == tp and cache.get("sz") == sz and cache.get("mt") == st.st_mtime_ns: compacts = int(cache.get("c") or 0)
        else:
            try:
                with open(tp, "rb") as f:
                    for ln in f:
                        if b'"compact_boundary"' in ln and b'"subtype"' in ln:
                            try:
                                if (o := json.loads(ln)) and isinstance(o, dict) and o.get("subtype") == "compact_boundary": compacts += 1
                            except Exception: pass
            except OSError: return None
            cache.update({"p": tp, "sz": sz, "mt": st.st_mtime_ns, "c": compacts}); dirty = True
        if compacts < 2:
            if dirty: _save_cache(cp, cache)
            return None
    odb = os.environ.get("ORCA_ORCHESTRATION_DB") or os.path.join(root, "orchestration.db")
    if os.path.isfile(odb):
        try: omt, now = os.stat(odb).st_mtime_ns, time.time()
        except OSError: return None
        if cache.get("omt") == omt and now - float(cache.get("ots") or 0) < 15.0: dc = int(cache.get("dc") or 0)
        else:
            nb = os.environ.get("NODE_BIN") or shutil.which("node") or os.path.expanduser("~/.local/lib/node/bin/node")
            try:
                p = subprocess.run([nb, "-e", _ACTIVE_DC_JS, odb, sid], capture_output=True, text=True, timeout=1.5)
                if p.returncode != 0: return None
                dc = int((p.stdout or "1").strip() or "1"); cache.update({"omt": omt, "ots": now, "dc": dc}); dirty = True
            except Exception: return None
        if dc > 0:
            if dirty: _save_cache(cp, cache)
            return None
    if dirty: _save_cache(cp, cache)
    return f"home_size={sz/(1024*1024):.1f}MB" if sz >= _HOME_BYTES else f"home_size={sz/(1024*1024):.1f}MB,compacts={compacts}"

def _check_pure_read(cmd: str) -> str | None:
    s = cmd.strip()
    if not s or _PURE_META_RE.search(s): return None
    try: toks = shlex.split(s)
    except ValueError: return None
    while toks and "=" in toks[0] and not toks[0].startswith("-"): toks.pop(0)
    if len(toks) < 2: return None
    prog = os.path.basename(toks[0])
    is_plain = lambda p: bool(p) and p != "-" and not p.startswith(("-", "/dev/")) and not any(ch in p for ch in "*?[")
    if prog == "cat":
        files, flags = [t for t in toks[1:] if not t.startswith("-")], [t for t in toks[1:] if t.startswith("-")]
        if len(files) == 1 and is_plain(files[0]) and all(f in ("-n", "-b") for f in flags): return f"cat {files[0]}"
    elif prog == "sed" and "-n" in toks[1:] and not any(a.startswith("-i") for a in toks[1:]):
        rest = [a for a in toks[1:] if a not in ("-n", "-e")]
        if len(rest) == 2 and _SED_RANGE_RE.match(rest[0]) and is_plain(rest[1]): return f"sed -n {rest[0]} {rest[1]}"
    return None

def _shadow_gates(cmd: str, payload: dict) -> tuple[str, dict] | None:
    if os.environ.get("ORCA_OWNER_OVERRIDE") == "1" or _OWNER.search(cmd): return None
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or payload.get("session_id") or "")
    hits: list[tuple[str, str]] = []
    if not _HOME_ALLOW_RE.search(cmd) and (d := _home_over_limit_idle(payload)): hits.append(("home_reset_gate", d))
    if "orchestration" in cmd and "worker-start" in cmd and os.environ.get("ORCA_REVIEW_LAUNCHER") != "1":
        try:
            lex = shlex.shlex(cmd, posix=True, punctuation_chars="();<>|&\n"); lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""
            for seg in _invocations(list(lex), "worker-start"):
                if models := [m for m in _flags(seg, "--model") if _MODEL_HIGH_RE.search(m)]:
                    head = _flags(seg, "--task-title") + [_first_line(v) for v in _flags(seg, "--spec")] + [_first_line(_read_head(p, 2048)) for p in _flags(seg, "--spec-file")]
                    if not _A1_RE.search("\n".join(head)): hits.append(("worker_model_gate", f"model={','.join(models)}")); break
        except Exception: pass
    if d := _check_pure_read(cmd): hits.append(("bash_pure_read_gate", d))
    for rule, detail in hits:
        mode = _gate_mode(rule)
        extra = {"rule": rule, "mode": mode, "would_block": True, "session_id": sid, "detail": detail[:160]}
        if mode == "ENFORCE": return _SHADOW_REASONS[rule], extra
        _tel("shadow_hit", 0, 0, extra)
    return None

def _flags(seg: list[str], name: str) -> list[str]: return [seg[i + 1] for i, t in enumerate(seg) if t == name and i + 1 < len(seg)] + [t.split("=", 1)[1] for t in seg if t.startswith(name + "=")]

def _read_head(path: str, limit: int) -> str:
    try:
        with open(path, "rb") as f: return f.read(limit).decode("utf-8", errors="replace")
    except OSError: return ""

def _segments(toks: list[str]) -> list[list[str]]:
    segs, cur = [], []
    for t in toks:
        if t and set(t) <= _SEP_CHARS:
            if cur: segs.append(cur); cur = []
        else: cur.append(t)
    if cur: segs.append(cur)
    return segs

def _invocations(toks: list[str], sub: str):
    for seg in _segments(toks):
        for i in range(1, len(seg) - 1):
            if seg[i] == "orchestration" and seg[i + 1] == sub and "orca" in seg[i - 1].lower():
                yield seg[i + 2:]

def _first_line(s: str) -> str: return s.split("\n", 1)[0]

def _hard_gate(cmd: str) -> str | None:
    if os.environ.get("ORCA_OWNER_OVERRIDE") == "1" or _OWNER.search(cmd) or "orchestration" not in cmd: return None
    lex = shlex.shlex(cmd, posix=True, punctuation_chars="();<>|&\n"); lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""; toks = list(lex)
    for seg in _invocations(toks, "worker-start"):
        head = _flags(seg, "--task-title") + [_first_line(v) for v in _flags(seg, "--spec")]
        head += [_first_line(_read_head(p, 2048)) for p in _flags(seg, "--spec-file")]
        text = "\n".join(head)
        if _G2_EXEMPT.search(text): continue
        if _G2_REVIEW.search(text): return _DENY_C
    for seg in _invocations(toks, "send"):
        tos = [v.strip().lower() for v in _flags(seg, "--to")]
        if any(v in ("bot:lead", "bot:utility") for v in tos) and any(v.strip().lower() == "handoff" for v in _flags(seg, "--type")):
            subs = _flags(seg, "--subject")
            text = "\n".join(subs + _flags(seg, "--body") + [_read_head(p, 4096) for p in _flags(seg, "--body-file")])
            if any(_REVIEW_HAND.search(s) for s in subs): return _DENY_A
            if not _SCOPE_EXEMPT.search(text): return _DENY_B
        if did := next((v.strip().split(":", 1)[1] for v in _flags(seg, "--to") if v.strip().startswith("dispatch:")), None):
            with open(os.path.expanduser(os.environ.get("ORCA_REVIEW_DISPATCHES", "~/.orca/state/review_dispatches.json")), encoding="utf-8") as f: reg = json.load(f)
            ent = reg.get(did) if isinstance(reg, dict) else None
            if isinstance(ent, dict) and ent.get("role") == "a4":
                if int(ent.get("round") or 0) >= 3: return _DENY_D
                with open(os.path.join(str(ent.get("pack_dir") or ""), "verdict.json"), encoding="utf-8") as f: vd = json.load(f)
                if isinstance(vd, dict) and vd.get("p0") == 0 and vd.get("p1") == 0 and not vd.get("blocking"): return _DENY_D
    return None

def main() -> int:
    wrapped = False
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else None
        if not isinstance(payload, dict) or payload.get("tool_name") not in (None, "Bash") or not isinstance(payload.get("tool_input"), dict):
            print("{}"); return 0
        tool_input = payload["tool_input"]; cmd = tool_input.get("command")
        if isinstance(cmd, str):
            if reason := _hard_gate(cmd): wrapped = True; return _deny(reason)
            if hit := _shadow_gates(cmd, payload): wrapped = True; return _deny(hit[0], hit[1])
        if tool_input.get("run_in_background") or not isinstance(cmd, str) or not should_wrap(cmd):
            print("{}"); return 0
        updated = dict(tool_input); updated["command"] = build_wrapped_command(cmd)
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": updated}}, ensure_ascii=False))
        wrapped = True; return 0
    except Exception:
        print("{}"); return 0
    finally:
        if not wrapped: _tel("pass")

if __name__ == "__main__": sys.exit(main())
