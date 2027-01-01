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

def _payload_session_id(payload) -> str:
    try:
        sid = payload.get("session_id") if isinstance(payload, dict) else ""
        return str(sid or os.environ.get("ORCA_AGENT_SESSION_ID") or "")
    except Exception:
        return ""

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
_DENY_ARGUS = "禁止擅自修改 review-bot 安全平台资产/漏洞状态（常设授权仅限 ci-platform MR 机器评论线程 Resolve，不包含 review-bot 资产写入）；确需操作请上报Planner取得 Owner 明确授权后使用 ORCA_OWNER_OVERRIDE=1"
_DENY_F = "禁止绕过 cron_daily_stage1.py --publish 六门禁直接向Utility Home 投递每日复盘正文；请走 Stage1 --draft → 六门禁 --publish 原子归档与单行链接！（其它合法 Orca send/Cron 通知不受限；Owner 明确授权可用 ORCA_OWNER_OVERRIDE=1）"
_DENY_ASSISTANT = (
    "禁止启动 assistant（未显式 --allow-assistant）：assistant 会向 Owner IM刷消息，已默认硬拦截。"
    "只读查询请改用 chat.py read <target> [--limit 10]、find <name>、chats [--limit 50]、docs <keyword> [--limit 15]，"
    "或 chat-cli --profile personal ... --as user。"
    "仅无 CLI 权限的紧急场景允许显式追加 --allow-assistant（默认 --retries 1）；Owner 明确授权可用 ORCA_OWNER_OVERRIDE=1。"
)
_ARGUS_WRITE_VERBS = frozenset({"update", "create", "delete", "add", "apply", "bind", "grant", "refresh", "save", "trigger", "waive", "approve", "reject", "ignore", "close", "set", "edit", "submit", "remove", "revoke", "mark", "resolve", "reopen", "modify", "patch"})
_ARGUS_CMD_LEADS = frozenset({"do", "then", "else", "elif", "if", "while", "until", "{", "!"})
_CLI_GLOBAL_VALUE_FLAGS = {"--site", "--cloud-site", "--network-profile", "--profile", "--format", "--as", "--jq", "--ai-auth-subject", "--ai-auth-app-key", "--bytecloud-user-jwt-file", "--http-header", "--vdc", "--socks5-proxy", "--http-proxy", "--http-timeout-ms", "--http-retry-count", "--http-retry-base-delay-ms", "--http-retry-max-delay-ms", "--http-print", "--http-trace-file", "--http-body-limit", "--trigger-source", "--auth-site", "--config", "--config-file", "--output", "-o", "--region", "--vregion", "--log-level"}
_CLI_GLOBAL_BOOL_FLAGS = {"--json", "-j", "--debug", "-d", "--tls1.2", "--http-debug", "--no-auto-upgrade", "--nomask", "--all-help", "--resolve-route", "--help", "-h", "--version", "-V", "-v", "--verbose", "--quiet", "-q", "--yes", "-y", "--dry-run", "--insecure", "--no-color", "--color", "--refresh"}
_ARGUS_BOOL_FLAGS = _CLI_GLOBAL_BOOL_FLAGS | {"--auto-execute", "--confirm-url-selection", "--publish-by-group", "--high-risk", "--did-auth", "--skip-doc-auth", "--remove-strategy", "--aspect-async", "--replace-rules", "--append-new-rule"}
_REVIEW_HAND = re.compile(r"\[review:(?:l[0-3]|auto)\]", re.I); _SCOPE_EXEMPT = re.compile(r"\[scope:(?:small|medium|large)\]|\[review:(?:none|design)\]", re.I)
_G2_EXEMPT = re.compile(r"action:a[125]\b|\[review:(?:none|design)\]", re.I)
_G2_REVIEW = re.compile(r"action:a3\b|\[review:l[0-3]\]|action:a4\b|盲审|终裁|独立[^\n]*审|审阅|gap sweep", re.I)
_OWNER = re.compile(r"(?:^|[;&|]\s*)ORCA_OWNER_OVERRIDE=1\b"); _SEP_CHARS = set(";&|()\n")
def _owner_override(cmd: str = "") -> bool: return os.environ.get("ORCA_OWNER_OVERRIDE") == "1" or bool(_OWNER.search(cmd))
_A12_EXPECTED_MODEL = "provider-primary/fast-model[1m]"
_SED_RANGE_RE = re.compile(r"^\d+(?:,(?:\d+|\$))?p(?:;\d+(?:,(?:\d+|\$))?p)*$")
_READONLY_PROGS = {"cd", "pwd", "echo", "printf", "ls", "wc", "stat", "true", "cat", "nl", "head", "tail", "sed"}
_HEAD_TAIL = {"head", "tail"}
_CTRL_KEYWORDS = {"for", "while", "until", "if", "case"}
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SHADOW_REASONS = {
    "bash_pure_read_gate": "纯文件读取（sed -n 区间 / 单文件 cat）请改用原生 Read(file_path, offset, limit)，避免走 Bash 包装开销！",
    "bash_py_json_gate": "纯 JSON 提取请改用 jq，避免用 python3 -c 解析 JSON！",
}

def _deny(reason: str, extra: dict | None = None, tel: bool = True) -> int:
    if tel:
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
_POLL_TOKEN_RE = re.compile(r"""(?P<do>(?:;|\n|\s)do(?=$|[;&|\s]))|(?P<done>(?:^|[;&|\n])\s*done(?=$|[;&|\s)'"]))|(?P<start>(?<![A-Za-z0-9_.-])(?:while|for)(?![A-Za-z0-9_.-]))""")
_PERF_JUMP_RE = re.compile(r"bench|qps|nsys|docker\s+run|(?<![A-Za-z0-9_])component-a(?![A-Za-z0-9_])", re.I)
_JS_PATH = r"""(?:"[^"\n]*/|'[^'\n]*/|[^\s;&|()"']*/)jump_session\.py["']?"""
_JS_CALL_RE = re.compile(r"""(?:^|[;&|(\n])\s*(?:(?:[^\s;&|()]*python[0-9.]*|bash|sh|env)\s+(?:-\S*\s+)*""" + _JS_PATH + r"""|""" + _JS_PATH + r""")""")
_JS_VAR_RE = re.compile(r"""(?:^|[;&|\n])\s*[A-Za-z_][A-Za-z0-9_]*=(?:"[^"\n]*/jump_session\.py[^"\n]*"|'[^'\n]*/jump_session\.py[^'\n]*'|[^\s;&|]*/jump_session\.py)(?=[\s;&|]|$)""")
_MLUrelay_host_RE = re.compile(r"(?:--session(?:\s+|=)['\"]?|SESSION=['\"]?)mlurelay_host(?:['\"]|\b)")
_PERF_HINT = "[perf-skill-route] 检测到压测/起服类 Bash 操作，实操前先 Read：\n- serving-performance: {root}/serving-performance/SKILL.md\n- local-debug-helper: {root}/local-debug-helper/SKILL.md"
_POLL_HINT = "[perf-skill-route] 禁止在 Bash 中用 while/for + sleep 手动轮询压测/起服任务；请改用压测/起服 Skill 内置工具或单次采样：\n- serving-performance: {root}/serving-performance/SKILL.md\n- local-debug-helper: {root}/local-debug-helper/SKILL.md\n紧急跳过：仅 Owner 明确授权时设置 ORCA_OWNER_OVERRIDE=1。"
_CTRL_LEADS = {"do", "then", "else", "elif", "if", "while", "until", "!", "time", "{", "}", "command", "builtin", "exec"}
_ARTIFACT_RE = re.compile(r"""(?ix)(?:^|[/\s])[^\s/]*(?:poll|watch)[^\s/]*\.(?:sh|log|out|txt)(?=$|[\s'\";&|])""")
_QC_STATUS_RE = re.compile(r"""(?ix)(?:^|[/\s])qc-[^\s/]*status\.(?:log|out|txt)(?=$|[\s'\";&|])""")
_HEREDOC_RE = re.compile(r"(?<!<)<<-?\s*(?:'([^']+)'|\"([^\"]+)\"|\\?([A-Za-z_][A-Za-z0-9_]*))")

def _heredoc_tags(line: str) -> list[str]:
    """Find heredoc tags on one line, ignoring quoted string literals."""
    tags = []
    i, n, q = 0, len(line), ""
    while i < n:
        c = line[i]
        if q:
            if c == "\\" and q == '"' and i + 1 < n:
                i += 2; continue
            if c == q: q = ""
            i += 1; continue
        if c in "'\"":
            q = c; i += 1; continue
        if c == "#" and (i == 0 or line[i - 1] in " \t\r\n;&|()"):
            break
        if c == "<" and line.startswith("<<", i) and not line.startswith("<<<", i):
            j = i + 2
            if j < n and line[j] == "-": j += 1
            while j < n and line[j] in " \t": j += 1
            m = re.match(r"(?:'([^']+)'|\"([^\"]+)\"|\\?([A-Za-z_][A-Za-z0-9_]*))", line[j:])
            if m:
                tags.append(next(g for g in m.groups() if g))
                i = j + m.end(); continue
        i += 1
    return tags

def _strip_heredocs(cmd: str) -> str:
    lines = cmd.splitlines(keepends=True); out = []; i = 0; n = len(lines)
    while i < n:
        line = lines[i]; out.append(line)
        tags = _heredoc_tags(line)
        if tags:
            for tag in tags:
                i += 1
                while i < n and lines[i].strip() != tag:
                    i += 1
        i += 1
    return "".join(out)

def _unquoted_skeleton(text: str) -> str:
    """Replace quoted string contents and comments with spaces; keep shell syntax."""
    out = []; i = 0; n = len(text); q = ""
    while i < n:
        c = text[i]
        if q:
            if c == "\\" and q == '"' and i + 1 < n:
                out.append(" "); out.append(" "); i += 2; continue
            if c == q:
                q = ""; out.append(" "); i += 1; continue
            out.append(" "); i += 1; continue
        if c in "'\"":
            q = c; out.append(" "); i += 1; continue
        if c == "\\" and i + 1 < n:
            out.append(c); out.append(text[i + 1]); i += 2; continue
        if c == "#" and (i == 0 or text[i - 1] in " \t\r\n;&|()"):
            while i < n and text[i] != "\n":
                out.append(" "); i += 1
            continue
        out.append(c); i += 1
    return "".join(out)

def _lex_segments(text: str, pipes: bool = False):
    try:
        lex = shlex.shlex(_argus_shell_text(text), posix=True, punctuation_chars=";&|\n()")
        lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""
        toks = list(lex)
    except Exception:
        return (None, None) if pipes else None
    segs, cur, flags = [], [], []
    pipe = False
    for t in toks:
        if t and set(t) <= _SEP_CHARS:
            if cur: segs.append(cur); cur = []; flags.append(pipe)
            pipe = t == "|"
        else: cur.append(t)
    if cur: segs.append(cur); flags.append(pipe)
    return (segs, flags) if pipes else segs

