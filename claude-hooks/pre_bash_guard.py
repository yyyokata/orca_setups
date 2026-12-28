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

def _tel(action, saved=0, code=0):
    try:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z"); p = os.environ.get("OPS_TELEMETRY_PATH") or os.path.expanduser("~/.orca/state/ops_telemetry.jsonl"); os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps({"ts": ts[:-2] + ":" + ts[-2:], "component": "pre_bash_guard", "action": action, "bytes_saved": int(saved), "exit": int(code)}, ensure_ascii=False) + "\n")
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


def main() -> int:
    wrapped = False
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
        if not isinstance(tool_input, dict) or tool_input.get("run_in_background"):
            print("{}")
            return 0
        cmd = tool_input.get("command")
        if not isinstance(cmd, str) or not should_wrap(cmd):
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
        wrapped = True
        return 0
    except Exception:
        print("{}")
        return 0
    finally:
        if not wrapped:
            _tel("pass")


if __name__ == "__main__":
    sys.exit(main())
