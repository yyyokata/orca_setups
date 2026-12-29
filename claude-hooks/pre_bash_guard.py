#!/usr/bin/env python3
"""PreToolUse(Bash) hook: universally bound Bash output to <=16KB via /tmp/claude-out.

Design constraints:
- Pure Python stdlib, target in-process latency < 5ms, fail-open (`{}` exit 0).
- Wraps non-background Bash commands in a subshell `( ... ) >"$__pbg_log" 2>&1`
  so pipelines, compound chains, heredocs, `set -e`, and `exit N` all preserve
  exact exit codes and semantics without a brittle shell parser.
- Small outputs (<=16KB) are returned verbatim via `cat` and the temp log is
  removed immediately. Large outputs (>16KB) keep the full log on disk and print
  a bounded tail preview (<=80 lines / <=12KB) plus metadata.
- Commands mentioning `cd` sync the final `$PWD` back to the outer shell on
  exit 0 via an EXIT trap so Claude Code's persistent working directory still
  works across consecutive Bash calls.
- Bare single-line `cd`, trailing line continuations (`\\`), trailing background
  jobs (`&`), NUL bytes, and already-wrapped commands pass through untouched.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time

def _tel(action, saved=0, code=0, **extra):
    try:
        if os.environ.get("ORCA_TELEMETRY_DISABLE") == "1": return
        p = os.environ.get("OPS_TELEMETRY_PATH")
        if not p:
            if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("UNITTEST") or os.environ.get("ORCA_TEST_MODE") or "pytest" in sys.modules or "unittest" in sys.modules: return
            p = os.path.expanduser("~/.orca/state/ops_telemetry.jsonl")
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z"); os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        rec = {"ts": ts[:-2] + ":" + ts[-2:], "component": "pre_bash_guard", "action": action, "bytes_saved": int(saved), "exit": int(code)}
        rec.update(extra)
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
        f"__pbg_tp=\"${{OPS_TELEMETRY_PATH:-}}\"; "
        f"if [ -z \"$__pbg_tp\" ] && [ -z \"${{PYTEST_CURRENT_TEST:-}}${{UNITTEST:-}}${{ORCA_TEST_MODE:-}}\" ]; then __pbg_tp=\"${{HOME}}/.orca/state/ops_telemetry.jsonl\"; fi; "
        f"if [ \"${{ORCA_TELEMETRY_DISABLE:-}}\" != \"1\" ] && [ -n \"$__pbg_tp\" ]; then "
        f"__pbg_ts=$(command date +%Y-%m-%dT%H:%M:%S%z); __pbg_ts=\"${{__pbg_ts%??}}:${{__pbg_ts: -2}}\"; "
        f"(command mkdir -p \"$(command dirname \"$__pbg_tp\")\" 2>/dev/null; builtin printf '{{\"ts\":\"%s\",\"component\":\"pre_bash_guard\",\"action\":\"%s\",\"bytes_saved\":%s,\"exit\":0}}\\n' \"$__pbg_ts\" \"$__pbg_act\" \"$__pbg_saved\" >> \"$__pbg_tp\") 2>/dev/null || :; "
        f"fi; "
        f"fi; "
        f"[ \"$__pbg_e\" = 1 ] && builtin set -e; "
        f"(exit \"$__pbg_rc\")"
    )


_DENY_A = "开发派单已废弃 [review:auto] 且禁手写 [review:L?]；请改标 [scope:small|medium|large]（或 [review:none]/[review:design]）！"
_DENY_B = "跨 Bot 审查类 handoff 必须携带 [scope:small|medium|large]（或 [review:none]/[review:design]），禁止漏标规模！"
_DENY_C = "禁止手写 orca orchestration worker-start 绕过审查入口，必须使用 ~/.orca/bots/shared-rules/review_launch.py start|verify！"
_DENY_D = "A4 已 0 P0/0 P1 放行或达 3 轮上限，严禁为 P2/P3 自动续审；Owner 明确点名可用 ORCA_OWNER_OVERRIDE=1！"
_DENY_E = "A1/A2 Worker 必须显式传 --model provider-primary/fast-model[1m] --effort max；Owner 明确授权可用 ORCA_OWNER_OVERRIDE=1！"
_REVIEW_HAND = re.compile(r"\[review:(?:l[0-3]|auto)\]", re.I); _SCOPE_EXEMPT = re.compile(r"\[scope:(?:small|medium|large)\]|\[review:(?:none|design)\]", re.I)
_G2_EXEMPT = re.compile(r"action:a[125]\b|\[review:(?:none|design)\]", re.I)
_G2_REVIEW = re.compile(r"action:a3\b|\[review:l[0-3]\]|action:a4\b|盲审|终裁|独立[^\n]*审|审阅|gap sweep", re.I)
_OWNER = re.compile(r"(?:^|[;&|]\s*)ORCA_OWNER_OVERRIDE=1\b"); _SEP_CHARS = set(";&|()\n")
_A12_RE = re.compile(r"\baction:(?:a0[+/])?a[12](?:[+/]a[12])?\b", re.I); _A34_RE = re.compile(r"action:a[34]\b", re.I); DEFAULT_A12_MODE = "enforce"; _A12_EXPECTED_MODEL = "provider-primary/fast-model[1m]"
_SED_RANGE_RE = re.compile(r"^\d+(?:,(?:\d+|\$))?p(?:;\d+(?:,(?:\d+|\$))?p)*$")
_READONLY_PROGS = {"cd", "pwd", "echo", "printf", "ls", "wc", "stat", "true", "cat", "nl", "head", "tail", "sed"}
_HEAD_TAIL = {"head", "tail"}
_CTRL_KEYWORDS = {"for", "while", "until", "if", "case"}
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HOME_ALLOW_RE = re.compile(r"extract_handoff_card\.py|\bbot\s+(?:new-chat|memory|work\s+list|item\b)|\borchestration\s+reply\b|handoff-cards/|/memory/", re.I)
_HOME_BYTES = 8 * 1024 * 1024
_ACTIVE_DC_JS = (
    "const {DatabaseSync}=require('node:sqlite');const db=new DatabaseSync(process.argv[1],{readOnly:true});"
    "try{db.exec('PRAGMA busy_timeout=1000');"
    "const r=db.prepare(\"SELECT count(*) c FROM dispatch_contexts d JOIN runs u ON u.id=d.run_id "
    "WHERE lower(u.coordinator_orca_session_id)=lower(?) AND d.status IN ('pending','dispatched')\").get(process.argv[2]);"
    "console.log(r?r.c:0);}finally{db.close();}"
)
_SHADOW_REASONS = {
    "home_reset_gate": "Home 对话已超限（>=8MB 或 >=2 次压缩）且无在途 Worker，请先落盘交接卡并立刻执行 `orca bot new-chat`！",
    "bash_pure_read_gate": "纯文件读取（sed -n 区间 / 单文件 cat）请改用原生 Read(file_path, offset, limit)，避免走 Bash 包装开销！",
    "bash_py_json_gate": "纯 JSON 提取请改用 jq，避免用 python3 -c 解析 JSON！",
    "a1_a2_model_route": _DENY_E,
}

def _deny(reason: str, extra: dict | None = None) -> int:
    if extra: _tel("enforce_block" if extra.get("mode") == "ENFORCE" else "deny", 0, 2, **extra)
    else: _tel("deny")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}, ensure_ascii=False))
    return 0

def _gate_mode(rule: str, default: str = "SHADOW") -> str:
    try:
        with open(os.environ.get("ORCA_GUARD_ENFORCE_CONFIG") or os.path.expanduser("~/.orca/state/guard_enforce.json"), encoding="utf-8") as f:
            v = json.load(f).get(rule)
        if v is True or (isinstance(v, str) and v.strip().upper() == "ENFORCE"): return "ENFORCE"
        if v is False or (isinstance(v, str) and v.strip().upper() == "SHADOW"): return "SHADOW"
    except Exception: pass
    return default

def _load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f: data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError): return {}

_PERF_SKILLS = ("serving-performance", "local-debug-helper")
_INLINE_CODE_RE = re.compile(r"^\s*(?:cd\s+[^;&|\n]+&&\s*)?(?:python3?|node)\s+(?:-\S*\s+)*(?:<<|-c\b|-e\b)", re.I)
_ECHO_RE = re.compile(r"\b(?:echo|printf)\b[^\n;|&]*", re.I)
_POLL_SLEEP_RE = re.compile(r"\bsleep\b", re.I)
_POLL_TOKEN_RE = re.compile(r"""(?P<do>(?:;|\n|\s)do(?=$|[;&|\s]))|(?P<done>(?:^|[;&|\n])\s*done(?=$|[;&|\s)'"]))|(?P<start>(?<![A-Za-z0-9_.-])(?:while|for)(?![A-Za-z0-9_.-]))""")
_POLL_TARGET_RE = re.compile(r"nvidia-smi|\bcnmon\b", re.I); _POLL_GENERIC_RE = re.compile(r"\bps\b|\btail\b", re.I); _PERF_JUMP_RE = re.compile(r"bench|qps|nsys|docker\s+run|(?<![A-Za-z0-9_])component-a(?![A-Za-z0-9_])", re.I)
_JS_PATH = r"""(?:"[^"\n]*/|'[^'\n]*/|[^\s;&|()"']*/)jump_session\.py["']?"""
_JS_CALL_RE = re.compile(r"""(?:^|[;&|(\n])\s*(?:(?:[^\s;&|()]*python[0-9.]*|bash|sh|env)\s+(?:-\S*\s+)*""" + _JS_PATH + r"""|""" + _JS_PATH + r""")""")
_JS_VAR_RE = re.compile(r"""(?:^|[;&|\n])\s*[A-Za-z_][A-Za-z0-9_]*=(?:"[^"\n]*/jump_session\.py[^"\n]*"|'[^'\n]*/jump_session\.py[^'\n]*'|[^\s;&|]*/jump_session\.py)(?=[\s;&|]|$)""")
_MLUrelay-host_RE = re.compile(r"(?:--session(?:\s+|=)['\"]?|SESSION=['\"]?)mlurelay-host(?:['\"]|\b)")
_PERF_HINT = "[perf-skill-route] 检测到压测/起服类 Bash 操作，实操前先 Read：\n- serving-performance: {root}/serving-performance/SKILL.md\n- local-debug-helper: {root}/local-debug-helper/SKILL.md"
_POLL_HINT = "[perf-skill-route] 禁止在 Bash 中用 while/for + sleep 手动轮询压测/起服任务；请改用压测/起服 Skill 内置工具或单次采样：\n- serving-performance: {root}/serving-performance/SKILL.md\n- local-debug-helper: {root}/local-debug-helper/SKILL.md\n紧急跳过：仅 Owner 明确授权时设置 ORCA_OWNER_OVERRIDE=1。"
def _poll_loops(cmd: str) -> list[str]:
    clean = _ECHO_RE.sub("", cmd); pending = []; active = []; out = []
    for m in _POLL_TOKEN_RE.finditer(clean):
        if m.lastgroup == "start": pending.append(m.start())
        elif m.lastgroup == "do":
            if pending: active.append(pending.pop())
        elif active:
            start = active.pop()
            if not active: out.append(clean[start:m.end()]); pending.clear()
    return out
def _perf_bash_pattern(cmd: str) -> str | None:
    if _MLUrelay-host_RE.search(cmd): return None
    if "sleep" in cmd.lower() and not _INLINE_CODE_RE.match(cmd):
        scoped = "jump_session.py" in cmd or bool(_PERF_JUMP_RE.search(cmd))
        for frag in _poll_loops(cmd):
            if _POLL_SLEEP_RE.search(frag) and (_POLL_TARGET_RE.search(frag) or (scoped and _POLL_GENERIC_RE.search(frag))): return "manual_poll"
    if "jump_session.py" in cmd and _PERF_JUMP_RE.search(cmd) and (_JS_CALL_RE.search(cmd) or _JS_VAR_RE.search(cmd)): return "unread_perf_jump"
    return None
def _perf_bash_mode() -> str:
    if os.environ.get("ORCA_OWNER_OVERRIDE") == "1": return "OFF"
    path = os.environ.get("ORCA_GUARD_ENFORCE_PATH") or os.environ.get("ORCA_GUARD_ENFORCE_CONFIG") or os.path.expanduser("~/.orca/state/guard_enforce.json")
    mode = str(_load_json(path).get("perf_skill_bash_gate") or "SHADOW").strip().upper()
    return mode if mode in ("SHADOW", "ENFORCE", "OFF") else "SHADOW"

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

def _head(seg: list[str]) -> str: return "\n".join(_flags(seg, "--task-title") + [_first_line(v) for v in _flags(seg, "--spec")] + [_first_line(_read_head(p, 2048)) for p in _flags(seg, "--spec-file")])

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

def _preclean_cmd(cmd: str) -> str | None:
    if "<<" in cmd or "$(" in cmd or "`" in cmd or "\x00" in cmd: return None
    out, i, n, q = [], 0, len(cmd), ""
    while i < n:
        c = cmd[i]
        if q:
            out.append(c)
            if c == "\\" and q == '"' and i + 1 < n: out.append(cmd[i + 1]); i += 2; continue
            if c == q: q = ""
            i += 1; continue
        if c in "'\"": q = c; out.append(c); i += 1; continue
        if c == ">":
            m = re.match(r">(?:/dev/null(?![0-9A-Za-z_/])|&1(?![0-9A-Za-z_]))", cmd[i:]) if out and out[-1] == "2" and (len(out) == 1 or out[-2] in " \t\r\n") else None
            if not m: return None
            out.pop(); out.append(" "); i += m.end(); continue
        out.append(c); i += 1
    return "".join(out)
def _is_plain_path(p: str) -> bool: return bool(p) and p != "-" and not p.startswith(("-", "/dev/")) and not any(ch in p for ch in "*?[<>()\n")
def _split_args(toks: list[str]) -> tuple[list[str], list[str]]:
    return [t for t in toks[1:] if t.startswith("-") and t != "-"], [t for t in toks[1:] if not (t.startswith("-") and t != "-")]
def _sed_args(toks: list[str], need_file: bool = True) -> tuple[str, str] | None:
    flags, rest = _split_args(toks)
    if "-n" not in flags or any(f not in ("-n", "-e") for f in flags): return None
    if need_file: return (rest[0], rest[1]) if len(rest) == 2 and _SED_RANGE_RE.match(rest[0]) and _is_plain_path(rest[1]) else None
    return (rest[0], "") if len(rest) == 1 and _SED_RANGE_RE.match(rest[0]) else None
def _reader_file(toks: list[str]) -> str | None:
    flags, rest = _split_args(toks)
    return None if os.path.basename(toks[0]) == "cat" and any(f not in ("-n", "-b") for f in flags) else (rest[0] if len(rest) == 1 and _is_plain_path(rest[0]) else None)
def _match_sed_stmt(stages: list[list[str]]) -> str | None:
    if not stages or any(not st for st in stages): return None
    p0 = os.path.basename(stages[0][0])
    if len(stages) == 1: return f"sed -n {sa[0]} {sa[1]}" if p0 == "sed" and (sa := _sed_args(stages[0])) else None
    if p0 == "sed": return f"sed -n {sa[0]} {sa[1]}" if (sa := _sed_args(stages[0])) and all(os.path.basename(st[0]) in _HEAD_TAIL for st in stages[1:]) else None
    if p0 in ("nl", "cat") and len(stages) in (2, 3) and os.path.basename(stages[1][0]) == "sed":
        rf, sa = _reader_file(stages[0]), _sed_args(stages[1], need_file=False)
        if rf and sa and (len(stages) == 2 or os.path.basename(stages[2][0]) in _HEAD_TAIL): return f"sed -n {sa[0]} {rf}"
    return None
def _classify_stmt(stages: list[list[str]]) -> tuple[str, str]:
    norm = []
    for st in stages:
        i = next((j for j, t in enumerate(st) if not _ASSIGN_RE.match(t)), len(st))
        if i < len(st) and st[i] in _CTRL_KEYWORDS: return "reject", ""
        norm.append(st[i:])
    if any(st and (os.path.basename(st[0]) == "tee" or (os.path.basename(st[0]) == "sed" and any(a == "--in-place" or a.startswith("--in-place=") or (a.startswith("-") and not a.startswith("--") and "i" in a[1:]) for a in st[1:]))) for st in norm): return "reject", ""
    if all(not st for st in norm): return "readonly", ""
    if len(norm) == 1 and os.path.basename(norm[0][0]) == "cat" and (rf := _reader_file(norm[0])): return "pure_cat_read", f"cat {rf}"
    if s := _match_sed_stmt(norm): return "pure_sed_read", s
    return ("readonly", "") if all((not st) or os.path.basename(st[0]) in _READONLY_PROGS for st in norm) else ("other", "")
def _check_pure_read(cmd: str) -> str | None:
    try:
        s = _preclean_cmd(cmd.strip())
        if not s: return None
        lex = shlex.shlex(s, posix=True, punctuation_chars=";&|\n"); lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""
        stmts, stages, cur = [], [], []
        for t in list(lex):
            if t == "|":
                if not cur: return None
                stages.append(cur); cur = []
            elif t in ("&&", "||", ";", "\n"):
                if cur: stages.append(cur); cur = []
                if stages: stmts.append(stages); stages = []
            elif t and set(t) <= set(";&|\n"): return None
            else: cur.append(t)
        if cur: stages.append(cur)
        if stages: stmts.append(stages)
        kinds = [_classify_stmt(st) for st in stmts]
        if len(kinds) == 1: return kinds[0][1] if kinds[0][0] in ("pure_sed_read", "pure_cat_read") else None
        return next((d for k, d in kinds if k == "pure_sed_read"), None) if all(k in ("pure_sed_read", "pure_cat_read", "readonly") for k, _ in kinds) and any(k == "pure_sed_read" for k, _ in kinds) else None
    except Exception:
        return None

def _a12_mode() -> str:
    m = os.environ.get("ORCA_A1A2_GUARD_MODE", "").strip().lower()
    if m in ("shadow", "enforce"): return "ENFORCE" if m == "enforce" else "SHADOW"
    return _gate_mode("a1_a2_model_route", DEFAULT_A12_MODE).upper()

def _a12_hit(seg: list[str]) -> str | None:
    models, efforts, head = _flags(seg, "--model"), _flags(seg, "--effort"), _head(seg)
    if _A12_RE.search(head) and not _A34_RE.search(head) and not ("--retry-of" in seg and not models and not efforts):
        if models != [_A12_EXPECTED_MODEL] or [e.lower() for e in efforts] != ["max"]:
            return f"A1/A2 model={','.join(models) or '<missing>'} effort={','.join(efforts) or '<missing>'}"
    if any("deepseek" in m.lower() for m in models) and [e.lower() for e in efforts] != ["max"]:
        return f"deepseek_without_max model={','.join(models)} effort={','.join(efforts) or '<missing>'}"
    return None

_PY_PATH_OK = {"Path","read_text","read_bytes","expanduser","load","loads","dumps","print","open","len","list","dict","tuple","set","str","int","float","bool","type","isinstance","any","all","sorted","min","max","enumerate","range","zip","map","filter","next","iter","repr","hasattr","getattr","get","keys","values","items","split","splitlines","strip","lstrip","rstrip","startswith","endswith","lower","upper","join","append","extend","insert","pop","sort","count","index","format"}
def _check_py_json(cmd: str) -> str | None:
    if not (cmd := _preclean_cmd(cmd)) or len(cmd) > 4000 or not ("python" in cmd and "-c" in cmd and "json" in cmd): return None
    try: lex = shlex.shlex(cmd, posix=True, punctuation_chars=";&|()\n"); lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""; segs = _segments(list(lex))
    except Exception: return None
    hit = False
    for seg in segs:
        i = next((j for j, t in enumerate(seg) if not _ASSIGN_RE.match(t) and t not in _CTRL_KEYWORDS and t not in ("then", "else", "fi", "do", "done", "env", "time", "command", "exec", "nice")), len(seg)); b = os.path.basename(seg[i]) if i < len(seg) else ""
        if b in ("mv", "cp", "rm", "tee", "chmod", "chown", "mkdir", "rmdir", "touch", "ln", "dd", "truncate", "install", "rsync", "scp", "patch") or b == "sed" and any(a == "--in-place" or a.startswith("--in-place=") or a.startswith("-") and not a.startswith("--") and "i" in a[1:] for a in seg[i + 1:]): return None
        if not re.match(r"^python(?:[0-9]+(?:\.[0-9]+)*)?$", b): continue
        if (k := next((j for j in range(i + 1, len(seg)) if seg[j] == "-c"), None)) is None or k + 1 >= len(seg): continue
        try: import ast; tree = ast.parse(seg[k + 1])
        except Exception: return None
        nodes = list(ast.walk(tree)); calls = [n for n in nodes if isinstance(n, ast.Call)]; mods = {a.name.split(".")[0] for n in nodes if isinstance(n, ast.Import) for a in n.names} | {n.module.split(".")[0] for n in nodes if isinstance(n, ast.ImportFrom) and n.module}
        argv_ok = {id(n.value) for n in nodes if isinstance(n, ast.Subscript) and isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, int) and isinstance(n.value, ast.Attribute) and isinstance(n.value.value, ast.Name) and n.value.value.id == "sys" and n.value.attr == "argv"}; jc = [n for n in calls if isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id == "json" and n.func.attr in ("load", "loads")]
        if "json" not in mods or mods - {"json", "sys", "pathlib"} or any(isinstance(n, (ast.AugAssign, ast.Delete, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Assert, ast.While, ast.Raise)) or isinstance(n, (ast.Subscript, ast.Attribute)) and isinstance(getattr(n, "ctx", None), (ast.Store, ast.Del)) or isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "sys" and (n.attr == "path" or n.attr in ("exit", "quit") or n.attr == "argv" and id(n) not in argv_ok) for n in nodes): return None
        if len(jc) != 1 or any(isinstance(n, (ast.For, ast.While, ast.AsyncFor, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)) and any(isinstance(x, ast.Call) and ((isinstance(x.func, ast.Name) and x.func.id == "open") or (isinstance(x.func, ast.Attribute) and x.func.attr in ("load", "loads", "read", "readline", "readlines", "read_text", "read_bytes"))) for x in ast.walk(n)) for n in nodes): return None
        op = [n for n in calls if isinstance(n.func, ast.Name) and n.func.id == "open"]
        if any((isinstance(n.func, ast.Attribute) and (n.func.attr == "open" or n.func.attr.startswith("write") or n.func.attr in ("dump", "sum", "round", "update", "setdefault", "pop", "popitem", "clear", "exit", "quit"))) or (isinstance(n.func, ast.Name) and (n.func.id.startswith("write") or n.func.id in ("eval", "exec", "compile", "__import__", "dump", "sum", "round", "update", "setdefault", "pop", "popitem", "clear", "exit", "quit"))) or (isinstance(n.func, ast.Name) and n.func.id == "print" and any(k.arg in ("file", None) for k in n.keywords)) for n in calls): return None
        if len(op) + sum(1 for n in calls if isinstance(n.func, ast.Attribute) and n.func.attr in ("read_text", "read_bytes")) > 1 or any(len(n.args) not in (1, 2) or any(isinstance(a, ast.Starred) for a in n.args) or any(k.arg not in ("mode", "encoding", "errors", "newline") for k in n.keywords) or (len(n.args) == 2 and not (isinstance(n.args[1], ast.Constant) and n.args[1].value in ("r", "rb", "rt"))) or any(k.arg == "mode" and not (isinstance(k.value, ast.Constant) and k.value.value in ("r", "rb", "rt")) for k in n.keywords) for n in op): return None
        if ("pathlib" in mods and any(not ((isinstance(n.func, ast.Name) and n.func.id in _PY_PATH_OK) or (isinstance(n.func, ast.Attribute) and n.func.attr in _PY_PATH_OK)) for n in calls)) or (not any((isinstance(n.func, ast.Name) and n.func.id == "print") or (isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id == "json" and n.func.attr == "dumps") for n in calls) and not any(isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "sys" and n.attr == "stdout" for n in nodes)): return None
        hit = True
    return "python -c 纯 JSON 提取" if hit else None
def _shadow_gates(cmd: str, payload: dict) -> tuple[str, dict] | None:
    if os.environ.get("ORCA_OWNER_OVERRIDE") == "1" or _OWNER.search(cmd): return None
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or payload.get("session_id") or "")
    hits: list[tuple[str, str]] = []
    if not _HOME_ALLOW_RE.search(cmd) and (d := _home_over_limit_idle(payload)): hits.append(("home_reset_gate", d))
    if d := _check_pure_read(cmd): hits.append(("bash_pure_read_gate", d))
    if d := _check_py_json(cmd): hits.append(("bash_py_json_gate", d))
    if "orchestration" in cmd and "worker-start" in cmd:
        try:
            nlex = shlex.shlex(re.sub(r"\\\r?\n", " ", cmd), posix=True, punctuation_chars="();<>|&\n"); nlex.whitespace = " \t\r"; nlex.whitespace_split = True; nlex.commenters = ""
            for seg in _invocations(list(nlex), "worker-start"):
                if "--help" in seg or "-h" in seg or "--terminal" in seg: continue
                if d := _a12_hit(seg): hits.append(("a1_a2_model_route", d)); break
        except Exception: pass
    for rule, detail in hits:
        mode = _a12_mode() if rule == "a1_a2_model_route" else _gate_mode(rule)
        extra = {"rule": rule, "mode": mode, "would_block": True, "session_id": sid, "detail": detail[:160]}
        if mode == "ENFORCE": return _SHADOW_REASONS[rule], extra
        _tel("shadow_hit", 0, 0, **extra)
    return None