def _exec_tokens(seg: list[str]) -> list[str]:
    i = 0
    while i < len(seg) and (_ASSIGN_RE.match(seg[i]) or seg[i] in _CTRL_LEADS):
        i += 1
    return seg[i:]

def _has_local_sleep(segs: list[list[str]]) -> bool:
    for seg in segs:
        ex = _exec_tokens(seg)
        if ex and os.path.basename(ex[0]) == "sleep":
            return True
    return False

_SLEEP_TOKEN_RE = re.compile(r"(?:\d+(?:\.\d+)?[smhd]?)+")
_SLEEP_PART_RE = re.compile(r"(\d+(?:\.\d+)?)([smhd]?)")
_SLEEP_REDIR_RE = re.compile(r"^(?:\d*[<>].*|[<>].*)$")
_SLEEP_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_LOCAL_SLEEP_LIMIT = 20.0
_REMOTE_SLEEP_LIMIT = 15.0

def _parse_sleep_args(args: list[str]) -> tuple[float, bool] | None:
    if not args:
        return None
    total = 0.0; long_unit = False
    for tok in args:
        if not _SLEEP_TOKEN_RE.fullmatch(tok):
            return None
        for num, unit in _SLEEP_PART_RE.findall(tok):
            val = float(num)
            if unit in ("m", "h", "d") and val > 0:
                long_unit = True
            total += val * _SLEEP_UNITS.get(unit or "s", 1.0)
    return total, long_unit

def _sleep_state(segs: list[list[str]], limit: float) -> str:
    sleeps = []
    for seg in segs:
        ex = _exec_tokens(seg)
        if ex and os.path.basename(ex[0]) == "sleep":
            args = []
            for tok in ex[1:]:
                if _SLEEP_REDIR_RE.match(tok):
                    break
                args.append(tok)
            sleeps.append(_parse_sleep_args(args))
    if not sleeps:
        return "none"
    if any(s is not None and (s[0] >= limit or s[1]) for s in sleeps):
        return "long"
    if any(s is None for s in sleeps):
        return "unknown"
    return "short"

def _has_sleep_loop(text: str) -> bool:
    if "while" not in text and "for" not in text:
        return False
    for frag in _poll_loops(text):
        fsegs = _lex_segments(frag)
        if fsegs is not None:
            if _has_local_sleep(fsegs):
                return True
        elif re.search(r"\bsleep\b", frag):
            return True
    return False

def _jump_vars(segs: list[list[str]]) -> set[str]:
    out = set()
    for seg in segs:
        i = 0
        while i < len(seg) and seg[i] in _CTRL_LEADS:
            i += 1
        while i < len(seg) and _ASSIGN_RE.match(seg[i]):
            t = seg[i]
            if "jump_session.py" in t:
                out.add(t.split("=", 1)[0])
            i += 1
    return out

def _is_jump_token(t: str, jump_vars: set[str]) -> bool:
    if t.endswith("jump_session.py") or t.endswith("/jump_session.py"):
        return True
    m = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?", t or "")
    return bool(m and m.group(1) in jump_vars)

def _jump_head_index(ex: list[str], jump_vars: set[str]) -> int | None:
    if not ex:
        return None
    if _is_jump_token(ex[0], jump_vars):
        return 0
    base = os.path.basename(ex[0]).lower()
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?|bash|sh|zsh", base):
        j = 1
        while j < len(ex) and ex[j].startswith("-") and ex[j] != "-":
            f = ex[j]
            if not f.startswith("--") and ("c" in f[1:] or ("m" in f[1:] and base.startswith("python"))):
                return None
            j += 1
        if j < len(ex) and _is_jump_token(ex[j], jump_vars):
            return j
    return None

_JS_LIFECYCLE_OPS = frozenset({"open", "close", "status"})
_JUMP_VALUE_FLAGS = {
    "--session": 1, "--socket": 1, "--target": 1, "--target-prompt": 1,
    "--prompt-suffix": 1, "--jump-login": 1, "--jump-prompt": 1, "--jump-prompt-regex": 1,
    "--mfa-pattern": 1, "--principal": 1, "--keytab": 1, "--timeout": 1, "--script": 1,
    "--command": 1, "--get": 1, "--put": 2, "--container": 1, "--container-user": 1,
}

def _jump_operation(ex: list[str], jump_vars: set[str], idx: int | None = None) -> str | None:
    if idx is None:
        idx = _jump_head_index(ex, jump_vars)
    if idx is None:
        return None
    i = idx + 1
    while i < len(ex):
        tok = ex[i]
        if tok == "--":
            i += 1; break
        if tok.startswith("-") and tok != "-":
            i += 1 if "=" in tok else _JUMP_VALUE_FLAGS.get(tok, 0) + 1
            continue
        return tok
    return ex[i] if i < len(ex) else None

def _has_poll_js(segs: list[list[str]]) -> bool:
    jump_vars = _jump_vars(segs)
    for seg in segs:
        ex = _exec_tokens(seg)
        idx = _jump_head_index(ex, jump_vars)
        if idx is not None and _jump_operation(ex, jump_vars, idx) not in _JS_LIFECYCLE_OPS:
            return True
    return False

def _iter_jump_commands(segs: list[list[str]]):
    jump_vars = _jump_vars(segs)
    for seg in segs:
        ex = _exec_tokens(seg)
        idx = _jump_head_index(ex, jump_vars)
        if idx is None or _jump_operation(ex, jump_vars, idx) != "exec":
            continue
        for j in range(idx + 1, len(ex)):
            if ex[j] == "--command" and j + 1 < len(ex):
                yield ex[j + 1]
            elif ex[j].startswith("--command="):
                yield ex[j].split("=", 1)[1]

def _iter_bash_commands(segs: list[list[str]]):
    for seg in segs:
        ex = _exec_tokens(seg)
        if not ex:
            continue
        i = 0
        while i < len(ex):
            base = os.path.basename(ex[i])
            if base in ("nohup", "setsid", "command", "builtin", "exec"):
                i += 1
                continue
            if base in ("env", "sudo"):
                i += 1
                while i < len(ex) and (ex[i].startswith("-") or _ASSIGN_RE.match(ex[i])):
                    i += 1
                continue
            if base == "timeout":
                i += 1
                while i < len(ex) and ex[i].startswith("-"):
                    i += 1
                if i < len(ex):
                    i += 1
                continue
            if base == "nice":
                i += 1
                while i < len(ex) and ex[i].startswith("-"):
                    if ex[i] == "-n" and i + 1 < len(ex):
                        i += 2
                    else:
                        i += 1
                continue
            if base in ("stdbuf", "ionice"):
                i += 1
                while i < len(ex) and ex[i].startswith("-"):
                    i += 1
                continue
            break
        if i >= len(ex) or os.path.basename(ex[i]) not in ("bash", "sh", "zsh"):
            continue
        flags = []; j = i + 1
        while j < len(ex) and ex[j].startswith("-") and ex[j] != "-":
            tok = ex[j]
            flags.append(tok)
            j += 1
            if not tok.startswith("--") and "o" in tok[1:]:
                o_idx = tok[1:].index("o")
                if (o_idx == len(tok[1:]) - 1 and j < len(ex)
                        and not ex[j].startswith(("-", "<<", "<", ">"))):
                    j += 1
        if any(("n" in f[1:] and not f.startswith("--")) for f in flags if f.startswith("-") and not f.startswith("--")):
            continue
        cflag = any(("c" in f[1:]) for f in flags if f.startswith("-") and not f.startswith("--"))
        if cflag and j < len(ex):
            yield ex[j]

def _nested_commands(segs: list[list[str]]):
    yield from _iter_jump_commands(segs)
    yield from _iter_bash_commands(segs)

def _has_js(segs: list[list[str]]) -> bool:
    jump_vars = _jump_vars(segs)
    for seg in segs:
        ex = _exec_tokens(seg)
        if _jump_head_index(ex, jump_vars) is not None:
            return True
    return False

def _has_gpu(segs: list[list[str]]) -> bool:
    for seg in segs:
        ex = _exec_tokens(seg)
        if ex and os.path.basename(ex[0]) in ("nvidia-smi", "cnmon"):
            return True
    return False

def _has_poll_generic(segs: list[list[str]]) -> bool:
    for seg in segs:
        ex = _exec_tokens(seg)
        if ex and os.path.basename(ex[0]) in ("ps", "tail"):
            return True
    return False

def _has_readiness_cmd(segs: list[list[str]]) -> bool:
    readiness = {"tail", "head", "cat", "grep", "egrep", "fgrep", "pgrep", "ps", "ls"}
    for seg in segs:
        ex = _exec_tokens(seg)
        if ex and os.path.basename(ex[0]) in readiness:
            return True
    return False

def _has_artifact(segs: list[list[str]]) -> bool:
    for seg in segs:
        for t in seg:
            low = t.lower()
            if "ci-watch" in low or "ci_watch" in low:
                continue
            if _ARTIFACT_RE.search(t) or _QC_STATUS_RE.search(t):
                return True
    return False
