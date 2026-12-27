#!/usr/bin/env python3
"""PreToolUse(Bash) hook: spool high-noise commands to /tmp/claude-out and bound output.

Design constraints:
- Pure Python stdlib, target full-process latency < 30ms.
- Fail-open: any parse/runtime error returns `{}` with exit 0.
- Preserves exact non-zero exit code via `(exit "$_rc")` and merges stderr.
- Small outputs (<=16KB) are returned in full; larger outputs are capped by a
  line/byte preview budget with total bytes/lines/log path/exit metadata.
- Single high-noise commands are rewritten only after a quote-aware safety
  scan; a trailing unquoted `2>&1` is stripped because the wrapper already
  merges stderr into the log.
- Compound commands are allowed when the chain containing a high-risk command
  is bounded by a downstream filter or a stdout redirect to a file. A bare
  unbounded `orca worktree ps` in a compound command is denied with a static
  rewrite hint.
- Shell metacharacters are never interpolated into wrapper or deny strings.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import sys
import time

SMALL_OUTPUT_BYTES = 16384
PREVIEW_LINES = 80
PREVIEW_BYTES = 12 * 1024
OUT_DIR = "/tmp/claude-out"

HELP_FLAGS = {"--help", "-h", "--version", "-V"}
ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
GIT_LOG_BOUND_RE = re.compile(r"^-(?:n\d*|\d+)$")
GIT_VALUE_OPTS = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--super-prefix",
    "--config-env",
}
GIT_DIFF_COMPACT = {
    "--stat",
    "--numstat",
    "--shortstat",
    "--name-only",
    "--name-status",
    "--quiet",
}
GIT_SHOW_COMPACT = GIT_DIFF_COMPACT | {"--no-patch", "-s"}
ORCA_EXES = {"orca", "${ORCA_CLI_COMMAND:-orca}"}
MAKE_COMPACT_FLAGS = {"-n", "--dry-run", "-q", "--question", "-t", "--touch"}
# Downstream pipeline stages that filter or truncate an upstream stream.
DOWNSTREAM_FILTERS = {
    "head",
    "tail",
    "wc",
    "grep",
    "egrep",
    "fgrep",
    "rg",
    "python",
    "python3",
    "jq",
    "sed",
    "awk",
    "cut",
    "tr",
    "sort",
    "uniq",
    "node",
    "less",
    "more",
    "column",
}
DENY_COMPOUND_REASON = (
    "[pre_bash_guard] 拦截未受限的大输出复合命令：`orca worktree ps` 输出通常 >100KB。"
    "请用管道截断/过滤（如 `| head -n 80`、`| tail -n 80`、`| wc -l`、`| grep -c ...`），"
    "或重定向落盘（如 `> /tmp/out.txt 2>&1`，保留 stderr 合并与退出码），"
    "或拆分为单条命令。"
)


def _quoted_end(s: str, i: int, *, reject_opaque: bool = True) -> int:
    """Return index after the quote starting at s[i], or -1 if invalid."""
    q = s[i]
    n = len(s)
    i += 1
    while i < n:
        ch = s[i]
        if ch in "\n\r\x00":
            return -1
        if q == "'":
            if ch == "'":
                return i + 1
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= n or s[i + 1] in "\n\r\x00":
                return -1
            i += 2
            continue
        if ch == '"':
            return i + 1
        if reject_opaque and (
            ch == "`" or (ch == "$" and i + 1 < n and s[i + 1] == "(")
        ):
            return -1
        i += 1
    return -1


def _scan_plain_command(cmd: str) -> bool:
    """Return True iff cmd has no unquoted shell metacharacters/substitutions."""
    s = cmd
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        if ch in "\n\r\x00":
            return False
        if ch in "'\"":
            end = _quoted_end(s, i)
            if end < 0:
                return False
            i = end
            continue
        if ch == "\\":
            if i + 1 >= n or s[i + 1] in "\n\r\x00":
                return False
            i += 2
            continue
        if ch == "`" or (ch == "$" and i + 1 < n and s[i + 1] == "("):
            return False
        if ch in "();|&><":
            return False
        if ch == "#" and (i == 0 or s[i - 1] in " \t"):
            return False
        if ch in "{}":
            if (i == 0 or s[i - 1] in " \t") and (
                i + 1 >= n or s[i + 1] in " \t"
            ):
                return False
        i += 1
    return True


def _is_unquoted_at(s: str, idx: int) -> bool:
    """Return True if idx is outside quotes and not escaped."""
    i = 0
    while i < idx:
        ch = s[i]
        if ch in "'\"":
            end = _quoted_end(s, i)
            if end < 0 or end > idx:
                return False
            i = end
            continue
        if ch == "\\":
            if i + 2 >= idx:
                return False
            i += 2
            continue
        i += 1
    return True


def normalize_simple_command(cmd: str):
    """Return a safely wrappable single-command string, or None."""
    s = cmd.strip()
    if not s:
        return None
    base = s
    if s.endswith("2>&1"):
        i = len(s) - 4
        if i > 0 and s[i - 1] in " \t" and _is_unquoted_at(s, i):
            cand = s[:i].rstrip()
            if cand:
                base = cand
    if not _scan_plain_command(base):
        return None
    return base


def split_chains(cmd: str):
    """Split top-level ; && || & and pipelines; None on opaque syntax."""
    s = cmd.strip()
    if not s:
        return None
    chains = []
    chain = []
    cur = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch in "\n\r\x00":
            return None
        if ch in "'\"":
            end = _quoted_end(s, i)
            if end < 0:
                return None
            cur.append(s[i:end])
            i = end
            continue
        if ch == "\\":
            if i + 1 >= n or s[i + 1] in "\n\r\x00":
                return None
            cur.append(ch)
            cur.append(s[i + 1])
            i += 2
            continue
        if ch == "`" or (ch == "$" and i + 1 < n and s[i + 1] == "("):
            return None
        if ch in "()":
            return None
        if ch == "<" and i + 1 < n and s[i + 1] == "<":
            return None
        if ch == "#" and (i == 0 or s[i - 1] in " \t"):
            return None
        if ch in ";|&":
            # `&>` / `&>>`, `>&`, `2>&1` and `>|` are redirections, not
            # control operators.
            if ch == "&" and i + 1 < n and s[i + 1] == ">":
                cur.append("&")
                i += 1
                continue
            if ch == "&" and i > 0 and s[i - 1] in "><":
                cur.append("&")
                i += 1
                continue
            if ch == "|" and i > 0 and s[i - 1] == ">":
                cur.append("|")
                i += 1
                continue
            st = "".join(cur).strip()
            cur = []
            if not st:
                return None
            chain.append(st)
            if ch == ";":
                chains.append(chain)
                chain = []
                i += 1
                continue
            if ch == "&":
                chains.append(chain)
                chain = []
                i += 2 if i + 1 < n and s[i + 1] == "&" else 1
                continue
            # ch == "|"
            if i + 1 < n and s[i + 1] == "|":
                chains.append(chain)
                chain = []
                i += 2
                continue
            i += 2 if i + 1 < n and s[i + 1] == "&" else 1
            continue
        cur.append(ch)
        i += 1
    st = "".join(cur).strip()
    if st:
        chain.append(st)
    elif chain:
        return None
    if chain:
        chains.append(chain)
    return chains if chains else None


def _skip_ws(s: str, i: int) -> int:
    while i < len(s) and s[i] in " \t":
        i += 1
    return i


def _read_word_end(s: str, i: int) -> int:
    n = len(s)
    while i < n:
        ch = s[i]
        if ch in "'\"":
            end = _quoted_end(s, i, reject_opaque=False)
            if end < 0:
                return n
            i = end
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch in " \t;|&<>()":
            break
        i += 1
    return i


def strip_redirects(stage: str):
    """Return (stage without redirects, stdout_redirected_to_file)."""
    s = stage
    n = len(s)
    out = []
    stdout_file = False
    i = 0
    while i < n:
        ch = s[i]
        if ch in "'\"":
            end = _quoted_end(s, i, reject_opaque=False)
            if end < 0:
                out.append(s[i:])
                break
            out.append(s[i:end])
            i = end
            continue
        if ch == "\\" and i + 1 < n:
            out.append(ch)
            out.append(s[i + 1])
            i += 2
            continue
        if ch == "&" and i + 1 < n and s[i + 1] == ">":
            j = i + 2
            if j < n and s[j] == ">":
                j += 1
            stdout_file = True
            j = _skip_ws(s, j)
            j = _read_word_end(s, j)
            out.append(" ")
            i = j
            continue
        if ch == ">":
            p = i - 1
            while p >= 0 and s[p].isdigit():
                p -= 1
            fd = ""
            if p < i - 1 and (p < 0 or s[p] in " \t"):
                fd = s[p + 1 : i]
                for _ in range(len(fd)):
                    if out and out[-1].isdigit():
                        out.pop()
            j = i + 1
            if j < n and s[j] in ">|":
                j += 1
            if j < n and s[j] == "&":
                j += 1
                k = _skip_ws(s, j)
                end = _read_word_end(s, k)
                target = s[k:end].strip().strip("\"'")
                if not target or not (target.isdigit() or target == "-"):
                    stdout_file = True
                out.append(" ")
                i = end
                continue
            if fd in ("", "1"):
                stdout_file = True
            j = _skip_ws(s, j)
            j = _read_word_end(s, j)
            out.append(" ")
            i = j
            continue
        if ch == "<":
            j = i + 1
            while j < n and s[j] in "<>&-":
                j += 1
            j = _skip_ws(s, j)
            j = _read_word_end(s, j)
            out.append(" ")
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out).strip(), stdout_file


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


def _git_diff_compact(tok: str) -> bool:
    return tok in GIT_DIFF_COMPACT or tok.startswith("--stat=")


def _git_show_compact(tok: str) -> bool:
    return tok in GIT_SHOW_COMPACT or tok.startswith("--stat=")


def _git_log_bound(tok: str) -> bool:
    return (
        tok in {"-n", "--max-count"}
        or tok.startswith("--max-count=")
        or bool(GIT_LOG_BOUND_RE.match(tok))
    )


def classify_git(rest: list[str]) -> str | None:
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--exec-path":
            return None
        if tok in GIT_VALUE_OPTS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    if i >= len(rest):
        return None
    sub = rest[i]
    sub_args = rest[i + 1 :]
    if sub == "diff":
        if any(_git_diff_compact(tok) for tok in sub_args):
            return None
        return "git-diff"
    if sub == "log":
        if any(_git_log_bound(tok) for tok in sub_args):
            return None
        return "git-log"
    if sub == "show":
        if any(_git_show_compact(tok) for tok in sub_args):
            return None
        return "git-show"
    return None


def classify_orca(rest: list[str]) -> str | None:
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        i += 1
    sub = rest[i:]
    if not sub:
        return None
    if sub[:3] == ["bot", "item", "show"]:
        args = sub[3:]
        if any(tok == "--after" or tok.startswith("--after=") for tok in args):
            return None
        return "orca-bot-item-show"
    if sub[:2] == ["worktree", "ps"]:
        return "orca-worktree-ps"
    if sub[:2] == ["skills", "get"]:
        args = sub[2:]
        if any(tok == "--list" or tok.startswith("--list=") for tok in args):
            return None
        return "orca-skills-get"
    if sub[:3] == ["bot", "work", "list"]:
        args = sub[3:]
        if any(tok == "--bot" or tok.startswith("--bot=") for tok in args):
            return None
        return "orca-bot-work-list"
    if sub[:2] == ["repo", "list"]:
        args = sub[2:]
        if any(tok == "--json" or tok.startswith("--json=") for tok in args):
            return "orca-repo-list-json"
        return None
    if sub[:2] == ["automations", "list"]:
        args = sub[2:]
        if any(tok == "--json" or tok.startswith("--json=") for tok in args):
            return "orca-automations-list-json"
        return None
    return None


def parse_stage(stage: str):
    """Strip redirects and parse argv/env once for classification/decisions."""
    clean, stdout_file = strip_redirects(stage)
    try:
        argv = shlex.split(clean, posix=True)
    except ValueError:
        return None
    idx = 0
    while idx < len(argv) and ENV_ASSIGN_RE.match(argv[idx]):
        idx += 1
    args = argv[idx:]
    return {
        "clean": clean,
        "stdout_file": stdout_file,
        "argv": argv,
        "args": args,
        "exe": os.path.basename(args[0]) if args else None,
        "rest": args[1:] if args else [],
    }


def classify_high_noise(stage: str, parsed=None) -> str | None:
    if parsed is None:
        parsed = parse_stage(stage)
    if parsed is None:
        return None
    clean = parsed["clean"]
    if OUT_DIR in clean or "[pre_bash_guard]" in clean:
        return None
    args = parsed["args"]
    exe = parsed["exe"]
    if exe is None:
        return None
    rest = parsed["rest"]

    if any(tok in HELP_FLAGS for tok in rest):
        return None

    if args[0] in ORCA_EXES:
        return classify_orca(rest)

    if exe == "cli-tool":
        if any(tok == "--jq" or tok.startswith("--jq=") for tok in rest):
            return None
        if any(tok == "--json" or tok.startswith("--json=") for tok in rest):
            return "json-cli"
        return None

    if exe == "git":
        return classify_git(rest)

    # Direct high-noise test/build runners
    if exe in {"pytest", "py.test", "ninja", "ctest"}:
        return "test-runner"

    # python -m pytest / unittest (also with leading flags such as -W error)
    if exe in {"python", "python3"} or exe.startswith("python3."):
        if is_python_module_runner(rest):
            return "python-test-runner"
        if is_python_pip_install(rest) and "--dry-run" not in rest:
            return "python-pip-install"
        return None

    # pip / pip3 install (long dependency-resolution / build output)
    if exe in {"pip", "pip3"} or exe.startswith("pip3."):
        if rest and rest[0] == "install" and "--dry-run" not in rest:
            return "pip-install"
        return None

    # make / make test / make build (skip dry-run or compact query flags)
    if exe in {"make", "gmake"}:
        if any(tok in MAKE_COMPACT_FLAGS for tok in rest):
            return None
        return "make"

    # cmake --build ...
    if exe == "cmake":
        return "cmake-build" if "--build" in rest else None

    # cargo test / build / check / clippy
    if exe == "cargo":
        if rest and rest[0] in {"test", "build", "check", "clippy"}:
            return "cargo"
        return None

    # go test / build / vet
    if exe == "go":
        if rest and rest[0] in {"test", "build", "vet"}:
            return "go"
        return None

    # npm / pnpm / yarn test (or run test/build / install / ci)
    if exe in {"npm", "pnpm", "yarn"}:
        if not rest:
            return None
        if rest[0] == "test":
            return "npm-test"
        if rest[0] in {"install", "ci"} and "--dry-run" not in rest:
            return "npm-install"
        if rest[0] == "run" and len(rest) >= 2 and rest[1] in {"test", "build"}:
            return "npm-run"
        return None

    return None


def _chain_bounded(chain: list[str], parsed_last=None) -> bool:
    parsed = parsed_last if parsed_last is not None else parse_stage(chain[-1])
    if parsed is None:
        return False
    if parsed["stdout_file"]:
        return True
    return parsed["exe"] in DOWNSTREAM_FILTERS


def build_wrapped_command(original_cmd: str) -> str:
    ts = time.strftime("%Y%m%d-%H%M%S")
    rand = secrets.token_hex(3)
    log_path = f"{OUT_DIR}/{ts}-{rand}.log"
    # Preserve exact exit code via `_rc=$?` and `(exit "$_rc")` (subshell exit
    # sets `$?` without terminating a persistent shell). Small outputs are
    # returned in full; larger outputs get a bounded preview plus metadata.
    return (
        f"mkdir -p {OUT_DIR} && _log={shlex.quote(log_path)} && "
        f"{{ {original_cmd.strip()}; }} >\"$_log\" 2>&1; "
        f"_rc=$?; "
        f"_bytes=$(wc -c < \"$_log\" 2>/dev/null | tr -d ' '); "
        f"_lines=$(wc -l < \"$_log\" 2>/dev/null | tr -d ' '); "
        f"[ -n \"$_bytes\" ] || _bytes=0; "
        f"[ -n \"$_lines\" ] || _lines=0; "
        f"if [ \"$_bytes\" -le {SMALL_OUTPUT_BYTES} ] 2>/dev/null; then "
        f"cat \"$_log\"; "
        f"else "
        f"printf '[pre_bash_guard] exit=%d bytes=%s lines=%s log=%s\\n' \"$_rc\" \"$_bytes\" \"$_lines\" \"$_log\"; "
        f"printf '... (output %s bytes, %s lines; full log saved to %s; showing bounded preview <= {PREVIEW_LINES} lines / {PREVIEW_BYTES} bytes) ...\\n' \"$_bytes\" \"$_lines\" \"$_log\"; "
        f"tail -n {PREVIEW_LINES} \"$_log\" | tail -c {PREVIEW_BYTES}; "
        f"printf '\\n... (preview truncated; full log: %s, exit=%d) ...\\n' \"$_log\" \"$_rc\"; "
        f"fi; "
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
        if not isinstance(cmd, str):
            print("{}")
            return 0

        base = normalize_simple_command(cmd)
        if base is not None:
            if not classify_high_noise(base):
                print("{}")
                return 0
            updated = dict(tool_input)
            updated["command"] = build_wrapped_command(base)
            out = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "updatedInput": updated,
                }
            }
            print(json.dumps(out, ensure_ascii=False))
            return 0

        chains = split_chains(cmd)
        if not chains:
            print("{}")
            return 0
        for chain in chains:
            parsed_stages = [parse_stage(stage) for stage in chain]
            if _chain_bounded(chain, parsed_stages[-1]):
                continue
            for stage, parsed in zip(chain, parsed_stages):
                if parsed is None:
                    continue
                if classify_high_noise(stage, parsed) != "orca-worktree-ps":
                    continue
                if parsed["stdout_file"]:
                    continue
                out = {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": DENY_COMPOUND_REASON,
                    }
                }
                print(json.dumps(out, ensure_ascii=False))
                return 0

        print("{}")
        return 0
    except Exception:
        print("{}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