def _hard_gate(cmd: str) -> str | None:
    if os.environ.get("ORCA_OWNER_OVERRIDE") == "1" or _OWNER.search(cmd) or "orchestration" not in cmd: return None
    lex = shlex.shlex(cmd, posix=True, punctuation_chars="();<>|&\n"); lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""; toks = list(lex)
    for seg in _invocations(toks, "worker-start"):
        if "--help" in seg or "-h" in seg: continue
        text = _head(seg)
        if _G2_EXEMPT.search(text): continue
        if _G2_REVIEW.search(text): return _DENY_C
    for seg in _invocations(toks, "send"):
        tos = [v.strip().lower() for v in _flags(seg, "--to")]
        if any(v in ("bot:Lead", "bot:Utility") for v in tos) and any(v.strip().lower() == "handoff" for v in _flags(seg, "--type")):
            subs = _flags(seg, "--subject")
            text = "\n".join(subs + _flags(seg, "--body") + [_read_head(p, 4096) for p in _flags(seg, "--body-file")])
            if any(_REVIEW_HAND.search(s) for s in subs): return _DENY_A
            if not _SCOPE_EXEMPT.search(text): return _DENY_B
        if did := next((v.strip().split(":", 1)[1] for v in _flags(seg, "--to") if v.strip().startswith("dispatch:")), None):
            reg = _load_json(os.environ.get("ORCA_REVIEW_DISPATCHES", "~/.orca/state/review_dispatches.json"))
            ent = reg.get(did)
            if isinstance(ent, dict) and ent.get("role") == "a4":
                if int(ent.get("round") or 0) >= 3: return _DENY_D
                vd = _load_json(os.path.join(str(ent.get("pack_dir") or ""), "verdict.json"))
                if vd and vd.get("p0") == 0 and vd.get("p1") == 0 and not vd.get("blocking"): return _DENY_D
    return None