_CI_EVIDENCE_RE = re.compile(r"(?i)nvidia-smi|\bcnmon\b|\bgpu|bench|qps|nsys|docker\s+run|component-a|jump[-_]session|_pull|artifact")
def _ci_poll_only(text: str, segs: list[list[str]], pipes: list[bool]) -> bool:
    ci = False
    for seg in segs:
        ex = _exec_tokens(seg)
        while ex and os.path.basename(ex[0]).lower() in ("timeout","nohup","setsid","env","sudo","nice","command","builtin","exec","stdbuf","ionice"):
            w = os.path.basename(ex.pop(0)).lower()
            while ex and (ex[0].startswith("-") or _ASSIGN_RE.match(ex[0]) or (w in ("timeout","nice") and re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", ex[0]))): ex.pop(0)
        if not ex: continue
        b, a = os.path.basename(ex[0]).lower(), [t.lower() for t in ex[1:]]
        if b.startswith("python") or b in ("bash","sh","zsh"): rest = [t for t in ex[1:] if not t.startswith("-")]; b = os.path.basename(rest[0]).lower() if rest and "-c" not in ex[1:] and "-e" not in ex[1:] else ""; a = []
        ci = ci or (b == "cli-tool" and "ci-platform" in a and "pipeline" in a and a.index("ci-platform") < a.index("pipeline")) or (b == "gh" and any(t in ("run","pr") for t in a) and any(t in ("view","checks","watch","list") for t in a)) or "ci-watch" in b or "ci_watch" in b
    return ci and not (_CI_EVIDENCE_RE.search(text) or _has_artifact(segs) or any(not p and _has_readiness_cmd([s]) for s, p in zip(segs, pipes)))
def _nested_readiness_poll(segs: list[list[str]]) -> bool:
    for nested in _iter_jump_commands(segs):
        text = _strip_heredocs(nested)
        nsegs = _lex_segments(text)
        if nsegs is None or not _has_local_sleep(nsegs):
            continue
        if not (_has_gpu(nsegs) or _has_readiness_cmd(nsegs)):
            continue
        if _has_sleep_loop(text) or _sleep_state(nsegs, _REMOTE_SLEEP_LIMIT) == "long":
            return True
    return False

def _sleep_probe_hit(segs: list[list[str]], local_long: bool, loop_sleep: bool, scoped: bool = False) -> bool:
    return (_has_gpu(segs) or _has_artifact(segs)
            or (loop_sleep and _has_js(segs))
            or (local_long and (loop_sleep or scoped) and (_has_readiness_cmd(segs) or _has_poll_js(segs))))

def _nested_has_probe(text: str, depth: int = 0, local_long: bool = False, loop_sleep: bool = False, scoped: bool = False) -> bool:
    if depth > 2:
        return False
    segs = _lex_segments(_strip_heredocs(text))
    if segs is None:
        return False
    if _sleep_probe_hit(segs, local_long, loop_sleep, scoped):
        return True
    return _has_local_sleep(segs) and any(True for _ in _nested_commands(segs))

def _manual_poll(cmd: str, depth: int = 0, remote: bool = False) -> bool:
    if depth > 2:
        return False
    text = _argus_shell_text(_strip_heredocs(cmd))
    if _MLUrelay_host_RE.search(text):
        return False
    low = text.lower()
    if "sleep" not in low and not re.search(r"nvidia-smi|\bcnmon\b", low):
        return False
    skel = _unquoted_skeleton(text)
    segs, pipes = _lex_segments(text, True)
    if segs is None:
        return False
    ci_only = _ci_poll_only(text, segs, pipes)
    scoped = _has_js(segs) or bool(_PERF_JUMP_RE.search(skel)) or _has_artifact(segs)
    probe_scoped = scoped or bool(_CI_EVIDENCE_RE.search(text)) or remote
    for frag in _poll_loops(skel):
        fsegs = _lex_segments(frag)
        if fsegs is None or not _has_local_sleep(fsegs):
            continue
        if _has_gpu(fsegs) or (scoped and (_has_poll_generic(fsegs) or _has_js(fsegs))):
            return True
    loop_sleep = _has_sleep_loop(cmd)
    limit = _REMOTE_SLEEP_LIMIT if remote else _LOCAL_SLEEP_LIMIT
    local_long = _sleep_state(segs, limit) == "long"
    if _has_local_sleep(segs) and (local_long or loop_sleep):
        if _sleep_probe_hit(segs, local_long, loop_sleep, probe_scoped) and not (ci_only and local_long and _has_readiness_cmd(segs)):
            return True
        for nested in _nested_commands(segs):
            if _nested_has_probe(nested, depth + 1, local_long, loop_sleep, probe_scoped):
                return True
    for nested in _iter_jump_commands(segs):
        if _manual_poll(nested, depth + 1, True):
            return True
    for nested in _iter_bash_commands(segs):
        if _manual_poll(nested, depth + 1, remote):
            return True
    return _nested_readiness_poll(segs)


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
def _unread_heredocs(cmd: str):
    lines = cmd.splitlines(keepends=True)
    out, docs, i, q = [], [], 0, ""
    while i < len(lines):
        line = lines[i]; tags, j, n = [], 0, len(line)
        while j < n:
            c = line[j]
            if q:
                if c == "\\" and q == '"' and j + 1 < n: j += 2; continue
                if c == q: q = ""
                j += 1; continue
            if c in "'\"": q = c; j += 1; continue
            if c == "\\" and j + 1 < n: j += 2; continue
            if c == "#" and (j == 0 or line[j - 1] in " \t\r\n;&|()"): break
            if c == "<" and line.startswith("<<", j) and not line.startswith("<<<", j):
                m = _HEREDOC_RE.match(line, j)
                if m:
                    tags.append(next(g for g in m.groups() if g)); j = m.end(); continue
            j += 1
        out.append(line)
        if tags and not q:
            for tag in tags:
                body = []; i += 1
                while i < len(lines) and lines[i].strip() != tag:
                    body.append(lines[i]); i += 1
                docs.append((tag, line, "".join(body)))
        i += 1
    return "".join(out), docs

def _unread_jump_args(seg: list[str], jump_vars: set[str]):
    ex = _exec_tokens(seg)
    idx = _jump_head_index(ex, jump_vars)
    if idx is None or _jump_operation(ex, jump_vars, idx) != "exec":
        return None
    args = ex[idx + 1:]
    return (next(iter(_flags(args, "--script")), None), next(iter(_flags(args, "--command")), None))

def _unread_producer_paths(seg: list[str]) -> list[str]:
    ex = _exec_tokens(seg)
    if not ex or os.path.basename(ex[0]) not in ("cat", "tee"):
        return []
    out = []
    for i, t in enumerate(ex[1:], 1):
        if t in (">", ">>") and i + 1 < len(ex): out.append(ex[i + 1])
        elif t.startswith(">>") and len(t) > 2: out.append(t[2:])
        elif t.startswith(">") and len(t) > 1: out.append(t[1:])
        elif os.path.basename(ex[0]) == "tee" and not t.startswith("-") and t != "-": out.append(t)
    return out

def _unread_bash_stdin(seg: list[str]) -> bool:
    ex = _exec_tokens(seg)
    if not ex or os.path.basename(ex[0]).lower() not in ("bash", "sh", "zsh"):
        return False
    cflag = sflag = nflag = False
    i = 1
    while i < len(ex):
        tok = ex[i]
        if tok.startswith("<<") or tok.startswith("&>") or re.match(r"^\d*[<>]", tok):
            i += 2 if re.fullmatch(r"(?:&>>?|(?:\d+)?(?:<<-?|<>|>>?|>&|<&|<))", tok) else 1
            continue
        if tok.startswith("-") and tok != "-":
            if not tok.startswith("--"):
                flags = tok[1:]
                cflag |= "c" in flags; sflag |= "s" in flags; nflag |= "n" in flags
                if "o" in flags and flags.index("o") == len(flags) - 1 and i + 1 < len(ex) and not ex[i + 1].startswith(("-", "<<", "<", ">")):
                    i += 1
            i += 1; continue
        if not sflag:
            return False
        i += 1
    return not (cflag or nflag)

def _unread_perf_jump(cmd: str, depth: int = 0, inherited_vars: set[str] | None = None) -> bool:
    if depth > 2:
        return False
    inherited = set(inherited_vars or ())
    if "jump_session.py" not in cmd and not inherited:
        return False
    stripped, docs = _unread_heredocs(cmd)
    segs = _lex_segments(stripped)
    if segs is None:
        return False
    jump_vars = _jump_vars(segs) | inherited
    producers = {}
    for tag, header, body in docs:
        for hseg in _lex_segments(header) or []:
            for path in _unread_producer_paths(hseg):
                producers.setdefault(path, []).append(body)
    for seg in segs:
        args = _unread_jump_args(seg, jump_vars)
        if args is None:
            continue
        script, command = args
        if (command and _PERF_JUMP_RE.search(command)) or (script and _PERF_JUMP_RE.search(script)):
            return True
        if script == "/dev/stdin":
            for tag, header, body in docs:
                for hseg in _lex_segments(header) or []:
                    hargs = _unread_jump_args(hseg, jump_vars)
                    if hargs is not None and hargs[0] == "/dev/stdin" and _PERF_JUMP_RE.search(body):
                        return True
        elif script and any(_PERF_JUMP_RE.search(body) for body in producers.get(script, ())):
            return True
    for nested in _iter_bash_commands(segs):
        if _unread_perf_jump(nested, depth + 1, jump_vars):
            return True
    for tag, header, body in docs:
        for hseg in _lex_segments(header) or []:
            if _unread_bash_stdin(hseg) and _unread_perf_jump(body, depth + 1, jump_vars):
                return True
    return False

def _perf_bash_pattern(cmd: str) -> str | None:
    if _MLUrelay_host_RE.search(cmd):
        return None
    if _manual_poll(cmd):
        return "manual_poll"
    if _unread_perf_jump(cmd):
        return "unread_perf_jump"
    return None


def _perf_bash_mode(cmd: str = "") -> str:
    if _owner_override(cmd): return "OFF"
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

# Item456 M1 automations_model_gate / M2 worker_action_model_gate / M3 mail_status_flood_gate
_DENY_M1_EMPTY = "automations create 必须显式传非空 --model 与 --effort；edit 切换 --agent/--model/--effort 路由时同样必须显式传非空 --model 与 --effort（纯 edit 不改模型路由不受限）！"
_DENY_M1_CHAT = "禁止 automations create/edit 使用 --runs-in chat（会污染当前对话）；请改用 --runs-in new --results-to chat --model provider-primary/fast-model[1m] --effort max！"
_DENY_FAST_EFFORT = "fast-model 仅允许搭配 --effort max（low/medium/high/缺省均非法）！"
_DENY_M2 = "Worker 派发必须带合法 [action:A0..A5] 或 [tier:...|action:A*|...] 标签并显式传非空 --model/--effort；A1/A2/A5 仅允许 --model provider-primary/fast-model[1m] --effort max；A0 仍须显式 model/effort；A3/A4 仅允许 review_launch.py 既有合法强模型派发，禁止手写直拉或审查豁免；Owner 明确授权可用 ORCA_OWNER_OVERRIDE=1！"
_MAIL_STATUS_HINT = "进度只写 Item comment，不发 status 邮件唤醒对方高档位对话"
_DENY_M3 = _MAIL_STATUS_HINT + "（mail_status_flood_gate；Owner 明确授权可用 ORCA_OWNER_OVERRIDE=1）"
_ACTION_TAG_RE = re.compile(r"\[action:\s*(a[0-5])\s*\]", re.I)
_TIER_ACTION_RE = re.compile(r"\[tier:[^\]\n]*\baction:\s*(a[0-5])\b[^\]\n]*\]", re.I)
_TAG_BRACKET_RE = re.compile(r"\[[^\]\n]+\]")
_MAIL_PURE_RE = re.compile(r"\[status\]|\[进度\]|已收到|收到|已接单|接单|进度同步|进度更新|进展同步|进展更新|处理中|进行中|开始处理|正在处理|已开始|已启动|\back\b|in[\s-]?progress", re.I)
_MAIL_PURE_HEAD_RE = re.compile(r"^\s*(?:\[status\]|\[进度\]|已收到|收到|已接单|接单|进度同步|进度更新|进展同步|进展更新|处理中|进行中|开始处理|正在处理|已开始|已启动|ack\b|in[\s-]?progress)", re.I)
_MAIL_FORMAL_RE = re.compile(r"\[(?:question|handoff|decision(?:_gate)?|blocked|escalation|worker_done|merge_ready)\]|\b(?:question|handoff|decision_gate|escalation|worker_done|merge_ready|blocked|blocker|blocking)\b|阻塞|待决策|请决策|决策|裁决|请裁决|交接|转交|请转交|交付|失败|报错|异常|已交卷|已交付|已闭环|终态|已结案|结案|验收通过|复核通过|已通过|已通过验收|已放行|放行|收尾|收口|已推送|已上线|已合入|已修复|已恢复|已回退|已关闭|已解决|已完结|完结|销账|已接手|已确认|裁定|已批准|已同意|已完成(?!\s*(?:\d|%|进度|阶段|一半|部分|第|中))|结论|回执", re.I)

def _opt_values(args: list[str], name: str, dash_missing: bool = True) -> list[str]:
    vals = []
    for i, t in enumerate(args):
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if t == name:
            vals.append("" if dash_missing and nxt.startswith("-") and nxt != "-" else nxt)
        elif t.startswith(name + "="):
            vals.append(t.split("=", 1)[1])
    return vals

def _has_flag(args: list[str], name: str) -> bool: return any(t == name or t.startswith(name + "=") for t in args)

def _fast_pair_hit(args: list[str]) -> str | None:
    models = [m.strip() for m in _opt_values(args, "--model")]
    if not any("fast-model" in m.lower() or "deepseek" in m.lower() for m in models): return None
    efforts = [e.strip() for e in _opt_values(args, "--effort")]
    if not efforts or any(e.lower() != "max" for e in efforts):
        return f"fast-model 搭配非法 --effort={','.join(efforts) or '<empty>'}"
    return None

def _leading_action_tags(line: str) -> list[str]:
    s, tags = re.sub(r"^[#>*\-]+\s*", "", line.lstrip(" \t\r\n")), []
    while True:
        s = s.lstrip()
        tm = _TAG_BRACKET_RE.match(s)
        if not tm: return tags
        tags += [x.group(1).lower() for rx in (_ACTION_TAG_RE, _TIER_ACTION_RE) for x in rx.finditer(tm.group(0))]
        s = s[tm.end():]

def _spec_text_actions(text: str) -> list[str]:
    ne = [x for x in text.splitlines()[:8] if x.strip()]
    acts = _leading_action_tags(ne[0]) if ne else []
    if not acts and ne and ne[0].lstrip().startswith("#"):
        for line in ne[1:5]:
            acts = _leading_action_tags(line)
            if acts: break
    return acts

def _head_actions(seg: list[str]) -> list[str]:
    acts = []
    for v in _opt_values(seg, "--task-title", False):
        acts += _leading_action_tags(_first_line(v))
    for v in _opt_values(seg, "--spec", False):
        acts += _spec_text_actions(v)
    for p in _opt_values(seg, "--spec-file", False):
        if p.strip() and p.strip() != "-":
            acts += _spec_text_actions(_read_head(os.path.expanduser(p), 4096))
    return acts

def _orca_invocations(cmd: str) -> list[tuple[str, str, list[str]]]:
    try:
        segs, env, out = _lex_segments(_strip_heredocs(cmd)), {}, []
        for seg in segs or []:
            _assistant_update_env(seg, env)
            argv = _assistant_command_head(seg, {k: v for k, v in env.items() if k != "ORCA_CLI_COMMAND"})
            if len(argv) < 3: continue
            t = argv[0].strip()
            if not t or not ("ORCA_CLI_COMMAND" in t or os.path.basename(t.rstrip("/")).lower() == "orca"): continue
            j = 1
            while j < len(argv) and argv[j] in ("--json", "-j", "--debug", "-d"): j += 1
            if j < len(argv):
                out.append((argv[j], argv[j + 1] if j + 1 < len(argv) else "", argv[j + 2:] if j + 2 < len(argv) else []))
        return out
    except Exception:
        return []

def _m1_eval(inv: tuple[str, str, list[str]]) -> dict | None:
    group, sub, args = inv
    if group != "automations" or sub not in ("create", "edit") or "--help" in args or "-h" in args: return None
    models = [m.strip() for m in _opt_values(args, "--model")]
    efforts = [e.strip() for e in _opt_values(args, "--effort")]
    runs = [r.strip().lower() for r in _opt_values(args, "--runs-in")]
    has_m, has_e, has_a = _has_flag(args, "--model"), _has_flag(args, "--effort"), _has_flag(args, "--agent")
    empty = not models or not efforts or any(not m for m in models) or any(not e for e in efforts)
    ms, es = ",".join(models) or "<missing>", ",".join(efforts) or "<missing>"
    base = {"rule": "automations_model_gate", "violation": True}
    if any(r == "chat" or r.startswith("chat:") for r in runs):
        return {**base, "reason": _DENY_M1_CHAT, "detail": f"automations {sub} --runs-in chat"}
    if sub == "create" and (not has_m or not has_e or empty):
        return {**base, "reason": _DENY_M1_EMPTY, "detail": f"automations {sub} missing/empty model={ms} effort={es}"}
    if sub == "edit":
        if (has_a or has_m or has_e) and (not has_m or not has_e or empty):
            return {**base, "reason": _DENY_M1_EMPTY, "detail": f"automations edit routing-change missing/empty model={ms} effort={es}"}
    if fp := _fast_pair_hit(args):
        return {**base, "reason": _DENY_FAST_EFFORT, "detail": f"automations {sub} {fp}"}
    return {"rule": "automations_model_gate", "violation": False, "detail": f"automations {sub} model={','.join(models) or '-'} effort={','.join(efforts) or '-'}"}

def _m2_eval(inv: tuple[str, str, list[str]]) -> dict | None:
    group, sub, args = inv
    if group != "orchestration" or sub != "worker-start" or "--help" in args or "-h" in args: return None
    acts, text = _head_actions(args), _head(args)
    base = {"rule": "worker_action_model_gate", "violation": True}
    if not acts:
        if _G2_REVIEW.search(text):
            return {**base, "reason": _DENY_C, "detail": "worker-start review-intent without structured action tag", "hard": True}
        return {**base, "reason": _DENY_M2, "detail": "worker-start missing legal action tag"}
    if len(set(acts)) > 1:
        return {**base, "reason": _DENY_M2, "detail": f"worker-start conflicting action tags={','.join(sorted(set(acts)))}"}
    action = acts[0]
    if action in ("a3", "a4"):
        return {**base, "reason": _DENY_C, "detail": f"worker-start direct action={action.upper()} forbidden", "hard": True}
    if _G2_REVIEW.search(text) and not _G2_EXEMPT.search(text):
        return {**base, "reason": _DENY_C, "detail": "worker-start review-intent bypass", "hard": True}
    models = [m.strip() for m in _opt_values(args, "--model")]
    efforts = [e.strip() for e in _opt_values(args, "--effort")]
    empty = not models or not efforts or any(not m for m in models) or any(not e for e in efforts)
    detail = f"action={action.upper()} model={','.join(models) or '<missing>'} effort={','.join(efforts) or '<missing>'}"
    if action in ("a1", "a2", "a5"):
        if empty or models != [_A12_EXPECTED_MODEL] or [e.lower() for e in efforts] != ["max"]:
            return {**base, "reason": _DENY_E if action in ("a1", "a2") else _DENY_M2, "detail": detail}
    elif action == "a0":
        if empty:
            return {**base, "reason": _DENY_M2, "detail": detail}
        if fp := _fast_pair_hit(args):
            return {**base, "reason": _DENY_FAST_EFFORT, "detail": f"{detail}; {fp}"}
    return {"rule": "worker_action_model_gate", "violation": False, "detail": detail}

def _reply_bot_lookup(args: list[str]) -> dict | None:
    ids = [x.strip() for x in _opt_values(args, "--id") if x.strip()]
    path = os.environ.get("ORCA_ORCHESTRATION_DB") or os.path.expanduser("~/.orca/orchestration.db")
    if not ids or not path or not os.path.isfile(path): return None
    try:
        import sqlite3
        con = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=0.05)
        try:
            con.execute("PRAGMA query_only=ON")
            row = con.execute("SELECT payload, subject, type FROM messages WHERE id = ?", (ids[0],)).fetchone()
        finally:
            con.close()
    except Exception:
        try:
            import shutil, subprocess
            node = os.environ.get("NODE_BIN") or shutil.which("node") or os.path.expanduser("~/.local/bin/node")
            code = ("const{DatabaseSync}=require('node:sqlite');const fs=require('fs');"
                    "const d=JSON.parse(fs.readFileSync(0,'utf8'));"
                    "const db=new DatabaseSync(d.p,{readOnly:true});"
                    "try{db.exec('PRAGMA busy_timeout=2000');}catch(e){}"
                    "const rows=db.prepare(d.q).all(...d.a);db.close();"
                    "process.stdout.write(JSON.stringify(rows.map(r=>Object.values(r))));")
            proc = subprocess.run([node, "-e", code], input=json.dumps({"p": path, "q": "SELECT payload, subject, type FROM messages WHERE id = ?", "a": [ids[0]]}), capture_output=True, text=True, timeout=5)
            if proc.returncode != 0:
                return None
            rows = json.loads(proc.stdout or "[]")
            if not rows:
                return None
            row = tuple(rows[0])
        except Exception:
            return None
    if not row: return None
    payload = row[0]
    if isinstance(payload, (bytes, bytearray)): payload = payload.decode("utf-8", errors="replace")
    s = payload if isinstance(payload, str) else ""
    if not s: return None
    keys = ("botRequest", "botAnswer", "botRequestNotice")
    try: data = json.loads(s)
    except Exception: data = None
    if not (isinstance(data, dict) and any(k in data for k in keys)) and not any(k in s for k in keys): return None
    return {"id": ids[0], "subject": row[1] or "", "type": row[2] or ""}

def _m3_eval(inv: tuple[str, str, list[str]]) -> dict | None:
    group, sub, args = inv
    if group != "orchestration" or sub not in ("send", "reply") or "--help" in args or "-h" in args: return None
    is_reply = sub == "reply"
    tos = [t.strip().lower() for t in _opt_values(args, "--to") if t.strip()]
    orig = None
    if any(t.startswith("bot:") for t in tos):
        target = "to=bot"
    elif is_reply and not tos:
        orig = _reply_bot_lookup(args)
        if not orig: return None
        target = "reply_bot=" + str(orig.get("id") or "")
    else:
        return None
    types = [t.strip().lower() for t in _opt_values(args, "--type") if t.strip()]
    subs = _opt_values(args, "--subject", False) + _opt_values(args, "--title", False)
    bodies = _opt_values(args, "--body", False)
    for p in _opt_values(args, "--body-file", False):
        if p.strip() and p.strip() != "-": bodies.append(_read_head(os.path.expanduser(p), 8192))
    subj, body = "\n".join(subs), "\n".join(bodies)
    if is_reply:
        formal = bool(_MAIL_FORMAL_RE.search(body))
        pure = bool(_MAIL_PURE_HEAD_RE.search(body)) or bool(_MAIL_PURE_RE.search(str((orig or {}).get("subject") or "")))
    else:
        formal = any(t != "status" for t in types) or bool(_MAIL_FORMAL_RE.search(subj)) or bool(_MAIL_FORMAL_RE.search(body))
        pure = bool(_MAIL_PURE_RE.search(subj))
    is_status = "status" in types and not is_reply
    hit = not formal and (is_status or pure)
    kind = "formal" if formal else ("pure_progress" if hit else "neutral")
    detail = f"{sub} {target} kind={kind}"
    if tos: detail += " type=" + (",".join(_opt_values(args, "--type")) or "<default>")
    return {"rule": "mail_status_flood_gate", "violation": hit, "hit": hit, "reason": _DENY_M3, "detail": detail}

def _policy_gates(cmd: str, payload: dict) -> tuple[str, dict] | None:
    try:
        low = cmd.lower()
        if "orca" not in low or not ("automations" in low or "orchestration" in low or ("--model" in low and ("--effort" in low or "fast-model" in low or "deepseek" in low))): return None
        invs = _orca_invocations(cmd)
        if not invs: return None
        ev = {"automations_model_gate": [], "worker_action_model_gate": [], "mail_status_flood_gate": []}
        worktrees = []
        for inv in invs:
            group, sub, args = inv
            helpish = "--help" in args or "-h" in args
            if group == "orchestration" and sub == "worker-start":
                if not helpish and "--terminal" not in args and not worktrees and (wd := _worktree_parent_dir_hit(args)):
                    worktrees.append(wd)
                if e := _m2_eval(inv):
                    ev["worker_action_model_gate"].append(e)
            elif group == "automations" and sub in ("create", "edit"):
                if not helpish and (e := _m1_eval(inv)): ev["automations_model_gate"].append(e)
            elif not helpish and (fp := _fast_pair_hit(args)):
                ev["automations_model_gate"].append({"rule": "automations_model_gate", "violation": True, "reason": _DENY_FAST_EFFORT, "detail": fp})
            if group == "orchestration" and sub in ("send", "reply") and (e := _m3_eval(inv)):
                ev["mail_status_flood_gate"].append(e)
        if not any(ev.values()) and not worktrees: return None
        m3_env = os.environ.get("ORCA_MAIL_STATUS_FLOOD_GATE", "").strip().upper()
        m3_mode = m3_env if m3_env in ("SHADOW", "ENFORCE") else _gate_mode("mail_status_flood_gate", "SHADOW").upper()
        legacy = os.environ.get("ORCA_A1A2_GUARD_MODE", "").strip().lower()
        worker_mode = ("ENFORCE" if legacy == "enforce" else "SHADOW") if legacy in ("shadow", "enforce") else _gate_mode("worker_action_model_gate", _gate_mode("a1_a2_model_route", "ENFORCE")).upper()
        modes = {
            "worker_action_model_gate": worker_mode,
            "automations_model_gate": _gate_mode("automations_model_gate", "ENFORCE").upper(),
            "mail_status_flood_gate": m3_mode,
        }
        rules = (("worker_action_model_gate", _DENY_M2), ("automations_model_gate", _DENY_M1_EMPTY), ("mail_status_flood_gate", _DENY_M3))
        sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or payload.get("session_id") or "")
        if _owner_override(cmd):
            for rule, _ in rules:
                if ev[rule]:
                    detail = "; ".join(str(e.get("detail") or "") for e in ev[rule])[:160]
                    _tel("allow", 0, 0, rule=rule, mode=modes[rule], decision="allow", reason="owner_override", override=True, session_id=sid, detail=detail)
            return None
        for rule, default_reason in rules:
            for e in ev[rule]:
                if e.get("violation") and (e.get("hard") or modes[rule] == "ENFORCE"):
                    return e.get("reason") or default_reason, {"rule": rule, "mode": "ENFORCE", "decision": "deny", "session_id": sid, "detail": str(e.get("detail") or "")[:160]}
        notice = False
        for rule, _ in rules:
            for e in ev[rule]:
                detail = str(e.get("detail") or "")[:160]
                if e.get("violation"):
                    _tel("shadow_hit", 0, 0, rule=rule, mode=modes[rule], decision="allow", would_block=True, session_id=sid, detail=detail)
                    notice = notice or rule == "mail_status_flood_gate"
                else:
                    _tel("allow", 0, 0, rule=rule, mode=modes[rule], decision="allow", session_id=sid, detail=detail)
        if notice: print(_MAIL_STATUS_HINT, file=sys.stderr)
        for detail in worktrees:
            _tel("shadow_hit", 0, 0, rule="worktree_parent_dir_gate", mode="SHADOW", would_block=False, advisory=True, session_id=sid, detail=detail[:160])
        return None
    except Exception:
        return None

