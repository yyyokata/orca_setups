#!/usr/bin/env python3
"""PreToolUse(Bash) hook: spool high-noise single commands to /tmp/claude-out and return tail 80 lines.

Design constraints:
- Pure Python stdlib, latency < 30ms.
- Fail-open: any parse/runtime error returns `{}` with exit 0.
- Preserves exact non-zero exit code of the wrapped command via `(exit "$_rc")`.
- Only rewrites explicit high-noise single commands without pipes, redirects,
  chaining, subshells, or already-bounded flags.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import sys
import time

TAIL_LINES = 80
OUT_DIR = "/tmp/claude-out"

# Shell constructs that disqualify a command from safe single-command wrapping.
UNSAFE_TOKENS = (
    "\n",
    "\r",
    ">",
    "2>&1",
    "|",
    "<<",
    "&&",
    "||",
    ";",
    "&",
    "`",
    "$(",
)

# Flags indicating output is already bounded or non-verbose metadata.
COMPACT_FLAGS = {
    "--stat",
    "--numstat",
    "--shortstat",
    "--name-only",
    "--name-status",
    "--oneline",
    "--help",
    "-h",
    "--version",
    "-V",
}

GIT_LOG_BOUND_RE = re.compile(r"^-(?:n\d*|\d+)$")
MAKE_COMPACT_FLAGS = {"-n", "--dry-run", "-q", "--question", "-t", "--touch"}


def is_python_module_runner(rest: list[str]) -> bool:
    """Match `python [-W error] [-X ...] -m pytest|unittest` with leading flags."""
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "-m":
            return i + 1 < len(rest) and rest[i + 1] in {"pytest", "unittest"}
        if tok in {"-W", "-X", "-Q"}:
            i += 2
            continue
        if tok.startswith(("-W", "-X", "-Q")) and len(tok) > 2:
            i += 1
            continue
        if tok == "-c":
            return False
        if tok.startswith("-"):
            i += 1
            continue
        return False
    return False


def is_python_pip_install(rest: list[str]) -> bool:
    """Match `python -m pip install ...` with leading flags."""
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "-m":
            return i + 2 < len(rest) and rest[i + 1] == "pip" and rest[i + 2] == "install"
        if tok in {"-W", "-X", "-Q"}:
            i += 2
            continue
        if tok.startswith(("-W", "-X", "-Q")) and len(tok) > 2:
            i += 1
            continue
        if tok == "-c":
            return False
        if tok.startswith("-"):
            i += 1
            continue
        return False
    return False


def is_high_noise_command(cmd: str) -> bool:
    stripped = cmd.strip()
    if not stripped:
        return False
    if OUT_DIR in stripped or "[pre_bash_guard]" in stripped:
        return False
    for tok in UNSAFE_TOKENS:
        if tok in stripped:
            return False

    try:
        argv = shlex.split(stripped, posix=True)
    except ValueError:
        return False
    if not argv:
        return False

    # Skip leading env assignments like FOO=1
    idx = 0
    while idx < len(argv) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", argv[idx]):
        idx += 1
    if idx >= len(argv):
        return False

    args = argv[idx:]
    exe = os.path.basename(args[0])
    rest = args[1:]

    if any(tok in COMPACT_FLAGS for tok in rest):
        return False

    # Direct high-noise test/build runners
    if exe in {"pytest", "py.test", "ninja", "ctest"}:
        return True

    # python -m pytest / unittest (also with leading flags such as -W error)
    if exe in {"python", "python3"} or exe.startswith("python3."):
        if is_python_module_runner(rest):
            return True
        if is_python_pip_install(rest) and "--dry-run" not in rest:
            return True
        return False

    # pip / pip3 install (long dependency-resolution / build output)
    if exe in {"pip", "pip3"} or exe.startswith("pip3."):
        if rest and rest[0] == "install" and "--dry-run" not in rest:
            return True
        return False

    # make / make test / make build (skip dry-run or compact query flags)
    if exe in {"make", "gmake"}:
        if any(tok in MAKE_COMPACT_FLAGS for tok in rest):
            return False
        return True

    # cmake --build ...
    if exe == "cmake":
        return "--build" in rest

    # cargo test / build / check / clippy
    if exe == "cargo":
        return bool(rest) and rest[0] in {"test", "build", "check", "clippy"}

    # go test / build / vet
    if exe == "go":
        return bool(rest) and rest[0] in {"test", "build", "vet"}

    # npm / pnpm / yarn test (or run test/build / install / ci)
    if exe in {"npm", "pnpm", "yarn"}:
        if not rest:
            return False
        if rest[0] == "test":
            return True
        if rest[0] in {"install", "ci"} and "--dry-run" not in rest:
            return True
        if rest[0] == "run" and len(rest) >= 2 and rest[1] in {"test", "build"}:
            return True
        return False

    # git diff / git log (when not already bounded)
    if exe == "git":
        if not rest:
            return False
        sub = rest[0]
        sub_args = rest[1:]
        if sub == "diff":
            return True
        if sub == "log":
            for tok in sub_args:
                if (
                    tok == "-n"
                    or tok.startswith("--max-count")
                    or GIT_LOG_BOUND_RE.match(tok)
                ):
                    return False
            return True

    return False


def build_wrapped_command(original_cmd: str) -> str:
    ts = time.strftime("%Y%m%d-%H%M%S")
    rand = secrets.token_hex(3)
    log_path = f"{OUT_DIR}/{ts}-{rand}.log"
    # Preserve exact exit code via `_rc=$?` and `(exit "$_rc")` (subshell exit
    # sets `$?` without terminating a persistent shell).
    return (
        f"mkdir -p {OUT_DIR} && _log={shlex.quote(log_path)} && "
        f"{{ {original_cmd.strip()}; }} >\"$_log\" 2>&1; "
        f"_rc=$?; "
        f"_lines=$(wc -l < \"$_log\" 2>/dev/null | tr -d ' '); "
        f"[ -n \"$_lines\" ] || _lines=0; "
        f"printf '[pre_bash_guard] exit=%d lines=%s log=%s\\n' \"$_rc\" \"$_lines\" \"$_log\"; "
        f"if [ \"$_lines\" -gt {TAIL_LINES} ] 2>/dev/null; then "
        f"printf '... (%d earlier lines saved to %s, showing tail {TAIL_LINES}) ...\\n' \"$((_lines - {TAIL_LINES}))\" \"$_log\"; "
        f"fi; "
        f"tail -n {TAIL_LINES} \"$_log\"; "
        f"(exit \"$_rc\")"
    )


def main() -> int:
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

        if tool_input.get("run_in_background"):
            print("{}")
            return 0

        cmd = tool_input.get("command")
        if not isinstance(cmd, str) or not is_high_noise_command(cmd):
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
        return 0
    except Exception:
        print("{}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