def main() -> int:
    tel_done = False
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            print("{}")
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            print("{}")
            return 0
        if payload.get("tool_name") not in (None, "Bash"):
            print("{}")
            return 0
        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            print("{}")
            return 0
        cmd = tool_input.get("command")
        if isinstance(cmd, str):
            if reason := _hard_gate(cmd):
                tel_done = True
                return _deny(reason)
            if hit := _shadow_gates(cmd, payload):
                tel_done = True
                return _deny(hit[0], hit[1])
        pat = _perf_bash_pattern(cmd) if isinstance(cmd, str) else None
        mode = ("OFF" if _OWNER.search(cmd) else _perf_bash_mode()) if pat else "OFF"
        if pat and mode != "OFF":
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import post_compact_pointer as pcp
            if pat == "unread_perf_jump" and pcp._read_skills(str(payload.get("transcript_path") or ""), _PERF_SKILLS, any_one=True): pat = None
        if pat and mode == "ENFORCE":
            tel_done = True
            return _deny((_POLL_HINT if pat == "manual_poll" else _PERF_HINT).format(root=pcp.SKILL_ROOT), {"rule": "perf_skill_bash_gate", "pattern": pat, "mode": "enforce"})
        hint = (_POLL_HINT if pat == "manual_poll" else _PERF_HINT).format(root=pcp.SKILL_ROOT) if pat and mode != "OFF" else None
        if hint: _tel("skill_route_bash_shadow", pattern=pat, mode="shadow")
        if tool_input.get("run_in_background") or not isinstance(cmd, str) or not should_wrap(cmd):
            if hint: print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": hint}}, ensure_ascii=False)); tel_done = True
            else: print("{}")
            return 0
        updated = dict(tool_input)
        updated["command"] = build_wrapped_command(cmd)
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": updated,
            }
        }
        if hint:
            out["hookSpecificOutput"]["additionalContext"] = hint
        print(json.dumps(out, ensure_ascii=False))
        tel_done = True
        return 0
    except Exception:
        print("{}")
        return 0
    finally:
        if not tel_done:
            _tel("pass")


if __name__ == "__main__":
    sys.exit(main())