# Item487 Req3: planner_dispatch_item_gate (Planner源头派活必须绑定父事项)
_PLANNER_BOT_ID = "62c4bdeb-5865-4488-8df0-c4ad20b23b0c"
_PLANNER_BOT_DIR = "~/.orca/bots/bot"
_PLANNER_DISPATCH_TARGETS = frozenset({"bot:lead", "bot:utility", "bot:utility", "bot:093ec676-9876-4902-ae79-c054781c72db", "bot:79868548-f7ac-4562-bb6f-f890c5ed8c1d"})
_PLANNER_ITEM_DENY = "Planner派活必须绑定已有父事项：请先执行 `orca bot item add --title ...` 创建父单（或确认当前会话已有活跃 Item），再在 worker-start / handoff 命令显式传入 `--item <n>`（planner_dispatch_item_gate；Owner 明确授权可用 ORCA_OWNER_OVERRIDE=1）"

def _planner_identity(payload: dict) -> bool:
    try:
        if str(os.environ.get("ORCA_BOT_ID") or "").strip() == _PLANNER_BOT_ID:
            return True
        cwd = str((payload.get("cwd") if isinstance(payload, dict) else None) or os.getcwd() or "").strip()
        if not cwd:
            return False
        bot_dir = os.path.realpath(os.path.expanduser(_PLANNER_BOT_DIR))
        cwd_rp = os.path.realpath(os.path.expanduser(cwd))
        return cwd_rp == bot_dir or cwd_rp.startswith(bot_dir + os.sep)
    except Exception:
        return False

