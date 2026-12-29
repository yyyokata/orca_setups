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
_A12_RE = re.compile(r"\baction:(?:a0[+/])?a[12](?:[+/]a[12])?\b", re.I); _A34_RE = re.compile(r"action:a[34]\b", re.I); DEFAULT_A12_MODE = "enforce"

def _deny(reason: str, logged: bool = False) -> int:
    if not logged: _tel("deny")
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}, ensure_ascii=False))
    return 0

def _load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f: data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError): return {}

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

def _hard_gate(cmd: str) -> str | None:
    if os.environ.get("ORCA_OWNER_OVERRIDE") == "1" or _OWNER.search(cmd) or "orchestration" not in cmd: return None
    lex = shlex.shlex(cmd, posix=True, punctuation_chars="();<>|&\n"); lex.whitespace = " \t\r"; lex.whitespace_split = True; lex.commenters = ""; toks = list(lex)
    nlex = shlex.shlex(re.sub(r"\\\r?\n", " ", cmd), posix=True, punctuation_chars="();<>|&\n"); nlex.whitespace = " \t\r"; nlex.whitespace_split = True; nlex.commenters = ""; ntoks = list(nlex)
    for seg in _invocations(toks, "worker-start"):
        if "--help" in seg or "-h" in seg: continue
        text = _head(seg)
        if _G2_EXEMPT.search(text): continue
        if _G2_REVIEW.search(text): return _DENY_C
    for seg in _invocations(ntoks, "worker-start"):
        if "--help" in seg or "-h" in seg or "--terminal" in seg: continue
        text = _head(seg)
        if _A12_RE.search(text) and not _A34_RE.search(text):
            if not ("--retry-of" in seg and not _flags(seg, "--model") and not _flags(seg, "--effort")):
                if _flags(seg, "--model") != ["provider-primary/fast-model[1m]"] or [e.lower() for e in _flags(seg, "--effort")] != ["max"]:
                    m = os.environ.get("ORCA_A1A2_GUARD_MODE", DEFAULT_A12_MODE).strip().lower(); mode = m if m in ("shadow", "enforce") else DEFAULT_A12_MODE
                    if mode == "shadow":
                        _tel("shadow_hit", rule="a1_a2_model_route", mode="shadow")
                    else:
                        _tel("deny", rule="a1_a2_model_route", mode="enforce"); return _DENY_E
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
        if isinstance(cmd, str) and (reason := _hard_gate(cmd)):
            tel_done = True
            return _deny(reason, reason == _DENY_E)
        if tool_input.get("run_in_background") or not isinstance(cmd, str) or not should_wrap(cmd):
            print("{}")
            return 0
        updated = dict(tool_input)
        updated["command"] = build_wrapped_command(cmd)
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": updated,
            }
        }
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