def _planner_active_item(sid: str, db: str) -> int | None:
    import sqlite3
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.1)
    try:
        try:
            row = conn.execute("SELECT number FROM open_chat_items WHERE lower(chat_id)=lower(?) LIMIT 1", (sid,)).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
            row = conn.execute("SELECT number FROM items WHERE lower(chat_id)=lower(?) AND status IN ('planned','working','waiting','needs_you') LIMIT 1", (sid,)).fetchone()
        return row[0] if row is not None else None
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _planner_dispatch_item_gate(cmd: str, payload: dict) -> tuple[str, dict] | None:
    try:
        if not _planner_identity(payload) or _owner_override(cmd):
            return None
        monitored = []
        for group, sub, args in _orca_invocations(cmd):
            if group != "orchestration":
                continue
            if sub == "worker-start":
                monitored.append(("worker-start", args, ""))
            elif sub == "send" and any(v.strip().lower() == "handoff" for v in _flags(args, "--type")):
                matched = [v.strip() for v in _flags(args, "--to") if v.strip() and not v.startswith("-") and v.strip().lower() in _PLANNER_DISPATCH_TARGETS]
                if matched:
                    monitored.append(("handoff", args, ",".join(matched)))
        if not monitored:
            return None
        mode = str(os.environ.get("ORCA_PLANNER_ITEM_GATE_MODE") or "").strip().upper()
        if mode not in ("SHADOW", "ENFORCE"):
            try:
                mode = str(_gate_mode("planner_dispatch_item_gate", "SHADOW") or "").strip().upper()
            except Exception:
                mode = "SHADOW"
            if mode not in ("SHADOW", "ENFORCE"):
                mode = "SHADOW"
        sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or payload.get("session_id") or "").strip()
        db = os.path.expanduser(os.environ.get("ORCA_BOT_ITEMS_DB") or "~/.orca/bot-items.sqlite")
        log_path = os.path.expanduser(os.environ.get("ORCA_PLANNER_ITEM_SHADOW_LOG") or "~/.orca/state/planner_dispatch_item_shadow.jsonl")
        def log(rec):
            try:
                os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except Exception as exc:
                print(f"[planner_dispatch_item_gate] shadow log write failed: {exc}", file=sys.stderr)
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z"); ts = ts[:-2] + ":" + ts[-2:]
        hits = []
        for kind, args, target in monitored:
            if _has_flag(args, "--help") or _has_flag(args, "-h") or any(v.strip() and not v.startswith("-") for v in _flags(args, "--item")) or str(os.environ.get("ORCA_AUTOMATION_ID") or "").strip() or str(os.environ.get("ORCA_CRON_MODE") or "").strip() == "1" or any((v.strip().lower().startswith("cron-") or v.strip().lower() == "orca:background-tasks") for v in _flags(args, "--from")):
                continue
            if kind == "worker-start" and not target:
                agents = [v.strip() for v in _flags(args, "--agent") if v.strip() and not v.startswith("-")]
                target = agents[0] if agents else "worker"
            detail = f"{kind} target={target} sid={sid or '<missing>'} db={db}"
            err = ""; active = None
            if not sid:
                err = "missing_session_id: ORCA_AGENT_SESSION_ID and payload.session_id are empty"
            else:
                try:
                    active = _planner_active_item(sid, db)
                except Exception as exc:
                    err = f"{type(exc).__name__}: {exc}"
            if err:
                log({"ts": ts, "session_id": sid, "bot": "Planner", "cmd_kind": kind, "target": target, "mode": mode, "would_block": False, "detail": detail, "shadow_error": err})
                _tel("shadow_error", 0, 0, rule="planner_dispatch_item_gate", mode=mode, decision="allow", would_block=False, session_id=sid, shadow_error=err[:200], detail=detail[:160])
                print(f"[planner_dispatch_item_gate] shadow_error ({mode}): {err}", file=sys.stderr)
                continue
            if active is not None:
                continue
            hit_detail = detail + " active_item=none"
            log({"ts": ts, "session_id": sid, "bot": "Planner", "cmd_kind": kind, "target": target, "mode": mode, "would_block": True, "detail": hit_detail, "shadow_error": ""})
            hits.append((hit_detail, kind, target))
        if not hits:
            return None
        if mode == "ENFORCE":
            return _PLANNER_ITEM_DENY, {"rule": "planner_dispatch_item_gate", "mode": "ENFORCE", "decision": "deny", "session_id": sid, "detail": hits[0][0][:160]}
        for hit_detail, kind, target in hits:
            _tel("shadow_hit", 0, 0, rule="planner_dispatch_item_gate", mode="SHADOW", decision="allow", would_block=True, session_id=sid, cmd_kind=kind, target=target, detail=hit_detail[:160])
        return None
    except Exception as exc:
        try:
            sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or (payload.get("session_id") if isinstance(payload, dict) else "") or "").strip()
            log_path = os.path.expanduser(os.environ.get("ORCA_PLANNER_ITEM_SHADOW_LOG") or "~/.orca/state/planner_dispatch_item_shadow.jsonl")
            ts = time.strftime("%Y-%m-%dT%H:%M:%S%z"); ts = ts[:-2] + ":" + ts[-2:]
            os.makedirs(os.path.dirname(log_path) or ".", exist_ok=True)
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": ts, "session_id": sid, "bot": "Planner", "cmd_kind": "unknown", "target": "", "mode": "SHADOW", "would_block": False, "detail": "planner_dispatch_item_gate unexpected exception", "shadow_error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False) + "\n")
            print(f"[planner_dispatch_item_gate] shadow_error: {type(exc).__name__}: {exc}", file=sys.stderr)
        except Exception:
            pass
        return None

_BROADCAST_ITEM_HOST_DENY = "禁止在播报/自动化宿主对话挂 Item：请先用 --chat new 开独立项目子对话，或显式 --chat <项目子对话ID> / --for bot:<目标>（broadcast_item_host_gate；Owner 授权可用 ORCA_OWNER_OVERRIDE=1）"
def _read_optional_json(path: str) -> dict:
    if not os.path.exists(path): return {}
    with open(path, encoding="utf-8") as f: data = json.load(f)
    return data if isinstance(data, dict) else {}

def _no_item_host_reason(chat_id: str) -> str:
    root = os.path.expanduser(os.environ.get("ORCA_ROOT") or "~/.orca")
    cid = str(chat_id or "").strip().lower()
    state = _read_optional_json(os.path.join(root, "bots", "bot", "patrol", "hourly_broadcast_state.json"))
    if str(state.get("chatId") or "").strip().lower() == cid: return "hourly_broadcast_state"
    extra = _read_optional_json(os.path.join(root, "state", "no_item_chat_ids.json"))
    raw_ids = extra.get("chatIds")
    ids = list(raw_ids) + [k for k in extra if k != "chatIds"] if isinstance(raw_ids, (list, dict)) else list(extra)
    if any(str(x or "").strip().lower() == cid for x in ids): return "no_item_chat_ids"
    db = os.path.expanduser(os.environ.get("ORCA_AGENT_SESSION_DB") or os.path.join(root, "agent-session-domain.db"))
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    try: row = con.execute("SELECT record_json FROM agent_session_records WHERE session_id = ?", (cid,)).fetchone()
    finally: con.close()
    rec = json.loads(row[0] or "{}") if row else {}
    if isinstance(rec, dict) and str(rec.get("conversationName") or "").startswith("[chat:broadcast]"): return "broadcast_conversation_prefix"
    orca_bin = os.environ.get("ORCA_CLI_COMMAND") or os.path.join(root, "cli", "bin", "orca")
    proc = subprocess.run([orca_bin if os.path.exists(orca_bin) else "orca", "worktree", "ps", "--json", "--limit", "100000"], capture_output=True, text=True, timeout=5)
    result = (json.loads(proc.stdout) if proc.returncode == 0 else {}).get("result") or {}
    if not isinstance(result, dict) or not isinstance(result.get("worktrees"), list): raise RuntimeError("worktree ps unavailable")
    for wt in result["worktrees"]:
        for ag in (wt.get("agents") or []) if isinstance(wt, dict) else []:
            if isinstance(ag, dict) and str(ag.get("orcaSessionId") or "").strip().lower() == cid and isinstance(ag.get("botLatestRequest"), dict) and ag["botLatestRequest"].get("from") == "automation": return "automation_session"
    return ""

def _broadcast_item_host_gate(cmd: str, payload: dict) -> tuple[str, dict] | None:
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or (payload.get("session_id") if isinstance(payload, dict) else "") or "").strip()
    try:
        if _owner_override(cmd): return None
        targets = []
        for group, sub, args in _orca_invocations(cmd):
            if group != "bot" or sub != "item" or not args or args[0] != "add": continue
            if _has_flag(args, "--help") or _has_flag(args, "-h") or _has_flag(args, "--for"): continue
            chats = [v.strip() for v in _opt_values(args, "--chat") if v.strip()]
            target = chats[-1] if chats else sid
            for _ in range(2):
                for pfx in ("chat:", "orca_session_id:"):
                    if target.lower().startswith(pfx): target = target[len(pfx):].strip()
            if target and target.lower() != "new": targets.append(target)
        if not targets: return None
        mode = _gate_mode("broadcast_item_host_gate", "SHADOW")
        hits = []
        for target in targets:
            try: reason = _no_item_host_reason(target)
            except Exception as exc:
                _tel("shadow_error", 0, 0, rule="broadcast_item_host_gate", mode=mode, decision="allow", would_block=False, session_id=sid, chat_id=target, shadow_error=f"{type(exc).__name__}: {exc}"[:200], detail=f"chat_id={target} sid={sid or '<missing>'}"[:160]); continue
            if reason: hits.append((target, reason))
        if not hits: return None
        target, reason = hits[0]
        if mode == "ENFORCE":
            return _BROADCAST_ITEM_HOST_DENY, {"rule": "broadcast_item_host_gate", "mode": "ENFORCE", "decision": "deny", "session_id": sid, "chat_id": target, "reason": reason, "detail": f"chat_id={target} reason={reason} sid={sid or '<missing>'}"[:160]}
        for target, reason in hits:
            _tel("shadow_hit", 0, 0, rule="broadcast_item_host_gate", mode="SHADOW", decision="allow", would_block=True, session_id=sid, chat_id=target, reason=reason, detail=f"chat_id={target} reason={reason} sid={sid or '<missing>'}"[:160])
        return None
    except Exception as exc:
        _tel("shadow_error", 0, 0, rule="broadcast_item_host_gate", mode="SHADOW", decision="allow", would_block=False, session_id=sid, shadow_error=f"{type(exc).__name__}: {exc}"[:200], detail="broadcast_item_host_gate unexpected exception"); return None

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
_WORKTREE_PARENT_REPOS = {
    "torch": ("torch", "framework/torch-<task>"),
    "project-a": ("project-a", "project-a/project-a-<task>"),
    "shared-skills": ("shared-skills", "skills/shared-skills-<task>"),
    "orca_setups": ("orca_setups", "environment/orca_setups-<task>"),
}
_WORKTREE_REPO_IDS = {
    "f1f2fe90-17fd-410f-9c98-79ad478d5e6e": "torch",
    "5bc8feef-1900-4baa-98bc-7de33e822ef0": "project-a",
    "8debd0b3-d975-42cb-b2aa-0c47263c8148": "project-a",
    "63cf4f44-cc3a-408c-afce-45de74f19d33": "shared-skills",
    "311c2f58-4a5f-49db-ab75-e3ffcb0a66e5": "orca_setups",
}
_WORKTREE_REPO_NAMES = {
    "torch": "torch", "org-a/torch": "torch",
    "project-a": "project-a", "project-a-mr90-consolidated": "project-a", "org-a/project-a": "project-a",
    "shared-skills": "shared-skills", "serving-common-skills": "shared-skills",
    "skills": "shared-skills", "org-a/shared-skills": "shared-skills",
    "orca_setups": "orca_setups", "orca-setups": "orca_setups", "environment/orca_setups": "orca_setups",
}
_WORKTREE_REPO_PATHS = {
    "framework/torch": "torch",
    "project-a/project-a": "project-a",
    "project-a/project-a-mr90-consolidated": "project-a",
    "skills/shared-skills": "shared-skills",
    "environment/orca_setups": "orca_setups",
}


def _worktree_repo_key(selector: str) -> str | None:
    raw = str(selector or "").strip()
    if not raw:
        return None
    low = raw.lower()
    if low.startswith("id:"):
        return _WORKTREE_REPO_IDS.get(low[3:].strip())
    if low.startswith("name:"):
        return _WORKTREE_REPO_NAMES.get(low[5:].strip())
    if low in _WORKTREE_REPO_IDS:
        return _WORKTREE_REPO_IDS[low]
    if low in _WORKTREE_REPO_NAMES:
        return _WORKTREE_REPO_NAMES[low]
    path_value = None
    if low.startswith("path:"):
        path_value = os.path.normpath(os.path.expanduser(raw[5:].strip())).replace("\\", "/").lower()
    elif "/" in low or low.startswith(("~", ".")):
        path_value = os.path.normpath(os.path.expanduser(raw)).replace("\\", "/").lower()
    if path_value is not None:
        for rel, repo_key in _WORKTREE_REPO_PATHS.items():
            if path_value == rel.lower() or path_value.endswith("/" + rel.lower()):
                return repo_key
        return None
    return _WORKTREE_REPO_NAMES.get(low)


def _worktree_parent_dir_hit(seg: list[str]) -> str | None:
    worktrees = [str(v).strip().lower() for v in _flags(seg, "--worktree")]
    create_modes = [v for v in worktrees if v in ("new-child", "new-top-level")]
    if not create_modes:
        return None
    for sel in _flags(seg, "--repo"):
        key = _worktree_repo_key(sel)
        if key:
            parent = _WORKTREE_PARENT_REPOS[key][1]
            return f"new worktree under {parent} first, then --worktree path:<abs> (repo={sel})"
    return None


def _shadow_gates(cmd: str, payload: dict) -> tuple[str, dict] | None:
    if _owner_override(cmd): return None
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or payload.get("session_id") or "")
    try:
        _hsg_dir = os.path.dirname(os.path.abspath(__file__))
        if _hsg_dir not in sys.path: sys.path.insert(0, _hsg_dir)
        import home_shadow_gates as _hsg
        _hsg.observe(
            cmd, payload, sid,
            tel=_tel, owner_override=_owner_override,
            strip_heredocs=_strip_heredocs, exec_tokens=_exec_tokens,
            lex_segments=_lex_segments,
        )
    except Exception:
        pass
    hits: list[tuple[str, str]] = []
    if d := _check_pure_read(cmd): hits.append(("bash_pure_read_gate", d))
    if d := _check_py_json(cmd): hits.append(("bash_py_json_gate", d))
    for rule, detail in hits:
        mode = _gate_mode(rule)
        extra = {"rule": rule, "mode": mode, "would_block": True, "session_id": sid, "detail": detail[:160]}
        if mode == "ENFORCE": return _SHADOW_REASONS[rule], extra
        _tel("shadow_hit", 0, 0, **extra)
    return None

def _argus_invocation_args(seg: list[str]) -> tuple[list[str], bool] | None:
    i = 0
    while i < len(seg) and (_ASSIGN_RE.match(seg[i]) or seg[i] in _ARGUS_CMD_LEADS): i += 1
    if i >= len(seg) or os.path.basename(seg[i]) != "cli-tool": return None
    i += 1
    help_seen = False
    while i < len(seg):
        tok = seg[i]
        if tok == "review-bot": return seg[i + 1:], help_seen
        if tok == "--": return (seg[i + 2:], help_seen) if i + 1 < len(seg) and seg[i + 1] == "review-bot" else None
        if tok.startswith("-") and tok != "-":
            if "=" in tok: i += 1
            elif tok in ("-h", "--help"): help_seen = True; i += 1
            elif tok in _CLI_GLOBAL_VALUE_FLAGS: i += 2
            elif tok in _CLI_GLOBAL_BOOL_FLAGS or tok.startswith("--no-"): i += 1
            elif i + 1 < len(seg) and seg[i + 1] == "review-bot": i += 1
            else: i += 1 if i + 1 >= len(seg) or seg[i + 1].startswith("-") else 2
            continue
        return None
    return None

def _argus_shell_text(cmd: str) -> str:
    out, i, n, quote = [], 0, len(cmd), ""
    while i < n:
        c = cmd[i]
        if quote == "'":
            out.append(c)
            if c == "'": quote = ""
            i += 1; continue
        if c == "\\" and i + 1 < n:
            if cmd[i + 1] == "\n": i += 2; continue
            out.append(c); out.append(cmd[i + 1]); i += 2; continue
        if quote == '"':
            out.append(c)
            if c == '"': quote = ""
            i += 1; continue
        if c in "'\"":
            quote = c; out.append(c); i += 1; continue
        if c == "#" and (not out or out[-1] in " \t\r\n;&|()"):
            while i < n and cmd[i] != "\n": i += 1
            continue
        out.append(c); i += 1
    return "".join(out)

def _argus_write_hit(cmd: str) -> bool:
    try:
        lex = shlex.shlex(_argus_shell_text(cmd), posix=True, punctuation_chars="();<>|&\n"); lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""
        for seg in _segments(list(lex)):
            invocation = _argus_invocation_args(seg)
            if invocation is None: continue
            args, global_help = invocation
            if global_help: continue
            hit = help_seen = options_ended = False
            i = 0
            while i < len(args):
                tok = args[i]
                if tok in (">", ">>", "<", "<<", ">&", "<&", "&>", "&>>"): i += 2; continue
                if not options_ended and tok == "--": options_ended = True; i += 1; continue
                if not options_ended and tok.startswith("-") and tok != "-":
                    if "=" in tok: i += 1; continue
                    if tok in ("-h", "--help"): help_seen = True; i += 1; continue
                    if tok in _ARGUS_BOOL_FLAGS or tok.startswith("--no-"): i += 1; continue
                    i += 2 if i + 1 < len(args) else 1
                    continue
                word = tok.lower()
                if word in _ARGUS_WRITE_VERBS or word.split("-", 1)[0] in _ARGUS_WRITE_VERBS: hit = True
                i += 1
            if hit and not help_seen: return True
    except Exception:
        pass
    return False

_DAILY_REVIEW_DELIVERY_RE = re.compile(r"每日复盘|今日复盘|复盘正文|每日全天\s*Token|daily[-_ ]review", re.I)


def _daily_review_home_bypass(seg: list[str]) -> bool:
    tos = [v.strip().lower() for v in _flags(seg, "--to")]
    if not any(v in ("bot:utility", "bot:utility", "jiling") for v in tos):
        return False
    # Only Home delivery (no explicit chat/topic/item routing) is closed here.
    if any(_flags(seg, name) for name in ("--chat", "--item", "--on", "--on-client")):
        return False
    frm = [v.strip().lower() for v in _flags(seg, "--from")]; types = [v.strip().lower() for v in _flags(seg, "--type")]
    subs = _flags(seg, "--subject")
    # Preserve Item365 / external-cron legal notifications from the supported background sender.
    if any(v in ("orca:background-tasks", "orca:orca-bg-wake", "orca-bg-wake") for v in frm) and any(
        re.search(r"\[CI终态\]|canary", sub, re.I) for sub in subs
    ):
        return False
    text = "\n".join(subs + _flags(seg, "--body") + [_read_head(path, 4096) for path in _flags(seg, "--body-file")])
    if re.search(r"每日复盘已出|每日复盘已发布|复盘正文|<!--\s*GATE:BIND_START|##\s*一、整体成本|daily[-_ ]review\s+(?:body|report)", text, re.I): return True
    if "question" in types or ("handoff" in types and re.search(r"\[scope:(?:small|medium|large)\]", text, re.I)) or re.search(r"部署|交接|过审|询问|请核对|排期|上线|进度", text, re.I): return False
    return bool(_DAILY_REVIEW_DELIVERY_RE.search(text))


_ASSISTANT_PY_FLAGS = frozenset({"-u", "-B", "-I", "-O", "-s", "-S", "-E"})
_ASSISTANT_PY_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")
_ASSISTANT_VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


def _assistant_expand(tok: str, env: dict[str, str]) -> str:
    if "$" not in tok:
        return tok
    return _ASSISTANT_VAR_RE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), tok)


def _assistant_update_env(seg: list[str], env: dict[str, str]) -> None:
    i = 1 if seg and os.path.basename(seg[0]) == "export" else 0
    for tok in seg[i:]:
        if not _ASSIGN_RE.match(tok):
            break
        name, val = tok.split("=", 1)
        env[name] = _assistant_expand(val, env)


def _assistant_skip_command(ex: list[str]) -> list[str] | None:
    i = 0
    while i < len(ex) and ex[i].startswith("-") and ex[i] != "-":
        flag = ex[i]; i += 1
        if flag == "--":
            return ex[i:]
        if flag in ("-v", "-V") or (not flag.startswith("--") and ("v" in flag[1:] or "V" in flag[1:])):
            return None
    if i < len(ex) and ex[i] == "--":
        i += 1
    return ex[i:]


def _assistant_skip_exec(ex: list[str]) -> list[str]:
    i = 0
    while i < len(ex) and ex[i].startswith("-") and ex[i] != "-":
        if ex[i] == "--":
            i += 1; break
        i += 2 if ex[i] == "-a" and i + 1 < len(ex) else 1
    return ex[i:]


def _assistant_command_head(seg: list[str], env: dict[str, str]) -> list[str]:
    toks = [_assistant_expand(t, env) for t in seg]
    ex = _exec_tokens(toks)
    prefix = toks[: len(toks) - len(ex)]
    wrapper = next((p for p in reversed(prefix) if p in ("command", "exec")), None)
    if wrapper == "command":
        ex = _assistant_skip_command(ex)
        if ex is None:
            return []
    elif wrapper == "exec":
        ex = _assistant_skip_exec(ex)
    while ex:
        base = os.path.basename(ex[0])
        if base == "env":
            i = 1
            while i < len(ex):
                t = ex[i]
                if t == "--":
                    i += 1; break
                if _ASSIGN_RE.match(t):
                    i += 1; continue
                if t.startswith("-"):
                    if t in ("-u", "--unset", "-C", "--chdir") and i + 1 < len(ex):
                        i += 2
                    else:
                        i += 1
                    continue
                break
            ex = ex[i:]
        elif base == "command":
            ex = _assistant_skip_command(ex[1:])
            if ex is None:
                return []
        elif base == "exec":
            ex = _assistant_skip_exec(ex[1:])
        elif base == "nohup":
            i = 1
            while i < len(ex) and ex[i].startswith("-"):
                if ex[i] == "--":
                    i += 1; break
                i += 1
            ex = ex[i:]
        elif base == "timeout":
            i = 1
            while i < len(ex) and ex[i].startswith("-"):
                if ex[i] == "--":
                    i += 1; break
                if ex[i] in ("-s", "--signal", "-k", "--kill-after") and i + 1 < len(ex):
                    i += 2
                else:
                    i += 1
            ex = ex[i + 1:] if i < len(ex) else []
        else:
            return ex
    return []


def _assistant_chat_query(argv: list[str]) -> bool:
    base = os.path.basename(argv[0])
    if base == "chat.py":
        rest = argv[1:]
    elif _ASSISTANT_PY_RE.match(base):
        i = 1
        while i < len(argv):
            tok = argv[i]
            if tok in _ASSISTANT_PY_FLAGS:
                i += 1
            elif tok == "-W":
                i += 2
            elif tok.startswith("-W") and len(tok) > 2:
                i += 1
            else:
                break
        if i >= len(argv) or os.path.basename(argv[i]) != "chat.py":
            return False
        rest = argv[i + 1:]
    else:
        return False
    if not rest or rest[0] != "query":
        return False
    for tok in rest[1:]:
        if tok == "--":
            break
        if tok == "--allow-assistant":
            return False
    return True


def _assistant_scan_segments(segs: list[list[str]], depth: int = 0) -> bool:
    env: dict[str, str] = {}
    for seg in segs:
        _assistant_update_env(seg, env)
        argv = _assistant_command_head(seg, env)
        if not argv:
            continue
        if os.path.basename(argv[0]) == "assistant" or _assistant_chat_query(argv):
            return True
    if depth == 0:
        for nested in _iter_bash_commands(segs):
            nsegs = _lex_segments(_strip_heredocs(nested))
            if nsegs and _assistant_scan_segments(nsegs, 1):
                return True
    return False


def _assistant_hard_gate(cmd: str) -> str | None:
    if "assistant" not in cmd and "chat.py" not in cmd:
        return None
    segs = _lex_segments(_strip_heredocs(cmd))
    if segs and _assistant_scan_segments(segs):
        return _DENY_ASSISTANT
    return None


_DENY_DEVBOX = "禁止直连 DevBox <devbox-ip> 执行 git clone/worktree/本地分支或在 Workspace 新建目录；请统一走唯一入口 shared-rules/devbox_smoke.py（固定单槽 flock+自动复原）；Owner 明确授权可用 ORCA_OWNER_OVERRIDE=1！"; _DEVBOX_WS = re.compile(r"^(?:~|\$HOME|\$\{HOME\}|/data00/home/[^/]+)/Workspace(?:/|$)")
def _devbox_git_bad(ex, j=1):
    while j < len(ex) and ex[j].startswith("-"): j += 1 + (ex[j] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace"))
    sub, ga = (ex[j], ex[j + 1:]) if j < len(ex) else ("", [])
    return sub == "clone" or (sub == "worktree" and "add" in ga) or (sub == "checkout" and any(a in ("-b", "-B") or (a.startswith("-") and not a.startswith("--") and set(a[1:]) & set("bB")) for a in ga)) or (sub == "switch" and any(a in ("-c", "-C", "--create") or (a.startswith("-") and not a.startswith("--") and set(a[1:]) & set("cC")) for a in ga))
def _devbox_scan(text, depth=0, ws=False):
    if depth > 2: return False
    for seg in _lex_segments(text) or []:
        if not (ex := _exec_tokens(seg)): continue
        p, args = os.path.basename(ex[0]), ex[1:]
        if p == "cd": ws = bool(args and _DEVBOX_WS.match(args[-1]))
        if (p == "git" and _devbox_git_bad(ex)) or (p == "mkdir" and any(_DEVBOX_WS.match(a) or (ws and not a.startswith(("-", "/", "~", "$HOME", "${HOME}"))) for a in args)): return True
        if p in ("bash", "sh", "zsh", "dash") and any(_devbox_scan(args[k + 1], depth + 1, ws) for k, a in enumerate(args[:-1]) if a.startswith("-") and not a.startswith("--") and "c" in a[1:]): return True
    return False
def _devbox_ssh_remote(ex, i=1):
    while i < len(ex) and ex[i].startswith("-") and ex[i] != "-": i += 2 if len(ex[i]) == 2 and ex[i][1] in "BbcDEeFIiJLlmOopQRSWw" else 1
    return " ".join(ex[i + 1:]) if i + 1 < len(ex) and any(h in ex[i] for h in ("<devbox-ip>", "<devbox-host>")) else None
def _devbox_hard_gate(cmd):
    if "<devbox-ip>" not in cmd and "<devbox-host>" not in cmd: return None
    for seg in _lex_segments(cmd) or []:
        ex = _exec_tokens(seg); r = _devbox_ssh_remote(ex) if ex and os.path.basename(ex[0]) == "ssh" else None
        if r and _devbox_scan(r): return _DENY_DEVBOX
    return None


def _hard_gate(cmd: str) -> str | None:
    if _owner_override(cmd): return None
    if reason := _assistant_hard_gate(cmd): return reason
    if "cli-tool" in cmd and _argus_write_hit(cmd): return _DENY_ARGUS
    if reason := _devbox_hard_gate(cmd): return reason
    if "orchestration" not in cmd or "send" not in cmd: return None
    lex = shlex.shlex(cmd, posix=True, punctuation_chars="();<>|&\n"); lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""; toks = list(lex)
    for seg in _invocations(toks, "send"):
        if _daily_review_home_bypass(seg):
            return _DENY_F
        tos = [v.strip().lower() for v in _flags(seg, "--to")]
        if any(v in ("bot:lead", "bot:utility", "bot:utility") for v in tos) and any(v.strip().lower() == "handoff" for v in _flags(seg, "--type")):
            subs = _flags(seg, "--subject")
            text = "\n".join(subs + _flags(seg, "--body") + [_read_head(p, 4096) for p in _flags(seg, "--body-file")])
            if any(_REVIEW_HAND.search(s) for s in subs): return _DENY_A
            if not _SCOPE_EXEMPT.search(text): return _DENY_B
        if did := next((v.strip().split(":", 1)[1] for v in _flags(seg, "--to") if v.strip().startswith("dispatch:")), None):
            reason = _review_dispatch_gate(did)
            if reason: return reason
    return None


def _work_ledger_db_path() -> str:
    env = (os.environ.get("ORCA_WORK_LEDGER_DB") or "").strip()
    if env: return os.path.expanduser(env)
    root = (os.environ.get("ORCA_ROOT") or "").strip()
    if not root:
        try:
            with open(os.path.expanduser("~/.orca/local-profile.json"), encoding="utf-8") as fh:
                prof = json.load(fh)
            root = str(prof.get("orca_root") or "").strip() if isinstance(prof, dict) else ""
        except Exception:
            root = ""
    root = os.path.expanduser(root or "~/.orca")
    return os.path.join(root, "state", "work_ledger.sqlite")


def _review_dispatch_gate(did: str) -> str | None:
    """A4 dispatch gate backed only by work_ledger.sqlite (fail-open)."""
    try:
        db = _work_ledger_db_path()
        if not os.path.isfile(db): return None
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.1)
        con.row_factory = sqlite3.Row
        try:
            row = con.execute(
                "SELECT action, review_level, round_no, verdict, p0, p1, p2_count, blocking "
                "FROM worker_runs WHERE dispatch_id = ?", (str(did),)
            ).fetchone()
        finally:
            con.close()
        if row is None: return None
        if str(row["action"] or "").upper() != "A4":
            return None
        if int(row["round_no"] or 0) >= 3: return _DENY_D
        if str(row["verdict"] or "") == "ok" and row["p0"] == 0 and row["p1"] == 0 and not row["blocking"]:
            return _DENY_D
    except Exception:
        return None
    return None


_CLI_HELP_TOOLS = {"cli-tool", "orca", "admin-cli", "perf_platform-cli", "tool-a"}
_CLI_HELP_SUB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
_HELP_FILTERS = {"cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "sed", "cut", "sort", "uniq", "wc", "tr", "nl", "column", "jq", "awk"}
def _help_filter_ok(seg: list[str]) -> bool:
    if not seg: return False
    b, a = os.path.basename(seg[0]), seg[1:]
    if b not in _HELP_FILTERS: return False
    if b == "sed" and any(x == "--in-place" or x.startswith("--in-place=") or (x.startswith("-") and not x.startswith("--") and "i" in x[1:]) for x in a): return False
    if b == "sort" and any(x in ("-o", "--output", "--compress-program") or x.startswith(("--output=", "--compress-program=")) for x in a): return False
    if b == "rg" and any(x == "--pre" or x.startswith("--pre=") for x in a): return False
    if b == "uniq" and len([x for x in a if not x.startswith("-")]) > 1: return False
    if b == "awk" and any("system" in x or ">" in x or "|" in x for x in a): return False
    return True
def _cli_help_pipelines(tokens: list[str]) -> list[list[list[str]]] | None:
    pipelines, stages, stage = [], [], []
    for t in tokens:
        if t == "|":
            if not stage: return None
            stages.append(stage); stage = []
        elif t and set(t) <= _SEP_CHARS:
            if stage: stages.append(stage); stage = []
            if stages: pipelines.append(stages); stages = []
        else:
            stage.append(t)
    if stage: stages.append(stage)
    if stages: pipelines.append(stages)
    return pipelines

def _cli_help_gate(cmd: str) -> str | None:
    try:
        norm = _argus_shell_text(_strip_heredocs(cmd.strip()))
        cdir = os.path.abspath(os.path.expanduser(os.environ.get("CLI_HELP_CACHE_DIR") or "~/.orca/state/cli-help-cache"))
        all_hits: list[tuple[str, tuple[str, ...], bool, str]] = []
        seen: set[tuple[str, tuple[str, ...]]] = set()
        cleaned = _preclean_cmd(norm)
        if not cleaned:
            return None
        lex = shlex.shlex(cleaned, posix=True, punctuation_chars=";&|\n()")
        lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""
        pipelines = _cli_help_pipelines(list(lex))
        if not pipelines:
            return None
        for pl in pipelines:
            if not pl or not pl[0]:
                continue
            first = _exec_tokens(pl[0])
            if not first:
                continue
            raw_tool = first[0]
            tool = "orca" if raw_tool == "${ORCA_CLI_COMMAND:-orca}" else os.path.basename(raw_tool)
            if tool not in _CLI_HELP_TOOLS or "--help" not in first:
                continue
            rest = first[1:]
            core = [(i, t) for i, t in enumerate(rest) if t not in ("--help", "--json")]
            sub = tuple(t for _, t in core)
            if not core or not all(_CLI_HELP_SUB_RE.match(t) for t in sub) or rest.index("--help") <= core[-1][0]:
                continue
            if not all(_help_filter_ok(st) for st in pl[1:]):
                continue
            path = os.path.join(cdir, f"{tool}__{'_'.join(sub)}.txt")
            cached = os.path.isfile(path) and os.path.getsize(path) > 0
            key = (tool, sub)
            if key not in seen:
                seen.add(key)
                all_hits.append((tool, sub, cached, path))
        if not all_hits:
            return None
        target_names = [f"{tool} {' '.join(sub)}" for tool, sub, _, _ in all_hits]
        if _owner_override(norm):
            _tel("cli_help_cache_gate", 0, 0, rule="cli_help_cache_gate", decision="allow", reason="owner_override", targets=target_names)
            return None
        cached_hits = [(tool, sub, path) for tool, sub, cached, path in all_hits if cached]
        if not cached_hits:
            _tel("cli_help_cache_gate", 0, 0, rule="cli_help_cache_gate", decision="allow", reason="uncached", targets=target_names)
            return None
        cached_names = [f"{tool} {' '.join(sub)}" for tool, sub, _ in cached_hits]
        reason = "\n".join(
            f"[cli-help-cache] 命中已缓存帮助（{tool} {' '.join(sub)} --help）：请用 Read(file_path={path}) 读取该缓存，勿重跑 --help。"
            for tool, sub, path in cached_hits
        )
        _tel("deny", 0, 2, rule="cli_help_cache_gate", decision="deny", targets=cached_names)
        return reason
    except Exception:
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
            if hit := _policy_gates(cmd, payload):
                tel_done = True
                return _deny(hit[0], hit[1])
            if hit := _planner_dispatch_item_gate(cmd, payload):
                tel_done = True
                return _deny(hit[0], hit[1])
            if hit := _broadcast_item_host_gate(cmd, payload):
                tel_done = True
                return _deny(hit[0], hit[1])
            if reason := _hard_gate(cmd):
                tel_done = True
                extra = {"rule": "assistant_hard_gate", "mode": "ENFORCE"} if reason == _DENY_ASSISTANT else None
                return _deny(reason, extra)
            if hit := _shadow_gates(cmd, payload):
                tel_done = True
                return _deny(hit[0], hit[1])
            if reason := _cli_help_gate(cmd):
                tel_done = True
                return _deny(reason, tel=False)
        pat = _perf_bash_pattern(cmd) if isinstance(cmd, str) else None
        mode = _perf_bash_mode(cmd) if pat else "OFF"
        sid = ""
        if pat and mode != "OFF":
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__))); import post_compact_pointer as pcp
            if pat == "unread_perf_jump" and pcp._read_skills(str(payload.get("transcript_path") or ""), _PERF_SKILLS, any_one=True): pat = None
            if pat:
                sid = _payload_session_id(payload)
        if pat and mode == "ENFORCE":
            tel_done = True
            return _deny((_POLL_HINT if pat == "manual_poll" else _PERF_HINT).format(root=pcp.SKILL_ROOT), {"rule": "perf_skill_bash_gate", "pattern": pat, "mode": "enforce", "session_id": sid})
        hint = (_POLL_HINT if pat == "manual_poll" else _PERF_HINT).format(root=pcp.SKILL_ROOT) if pat and mode != "OFF" else None
        if hint: _tel("skill_route_bash_shadow", pattern=pat, mode="shadow", session_id=sid)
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
