#!/usr/bin/env python3
"""Contract and real-execution smoke tests for Claude Code PreToolUse hooks.

Covers Read rendered-`cat -n` slice/unsliced accounting, anti-deadlock/duplicate
boundaries, and the universal subshell output-bounding spooler in
`pre_bash_guard.py` (small pass-through, >16KB truncation, exit codes, `cd`
persistence, profile alias/function isolation, outer `errexit`, signal/timeout
recovery, log permissions/fail-open, and in-process latency).
"""

from __future__ import annotations

import builtins
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if (ROOT / "candidate" / "pre_read_guard.py").is_file():
    HOOK_DIR = ROOT / "candidate"
else:
    HOOK_DIR = ROOT.parent
READ_HOOK = str(HOOK_DIR / "pre_read_guard.py")
BASH_HOOK = str(HOOK_DIR / "pre_bash_guard.py")
OMIT = object()

_ISO_TEL = "/dev/null"
os.environ["OPS_TELEMETRY_PATH"] = _ISO_TEL


def _isolated_env(**extra) -> dict:
    env = os.environ.copy()
    for key in ("PYTEST_CURRENT_TEST", "UNITTEST", "ORCA_TEST_MODE", "ORCA_TELEMETRY_DISABLE"):
        env.pop(key, None)
    env["OPS_TELEMETRY_PATH"] = _ISO_TEL
    for key, value in extra.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


_CREATED_STATE_FILES: list[str] = []
_SID_COUNTER = 0


def _next_sid(prefix: str = "ut") -> str:
    global _SID_COUNTER
    _SID_COUNTER += 1
    sid = f"item192_{prefix}_{os.getpid()}_{_SID_COUNTER}"
    _CREATED_STATE_FILES.append(f"/tmp/claude-read-guard-{sid}.json")
    return sid


def tearDownModule():
    for path in _CREATED_STATE_FILES:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def run_hook(script: str, payload, raw_input: bytes | None = None, timeout: float = 10.0, env=None):
    data = raw_input if raw_input is not None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    start = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, script],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        env=_isolated_env() if env is None else env,
    )
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    if proc.returncode != 0:
        raise AssertionError(
            f"hook exit={proc.returncode} stderr={proc.stderr.decode('utf-8', 'replace')!r}"
        )
    out = proc.stdout.decode("utf-8", "replace").strip()
    parsed = json.loads(out) if out else {}
    return parsed, elapsed_ms


def outcome(obj) -> tuple[str, object]:
    if not obj:
        return ("allow", None)
    hso = obj.get("hookSpecificOutput")
    if not isinstance(hso, dict):
        raise AssertionError(f"bad hookSpecificOutput: {obj!r}")
    if hso.get("hookEventName") != "PreToolUse":
        raise AssertionError(f"bad hookEventName: {obj!r}")
    if hso.get("permissionDecision") == "deny":
        if "updatedInput" in hso:
            raise AssertionError(f"deny must not carry updatedInput: {obj!r}")
        reason = hso.get("permissionDecisionReason")
        if not isinstance(reason, str) or not reason:
            raise AssertionError(f"missing deny reason: {obj!r}")
        return ("deny", reason)
    if "updatedInput" in hso:
        if "permissionDecision" in hso:
            raise AssertionError(f"rewrite must not carry permissionDecision: {obj!r}")
        updated = hso["updatedInput"]
        if not isinstance(updated, dict) or not isinstance(updated.get("command"), str):
            raise AssertionError(f"bad updatedInput: {obj!r}")
        return ("rewrite", updated)
    raise AssertionError(f"unexpected hook output: {obj!r}")


def read_payload(path, offset=OMIT, limit=OMIT, pages=OMIT, session_id=OMIT, **extra):
    tool_input = {"file_path": str(path)}
    if offset is not OMIT:
        tool_input["offset"] = offset
    if limit is not OMIT:
        tool_input["limit"] = limit
    if pages is not OMIT:
        tool_input["pages"] = pages
    tool_input.update(extra)
    payload = {"tool_name": "Read", "tool_input": tool_input}
    if session_id is not OMIT:
        payload["session_id"] = session_id
    return payload


def bash_payload(cmd, **tool_extra):
    tool_input = {"command": cmd}
    tool_input.update(tool_extra)
    return {"tool_name": "Bash", "tool_input": tool_input}


def bash_outcome(cmd: str, **tool_extra):
    obj, _ = run_hook(BASH_HOOK, bash_payload(cmd, **tool_extra))
    return outcome(obj)


def log_path_from_command(command: str) -> str | None:
    m = re.search(r"(?:__pbg_log|_log)=(?:'([^']+)'|([^\s;]+))", command)
    if not m:
        return None
    return m.group(1) or m.group(2)


def read_outcome(path, **kwargs):
    obj, _ = run_hook(READ_HOOK, read_payload(path, **kwargs))
    return outcome(obj)


def load_module(name: str, path: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def call_main_inproc(mod, payload) -> dict:
    old_in, old_out = sys.stdin, sys.stdout
    sys.stdin = io.StringIO(json.dumps(payload, ensure_ascii=False))
    sys.stdout = io.StringIO()
    try:
        rc = mod.main()
        raw = sys.stdout.getvalue()
    finally:
        sys.stdin, sys.stdout = old_in, old_out
    if rc != 0:
        raise AssertionError(f"main rc={rc}")
    return json.loads(raw) if raw.strip() else {}


class TestPreReadGuard(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="item192_read_")
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)

    def write(self, name: str, data: bytes) -> Path:
        p = self.dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def assert_allow(self, path, **kwargs):
        kind, val = read_outcome(path, **kwargs)
        self.assertEqual(kind, "allow", f"expected allow for {path}: {val!r}")

    def assert_deny(self, path, contains: str | None = None, **kwargs):
        kind, val = read_outcome(path, **kwargs)
        self.assertEqual(kind, "deny", f"expected deny for {path}: {val!r}")
        if contains:
            self.assertIn(contains, val)
        return val

    def test_unsliced_size_boundary_and_chinese(self):
        # Rendered bytes = raw bytes + `lineno\t` prefix per line. Two lines:
        # line 1 raw 100 (prefix 2) + line 2 raw k+1 (prefix 2) = k + 105.
        exact = self.write("exact.txt", b"a" * 99 + b"\n" + b"b" * 16279 + b"\n")
        self.assertEqual(exact.stat().st_size, 16380)
        self.assert_allow(exact)

        over = self.write("over.txt", b"a" * 99 + b"\n" + b"b" * 16280 + b"\n")
        self.assertEqual(over.stat().st_size, 16381)
        reason = self.assert_deny(over, contains="行号前缀")
        self.assertIn("16,384", reason)
        self.assertIn("16,385", reason)

        # Raw 16384 B now overflows once the cat -n prefix is accounted for.
        raw_16k = self.write("raw16k.txt", b"a" * 99 + b"\n" + b"b" * 16283 + b"\n")
        self.assertEqual(raw_16k.stat().st_size, 16384)
        self.assert_deny(raw_16k, contains="16,388")

        zh = self.write("中文文档.md", ("中文内容测试" * 2000 + "\n").encode("utf-8"))
        reason = self.assert_deny(zh, contains="拦截无切片整读")
        self.assertIn("中文文档.md", reason)

    def test_rendered_prefix_short_lines_and_self_consistency(self):
        # 1200 short lines * 13 B = 15600 B raw (<=16KB), but rendered with
        # `lineno\t` prefixes = 20493 B (>20KB) -> unsliced deny.
        short_many = self.write("short_many.txt", (b"x" * 12 + b"\n") * 1200)
        self.assertEqual(short_many.stat().st_size, 15600)
        reason = self.assert_deny(short_many, contains="拦截无切片整读")
        self.assertIn("行号前缀", reason)
        self.assertIn("20,493", reason)

        # Ordinary short files remain allowed.
        normal = self.write("normal_small.txt", (b"y" * 19 + b"\n") * 50)
        self.assert_allow(normal)
        under = self.write("under_limit.txt", (b"x" * 4 + b"\n") * 1400)
        self.assert_allow(under, offset=1)

        # Slice suggestions must account for the prefix and pass on retry,
        # including across line-number digit boundaries and skewed line sizes.
        # 2200 * 13 B lines: slices crossing line 1000 use 4/5-byte prefixes.
        cross = self.write("cross_digits.txt", (b"x" * 12 + b"\n") * 2200)
        skewed = self.write(
            "skewed.txt",
            (b"a" * 9 + b"\n") * 10 + (b"b" * 199 + b"\n") * 200,
        )
        cases = [
            (short_many, 1, 1200),
            (cross, 950, 1000),
            (cross, 995, 1000),
            (skewed, 1, 200),
        ]
        for path, offset, limit in cases:
            with self.subTest(path=path.name, offset=offset, limit=limit):
                reason = self.assert_deny(
                    path,
                    contains="拦截大切片读取",
                    offset=offset,
                    limit=limit,
                )
                self.assertIn("含 cat -n 行号前缀", reason)
                m = re.search(
                    r"Read\(file_path=\.\.\., offset=(\d+), limit=(\d+)\)", reason
                )
                self.assertIsNotNone(m, reason)
                self.assertEqual(int(m.group(1)), offset)
                suggested = int(m.group(2))
                self.assertGreaterEqual(suggested, 1)
                self.assertLess(suggested, limit)
                self.assertEqual(re.findall(r"limit=(\d+)", reason), [str(suggested)])
                self.assert_allow(path, offset=offset, limit=suggested)

        # Unsliced denial suggests a limit that also passes on retry.
        reason = self.assert_deny(short_many, contains="拦截无切片整读")
        m = re.search(r"offset=1, limit=(\d+)", reason)
        self.assertIsNotNone(m, reason)
        self.assert_allow(short_many, offset=1, limit=int(m.group(1)))

    def test_rendered_deny_does_not_pollute_duplicate_state(self):
        p = self.write("deny_state.txt", (b"x" * 12 + b"\n") * 1200)
        sid = _next_sid("deny")
        state_path = f"/tmp/claude-read-guard-{sid}.json"
        self.assert_deny(p, session_id=sid, contains="拦截无切片整读")
        self.assertFalse(os.path.exists(state_path))
        self.assert_deny(
            p,
            session_id=sid,
            offset=1,
            limit=1200,
            contains="拦截大切片读取",
        )
        self.assertFalse(os.path.exists(state_path))
        self.assert_allow(p, session_id=sid, offset=1, limit=10)
        self.assertTrue(os.path.exists(state_path))
        self.assert_deny(
            p, session_id=sid, offset=1, limit=10, contains="重复读取"
        )

    def test_slice_accounting_and_suggestion(self):
        line = ("中文字符测试行" * 20 + "\n").encode("utf-8")  # 421 B/line
        zh = self.write("big_zh.md", line * 100)

        reason = self.assert_deny(
            zh, contains="拦截大切片读取", offset=1, limit=100
        )
        m = re.search(r"Read\(file_path=\.\.\., offset=(\d+), limit=(\d+)\)", reason)
        self.assertIsNotNone(m, reason)
        self.assertEqual(int(m.group(1)), 1)
        suggested = int(m.group(2))
        self.assertGreaterEqual(suggested, 1)
        self.assertLess(suggested, 100)
        self.assertEqual(re.findall(r"limit=(\d+)", reason), [str(suggested)])
        self.assertIn("offset=1 起 100 行", reason)
        # Suggested retry makes progress and is allowed.
        self.assert_allow(zh, offset=1, limit=suggested)
        # Legitimate small slices are allowed.
        self.assert_allow(zh, offset=1, limit=10)
        self.assert_allow(zh, offset=2, limit=5)

        # limit-only (no offset) defaults offset to 1 and checks 100 lines.
        reason = self.assert_deny(zh, contains="offset=1 起 100 行", limit=100)
        self.assert_allow(zh, limit=5)

        # Exact rendered slice boundary: 16384 allowed, 16385 denied.
        exact = self.write("exact.txt", b"a" * 99 + b"\n" + b"b" * 16279 + b"\n")
        self.assert_allow(exact, offset=1, limit=200)
        over = self.write("over.txt", b"a" * 99 + b"\n" + b"b" * 16280 + b"\n")
        reason = self.assert_deny(over, offset=1, limit=200)
        m = re.search(r"Read\(file_path=\.\.\., offset=(\d+), limit=(\d+)\)", reason)
        self.assertIsNotNone(m, reason)
        self.assertEqual(int(m.group(2)), 1)
        self.assert_allow(over, offset=1, limit=int(m.group(2)))

    def test_offset_only_default_limit(self):
        # 3000 lines * 20 B: default limit 2000 lines -> 40000 B > 16KB.
        big = self.write("many.txt", (b"x" * 19 + b"\n") * 3000)
        reason = self.assert_deny(
            big, contains="offset=1 起默认 2000 行", offset=1
        )
        m = re.search(r"Read\(file_path=\.\.\., offset=(\d+), limit=(\d+)\)", reason)
        self.assertIsNotNone(m, reason)
        suggested = int(m.group(2))
        self.assertGreaterEqual(suggested, 1)
        self.assertLess(suggested, 2000)
        self.assertEqual(re.findall(r"limit=(\d+)", reason), [str(suggested)])
        self.assert_allow(big, offset=1, limit=suggested)
        self.assert_allow(big, offset=1, limit=10)

        # 2500 short lines * 5 B = 12500 B raw but rendered = 18893 B -> deny
        # under the default 2000-line slice; the suggested limit retries clean.
        small = self.write("many_small.txt", (b"x" * 4 + b"\n") * 2500)
        reason = self.assert_deny(
            small, contains="offset=1 起默认 2000 行", offset=1
        )
        m = re.search(r"Read\(file_path=\.\.\., offset=(\d+), limit=(\d+)\)", reason)
        self.assertIsNotNone(m, reason)
        suggested = int(m.group(2))
        self.assertGreaterEqual(suggested, 1)
        self.assertLess(suggested, 2000)
        self.assert_allow(small, offset=1, limit=suggested)
        # 1400 short lines rendered = 12893 B <= 16KB -> default slice allowed.
        under = self.write("many_under.txt", (b"x" * 4 + b"\n") * 1400)
        self.assert_allow(under, offset=1)

    def test_offset_beyond_eof_and_offset_compatibility(self):
        p = self.write("five.txt", (b"a" * 99 + b"\n") * 5)
        self.assert_allow(p, offset=100, limit=200)
        self.assert_allow(p, offset=6, limit=200)
        self.assert_allow(p, offset=5, limit=200)
        self.assert_allow(p, offset=0, limit=5)
        self.assert_allow(p, offset=-2, limit=5)

    def test_anti_deadlock_single_line_and_huge_first_line(self):
        huge_line = self.write("huge_line.json", b"x" * 50000 + b"\n")
        self.assert_deny(huge_line, contains="拦截无切片整读")
        self.assert_allow(huge_line, offset=1, limit=1)
        reason = self.assert_deny(
            huge_line, offset=1, limit=200, contains="拦截大切片读取"
        )
        self.assertIn("offset=1, limit=1", reason)
        self.assert_allow(huge_line, offset=2, limit=1)

        huge_first = self.write(
            "huge_first.txt", b"y" * 20000 + b"\n" + b"z" * 100 + b"\n"
        )
        self.assert_deny(huge_first, contains="拦截无切片整读")
        reason = self.assert_deny(
            huge_first, offset=1, limit=200, contains="拦截大切片读取"
        )
        self.assertIn("offset=1, limit=1", reason)
        self.assert_allow(huge_first, offset=1, limit=1)
        self.assert_allow(huge_first, offset=2, limit=1)

        # Small first line, huge second line: deny multi-line slice, then
        # limit=1 succeeds for line 1 and offset=2, limit=1 succeeds for line 2.
        second_huge = self.write("second_huge.txt", b"short\n" + b"x" * 20000 + b"\n")
        reason = self.assert_deny(second_huge, offset=1, limit=200)
        m = re.search(r"Read\(file_path=\.\.\., offset=(\d+), limit=(\d+)\)", reason)
        self.assertIsNotNone(m, reason)
        self.assertEqual(int(m.group(1)), 1)
        self.assertEqual(int(m.group(2)), 1)
        self.assert_allow(second_huge, offset=1, limit=1)
        self.assert_allow(second_huge, offset=2, limit=1)

        minified = self.write("minified.json", b"x" * 30000)
        self.assert_deny(minified, contains="拦截无切片整读")
        self.assert_allow(minified, offset=1, limit=1)
        reason = self.assert_deny(
            minified, offset=1, limit=100, contains="拦截大切片读取"
        )
        self.assertIn("offset=1, limit=1", reason)

    def test_whitelist_and_binary(self):
        big_text = ("x" * 100 + "\n").encode() * 350
        for name in ("SKILL.md", "SOUL.md", "MEMORY.md", "AGENTS.md", "CLAUDE.md"):
            self.assert_allow(self.write(name, big_text))
        for ext in (
            ".png", ".jpg", ".jpeg", ".pdf", ".ipynb", ".zip", ".so",
            ".parquet", ".mp4", ".woff2", ".PNG",
        ):
            self.assert_allow(self.write("asset" + ext, big_text))
        self.assert_deny(self.write("normal.md", big_text), contains="拦截无切片整读")

        # Whitelist wins even for raw<=32KB files whose rendered output >32KB.
        short_skill = self.write("short_doc/SKILL.md", (b"x" * 12 + b"\n") * 2200)
        self.assertEqual(short_skill.stat().st_size, 28600)
        self.assert_allow(short_skill)
        self.assert_deny(
            self.write("short_many.md", (b"x" * 12 + b"\n") * 2200),
            contains="行号前缀",
        )

        binary = self.write("data.dat", b"\x00\n" + (b"a" * 100 + b"\n") * 350)
        self.assert_allow(binary)
        self.assert_allow(binary, offset=1, limit=200)

    def test_special_paths(self):
        big = ("x" * 100 + "\n").encode() * 350
        names = [
            "中文 文件.md",
            "single'quote.md",
            'double"quote.md',
            "dollar$semi;.md",
            "paren(1).md",
        ]
        for name in names:
            p = self.write(name, big)
            self.assert_deny(p, contains=Path(name).name)
            self.assert_allow(p, offset=1, limit=10)

    def test_missing_directory_empty_pages_and_invalid_inputs(self):
        self.assert_allow(self.dir / "missing.txt")
        self.assert_allow(self.dir)
        self.assert_allow(self.write("empty.txt", b""))
        self.assert_allow(self.write("one.txt", b"x"))

        big = self.write("pages.txt", ("x" * 100 + "\n").encode() * 300)
        self.assert_allow(big, pages=1)
        self.assert_allow(big, pages=2)
        self.assert_allow(big, offset="bad", limit=10)
        self.assert_allow(big, offset=1, limit="bad")
        self.assert_allow(big, offset=True, limit=True)

        # Malformed/irrelevant payloads fail open with {}.
        for payload in (
            {"tool_name": "Grep", "tool_input": {"pattern": "x"}},
            {"tool_name": "Read", "tool_input": {"file_path": 123}},
            {"tool_name": "Read", "tool_input": {}},
            {"tool_name": "Read", "tool_input": []},
            {"tool_name": "Read"},
        ):
            obj, _ = run_hook(READ_HOOK, payload)
            self.assertEqual(outcome(obj)[0], "allow", payload)
        # Baseline contract treats missing tool_name as matching Read.
        obj, _ = run_hook(READ_HOOK, {"tool_input": {"file_path": str(big)}})
        self.assertEqual(outcome(obj)[0], "deny")
        for raw in (b"", b"   ", b"{", b"[]", b"null", b"not-json"):
            obj, _ = run_hook(READ_HOOK, None, raw_input=raw)
            self.assertEqual(obj, {}, raw)

    def test_duplicate_read(self):
        p = self.write("dup.txt", (b"x" * 79 + b"\n") * 100)  # 8000 B
        sid = _next_sid("dup")
        self.assert_allow(p, session_id=sid)
        reason = self.assert_deny(p, session_id=sid, contains="重复读取")
        self.assertIn("dup.txt", reason)

        # Different session is independent.
        sid2 = _next_sid("dup")
        self.assert_allow(p, session_id=sid2)

        # Modified file (mtime/size) resets duplicate state.
        p.write_bytes((b"y" * 79 + b"\n") * 101)
        self.assert_allow(p, session_id=sid)
        self.assert_deny(p, session_id=sid, contains="重复读取")

        # Same file, different slice keys are independent.
        q = self.write("slice_dup.txt", (b"x" * 79 + b"\n") * 100)
        sid3 = _next_sid("dup")
        self.assert_allow(q, offset=1, limit=10, session_id=sid3)
        self.assert_deny(q, offset=1, limit=10, session_id=sid3, contains="重复读取")
        self.assert_allow(q, offset=2, limit=10, session_id=sid3)
        self.assert_allow(q, offset=1, limit=20, session_id=sid3)

        # Boundary: 6144 B not checked, 6145 B checked.
        p6144 = self.write("d6144.txt", b"x" * 6144)
        sid4 = _next_sid("dup")
        self.assert_allow(p6144, session_id=sid4)
        self.assert_allow(p6144, session_id=sid4)
        p6145 = self.write("d6145.txt", b"x" * 6145)
        sid5 = _next_sid("dup")
        self.assert_allow(p6145, session_id=sid5)
        self.assert_deny(p6145, session_id=sid5, contains="重复读取")

        # pages skips duplicate rule; invalid session_id skips duplicate rule.
        self.assert_allow(q, pages=1, session_id=sid3)
        self.assert_allow(q, pages=1, session_id=sid3)
        self.assert_allow(q, session_id="bad/sid")
        self.assert_allow(q, session_id="bad/sid")
        self.assert_allow(q, session_id="bad sid")
        self.assert_allow(q, session_id="bad sid")
        self.assertFalse(os.path.exists("/tmp/claude-read-guard-bad/sid.json"))

        # Corrupt state recovers and permissions are 0600.
        sid6 = _next_sid("dup")
        state_path = f"/tmp/claude-read-guard-{sid6}.json"
        Path(state_path).write_text("{not json", encoding="utf-8")
        self.assert_allow(q, session_id=sid6)
        self.assert_deny(q, session_id=sid6, contains="重复读取")
        self.assertEqual(stat.S_IMODE(os.stat(state_path).st_mode), 0o600)



class TestPreBashGuard(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="pbg_test_")
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.created_logs: list[str] = []
        self.addCleanup(self._cleanup_logs)

    def _cleanup_logs(self):
        for log in self.created_logs:
            for path in (log, log + ".pwd"):
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass

    def _run_wrapped(self, cmd: str, check_pwd: bool = False):
        kind, val = bash_outcome(cmd)
        self.assertEqual(kind, "rewrite", f"expected rewrite for {cmd!r}, got {kind}: {val!r}")
        updated = val["command"]
        syntax = subprocess.run(["bash", "-n", "-c", updated], capture_output=True, env=_isolated_env())
        self.assertEqual(
            syntax.returncode, 0, f"bash -n failed: {syntax.stderr.decode('utf-8', 'replace')}"
        )
        run_cmd = updated
        if check_pwd:
            run_cmd += '; __t_rc=$?; printf "PWD=%s\\n" "$PWD" >&2; exit "$__t_rc"'
        proc = subprocess.run(["bash", "-c", run_cmd], capture_output=True, timeout=20, env=_isolated_env())
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        log_path = log_path_from_command(updated)
        if log_path:
            self.created_logs.append(log_path)
        return proc.returncode, out, err, log_path, updated

    def test_small_output_exact_and_cleans_log(self):
        rc, out, _, log_path, _ = self._run_wrapped("printf 'abc'; printf 'err' >&2; exit 7")
        self.assertEqual(rc, 7)
        self.assertEqual(out, "abcerr")
        self.assertIsNotNone(log_path)
        self.assertFalse(os.path.exists(log_path))

    def test_large_output_truncated_and_persisted(self):
        # Covers exit 0 and non-zero large outputs, 16320B headroom (F10), and 0600 log perms (F8).
        big_cmd = "python3 - <<'PY'\nfor i in range(400): print(f'line-{i:04d}-" + "x" * 60 + "')\nPY"
        rc, out, _, log_path, _ = self._run_wrapped(big_cmd)
        self.assertEqual(rc, 0)
        self.assertTrue(out.startswith("[pre_bash_guard] exit=0 bytes="))
        self.assertLessEqual(len(out.encode("utf-8")), 16384)
        self.assertIn("line-0399-", out)
        self.assertTrue(os.path.exists(log_path))
        self.assertGreater(os.path.getsize(log_path), 20000)
        self.assertEqual(stat.S_IMODE(os.stat(log_path).st_mode), 0o600)

        rc_nz, out_nz, _, log_nz, _ = self._run_wrapped("python3 -c 'print(\"x\"*16375)'; exit 7")
        self.assertEqual(rc_nz, 7)
        self.assertTrue(out_nz.startswith("[pre_bash_guard] exit=7 bytes="))
        self.assertLessEqual(len(out_nz.encode("utf-8")), 16384)
        self.assertTrue(os.path.exists(log_nz))

    def test_compound_heredoc_set_e_exit_comment_and_vars(self):
        cases = [
            ("set -e\necho one\nfalse\necho two", 1, "one\n"),
            ("echo hi; exit 42", 42, "hi\n"),
            ("# only a comment", 0, ""),
            ("__pbg_log=bad; _rc=99; echo ok", 0, "ok\n"),
            ("printf 'a\\nb\\nc\\n' | nl -ba | sed -n '2,3p'", 0, "     2\tb\n     3\tc\n"),
            ("echo \\\\", 0, "\\\n"),
        ]
        for cmd, exp_rc, exp_out in cases:
            with self.subTest(cmd=cmd):
                rc, out, _, _, _ = self._run_wrapped(cmd)
                self.assertEqual(rc, exp_rc)
                self.assertEqual(out, exp_out)

    def test_outer_errexit_and_profile_pollution_isolation(self):
        # G1: outer `bash -e` must still flush output before returning non-zero.
        kind, val = bash_outcome("printf before; false; printf after")
        self.assertEqual(kind, "rewrite")
        lp = log_path_from_command(val["command"])
        if lp:
            self.created_logs.append(lp)
        proc = subprocess.run(["bash", "-e", "-c", val["command"]], capture_output=True, text=True, timeout=10, env=_isolated_env())
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "before")

        # F4: user aliases/functions for cat/wc/rm/tail/mkdir/cd must not pollute wrapper.
        prelude = (
            "cat() { echo FUNC-CAT; }; wc() { echo 0; }; rm() { echo FUNC-RM; return 1; }; "
            "tail() { echo FUNC-TAIL; }; mkdir() { echo FUNC-MKDIR; return 1; }; "
            "cd() { echo FUNC-CD; builtin cd \"$@\"; }; "
        )
        _, v_small = bash_outcome("echo hi")
        lp_s = log_path_from_command(v_small["command"])
        if lp_s:
            self.created_logs.append(lp_s)
        p_s = subprocess.run(["bash", "-c", prelude + v_small["command"]], capture_output=True, text=True, timeout=10, env=_isolated_env())
        self.assertEqual((p_s.returncode, p_s.stdout), (0, "hi\n"))

        _, v_big = bash_outcome("python3 -c 'print(\"x\"*20000)'")
        lp_b = log_path_from_command(v_big["command"])
        if lp_b:
            self.created_logs.append(lp_b)
        p_b = subprocess.run(["bash", "-c", prelude + v_big["command"]], capture_output=True, text=True, timeout=10, env=_isolated_env())
        self.assertEqual(p_b.returncode, 0)
        self.assertTrue(p_b.stdout.startswith("[pre_bash_guard] exit=0 "))
        self.assertLessEqual(len(p_b.stdout.encode("utf-8")), 16384)

    def test_signal_interrupt_recovery_and_fail_open(self):
        # F2: SIGTERM/SIGINT recovers buffered output promptly and preserves signal exit status.
        for sig, kill_pg, body, expect_out in (
            (signal.SIGTERM, False, "echo BEFORE; sleep 1.0; echo AFTER", True),
            (signal.SIGTERM, True, "echo BEFORE; sleep 1.0; echo AFTER", True),
            (signal.SIGINT, True, "echo BEFORE; sleep 1.0; echo AFTER", True),
            (signal.SIGTERM, True, "sleep 1.0", False),
        ):
            with self.subTest(sig=sig, kill_pg=kill_pg, expect_out=expect_out):
                _, val = bash_outcome(body)
                lp = log_path_from_command(val["command"])
                if lp:
                    self.created_logs.append(lp)
                t0 = time.monotonic()
                proc = subprocess.Popen(
                    ["bash", "-c", val["command"]],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                    env=_isolated_env(),
                )
                time.sleep(0.15)
                (os.killpg if kill_pg else os.kill)(proc.pid, sig)
                out, _ = proc.communicate(timeout=3)
                dt = time.monotonic() - t0
                self.assertEqual(proc.returncode, -sig)
                self.assertLess(dt, 0.7)
                if expect_out:
                    self.assertIn("[pre_bash_guard] interrupted", out)
                    self.assertIn("BEFORE", out)
                    self.assertNotIn("AFTER", out)
                else:
                    self.assertEqual(out, "")
                    self.assertFalse(os.path.exists(lp))

        # F8: fail-open when log dir cannot be created/written.
        bash_mod = load_module("pbg_failopen_mod", BASH_HOOK)
        bad_dir = str(self.dir / "not_a_dir")
        Path(bad_dir).write_text("file", encoding="utf-8")
        old_dir = bash_mod.OUT_DIR
        try:
            bash_mod.OUT_DIR = bad_dir
            wrapped = bash_mod.build_wrapped_command("echo STILL_RUNS; exit 3")
        finally:
            bash_mod.OUT_DIR = old_dir
        proc = subprocess.run(["bash", "-c", wrapped], capture_output=True, text=True, timeout=10, env=_isolated_env())
        self.assertEqual((proc.returncode, proc.stdout), (3, "STILL_RUNS\n"))

    def test_cd_persistence_preserved_on_success_only(self):
        weird = self.dir / "-space dir"
        weird.mkdir()
        target = os.path.realpath(str(weird))
        rc, out, err, _, _ = self._run_wrapped(f"cd -- {shlex.quote(target)} && pwd", check_pwd=True)
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), target)
        self.assertEqual(err.strip(), f"PWD={target}")

        rc2, _, err2, _, _ = self._run_wrapped(f"cd -- {shlex.quote(target)} && false", check_pwd=True)
        self.assertEqual(rc2, 1)
        self.assertNotEqual(err2.strip(), f"PWD={target}")

    def test_skip_cases_and_idempotency(self):
        # Background flag skipped.
        self.assertEqual(bash_outcome("echo hi", run_in_background=True), ("allow", None))
        # Bare cd, trailing line continuation, trailing background &, NUL, empty skipped.
        for cmd in ("", "   ", "cd", "cd /tmp", "echo hi \\", "sleep 1 &", "echo \x00"):
            with self.subTest(cmd=cmd):
                self.assertEqual(bash_outcome(cmd), ("allow", None))
        # F3/F11: diagnostic queries, escaped trailing space, comment ending in &, cmd-sub cd MUST wrap.
        for cmd in (
            "grep foo /tmp/claude-out/sample.log",
            "rg '[pre_bash_guard] exit=' ~/.claude/projects",
            "echo foo\\ ",
            "echo hi\n# note &",
            "cd $(echo /tmp)",
        ):
            with self.subTest(must_wrap=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "rewrite")
                self.assertEqual(bash_outcome(val["command"]), ("allow", None))
        # Invalid/non-Bash payloads fail open.
        for payload in (
            {"tool_name": "Read", "tool_input": {"file_path": "x"}},
            {"tool_name": "Bash", "tool_input": {}},
            {"tool_name": "Bash", "tool_input": {"command": 123}},
        ):
            obj, _ = run_hook(BASH_HOOK, payload)
            self.assertEqual(obj, {})
        for raw in (b"", b"   ", b"{", b"null", b"not-json"):
            obj, _ = run_hook(BASH_HOOK, None, raw_input=raw)
            self.assertEqual(obj, {})
        # Missing tool_name defaults to Bash.
        obj, _ = run_hook(BASH_HOOK, {"tool_input": {"command": "echo hi"}})
        self.assertEqual(outcome(obj)[0], "rewrite")

    def test_latency_in_process_millisecond_scale(self):
        read_mod = load_module("pbg_read_mod", READ_HOOK)
        bash_mod = load_module("pbg_bash_mod", BASH_HOOK)
        small = self.dir / "small.txt"
        small.write_bytes(b"x" * 1000 + b"\n")
        huge_line = self.dir / "huge.txt"
        huge_line.write_bytes(b"x" * 500_000 + b"\n")

        def measure(mod, payload, n=80):
            times = []
            for _ in range(n):
                t0 = time.perf_counter()
                out = call_main_inproc(mod, payload)
                times.append((time.perf_counter() - t0) * 1000.0)
            self.assertIsInstance(out, dict)
            times.sort()
            return times

        cases = {
            "bash_rewrite": (bash_mod, bash_payload("git show HEAD | sed -n '1,200p'")),
            "bash_allow": (bash_mod, bash_payload("cd /tmp")),
            "read_allow": (read_mod, read_payload(small)),
            "read_deny": (read_mod, read_payload(huge_line)),
        }
        for name, (mod, payload) in cases.items():
            with self.subTest(case=name):
                times = measure(mod, payload)
                p95 = times[int(len(times) * 0.95)]
                self.assertLess(p95, 2.0, f"{name} p95={p95:.3f}ms")


class TestTelemetryIsolation(unittest.TestCase):
    def test_test_env_skips_default_and_disable_wins(self):
        with tempfile.TemporaryDirectory(prefix="item305_tel_") as td:
            home = Path(td)
            sample = home / "sample.txt"
            sample.write_text("hello\n", encoding="utf-8")
            default_tel = home / ".orca" / "state" / "ops_telemetry.jsonl"
            for marker in ("PYTEST_CURRENT_TEST", "UNITTEST", "ORCA_TEST_MODE"):
                with self.subTest(marker=marker):
                    env = _isolated_env(OPS_TELEMETRY_PATH=None, HOME=str(home), **{marker: "1"})
                    self.assertEqual(run_hook(READ_HOOK, read_payload(sample), env=env)[0], {})
                    self.assertFalse(default_tel.exists())
            env = _isolated_env(OPS_TELEMETRY_PATH=None, HOME=str(home), PYTEST_CURRENT_TEST="1")
            obj, _ = run_hook(BASH_HOOK, bash_payload("echo hi"), env=env)
            self.assertEqual(outcome(obj)[0], "rewrite")
            wrapped = obj["hookSpecificOutput"]["updatedInput"]["command"]
            proc = subprocess.run(["bash", "-c", wrapped], capture_output=True, text=True, timeout=10, env=env)
            self.assertEqual((proc.returncode, proc.stdout), (0, "hi\n"))
            self.assertFalse(default_tel.exists())

            explicit = home / "explicit.jsonl"
            env = _isolated_env(
                OPS_TELEMETRY_PATH=str(explicit), HOME=str(home), ORCA_TELEMETRY_DISABLE="1"
            )
            self.assertEqual(run_hook(READ_HOOK, read_payload(sample), env=env)[0], {})
            obj, _ = run_hook(BASH_HOOK, bash_payload("echo hi"), env=env)
            self.assertEqual(outcome(obj)[0], "rewrite")
            wrapped = obj["hookSpecificOutput"]["updatedInput"]["command"]
            proc = subprocess.run(["bash", "-c", wrapped], capture_output=True, text=True, timeout=10, env=env)
            self.assertEqual((proc.returncode, proc.stdout), (0, "hi\n"))
            self.assertFalse(explicit.exists())

    def test_explicit_telemetry_path_writes_normally(self):
        with tempfile.TemporaryDirectory(prefix="item305_tel_pos_") as td:
            root = Path(td)
            sample = root / "sample.txt"
            sample.write_text("hello\n", encoding="utf-8")
            explicit = root / "tel.jsonl"
            env = _isolated_env(OPS_TELEMETRY_PATH=str(explicit))
            run_hook(READ_HOOK, read_payload(sample), env=env)
            obj, _ = run_hook(BASH_HOOK, bash_payload("echo hi"), env=env)
            wrapped = obj["hookSpecificOutput"]["updatedInput"]["command"]
            proc = subprocess.run(["bash", "-c", wrapped], capture_output=True, text=True, timeout=10, env=env)
            self.assertEqual((proc.returncode, proc.stdout), (0, "hi\n"))
            recs = [json.loads(l) for l in explicit.read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertTrue(any(r["component"] == "pre_read_guard" for r in recs))
            self.assertTrue(any(r["component"] == "pre_bash_guard" for r in recs))


class TestPerfSkillRouteHooks(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="item296_route_")
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.transcript = self.dir / "transcript.jsonl"
        self.transcript.write_text("", encoding="utf-8")
        self.guard = self.dir / "guard.json"
        self.telemetry = self.dir / "telemetry.jsonl"
        self.env = _isolated_env(
            ORCA_GUARD_ENFORCE_PATH=str(self.guard),
            OPS_TELEMETRY_PATH=str(self.telemetry),
            ORCA_AGENT_SESSION_ID="",
            ORCA_OWNER_OVERRIDE=None,
        )
        self.set_guard("SHADOW")

    def set_guard(self, mode):
        self.guard.write_text(json.dumps({"perf_skill_bash_gate": mode}), encoding="utf-8")

    def tel_records(self):
        if not self.telemetry.exists():
            return []
        return [json.loads(x) for x in self.telemetry.read_text(encoding="utf-8").splitlines() if x.strip()]

    def write_tool_uses(self, *uses):
        lines = [{"type": "assistant", "message": {"content": [u]}} for u in uses]
        self.transcript.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")

    def test_channel_b_hit_read_skill_perf_platformperf_and_zero_io(self):
        pcp_hook = str(HOOK_DIR / "post_compact_pointer.py")
        payload = {"hook_event_name": "UserPromptSubmit", "transcript_path": str(self.transcript),
                   "prompt": "请按 GPU6 同卡对称 ABBA 实机压测方案执行"}
        obj, _ = run_hook(pcp_hook, payload, env=self.env)
        hso = obj["hookSpecificOutput"]
        self.assertEqual(hso["hookEventName"], "UserPromptSubmit")
        self.assertIn("[perf-skill-route]", hso["additionalContext"])
        self.assertIn("- serving-performance: ~/Workspace/performance/.claude/skills/serving-performance/SKILL.md", hso["additionalContext"])
        rec = self.tel_records()[-1]
        self.assertEqual((rec["action"], rec["detail"], rec["skills"]),
                         ("skill_route_inject", "serving-performance", ["serving-performance"]))

        link_dir = self.dir / "realpath-test"
        link_dir.mkdir()
        link = link_dir / "SKILL.md"
        link.symlink_to("~/Workspace/skills/shared-skills/serving-performance/SKILL.md")
        self.write_tool_uses({"type": "tool_use", "name": "Read", "input": {"file_path": str(link)}})
        obj2, _ = run_hook(pcp_hook, payload, env=self.env)
        self.assertEqual(obj2, {})
        self.assertEqual(len(self.tel_records()), 1)

        # Native Skill (unscoped and performance:-scoped) also skips Channel B injection.
        for skill, prompt in (("serving-performance", "GPU6 ABBA 实机压测"),
                              ("performance:local-debug-helper", "请用 local-debug-helper 开发机起服")):
            self.write_tool_uses({"type": "tool_use", "name": "Skill", "input": {"skill": skill}})
            obj_s, _ = run_hook(pcp_hook, {"hook_event_name": "UserPromptSubmit", "transcript_path": str(self.transcript),
                                           "prompt": prompt}, env=self.env)
            self.assertEqual(obj_s, {}, skill)
        self.assertEqual(len(self.tel_records()), 1)

        self.transcript.write_text("", encoding="utf-8")
        obj3, _ = run_hook(pcp_hook, {"hook_event_name": "UserPromptSubmit", "transcript_path": str(self.transcript),
                                      "prompt": "用 perf_platformperf 查 PilotBench 的 GPU6 ABBA 数据"}, env=self.env)
        ctx = obj3["hookSpecificOutput"]["additionalContext"]
        self.assertIn("serving-performance", ctx)
        self.assertNotIn("perf_platform-cli:", ctx)

        before = len(self.tel_records())
        obj4, _ = run_hook(pcp_hook, {"hook_event_name": "UserPromptSubmit", "transcript_path": str(self.transcript),
                                      "prompt": "整理一下今天的工作日志"}, env=self.env)
        self.assertEqual(obj4, {})
        self.assertEqual(len(self.tel_records()), before)

        # Zero-hit on a >=15MB transcript must neither call _read_skills nor open the transcript.
        big = self.dir / "large_zero.jsonl"
        with open(big, "wb") as fh:
            fh.truncate(16 * 1024 * 1024 + 1)
        mod = load_module("pcp_zeroio", pcp_hook)
        real_open = builtins.open
        read_calls, open_calls = [], []
        def spy_open(file, *a, **kw):
            try: path = os.path.abspath(os.fspath(file))
            except TypeError: path = ""
            if path == str(big):
                open_calls.append(path)
                return io.BytesIO(b"")
            return real_open(file, *a, **kw)
        def spy_read(*a, **kw):
            read_calls.append((a, kw))
            return set()
        old_read = mod._read_skills
        mod._read_skills = spy_read
        try:
            with unittest.mock.patch.dict(
                os.environ,
                _isolated_env(OPS_TELEMETRY_PATH=str(self.telemetry), ORCA_AGENT_SESSION_ID=""),
                clear=True,
            ):
                with unittest.mock.patch("builtins.open", new=spy_open):
                    out = call_main_inproc(mod, {"hook_event_name": "UserPromptSubmit", "transcript_path": str(big),
                                                 "prompt": "整理一下今天的工作日志"})
        finally:
            mod._read_skills = old_read
        self.assertEqual(read_calls, [])
        self.assertEqual(open_calls, [])
        self.assertNotIn("[perf-skill-route]", out.get("hookSpecificOutput", {}).get("additionalContext", ""))
        self.assertNotIn("skill_route_inject", [r["action"] for r in self.tel_records()[before:]])

    def test_channel_b_merge_rollover_and_home_tail(self):
        mod = load_module("pcp_merge", str(HOOK_DIR / "post_compact_pointer.py"))
        prompt = "GPU6 实机压测"
        with unittest.mock.patch.dict(
            os.environ,
            _isolated_env(OPS_TELEMETRY_PATH=str(self.telemetry), ORCA_AGENT_SESSION_ID=""),
            clear=True,
        ):
            old_build, old_hb, old_ht = mod._build_message, mod._home_bot_dir, mod._consume_home_tail
            mod._build_message = lambda **kw: ("ROLLOVER_MSG", "home_hard")
            try:
                out = call_main_inproc(mod, {"hook_event_name": "UserPromptSubmit", "transcript_path": str(self.transcript),
                                             "prompt": prompt})
            finally:
                mod._build_message = old_build
            ctx = out["hookSpecificOutput"]["additionalContext"]
            self.assertTrue(ctx.startswith("ROLLOVER_MSG\n\n[perf-skill-route]"))
            recs = self.tel_records()
            self.assertIn(("skill_route_inject", "serving-performance"),
                          [(r["action"], r.get("detail")) for r in recs])
            self.assertIn(("inject", "home_hard"), [(r["action"], r.get("detail")) for r in recs])

            mod._build_message = lambda **kw: (None, "")
            mod._home_bot_dir = lambda: "/tmp/fake-bot"
            mod._consume_home_tail = lambda *a: ("TAIL_MSG", "home_tail:owner")
            try:
                out2 = call_main_inproc(mod, {"hook_event_name": "UserPromptSubmit", "transcript_path": str(self.transcript),
                                              "prompt": prompt})
            finally:
                mod._build_message, mod._home_bot_dir, mod._consume_home_tail = old_build, old_hb, old_ht
            ctx2 = out2["hookSpecificOutput"]["additionalContext"]
            self.assertTrue(ctx2.startswith("TAIL_MSG\n\n[perf-skill-route]"))
            self.assertIn(("inject", "home_tail:owner"),
                          [(r["action"], r.get("detail")) for r in self.tel_records()])

    def test_item412_l20_route_context_and_draft_preview_table(self):
        mod = load_module("pcp_item412_table", str(HOOK_DIR / "post_compact_pointer.py"))
        pre = mod._WORKER_PREAMBLE
        def worker(task):
            return pre + "\nYour coordinator:\n=== TASK ===\n" + task
        cases = [
            # Three production false-positive classes: draft/preview broadcasts and CI research background route.
            ("broadcast_draft_preview", worker(
                "你是「工作日定时事务播报」的后台独立出稿模拟验证会话（fast-model:max，阶段一预览验收，严禁投递或修改线上任何文件）。\n"
                "本次演练仅执行「第 2 步：Read 预采包 -> 单轮语义筛选、业务提炼与排版 -> Write 预览终稿」，严禁运行任何脚本。\n\n"
                "示例句：例如千川事项评论中顺带提到 CLI 自动升级，不得写成千川主线，千川主线仍是多 BS 对照与 L20 纯三版本 110 ms 压测。"
            ), []),
            ("broadcast_concise_preview", worker(
                "你是「工作日定时事务播报」的后台独立出稿模拟验证会话（fast-model:max，阶段一精炼修订预览轮，严禁投递或修改线上任何文件）。\n"
                "本次演练仅执行「第 2 步：Read 预采包 -> 单轮语义筛选、凝练提炼与排版 -> Write 预览终稿」，严禁运行任何 Bash/脚本工具！\n\n"
                "示例句：千川主线仍是多 BS 对照与 L20 纯三版本 110 ms 压测。"
            ), []),
            ("ci_research_background_route",
             "──── From: owner (handoff) ────\n"
             "Subject: Owner 约束补充：ci-platform 原生 CI 暂无 XPU 机器\n"
             "请确保本次调研与 Spec 严格分层：\n"
             "1. Issue #25（ci-platform 原生 CI 接入）：纯 CPU 轻量沙箱，绝不引入 XPU/实卡依赖；\n"
             "2. Issue #26（Core 引擎实卡 + OpenPerf 闭环）：明确归属远端 relay_host/L20 真机受控冒烟路线，不进 ci-platform 原生 CI。",
             []),
            ("l20_bare_no_intent", "在 L20 上做实验", []),
            ("l20_status_negative_mention", "状态同步：不包含 L20 BS18/38/58 性能结果或 perf_platform Perf", []),
            ("l20_plan_route_no_intent", "CI 规划：远端 relay_host/L20 真机受控冒烟路线", []),
            ("quoted_history", "> GPU7 L20 ABBA 实机压测\n请整理日志", []),
            ("fenced_history", "```\nGPU7 L20 ABBA 实机压测\n```\n请整理日志", []),
            ("review_reject", "[review:L2] 对 ABBA GPU7 实机压测结果做最终裁决", []),
            ("action_a3_reject", "[action:A3] 审查 GPU7 L20 实机压测", []),
            ("status_wrapper", "──── From: someone (status) ────\nGPU7 ABBA 实机压测", []),
            # Existing true positives and the must-keep read-only overload probe.
            ("abba", "执行 ABBA 实测", ["serving-performance"]),
            ("gpu6_symmetric_load", "请按 GPU6 同卡对称 ABBA 实机压测方案执行", ["serving-performance"]),
            ("l20_near_intent_line", "在 L20 上执行压测", ["serving-performance"]),
            ("l20_title_zone_intent", "[scope:medium][review:none]\n任务：L20 四臂最大吞吐复验", ["serving-performance"]),
            ("l20_bench_intent_line", "L20 benchmark 复验", ["serving-performance"]),
            ("cfe_probe_l20_context", worker(
                "[scope:medium][review:none][tier:T1|action:A1|m:fast-model-max] Erdos Pilot 过载保护 GPU 机本地过载压测轻量可行性只读探测\n\n"
                "## 绝对安全红线\n"
                "1. 绝对禁止干扰千川正在跑的 L20 压测（dispatch:ctx_example）。"
            ), ["serving-performance"]),
            ("bench_runner", "用 bench_runner 跑一次", ["serving-performance"]),
            ("jump_remote", "用 jump-remote-session 连远端", ["serving-performance"]),
            ("serving_name", "先读 serving-performance 再执行", ["serving-performance"]),
            ("local_serving_helper", "使用 local-debug-helper 开发机起服", ["local-debug-helper"]),
            ("broadcast_marker_with_real_load", "修复播报脚本后执行 GPU7 ABBA 实机压测", ["serving-performance"]),
        ]
        for label, prompt, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(sorted(mod._match_skills(prompt)), sorted(expected))

    def test_pilotbench_mr_governance_route_table(self):
        mod = load_module("pcp_pilotbench_table", str(HOOK_DIR / "post_compact_pointer.py"))

        def handoff(subject, body):
            return (
                "──── From: ORCA_SESSION_ID:00000000-0000-0000-0000-000000000000 "
                "(orca_session_id:00000000-0000-0000-0000-000000000000) (handoff) ────\n"
                f"Subject: {subject}\n{body}"
            )

        cases = [
            # Anonymized production false positives: bare pilotbench in MR/approval governance context.
            ("fp_owner_mr_approval_no_tag",
             "看下某同事最近和我的对话，基本都是 pilotbench 的提交要我通过，引导他以后直接找桥接机器人，"
             "他提的 mr 随便看看，没有极大问题或者极大优化点直接给合入。", []),
            ("fp_handoff_pilotbench_mr_authorization_tagged",
             handoff(
                 "[scope:small] 桥接层适配某同事 pilotbench MR 常设授权（readonly_guest 核查与必要放行）",
                 "某同事（含其代提的同路径 pilotbench 团队 MR）通过桥转发来的仓库A/仓库B 纯 pilotbench 工具 MR"
                 "（路径严限 inference/pilot/tools/pilotbench*），轻量看一眼 diff，"
                 "无极大问题或极大优化点即 Approve 并 Merge。",
             ), []),
            # Tagged governance negative: intent passes on perf words, first_content alone rejects.
            ("fp_scope_tag_pilotbench_mr_approval",
             "[scope:small] PilotBench MR 审批授权\n该 MR 改动 P99/QPS 压测 timeline 统计，请核对 diff 后 Approve 并 Merge。", []),
            # True perf_platform Perf positives keep routing on both normal and tagged/handoff entries.
            ("perf_platform_cli_explicit_with_pilotbench", "用 perf_platform-cli 查 PilotBench 工具状态", ["perf_platform-cli"]),
            ("perf_platform_cli_explicit_with_pilotbench_tagged",
             handoff("[scope:small] 用 perf_platform-cli 查 PilotBench 工具状态", "请执行只读查询。"), ["perf_platform-cli"]),
            ("pilotbench_perf_task_dataset", "在 PilotBench 上提交 Perf Task / 查 Perf Dataset", ["perf_platform-cli"]),
            ("pilotbench_load_timeline_no_tag", "PilotBench 压测任务 timeline", ["perf_platform-cli"]),
            ("pilotbench_load_timeline_scope_tagged", "[scope:small] PilotBench 压测任务 timeline", ["perf_platform-cli"]),
            ("pilotbench_load_timeline_handoff_subject",
             handoff("[scope:small] PilotBench 压测任务 timeline 对齐", "请按该任务继续整理结果。"), ["perf_platform-cli"]),
            ("perf_platformperf_mutual_exclusion_pilotbench", "用 perf_platformperf 查 PilotBench 压测任务 timeline", []),
            # Formal perf_platform Perf workflows from perf_platform-cli SKILL.md / A4 F1.
            ("pilotbench_perf_dataset_cli", "在 PilotBench 查 perf-dataset 列表", ["perf_platform-cli"]),
            ("pilotbench_perf_dataset_underscore", "PilotBench perf_dataset 版本对比", ["perf_platform-cli"]),
            ("pilotbench_perf_plurals_english",
             "select Perf Datasets, create and stop Perf Tasks in PilotBench, monitor Perf Jobs, export Timelines",
             ["perf_platform-cli"]),
            ("pilotbench_perf_tasks_jobs", "在 PilotBench 查看 Perf Tasks 和 Perf Jobs", ["perf_platform-cli"]),
            ("pilotbench_perf_platform_perf_compare", "用 PilotBench 跑 perf_platform Perf 对比两个模型", ["perf_platform-cli"]),
            ("pilotbench_benchmark_latency", "在 PilotBench 上跑 benchmark 看 TTFT/TPOT/P95 延迟", ["perf_platform-cli"]),
            ("pilotbench_perf_compare_tagged",
             "[scope:small] PilotBench 性能对比任务\n请拉取 Perf Task 123 的 QPS/P99 timeline", ["perf_platform-cli"]),
        ]
        for label, prompt, expected in cases:
            with self.subTest(label=label):
                got = sorted(mod._match_skills(prompt))
                self.assertEqual(got, sorted(expected))
                if not expected:
                    self.assertNotIn("perf_platform-cli", got)

        # F3: prove the tagged governance negative reaches _tagged_skill_allowed and is
        # rejected there; restoring the old tagged guard makes this table case fail.
        guarded_prompt = next(p for label, p, _ in cases if label == "fp_scope_tag_pilotbench_mr_approval")
        rz, intent = mod._actionable_prompt(guarded_prompt)
        self.assertEqual(mod._first_content_line(rz), "PilotBench MR 审批授权")
        self.assertTrue(mod._perf_platform_cli_allowed(intent))
        self.assertFalse(mod._perf_platform_cli_allowed(mod._first_content_line(rz)))
        orig_tagged = mod._tagged_skill_allowed
        calls = []

        def spy(name, first_content):
            result = orig_tagged(name, first_content)
            calls.append((name, first_content, result))
            return result

        mod._tagged_skill_allowed = spy
        try:
            self.assertEqual(mod._match_skills(guarded_prompt), [])
        finally:
            mod._tagged_skill_allowed = orig_tagged
        self.assertEqual(calls, [("perf_platform-cli", "PilotBench MR 审批授权", False)])

        def old_tagged_guard(name, first_content):
            if name != "perf_platform-cli":
                return orig_tagged(name, first_content)
            if not first_content:
                return False
            rx = next(r for n, r in mod.SKILL_RES if n == name)
            return bool(rx.search(first_content)) and not mod._perf_platformPERF_RE.search(first_content)

        mod._tagged_skill_allowed = old_tagged_guard
        try:
            mutated = mod._match_skills(guarded_prompt)
        finally:
            mod._tagged_skill_allowed = orig_tagged
        self.assertEqual(mutated, ["perf_platform-cli"])

    def test_channel_c_manual_poll_shadow_and_relay_host_health_allow(self):
        pbg_hook = str(HOOK_DIR / "pre_bash_guard.py")
        cmd = "while true; do sleep 1; nvidia-smi; done"
        obj, _ = run_hook(pbg_hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                     "transcript_path": str(self.transcript), "tool_input": {"command": cmd}}, env=self.env)
        hso = obj["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", hso)
        self.assertIn("serving-performance/SKILL.md", hso["additionalContext"])
        self.assertIn("local-debug-helper/SKILL.md", hso["additionalContext"])
        self.assertIn("ORCA_OWNER_OVERRIDE=1", hso["additionalContext"])
        self.assertNotIn("实操前先 Read", hso["additionalContext"])
        rec = [r for r in self.tel_records() if r["action"] == "skill_route_bash_shadow"][-1]
        self.assertEqual((rec["pattern"], rec["mode"]), ("manual_poll", "shadow"))
        obj_bg, _ = run_hook(pbg_hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                        "transcript_path": str(self.transcript),
                                        "tool_input": {"command": cmd, "run_in_background": True}}, env=self.env)
        self.assertIn("additionalContext", obj_bg["hookSpecificOutput"])
        self.assertNotIn("permissionDecision", obj_bg["hookSpecificOutput"])
        for safe in (
            "python3 /x/jump_session.py exec --session mlurelay_host --command 'bench qps nsys docker run component-a'",
            "sleep 2 && ps -ef",
        ):
            obj_s, _ = run_hook(pbg_hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                           "transcript_path": str(self.transcript), "tool_input": {"command": safe}}, env=self.env)
            self.assertNotIn("permissionDecision", obj_s.get("hookSpecificOutput", {}))
            self.assertNotIn("additionalContext", obj_s.get("hookSpecificOutput", {}))

    def test_channel_c_manual_poll_enforce_hint_scope_and_mlurelay_host(self):
        pbg_hook = str(HOOK_DIR / "pre_bash_guard.py")
        self.set_guard("ENFORCE")
        poll_payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "transcript_path": str(self.transcript),
                        "tool_input": {"command": "while true; do sleep 1; nvidia-smi; done"}}
        obj, _ = run_hook(pbg_hook, poll_payload, env=self.env)
        kind, reason = outcome(obj)
        self.assertEqual(kind, "deny")
        self.assertIn("serving-performance/SKILL.md", reason)
        self.assertIn("local-debug-helper/SKILL.md", reason)
        self.assertIn("while/for", reason)
        self.assertIn("sleep", reason)
        self.assertIn("ORCA_OWNER_OVERRIDE=1", reason)
        self.assertNotIn("实操前先 Read", reason)
        rec = self.tel_records()[-1]
        self.assertEqual((rec["action"], rec["rule"], rec["pattern"], rec["mode"]),
                         ("deny", "perf_skill_bash_gate", "manual_poll", "enforce"))

        for cmd in (
            "while sleep 5; do nvidia-smi; done",
            'while true; do for g in 0 1; do nvidia-smi -i "$g"; done; sleep 5; done',
            'while true; do grep -q "DONE" bench.log && break; tail -n 5 bench.log; sleep 10; done',
            'while true; do grep -q "done" bench.log && break; tail -n 5 bench.log; sleep 10; done',
        ):
            with self.subTest(cmd=cmd):
                obj_b1, _ = run_hook(pbg_hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                                "transcript_path": str(self.transcript), "tool_input": {"command": cmd}}, env=self.env)
                self.assertEqual(outcome(obj_b1)[0], "deny")
                rec_b1 = self.tel_records()[-1]
                self.assertEqual((rec_b1["pattern"], rec_b1["mode"]), ("manual_poll", "enforce"))

        for cmd in (
            'python3 /x/jump_session.py exec --session gpu6-n017 --command "while true; do sleep 5; nvidia-smi; done"',
            "python3 /x/jump_session.py exec --session gpu6-n017 --command 'while true; do sleep 5; nvidia-smi; done'",
            "bash -c 'while true; do sleep 5; nvidia-smi; done'",
        ):
            with self.subTest(cmd=cmd):
                obj_q, _ = run_hook(pbg_hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                               "transcript_path": str(self.transcript), "tool_input": {"command": cmd}}, env=self.env)
                self.assertEqual(outcome(obj_q)[0], "deny")
                rec_q = self.tel_records()[-1]
                self.assertEqual((rec_q["pattern"], rec_q["mode"]), ("manual_poll", "enforce"))

        self.write_tool_uses(
            {"type": "tool_use", "name": "Read", "input": {"file_path": "~/Workspace/performance/.claude/skills/serving-performance/SKILL.md"}},
            {"type": "tool_use", "name": "Read", "input": {"file_path": "~/Workspace/performance/.claude/skills/local-debug-helper/SKILL.md"}},
        )
        obj2, _ = run_hook(pbg_hook, poll_payload, env=self.env)
        kind2, reason2 = outcome(obj2)
        self.assertEqual(kind2, "deny")
        self.assertNotIn("实操前先 Read", reason2)

        generic = "for i in 1 2 3; do sleep 2; tail -n 20 build.log; done"
        obj3, _ = run_hook(pbg_hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                      "transcript_path": str(self.transcript), "tool_input": {"command": generic}}, env=self.env)
        self.assertEqual(outcome(obj3)[0], "rewrite")
        self.assertNotIn("additionalContext", obj3["hookSpecificOutput"])
        for session in ("--session=mlurelay_host", "--session mlurelay_host"):
            for cmd in (
                f'python3 /x/jump_session.py exec {session} --command "while true; do sleep 5; nvidia-smi; done"',
                f"python3 /x/jump_session.py exec {session} --command 'while true; do sleep 5; nvidia-smi; done'",
            ):
                with self.subTest(cmd=cmd):
                    obj4, _ = run_hook(pbg_hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                                  "transcript_path": str(self.transcript), "tool_input": {"command": cmd}}, env=self.env)
                    self.assertEqual(outcome(obj4)[0], "rewrite")
                    self.assertNotIn("additionalContext", obj4["hookSpecificOutput"])

    def test_item388_manual_poll_thresholds_lifecycle_and_strict_loops(self):
        pbg_hook = str(HOOK_DIR / "pre_bash_guard.py")
        mod = load_module("pbg_item388_poll", pbg_hook)
        poll_cases = [
            "sleep 20; nvidia-smi",
            "sleep 1m; nvidia-smi",
            "sleep 1h; nvidia-smi",
            "sleep 30; tail -n 5 /tmp/run.log",
            "sleep 20; python3 /x/jump_session.py exec --session s --command 'tail -n 2 log'",
            "sleep 20; python3 /x/jump_session.py status --session s; python3 /x/jump_session.py exec --session s --command 'tail -n 2 log'",
            "sleep 20; python3 /x/jump_session.py status --session s; tail -n 5 log",
            "python3 /x/jump_session.py exec --session s --command 'sleep 15; tail -n 2 log'",
            "python3 /x/jump_session.py exec --session s --command 'sleep 1m; nvidia-smi'",
            "python3 /x/jump_session.py exec --session s --command \"bash -c 'sleep 15; nvidia-smi'\"",
            "python3 /x/jump_session.py exec --session s --command \"nohup setsid bash -c 'sleep 15; tail -n 2 log'\"",
            "bash -c 'sleep 20; nvidia-smi'",
            "while true; do sleep 1; nvidia-smi; done",
            "while true; do sleep $D; nvidia-smi; done",
            "while true; do sleep 1; python3 /x/jump_session.py status --session s; done",
            "while true; do sleep 1; bash -c 'python3 /x/jump_session.py status --session s'; done",
            "while true; do sleep 1; done; nvidia-smi",
            "while true; do sleep 1; done; python3 /x/jump_session.py status --session s",
            'python3 /x/jump_session.py exec --session s --command "while true; do sleep 1; nvidia-smi; done"',
            "bash -c 'while true; do sleep 1; tail -n 5 bench.log; done'",
            "nohup setsid bash -c 'while true; do sleep 1; nvidia-smi; done'",
            "python3 /x/jump_session.py exec --session s --command \"nohup setsid bash -c 'while true; do sleep 1; nvidia-smi; done'\"",
            "cat > /tmp/w.sh <<'EOF'\nwhile true; do sleep 1; tail -n 1 log; done\nEOF\nsleep 2; cat /tmp/qc-status.log",
            "python3 /x/jump_session.py exec --session s --command 'while true; do sleep 1; tail -n 2 log; done'",
            "pgrep -af bench_runner; nohup bench_runner & sleep 20; ps -ef",
        ]
        allow_cases = [
            "sleep 19.9; nvidia-smi",
            "sleep 19; tail -n 5 log",
            "sleep $D; nvidia-smi",
            "sleep 20; echo done",
            "sleep 8; python3 /x/jump_session.py status --session s",
            "python3 -c 'cases=[\"while true; do sleep 1; nvidia-smi; done\"]'",
            "python3 /x/jump_session.py close --session s; sleep 1; python3 /x/jump_session.py status --session s",
            "setsid nohup python3 /x/jump_session.py open --session s > /tmp/o.log 2>&1 < /dev/null & echo started $!; sleep 6; python3 /x/jump_session.py status --session s | head -5",
            "sleep 25; python3 /x/jump_session.py status --session s",
            "sleep 25; bash -c 'python3 /x/jump_session.py status --session s'",
            "python3 /x/jump_session.py exec --session s --command 'sleep 14.9; tail -n 2 log'",
            "python3 /x/jump_session.py exec --session s --command \"bash -c 'sleep 14.9; tail -n 2 log'\"",
            "bash -c 'sleep 19.9; nvidia-smi'",
            "python3 /x/jump_session.py exec --session s --command 'sleep $N; tail -n 2 log'",
            "python3 /x/jump_session.py exec --session s --command 'sleep 2; pgrep -af bench_runner; ps -ef'",
            "pgrep -af bench_runner; nohup bench_runner & sleep 2; ps -ef",
            "pgrep -af bench_runner; pkill -TERM -f bench_runner; sleep 1; pkill -TERM -f bench_runner",
            "pgrep -af bench_runner; sleep 1; echo ok",
            "sleep 2 && ps -ef",
            "for i in 1 2 3; do sleep 2; tail -n 20 build.log; done",
            "for i in 1 2 3; do sleep 2; bash -c 'tail -n 20 build.log'; done",
        ]
        for cmd in poll_cases:
            with self.subTest(cmd=cmd, want="manual_poll"):
                self.assertTrue(mod._manual_poll(cmd))
                self.assertEqual(mod._perf_bash_pattern(cmd), "manual_poll")
        for cmd in allow_cases:
            with self.subTest(cmd=cmd, want="allow"):
                self.assertFalse(mod._manual_poll(cmd))
                self.assertNotEqual(mod._perf_bash_pattern(cmd), "manual_poll")

        lifecycle = "sleep 8; python3 /x/jump_session.py status --session s"
        obj, _ = run_hook(pbg_hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                     "transcript_path": str(self.transcript),
                                     "tool_input": {"command": lifecycle}}, env=self.env)
        self.assertEqual(outcome(obj)[0], "rewrite")
        self.assertNotIn("additionalContext", obj["hookSpecificOutput"])
        obj_p, _ = run_hook(pbg_hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                       "transcript_path": str(self.transcript),
                                       "tool_input": {"command": "sleep 20; nvidia-smi"}}, env=self.env)
        self.assertIn("additionalContext", obj_p["hookSpecificOutput"])
        rec = [r for r in self.tel_records() if r["action"] == "skill_route_bash_shadow"][-1]
        self.assertEqual((rec["pattern"], rec["mode"]), ("manual_poll", "shadow"))

    def test_channel_c_ci_poll_allow_and_mixed_keep_manual_poll(self):
        pbg_hook = str(HOOK_DIR / "pre_bash_guard.py")
        mod = load_module("pbg_ci_poll_allow", pbg_hook)
        allow_cases = [
            "for i in 1 2 3; do sleep 30; timeout 60 cli-tool --json ci-platform pipeline runs get -R org/repo --pipeline 'Unit Tests & Coverage' --run-id 1 > run_${i}.json; done",
            "while true; do sleep 30; gh run view 123 --json status,conclusion | head -c 200; done",
            "for i in 1 2; do sleep 25; gh pr checks 123 --watch; done",
            "for i in 1 2; do sleep 30; python3 '/x/ci_watch.py' status --repo org/repo; done",
            "for i in 1 2; do sleep 60; OUT=$(timeout 60 cli-tool --json ci-platform pipeline runs get --run-id 1); echo \"$(echo \"$OUT\" | head -1 | tail -c 200)\"; ACT=$(echo \"$OUT\" | tail -1); done",
        ]
        mixed_cases = [
            "while true; do sleep 30; cli-tool --json ci-platform pipeline runs get --run-id 1; nvidia-smi; done",
            "while true; do sleep 30; gh run view 123; cnmon; done",
            "for i in 1 2; do sleep 30; cli-tool --json ci-platform pipeline runs get --run-id 1; pgrep -af bench_runner; ps -ef; done",
            "for i in 1 2; do sleep 30; gh run view 123; python3 /x/jump_session.py status --session s | head -5; done",
            "while true; do sleep 30; cli-tool --json ci-platform pipeline runs get --run-id 1; ls /tmp/_pull/out; done",
            "while true; do sleep 30; gh run view 123; tail -n 5 /tmp/artifact.log; done",
            "for i in 1 2; do sleep 30; cli-tool --json ci-platform pipeline runs get --run-id 1; tail -n 5 /tmp/run.log; done",
            "for i in 1 2; do sleep 30; cli-tool --json ci-platform pipeline runs get --run-id 1; cat /tmp/tasks/id.output | tail -40; done",
            "for i in 1 2; do sleep 30; cli-tool --json ci-platform pipeline runs get --run-id 1; bash -c 'tail -n 5 log'; done",
            "for i in 1 2; do sleep 30; cli-tool --json ci-platform pipeline runs get --run-id 1; if grep -q READY /tmp/run.log; then break; fi; done",
            "for i in 1 2; do sleep 30; gh run view 123; OUT=$(tail -n 5 /tmp/run.log); echo \"$OUT\"; done",
            "sleep 30; echo 'cli-tool --json ci-platform pipeline runs get'; tail -n 5 /tmp/run.log",
            "# cli-tool --json ci-platform pipeline runs get\nsleep 30; tail -n 5 /tmp/run.log",
        ]
        for cmd in allow_cases:
            with self.subTest(cmd=cmd, want="allow"):
                self.assertFalse(mod._manual_poll(cmd))
                self.assertNotEqual(mod._perf_bash_pattern(cmd), "manual_poll")
        for cmd in mixed_cases:
            with self.subTest(cmd=cmd, want="manual_poll"):
                self.assertTrue(mod._manual_poll(cmd))
                self.assertEqual(mod._perf_bash_pattern(cmd), "manual_poll")

    def test_channel_c_read_and_native_skill_allow_unread_jump_enforce(self):
        pcp_hook = str(HOOK_DIR / "post_compact_pointer.py")
        pbg_hook = str(HOOK_DIR / "pre_bash_guard.py")
        self.set_guard("ENFORCE")
        jump = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "transcript_path": str(self.transcript),
                "tool_input": {"command": "python3 /x/jump_session.py exec --session gpu6-n017 --command 'bench --qps --nsys'"}}

        self.write_tool_uses({"type": "tool_use", "name": "Read",
                              "input": {"file_path": "~/Workspace/performance/.claude/skills/serving-performance/SKILL.md"}})
        obj, _ = run_hook(pbg_hook, jump, env=self.env)
        self.assertEqual(outcome(obj)[0], "rewrite")
        self.assertNotIn("additionalContext", obj["hookSpecificOutput"])

        for skill, prompt in (("serving-performance", "GPU6 ABBA 实机压测"),
                              ("performance:local-debug-helper", "请用 local-debug-helper 开发机起服")):
            self.write_tool_uses({"type": "tool_use", "name": "Skill", "input": {"skill": skill}})
            obj_c, _ = run_hook(pbg_hook, jump, env=self.env)
            self.assertEqual(outcome(obj_c)[0], "rewrite", skill)
            self.assertNotIn("additionalContext", obj_c["hookSpecificOutput"])
            obj_b, _ = run_hook(pcp_hook, {"hook_event_name": "UserPromptSubmit", "transcript_path": str(self.transcript),
                                           "prompt": prompt}, env=self.env)
            self.assertEqual(obj_b, {}, skill)

    def test_channel_c_any_one_stops_after_first_hit(self):
        mod = load_module("pcp_anyone", str(HOOK_DIR / "post_compact_pointer.py"))
        self.write_tool_uses(
            {"type": "tool_use", "name": "Skill", "input": {"skill": "serving-performance"}},
            {"type": "tool_use", "name": "Skill", "input": {"skill": "local-debug-helper"}},
        )
        names = ("serving-performance", "local-debug-helper")
        self.assertEqual(mod._read_skills(str(self.transcript), names, any_one=True), {"serving-performance"})
        self.assertEqual(mod._read_skills(str(self.transcript), names), set(names))

    def test_channel_c_unread_jump_shadow_enforce_and_override(self):
        pbg_hook = str(HOOK_DIR / "pre_bash_guard.py")
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "transcript_path": str(self.transcript),
                   "tool_input": {"command": "python3 /x/jump_session.py exec --session gpu6-n017 --command 'bench --qps --nsys'"}}
        obj, _ = run_hook(pbg_hook, payload, env=self.env)
        hso = obj["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", hso)
        self.assertIn("serving-performance/SKILL.md", hso["additionalContext"])
        rec = [r for r in self.tel_records() if r["action"] == "skill_route_bash_shadow"][-1]
        self.assertEqual((rec["pattern"], rec["mode"]), ("unread_perf_jump", "shadow"))

        self.set_guard("ENFORCE")
        obj_e, _ = run_hook(pbg_hook, payload, env=self.env)
        kind, reason = outcome(obj_e)
        self.assertEqual(kind, "deny")
        self.assertIn("serving-performance/SKILL.md", reason)
        self.assertIn("local-debug-helper/SKILL.md", reason)
        rec_e = self.tel_records()[-1]
        self.assertEqual((rec_e["action"], rec_e["rule"], rec_e["pattern"], rec_e["mode"]),
                         ("deny", "perf_skill_bash_gate", "unread_perf_jump", "enforce"))

        before = len(self.tel_records())
        env_override = dict(self.env, ORCA_OWNER_OVERRIDE="1")
        obj_o, _ = run_hook(pbg_hook, payload, env=env_override)
        self.assertNotIn("permissionDecision", obj_o.get("hookSpecificOutput", {}))
        self.assertNotIn("additionalContext", obj_o.get("hookSpecificOutput", {}))
        self.assertEqual(len(self.tel_records()), before)

    def test_item303_consume_home_tail_strip_preambles(self):
        mod = load_module("pcp_item303_tail", str(HOOK_DIR / "post_compact_pointer.py"))
        mem = self.dir / "bot_tail" / "memory"
        mem.mkdir(parents=True)
        old_jsonl = self.dir / "old_home.jsonl"

        def run(prompt):
            (mem / "last-home-tail.consumed.md").unlink(missing_ok=True)
            (mem / "last-home-tail.md").write_text(
                f"<!-- old_jsonl: {old_jsonl} | ts: now -->\nOwner: 上一轮问题\nBot: 上一轮回答\n",
                encoding="utf-8",
            )
            return mod._consume_home_tail(str(mem.parent), str(self.transcript), prompt)

        cases = [
            ("owner_orca_block",
             '[Orca: your other chats active in the last 48 h...]\n<<<\nchat:1 "[自动换新] test"\n>>>\n\n'
             "<system-reminder>x</system-reminder>\n\n你的home被清空了？",
             "home_tail:owner", False),
            ("owner_multi_blocks",
             "[Orca: your other chats active in the last 48 h...]\n<<<\nchat:1 chat\n>>>\n"
             "[Your MEMORY.md updated]\nChanged: a\n<<<\nb\n>>>\n\nOwner 提问",
             "home_tail:owner", False),
            ("wake_with_orca_prefix",
             "[Orca: your other chats active in the last 48 h...]\n<<<\nchat:1 chat\n>>>\n\n"
             "──── From: ORCA:BACKGROUND-TASKS (status) ────\nSubject: [自动换新] 上一轮 Home 交接卡已落盘",
             "home_tail:wake", True),
            ("wake_bare_tag", "[自动换新] 上一轮 Home 交接卡已落盘", "home_tail:wake", True),
            ("wake_side_chat", "ORCA:SIDE-CHAT: 检查状态", "home_tail:wake", True),
            ("owner_linked_skills",
             "[The skills from your linked projects are available below.]\nSkills from serving:\n- serving-performance\n\n你的home被清空了？",
             "home_tail:owner", False),
            ("owner_soul_no_fence",
             "[Your SOUL.md was updated; review and follow the new rules]\n# Utility\n核心原则\n"
             "## Never\n- 禁止越权\n\n你的home被清空了？",
             "home_tail:owner", False),
            ("wake_multi_memory_no_tag",
             "[Orca: your other chats active in the last 48 h...]\n<<<\nchat:1 ordinary\n>>>\n\n"
             "[Your memory/ files updated]\nChanged: a.md\n<<<\nhello\n>>>\nAdded: b.md\n<<<\nworld\n>>>\n\n"
             "──── From: ORCA_SESSION_ID:EXAMPLE (status) ────\nSubject: sync done",
             "home_tail:wake", True),
            ("owner_multi_memory",
             "[Orca: your other chats active in the last 48 h...]\n<<<\nchat:1 ordinary\n>>>\n\n"
             "[Your memory/ files updated]\nChanged: a.md\n<<<\nhello\n>>>\nAdded: b.md\n<<<\nworld\n>>>\n\n"
             "Owner 提问",
             "home_tail:owner", False),
        ]
        for name, prompt, want_detail, want_marker in cases:
            with self.subTest(name=name):
                msg, detail = run(prompt)
                self.assertEqual(detail, want_detail)
                self.assertEqual(mod.HOME_TAIL_MARKER in (msg or ""), want_marker)

    def test_item303_post_compact_pointer_home_soft(self):
        mod = load_module("pcp_item303_soft", str(HOOK_DIR / "post_compact_pointer.py"))
        with unittest.mock.patch.object(mod, "_is_home_carryover_only", return_value=False):
            for event, size_bytes, compacts, compact_start in (
                ("UserPromptSubmit", 4 * 1024 * 1024, 0, False),
                ("UserPromptSubmit", 1024, 1, False),
                ("SessionStart", 1024, 0, True),
            ):
                with self.subTest(event=event, size_bytes=size_bytes, compacts=compacts):
                    msg, detail = mod._build_message(
                        event=event, is_home=True, transcript_path=str(self.transcript),
                        size_bytes=size_bytes, compacts=compacts, is_compact_start=compact_start)
                    self.assertTrue(detail.startswith("home_soft:"), detail)
                    self.assertIn("严禁", msg)
                    self.assertIn("cron_cleanup_chats.py", msg)
                    self.assertNotIn("强制执行", msg)
                    self.assertNotIn("立刻执行 `orca bot new-chat`", msg)
                    if event == "SessionStart":
                        self.assertTrue(msg.startswith(f"[post_compact_pointer] Compaction #1 (`{self.transcript}`)."))

    def test_item303_pre_bash_guard_home_reset_gate_removed(self):
        pbg_hook = str(HOOK_DIR / "pre_bash_guard.py")
        root = self.dir / "orca_root"
        bot_dir = root / "bots" / "bot-4"
        bot_dir.mkdir(parents=True)
        db = root / "agent-session-domain.db"
        con = sqlite3.connect(db)
        try:
            con.execute("CREATE TABLE agent_session_records (session_id TEXT, record_json TEXT)")
            con.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                        ("home_ut", json.dumps({"conversationName": "Home", "launchDirectory": str(bot_dir)})))
            con.commit()
        finally:
            con.close()
        big = self.dir / "home_big.jsonl"
        with open(big, "wb") as fh:
            fh.truncate(8 * 1024 * 1024 + 1)
        self.guard.write_text(json.dumps({"home_reset_gate": "ENFORCE"}), encoding="utf-8")
        env = _isolated_env(
            ORCA_GUARD_ENFORCE_PATH=str(self.guard),
            ORCA_GUARD_ENFORCE_CONFIG=str(self.guard),
            ORCA_ROOT=str(root),
            ORCA_AGENT_SESSION_ID="home_ut",
            ORCA_AGENT_SESSION_DB=str(db),
            ORCA_ORCHESTRATION_DB=None,
            OPS_TELEMETRY_PATH=str(self.telemetry),
            ORCA_OWNER_OVERRIDE=None,
        )
        obj, _ = run_hook(pbg_hook, {"hook_event_name": "PreToolUse", "tool_name": "Bash",
                                     "transcript_path": str(big), "session_id": "home_ut",
                                     "tool_input": {"command": "echo ok"}}, env=env)
        kind = outcome(obj)[0] if obj else "allow"
        self.assertNotEqual(kind, "deny")


class TestArgusWriteGate(unittest.TestCase):
    DENY = "禁止擅自修改 review-bot 安全平台资产/漏洞状态（常设授权仅限 ci-platform MR 机器评论线程 Resolve，不包含 review-bot 资产写入）；确需操作请上报Planner取得 Owner 明确授权后使用 ORCA_OWNER_OVERRIDE=1"

    def _run(self, cmd, **env_extra):
        env_extra.setdefault("ORCA_OWNER_OVERRIDE", None)
        env_extra.setdefault("ORCA_GUARD_ENFORCE_CONFIG", "/dev/null")
        env_extra.setdefault("ORCA_GUARD_ENFORCE_PATH", "/dev/null")
        env_extra.setdefault("ORCA_AGENT_SESSION_ID", "")
        env_extra.setdefault("ORCA_TELEMETRY_DISABLE", "1")
        obj, _ = run_hook(BASH_HOOK, bash_payload(cmd), env=_isolated_env(**env_extra))
        return outcome(obj)

    def test_argus_write_commands_are_denied(self):
        verbs = (
            "update", "create", "delete", "add", "apply", "bind", "grant", "refresh",
            "save", "trigger", "waive", "approve", "reject", "ignore", "close", "set",
            "edit", "submit", "remove", "revoke", "mark", "resolve", "reopen", "modify", "patch",
        )
        cases = [
            "cli-tool review-bot native-security result update --id 501 --status confirmed",
            "cli-tool --json review-bot native-asset tag apply --asset-id 101 --tag-name demo",
            "cli-tool review-bot result update --id 1",
            "echo ok && cli-tool review-bot hybrid safe-url add --app-id 1",
            "cli-tool review-bot native-security exemption apply --task-id 401 --approve-type term",
            "echo ok ; cli-tool review-bot native-asset ci-platform delete --id 101",
            "echo ok || cli-tool review-bot native-asset permission grant --asset-id 101",
            "echo ok | cli-tool review-bot native-asset owner add --asset-id 101",
            "echo ok\ncli-tool review-bot openapi asset create --id 101",
            "FOO=1 /usr/local/bin/cli-tool --site cn --profile foo --format json --as user --jq .data review-bot hybrid ticket create --payload-json '{}'",
            "cli-tool --json review-bot native-asset ci-platform update --id 101",
            "cli-tool review-bot native-asset permission refresh --asset-id 101",
            "cli-tool review-bot hybrid gecko bind --app-id 1",
            "cli-tool review-bot hybrid jsb apply --platform h5",
            "cli-tool review-bot hybrid host-strategy apply --hosts 1000:sample-host",
            "cli-tool review-bot openapi save --id 1",
            "cli-tool review-bot openapi trigger --id 1",
            "cli-tool review-bot native-security result update --help && cli-tool --json review-bot native-asset tag apply --asset-id 101",
            "for id in 501 502; do cli-tool review-bot native-security result update --id \"$id\" --status confirmed; done",
            "while read -r id; do cli-tool review-bot native-security result update --id \"$id\"; done",
            "if true; then cli-tool review-bot native-security result update --id 501; fi",
            "if false; then echo ok; else cli-tool review-bot native-security result update --id 501; fi",
            "if cli-tool review-bot native-security result update --id 501; then echo ok; fi",
            "{ cli-tool review-bot native-security result update --id 501; }",
            "! cli-tool review-bot native-security result update --id 501",
            "cli-tool --json \\\n  review-bot native-security result update --id 501 --status confirmed",
            "cli-tool review-bot native-security result \\\n  update --id 501 --status confirmed",
            "cli-tool review-bot native-security result update \\\n  --id 501 --status confirmed",
            "cli-tool review-bot native-security result \"upd\\\nate\" --id 501",
            "echo ok \\\n  && cli-tool review-bot native-security result update --id 501",
            "# don't skip\ncli-tool review-bot native-security result update --id 501",
            "# see --help\ncli-tool review-bot native-security result update --id 501",
            "cli-tool review-bot native-security result update --id 501 # owner's fix",
            "cli-tool review-bot native-security result update --id 501 # see --help",
            "cli-tool review-bot native-security result update --url https://a.b/doc#frag # see --help",
            "cli-tool review-bot native-security result update --keyword \"# not --help\" --id 501",
        ] + [f"cli-tool review-bot native-asset ci-platform {v} --id 1" for v in verbs]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                kind, reason = self._run(cmd)
                self.assertEqual(kind, "deny", cmd)
                self.assertEqual(reason, self.DENY, cmd)

    def test_argus_owner_override_allows_writes(self):
        for cmd in (
            "ORCA_OWNER_OVERRIDE=1 cli-tool review-bot native-security result update --id 501",
            "echo ok && ORCA_OWNER_OVERRIDE=1 cli-tool review-bot native-asset tag apply --asset-id 101",
            "ORCA_OWNER_OVERRIDE=1 /usr/local/bin/cli-tool --json review-bot openapi asset delete --id 1",
            "ORCA_OWNER_OVERRIDE=1 cli-tool --json \\\n  review-bot native-security result update --id 501",
        ):
            with self.subTest(mode="inline", cmd=cmd):
                kind, val = self._run(cmd)
                self.assertEqual(kind, "rewrite", f"inline override must allow: {cmd}: {val!r}")
        for cmd in (
            "cli-tool review-bot native-security result update --id 501",
            "cli-tool --json review-bot native-asset delete --id 101",
        ):
            with self.subTest(mode="env", cmd=cmd):
                kind, val = self._run(cmd, ORCA_OWNER_OVERRIDE="1")
                self.assertEqual(kind, "rewrite", f"env override must allow: {cmd}: {val!r}")

    def test_argus_readonly_help_and_flag_values_are_allowed(self):
        read_only = (
            "list", "get", "detail", "show", "status", "search", "query", "view",
            "describe", "export", "user", "graph", "urls", "tree", "result",
            "issue-result", "scan-result", "task-result-branch", "task-result-default",
        )
        cases = [f"cli-tool review-bot native-asset {w}" for w in read_only] + [
            "cli-tool review-bot native-security result list --asset-id 101 --asset-type ci-platform",
            "cli-tool --json review-bot native-asset graph get --asset-id 101 --asset-type ci-platform",
            "cli-tool --as user --json review-bot native-security result update --help",
            "cli-tool review-bot native-security result update -h --yes",
            "cli-tool review-bot hybrid safe-url add --help",
            "cli-tool --json review-bot native-asset delete --help",
            "cli-tool --json review-bot hybrid host search --keyword update --platform h5",
            "cli-tool review-bot hybrid app list --search delete",
            "cli-tool review-bot hybrid host search --keyword=update --search=delete",
            "cli-tool review-bot native-asset ci-platform list --name update --tag-name delete",
            "echo ok && cli-tool review-bot native-security result list",
            "echo ok ; cli-tool review-bot native-security result list",
            "echo ok || cli-tool review-bot native-security result list",
            "echo ok | cli-tool review-bot native-security result list",
            "echo ok\ncli-tool review-bot native-security result list",
            "FOO=1 /path/to/cli-tool --json review-bot native-security result list",
            "cli-tool --site delete --profile update --format json --as create --jq trigger -j review-bot native-security result list",
            "cli-tool review-bot native-security result update --help && cli-tool review-bot native-asset graph get",
            'echo "cli-tool review-bot native-security result update"',
            "echo 'cli-tool review-bot hybrid safe-url add'",
            "printf '%s\\n' 'cli-tool review-bot native-asset delete'",
            "cli-tool review-bot native-asset list > update",
            "for id in 501 502; do cli-tool review-bot native-security result list --asset-id \"$id\"; done",
            "if true; then cli-tool review-bot native-security result list --asset-id 101; fi",
            "{ cli-tool review-bot native-security result list --asset-id 101; }",
            "cli-tool --json \\\n  review-bot native-security result list --asset-id 101",
            "cli-tool review-bot native-security result \\\n  list --asset-id 101",
            "echo ok \\\n  && cli-tool review-bot native-security result list --asset-id 101",
            "cli-tool review-bot native-security result 'upd\\\nate' --id 501",
            "cli-tool review-bot native-security result list --asset-id 101 # check update later",
            "cli-tool review-bot native-security result list --asset-id 101 # don't --help",
            "# check update later\ncli-tool review-bot native-security result list --asset-id 101",
            "cli-tool review-bot native-security result update --url https://a.b/doc#frag --help",
            "cli-tool review-bot native-security result list --url https://a.b/doc#update",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                kind, val = self._run(cmd)
                self.assertEqual(kind, "rewrite", f"must allow: {cmd}: {val!r}")


class TestHomeShadowGates(unittest.TestCase):
    """Item 460 P1 SHADOW rules: bare bot --to, duplicate reply msg_id, direct prod edits."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="item460_shadow_")
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.telemetry = self.dir / "telemetry.jsonl"
        self.state = self.dir / "shadow_state.json"
        self.mod = load_module("home_shadow_gates_ut", str(HOOK_DIR / "home_shadow_gates.py"))
        self.pbg = load_module("pre_bash_guard_shadow_ut", BASH_HOOK)
        self.sid = "sess_item460_shadow"

    def _env(self, **extra):
        return _isolated_env(
            OPS_TELEMETRY_PATH=str(self.telemetry),
            ORCA_HOME_SHADOW_STATE=str(self.state),
            ORCA_AGENT_SESSION_ID=self.sid,
            HOME=str(self.dir),
            **extra,
        )

    def _run_raw(self, cmd, env=None):
        data = json.dumps(bash_payload(cmd), ensure_ascii=False).encode("utf-8")
        proc = subprocess.run(
            [sys.executable, BASH_HOOK],
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10.0,
            env=env if env is not None else self._env(),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        stdout = proc.stdout.decode("utf-8", "replace").strip()
        return (json.loads(stdout) if stdout else {}), proc.stderr.decode("utf-8", "replace")

    def _shadow_records(self):
        if not self.telemetry.exists():
            return []
        out = []
        for line in self.telemetry.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("action") == "shadow_hit":
                out.append(rec)
        return out

    def _observe(self, cmd, *, sid=None, now=None, state_path=None):
        calls = []
        buf = io.StringIO()

        def tel_fn(action, saved=0, code=0, **extra):
            calls.append({"action": action, "saved": saved, "code": code, **extra})

        hits = self.mod.observe(
            cmd,
            {"session_id": sid or self.sid},
            sid or self.sid,
            tel=tel_fn,
            now=now,
            state_path=str(state_path or self.state),
            stream=buf,
            owner_override=self.pbg._owner_override,
            strip_heredocs=self.pbg._strip_heredocs,
            exec_tokens=self.pbg._exec_tokens,
            lex_segments=self.pbg._lex_segments,
        )
        return hits, calls, buf.getvalue()

    def test_bare_bot_to_shadow_table(self):
        positives = [
            "orca orchestration send --to bot:Planner --type handoff --subject s --body b",
            "orca orchestration send --to=bot:Utility --type question --subject s --body b",
            "env FOO=1 orca orchestration send --json --to bot:Planner --type handoff --subject s --body b",
            "orca orchestration send --to bot:Planner --type handoff --subject s --body b --json",
        ]
        for cmd in positives:
            with self.subTest(cmd=cmd):
                self.state.unlink(missing_ok=True)
                hits, calls, stderr = self._observe(cmd)
                self.assertEqual(hits, ["bare_bot_to_shadow"])
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["rule"], "bare_bot_to_shadow")
                self.assertEqual(calls[0]["mode"], "SHADOW")
                self.assertEqual(len(stderr.splitlines()), 1)
                self.assertIn("bare_bot_to_shadow", stderr)
        negatives = [
            "orca orchestration send --to bot:Planner --chat new --type handoff --subject s --body b",
            "orca orchestration send --to bot:Utility --chat=abc --type question --subject s --body b",
            "orca orchestration send --to bot:Planner --item 459 --type handoff --subject s --body b",
            "orca orchestration send --to=bot:Utility --item=459 --type handoff --subject s --body b",
            "orca orchestration send --to bot:测试员 --type handoff --subject s --body b",
            "orca orchestration send --to bot:测试员 --type handoff --subject s --body 'orca orchestration send --to bot:Utility --type handoff'",
            "orca orchestration send --to bot:测试员 --type handoff --subject s --body text orca orchestration send --to bot:Planner",
            "echo \"orca orchestration send --to bot:Planner --type handoff --subject s --body b\"",
            "orca orchestration send --to bot:Planner --type handoff --help --subject s --body b",
            "orca orchestration reply --to bot:Planner --id msg_1 --body b",
        ]
        for cmd in negatives:
            with self.subTest(cmd=cmd):
                hits, calls, stderr = self._observe(cmd)
                self.assertEqual(hits, [], f"unexpected hit for {cmd!r}")
                self.assertEqual(calls, [])
                self.assertEqual(stderr, "")

    def test_direct_prod_edit_shadow_table(self):
        positives = [
            "cp /tmp/x.py ~/.claude/hooks/pre_bash_guard.py",
            "cp /tmp/x.py ~/.claude/hooks/pre_bash_guard.py",
            "mv /tmp/x.py ~/.orca/bots/bot-4/scripts/cron_canary_gate.py",
            "install -m 644 /tmp/x.py ~/.orca/bots/bot-4/scripts/new_script.py",
            "echo 'x=1' > ~/.claude/hooks/foo.py",
            "printf x >> ~/.orca/bots/bot-4/scripts/foo.py",
            "cat > ~/.claude/hooks/foo.py <<'EOF'\nprint(1)\nEOF",
            "tee ~/.claude/hooks/foo.py < /tmp/input.txt",
            "sed -i 's/a/b/' ~/.claude/hooks/foo.py",
            "rm ~/.claude/hooks/foo.py",
            "cp /tmp/x.py \"$HOME/.claude/hooks/foo.py\"",
            "cp /tmp/x.py '${HOME}/.orca/bots/bot-4/scripts/foo.py'",
            "echo 'x=1' >~/.claude/hooks/foo.py",
            "echo 'x=1' >>~/.claude/hooks/foo.py",
            "cat >~/.claude/hooks/foo.py <<'EOF'\nprint(1)\nEOF",
            "printf x 1>~/.orca/bots/bot-4/scripts/foo.py",
            "printf x 1>>~/.orca/bots/bot-4/scripts/foo.py",
            "echo x &>~/.claude/hooks/foo.py",
            "echo x &> ~/.claude/hooks/foo.py",
            "cp /tmp/x.py ~/.claude/hooks/foo.py >/dev/null",
            "cp /tmp/x.py ~/.claude/hooks/foo.py 2>/dev/null",
            "cp /tmp/x.py ~/.claude/hooks/foo.py >/dev/null 2>&1",
            "rm </dev/null ~/.claude/hooks/foo.py",
        ]
        for cmd in positives:
            with self.subTest(cmd=cmd):
                self.state.unlink(missing_ok=True)
                hits, calls, stderr = self._observe(cmd)
                self.assertEqual(hits, ["direct_prod_edit_shadow"], f"missed {cmd!r}")
                self.assertEqual(calls[0]["rule"], "direct_prod_edit_shadow")
                self.assertEqual(calls[0]["mode"], "SHADOW")
                self.assertEqual(len(stderr.splitlines()), 1)
        negatives = [
            "python3 ~/.orca/bots/bot-4/scripts/deploy_script.py --tag item460 /tmp/x.py ~/.claude/hooks/foo.py",
            "python3 ~/.orca/bots/bot-4/scripts/deploy_script.py --tag item460 /tmp/x.py ~/.claude/hooks/foo.py",
            "~/.orca/bots/bot-4/scripts/deploy_script.py --tag item460 /tmp/x.py ~/.claude/hooks/foo.py",
            "cat ~/.claude/hooks/pre_bash_guard.py",
            "ls -la ~/.claude/hooks/",
            "grep -n foo ~/.claude/hooks/pre_bash_guard.py",
            "sha256sum ~/.orca/bots/bot-4/scripts/cron_canary_gate.py",
            "sed -n '1,20p' ~/.claude/hooks/pre_bash_guard.py",
            "cp ~/.claude/hooks/pre_bash_guard.py /tmp/backup.py",
            "head -5 ~/.orca/bots/bot-4/scripts/deploy_script.py",
            "git diff -- ~/.claude/hooks/pre_bash_guard.py",
            "echo \"cp /tmp/x.py ~/.claude/hooks/foo.py\"",
            "orca orchestration send --to bot:测试员 --body \"cp /tmp/x.py ~/.claude/hooks/foo.py\"",
            "cp /tmp/x.py /tmp/foo.py",
            "cp /tmp/x.py ~/.orca/bots/bot-4/scripts/foo.txt",
            "cp /tmp/x.py ~/.orca/bots/bot-3/scripts/foo.py",
            "python3 -c \"open('~/.claude/hooks/foo.py','w').write('x')\"",
            "cat ~/.claude/hooks/foo.py 2>/dev/null",
            "cat </dev/null ~/.claude/hooks/foo.py",
            "cp /tmp/x.py /tmp/foo.py 2>/dev/null",
        ]
        for cmd in negatives:
            with self.subTest(cmd=cmd):
                hits, calls, stderr = self._observe(cmd)
                self.assertEqual(hits, [], f"unexpected hit for {cmd!r}")
                self.assertEqual(calls, [])
                self.assertEqual(stderr, "")

    def test_dup_reply_msgid_key_window_and_cross_session(self):
        cmd = "orca orchestration reply --id msg_item460_dup --body 'done 终态'"
        hits, calls, stderr = self._observe(cmd, sid="sid-A", now=1000.0)
        self.assertEqual(hits, [])
        self.assertEqual(calls, [])
        self.assertEqual(stderr, "")
        # Same (session_id, msg_id) within 10 minutes -> 2nd hit.
        hits, calls, stderr = self._observe(cmd, sid="sid-A", now=1000.0 + 599.0)
        self.assertEqual(hits, ["dup_reply_msgid_shadow"])
        self.assertEqual(calls[0]["rule"], "dup_reply_msgid_shadow")
        self.assertEqual(len(stderr.splitlines()), 1)
        # Different session with same msg_id is independent (first reply, no hit).
        hits, _, _ = self._observe(cmd, sid="sid-B", now=1000.0 + 1.0)
        self.assertEqual(hits, [])
        # Different msg_id in same session is independent.
        hits, _, _ = self._observe("orca orchestration reply --id msg_item460_other --body ok", sid="sid-A", now=1000.0 + 2.0)
        self.assertEqual(hits, [])
        # A never-hit session's first reply does not collide with A's state.
        hits, _, _ = self._observe(cmd, sid="sid-B", now=1000.0 + 2.0)
        self.assertEqual(hits, ["dup_reply_msgid_shadow"])
        # Exact 10-minute boundary is expired (not a hit).
        state2 = self.dir / "boundary.json"
        hits, _, _ = self._observe(cmd, sid="sid-C", now=2000.0, state_path=state2)
        self.assertEqual(hits, [])
        hits, _, _ = self._observe(cmd, sid="sid-C", now=2600.0, state_path=state2)
        self.assertEqual(hits, [])
        # A second reply after the boundary resets the window and is tracked again.
        hits, _, _ = self._observe(cmd, sid="sid-C", now=2600.0 + 599.0, state_path=state2)
        self.assertEqual(hits, ["dup_reply_msgid_shadow"])
        # State file is bounded and expired entries are pruned.
        state3 = self.dir / "bounded.json"
        for i in range(140):
            hits, _, _ = self._observe(
                f"orca orchestration reply --id msg_item460_bound_{i} --body ok",
                sid=f"sid-bound-{i}", now=5000.0, state_path=state3,
            )
            self.assertEqual(hits, [])
        data = json.loads(state3.read_text(encoding="utf-8"))
        total = sum(len(v) for v in data["replies"].values())
        self.assertLessEqual(total, 128)
        self.assertGreater(total, 0)
        # Corrupt state fail-open: first observe never raises and never false-hits.
        corrupt = self.dir / "corrupt.json"
        corrupt.write_text("{not json", encoding="utf-8")
        hits, _, _ = self._observe(cmd, sid="sid-D", now=3000.0, state_path=corrupt)
        self.assertEqual(hits, [])
        # Unwritable state path fail-open.
        hits, _, _ = self._observe(cmd, sid="sid-E", now=3000.0, state_path=str(self.dir))
        self.assertEqual(hits, [])

    def test_shadow_rules_emit_telemetry_stderr_without_changing_decision(self):
        # bare_bot_to
        obj, stderr = self._run_raw("orca orchestration send --to bot:Planner --type handoff --subject s --body b")
        self.assertNotEqual(outcome(obj)[0], "deny")
        self.assertEqual(len(stderr.splitlines()), 1)
        self.assertIn("bare_bot_to_shadow", stderr)
        recs = self._shadow_records()
        self.assertEqual([r["rule"] for r in recs], ["bare_bot_to_shadow"])
        self.assertEqual(recs[0]["mode"], "SHADOW")
        self.assertEqual(recs[0]["component"], "pre_bash_guard")
        # direct_prod_edit
        direct_hits = [
            "cp /tmp/x.py ~/.claude/hooks/probe_never_executed.py",
            "echo 'x=1' >~/.claude/hooks/probe_never_executed.py",
            "printf x 1>~/.orca/bots/bot-4/scripts/probe_never_executed.py",
            "cp /tmp/x.py ~/.claude/hooks/probe_never_executed.py 2>/dev/null",
            "rm </dev/null ~/.claude/hooks/probe_never_executed.py",
        ]
        for cmd in direct_hits:
            self.telemetry.unlink(missing_ok=True)
            obj, stderr = self._run_raw(cmd)
            self.assertNotEqual(outcome(obj)[0], "deny", cmd)
            self.assertEqual(len(stderr.splitlines()), 1, (cmd, stderr))
            self.assertIn("direct_prod_edit_shadow", stderr)
            recs = self._shadow_records()
            self.assertEqual([r["rule"] for r in recs], ["direct_prod_edit_shadow"], cmd)
        self.telemetry.unlink(missing_ok=True)
        for cmd in (
            "cat ~/.claude/hooks/probe_never_executed.py",
            "cp /tmp/x.py /tmp/probe_never_executed.py",
            "python3 ~/.orca/bots/bot-4/scripts/deploy_script.py --tag item460 /tmp/x.py ~/.claude/hooks/probe.py",
        ):
            obj, stderr = self._run_raw(cmd)
            self.assertNotEqual(outcome(obj)[0], "deny", cmd)
            self.assertEqual(stderr, "", cmd)
        self.assertEqual(
            [r["rule"] for r in self._shadow_records() if r.get("rule") == "direct_prod_edit_shadow"], [])
        # dup_reply_msgid: first reply no hit, second reply hits.
        self.telemetry.unlink(missing_ok=True)
        reply = "orca orchestration reply --id msg_item460_hook --body ok"
        obj1, stderr1 = self._run_raw(reply)
        self.assertNotEqual(outcome(obj1)[0], "deny")
        self.assertEqual(stderr1, "")
        self.assertEqual(self._shadow_records(), [])
        obj2, stderr2 = self._run_raw(reply)
        self.assertNotEqual(outcome(obj2)[0], "deny")
        self.assertEqual(len(stderr2.splitlines()), 1)
        self.assertIn("dup_reply_msgid_shadow", stderr2)
        recs = self._shadow_records()
        self.assertEqual([r["rule"] for r in recs], ["dup_reply_msgid_shadow"])
        # Existing hard-deny decision is unchanged.
        objd, _ = self._run_raw("cli-tool review-bot native-security result update --id 501 --status confirmed")
        self.assertEqual(outcome(objd)[0], "deny")
        # Owner override suppresses new shadow hits (still never blocks).
        self.telemetry.unlink(missing_ok=True)
        for cmd in (
            "ORCA_OWNER_OVERRIDE=1 orca orchestration send --to bot:Planner --type handoff --subject s --body b",
            "ORCA_OWNER_OVERRIDE=1 cp /tmp/x.py ~/.claude/hooks/probe.py",
        ):
            obj, stderr = self._run_raw(cmd)
            self.assertNotEqual(outcome(obj)[0], "deny")
            self.assertEqual(stderr, "")
        self.assertEqual(self._shadow_records(), [])


class TestItem456PolicyGates(unittest.TestCase):
    FAST = "provider-primary/fast-model[1m]"
    REASON = "provider-secondary/reasoning-model[1m]"
    HINT = "进度只写 Item comment，不发 status 邮件唤醒对方高档位对话"

    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="item456_policy_")
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        (self.dir / "home").mkdir()
        (self.dir / "help").mkdir()
        self._n = 0

    def _run(self, cmd, *, guard=None, env_extra=None, db=None):
        self._n += 1
        guard_path = self.dir / f"guard_{self._n}.json"
        guard_path.write_text(json.dumps(guard or {}), encoding="utf-8")
        tel = self.dir / f"tel_{self._n}.jsonl"
        env = {k: v for k, v in _isolated_env().items() if not k.startswith("ORCA_")}
        env.update({
            "HOME": str(self.dir / "home"),
            "OPS_TELEMETRY_PATH": str(tel),
            "ORCA_GUARD_ENFORCE_CONFIG": str(guard_path),
            "ORCA_AGENT_SESSION_ID": "item456_test",
            "CLI_HELP_CACHE_DIR": str(self.dir / "help"),
        })
        if db is not None:
            env["ORCA_ORCHESTRATION_DB"] = str(db)
        if env_extra:
            env.update(env_extra)
        payload = {"session_id": "item456_test", "tool_name": "Bash", "tool_input": {"command": cmd}}
        proc = subprocess.run(
            [sys.executable, BASH_HOOK],
            input=json.dumps(payload, ensure_ascii=False),
            text=True, capture_output=True, env=env, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        obj = json.loads(proc.stdout.strip() or "{}")
        kind, val = outcome(obj) if obj else ("allow", None)
        if kind == "rewrite":
            kind, val = "allow", None
        records = []
        if tel.exists():
            records = [json.loads(line) for line in tel.read_text(encoding="utf-8").splitlines() if line.strip()]
        return kind, val, proc.stderr, records

    @staticmethod
    def _has(records, rule, **fields):
        return any(all(r.get(k) == v for k, v in fields.items()) for r in records if r.get("rule") == rule)

    @staticmethod
    def _record(records, rule, **fields):
        return next((r for r in records if r.get("rule") == rule and all(r.get(k) == v for k, v in fields.items())), None)

    def _make_real_schema_db(self):
        node = os.environ.get("NODE_BIN") or shutil.which("node") or os.path.expanduser("~/.local/bin/node")
        if not node or not os.path.exists(node):
            self.skipTest("node:sqlite unavailable")
        db = self.dir / "orchestration.sqlite"
        sql = """
CREATE TABLE messages (id TEXT PRIMARY KEY, payload TEXT, subject TEXT, type TEXT);
CREATE TABLE bot_groups (id TEXT PRIMARY KEY, record TEXT);
CREATE TRIGGER bot_groups_keep_remoteMembers AFTER UPDATE ON bot_groups
BEGIN SELECT OLD.record -> '$.remoteMembers'; END;
INSERT INTO messages(id,payload,subject,type) VALUES
 ('m_bot','{"botRequest":{"from":"bot:Lead"}}','进度同步','handoff'),
 ('m_bot_formal','{"botAnswer":{"status":"blocked"}}','Item 2','question'),
 ('m_nonbot','{"taskId":"task_1"}','worker_done','worker_done');
"""
        js = ("const{DatabaseSync}=require('node:sqlite');const d=JSON.parse(require('fs').readFileSync(0,'utf8'));"
              "const db=new DatabaseSync(d.p);db.exec(d.sql);db.close();")
        proc = subprocess.run(
            [node, "-e", js], input=json.dumps({"p": str(db), "sql": sql}),
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr[-400:])
        if sqlite3.sqlite_version_info < (3, 38, 0):
            with self.assertRaises(sqlite3.DatabaseError):
                con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                try:
                    con.execute("SELECT 1 FROM messages").fetchone()
                finally:
                    con.close()
        return db

    def test_m1_create_edit_and_fast_pair_contract(self):
        ft = self.FAST
        cases = [
            ("create_ok", f"orca automations create --name a --model {ft} --effort max", "allow", None),
            ("create_missing_model", "orca automations create --name a --effort max", "deny", "--model"),
            ("create_empty_effort", f"orca automations create --name a --model={ft} --effort=", "deny", "非空"),
            ("create_runs_chat", f"orca automations create --name a --runs-in=chat --model {ft} --effort max", "deny", "--runs-in new"),
            ("create_fast_high", f"orca automations create --name a --model {ft} --effort high", "deny", "max"),
            ("edit_model_only", f"orca automations edit id1 --model {ft}", "deny", "非空"),
            ("edit_effort_only", "orca automations edit id1 --effort high", "deny", "非空"),
            ("edit_agent_missing_pair", "orca automations edit id1 --agent bot", "deny", "非空"),
            ("edit_agent_pair_ok", f"orca automations edit id1 --agent bot --model {ft} --effort max", "allow", None),
            ("edit_pure_disabled", "orca automations edit id1 --disabled", "allow", None),
            ("edit_fast_high", f"orca automations edit id1 --model {ft} --effort high", "deny", "max"),
            ("generic_fast_missing_effort", f"orca bot set --model {ft}", "deny", "max"),
        ]
        for name, cmd, expected, needle in cases:
            with self.subTest(name=name):
                kind, val, _, recs = self._run(cmd)
                self.assertEqual(kind, expected, val)
                if needle:
                    self.assertIn(needle, val)
                self.assertTrue(self._has(recs, "automations_model_gate", decision=expected))
                self.assertFalse(self._has(recs, "worker_action_model_gate"))

    def test_m2_worker_contract(self):
        ft, rt = self.FAST, self.REASON
        cases = [
            ("a0_fast_max", f"orca orchestration worker-start --task-title '[action:A0] script' --model {ft} --effort max", "allow", None),
            ("a0_fast_high", f"orca orchestration worker-start --task-title '[action:A0] script' --model {ft} --effort high", "deny", "max"),
            ("a0_reason_high", f"orca orchestration worker-start --task-title '[action:A0] script' --model {rt} --effort high", "allow", None),
            ("a1_fast_max", f"orca orchestration worker-start --task-title '[action:A1] collect' --model {ft} --effort max", "allow", None),
            ("a2_fast_max", f"orca orchestration worker-start --task-title '[scope:small][action:A2] work' --model {ft} --effort max", "allow", None),
            ("a2_high", f"orca orchestration worker-start --task-title '[action:A2] work' --model {ft} --effort high", "deny", "A1/A2 Worker"),
            ("a2_missing_model", "orca orchestration worker-start --task-title '[action:A2] work' --effort max", "deny", "A1/A2 Worker"),
            ("a5_fast_max", f"orca orchestration worker-start --task-title '[action:A5] summarize' --model {ft} --effort max", "allow", None),
            ("a5_reason_high", f"orca orchestration worker-start --task-title '[action:A5] summarize' --model {rt} --effort high", "deny", "max"),
            ("a3_direct", f"orca orchestration worker-start --task-title '[action:A3] review' --model {ft} --effort max", "deny", "禁止手写"),
            ("a4_direct", f"orca orchestration worker-start --task-title '[action:A4] verify' --model {rt} --effort high", "deny", "禁止手写"),
            ("tier_tag", f"orca orchestration worker-start --task-title '[tier:T2|action:A2|m:fast-model-max] work' --model {ft} --effort max", "allow", None),
            ("missing_tag", f"orca orchestration worker-start --task-title 'no tag' --model {ft} --effort max", "deny", "action"),
            ("review_intent_no_tag", f"orca orchestration worker-start --task-title '审阅包' --model {ft} --effort max", "deny", "禁止手写"),
            ("a0_review_word_preserved", f"orca orchestration worker-start --task-title '[action:A0] 采集审阅包' --model {ft} --effort max", "deny", "禁止手写"),
        ]
        for name, cmd, expected, needle in cases:
            with self.subTest(name=name):
                kind, val, _, recs = self._run(cmd)
                self.assertEqual(kind, expected, val)
                if needle:
                    self.assertIn(needle, val)
                self.assertTrue(self._has(recs, "worker_action_model_gate", decision=expected))
                self.assertFalse(self._has(recs, "automations_model_gate"))

    def test_worker_mode_compatibility_and_single_entry(self):
        wrong = f"orca orchestration worker-start --task-title '[action:A2] work' --model {self.REASON} --effort high"
        kind, val, _, recs = self._run(wrong, guard={"worker_action_model_gate": "SHADOW"})
        self.assertEqual(kind, "allow", val)
        self.assertTrue(self._has(recs, "worker_action_model_gate", action="shadow_hit", mode="SHADOW", decision="allow", would_block=True))
        self.assertFalse(self._has(recs, "a1_a2_model_route"))
        self.assertFalse(self._has(recs, "worker_action_model_gate", action="enforce_block"))

        kind, val, _, recs = self._run(wrong, guard={"a1_a2_model_route": "SHADOW"})
        self.assertEqual(kind, "allow", val)
        self.assertTrue(self._has(recs, "worker_action_model_gate", action="shadow_hit", mode="SHADOW", would_block=True))

        kind, val, _, recs = self._run(
            wrong,
            guard={"a1_a2_model_route": "ENFORCE", "worker_action_model_gate": "ENFORCE"},
            env_extra={"ORCA_A1A2_GUARD_MODE": "shadow"},
        )
        self.assertEqual(kind, "allow", val)
        self.assertTrue(self._has(recs, "worker_action_model_gate", action="shadow_hit", mode="SHADOW", would_block=True))
        self.assertFalse(self._has(recs, "a1_a2_model_route"))

        fast_wrong = f"orca orchestration worker-start --task-title '[action:A2] work' --model {self.FAST} --effort high"
        kind, val, _, recs = self._run(
            fast_wrong,
            guard={"worker_action_model_gate": "SHADOW", "a1_a2_model_route": "SHADOW", "automations_model_gate": "ENFORCE"},
        )
        self.assertEqual(kind, "allow", val)
        self.assertTrue(self._has(recs, "worker_action_model_gate", action="shadow_hit", mode="SHADOW", would_block=True))
        self.assertFalse(self._has(recs, "automations_model_gate"))

        kind, val, _, recs = self._run(
            f"orca orchestration worker-start --task-title '[action:A3] review' --model {self.FAST} --effort max",
            guard={"worker_action_model_gate": "SHADOW"},
        )
        self.assertEqual(kind, "deny", val)
        self.assertIn("禁止手写", val)
        self.assertTrue(self._has(recs, "worker_action_model_gate", action="enforce_block", mode="ENFORCE", decision="deny"))

    def test_legacy_deny_a_b_d_f_preserved(self):
        reg = self.dir / "review_dispatches.json"
        reg.write_text(json.dumps({"abc": {"role": "a4", "round": 3}}), encoding="utf-8")
        cases = [
            ("deny_a", "orca orchestration send --to bot:Lead --type handoff --subject '[review:auto] x' --body 'x'", "开发派单已废弃", None),
            ("deny_b", "orca orchestration send --to bot:Lead --type handoff --subject 'Item 1' --body 'no scope'", "必须携带", None),
            ("deny_d", "orca orchestration send --to dispatch:abc --type handoff --subject '[scope:small] x' --body 'x'", "3 轮上限", {"ORCA_REVIEW_DISPATCHES": str(reg)}),
            ("deny_f", "orca orchestration send --to bot:Utility --subject '每日复盘已出' --body '每日复盘正文'", "禁止绕过 cron_daily_stage1.py", None),
        ]
        for name, cmd, needle, env_extra in cases:
            with self.subTest(name=name):
                kind, val, _, _ = self._run(cmd, env_extra=env_extra)
                self.assertEqual(kind, "deny", val)
                self.assertIn(needle, val)

    def test_m3_mail_modes_and_real_schema_reply(self):
        db = self._make_real_schema_db()
        hint = self.HINT
        status_send = "orca orchestration send --to bot:Lead --type status --subject '[status] progress' --body 'step 1'"
        kind, val, err, recs = self._run(status_send)
        self.assertEqual(kind, "allow", val)
        self.assertEqual(err.count(hint), 1)
        self.assertTrue(self._has(recs, "mail_status_flood_gate", action="shadow_hit", mode="SHADOW", decision="allow", would_block=True))

        kind, val, err, recs = self._run("orca orchestration send --to bot:Lead --type status --subject '已接单，遇阻塞待决策' --body 'blocked'")
        self.assertEqual(kind, "allow", val)
        self.assertNotIn(hint, err)
        self.assertTrue(self._has(recs, "mail_status_flood_gate", action="allow", decision="allow"))
        self.assertFalse(self._has(recs, "mail_status_flood_gate", action="shadow_hit"))

        kind, val, _, recs = self._run(status_send, guard={"mail_status_flood_gate": "ENFORCE"})
        self.assertEqual(kind, "deny", val)
        self.assertIn(hint, val)
        self.assertTrue(self._has(recs, "mail_status_flood_gate", action="enforce_block", mode="ENFORCE", decision="deny"))

        reply = "orca orchestration reply --id m_bot --body '已收到，处理中'"
        kind, val, err, recs = self._run(reply, db=db)
        self.assertEqual(kind, "allow", val)
        self.assertEqual(err.count(hint), 1)
        rec = self._record(recs, "mail_status_flood_gate", action="shadow_hit", mode="SHADOW", decision="allow", would_block=True)
        self.assertIsNotNone(rec)
        self.assertIn("reply_bot=m_bot", rec.get("detail", ""))

        kind, val, _, recs = self._run(reply, guard={"mail_status_flood_gate": "ENFORCE"}, db=db)
        self.assertEqual(kind, "deny", val)
        self.assertIn(hint, val)
        self.assertTrue(self._has(recs, "mail_status_flood_gate", action="enforce_block", mode="ENFORCE", decision="deny"))

        kind, val, err, recs = self._run(
            "orca orchestration reply --id m_bot_formal --body '已接单，遇阻塞待决策'",
            guard={"mail_status_flood_gate": "ENFORCE"}, db=db,
        )
        self.assertEqual(kind, "allow", val)
        self.assertNotIn(hint, err)
        self.assertTrue(self._has(recs, "mail_status_flood_gate", action="allow", decision="allow"))

        kind, val, err, recs = self._run("orca orchestration reply --id m_nonbot --body '收到'", db=db)
        self.assertEqual(kind, "allow", val)
        self.assertNotIn(hint, err)
        self.assertFalse(self._has(recs, "mail_status_flood_gate"))

    def test_owner_override_m1_m2_m3(self):
        cases = [
            ("m1", "ORCA_OWNER_OVERRIDE=1 orca automations create --name a --effort max", "automations_model_gate"),
            ("m2", "ORCA_OWNER_OVERRIDE=1 orca orchestration worker-start --task-title 'no tag'", "worker_action_model_gate"),
            ("m3", "ORCA_OWNER_OVERRIDE=1 orca orchestration send --to bot:Lead --type status --subject '[status] x' --body 'ok'", "mail_status_flood_gate"),
        ]
        for name, cmd, rule in cases:
            with self.subTest(name=name):
                kind, val, err, recs = self._run(cmd, guard={"mail_status_flood_gate": "ENFORCE"})
                self.assertEqual(kind, "allow", val)
                self.assertTrue(self._has(recs, rule, action="allow", decision="allow", reason="owner_override", override=True))
                self.assertFalse(self._has(recs, rule, action="enforce_block"))

    def _seed_broadcast_host_root(self, *, state=None, no_item=None, records=None, raw_state=None, worktrees=None, raw_worktree=None):
        root = self.dir / "orca"
        (root / "bots" / "bot" / "patrol").mkdir(parents=True, exist_ok=True)
        (root / "state").mkdir(parents=True, exist_ok=True)
        sp = root / "bots" / "bot" / "patrol" / "hourly_broadcast_state.json"
        if raw_state is not None: sp.write_text(raw_state, encoding="utf-8")
        elif state is not None: sp.write_text(json.dumps(state), encoding="utf-8")
        elif sp.exists(): sp.unlink()
        np = root / "state" / "no_item_chat_ids.json"
        if no_item is not None: np.write_text(json.dumps(no_item), encoding="utf-8")
        elif np.exists(): np.unlink()
        db = root / "agent-session-domain.db"
        if db.exists(): db.unlink()
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE agent_session_records (session_id TEXT PRIMARY KEY, record_json TEXT NOT NULL)")
        for sid, rec in (records or {}).items():
            con.execute("INSERT INTO agent_session_records VALUES (?, ?)", (sid, rec if isinstance(rec, str) else json.dumps(rec)))
        con.commit(); con.close()
        payload = raw_worktree if raw_worktree is not None else json.dumps({"ok": True, "result": {"worktrees": worktrees or []}})
        fake = root / "fake-orca"; fake.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write({payload!r})\n", encoding="utf-8"); fake.chmod(0o755)
        return {"ORCA_ROOT": str(root), "ORCA_AGENT_SESSION_DB": str(db), "ORCA_CLI_COMMAND": str(fake)}

    def test_broadcast_item_host_gate_structured_matrix(self):
        env = self._seed_broadcast_host_root(
            state={"chatId": "chat-bc"}, no_item={"chatIds": ["chat-n1"], "chat-n2": True},
            records={"chat-marker": {"conversationName": "[chat:broadcast] 22:00"}, "chat-ok": {"conversationName": "普通项目对话"}},
            worktrees=[{"agents": [
                {"orcaSessionId": "chat-auto", "botLatestRequest": {"from": "automation", "name": "SLA复检"}, "conversationName": "Utility"},
                {"orcaSessionId": "chat-person", "botLatestRequest": {"from": "person", "name": "owner"}}]}],
        )
        base = "orca bot item add --title t"
        hits = [("chat-bc", "hourly_broadcast_state"), ("chat-n1", "no_item_chat_ids"), ("chat-n2", "no_item_chat_ids"),
                ("chat-auto", "automation_session"), ("chat-marker", "broadcast_conversation_prefix")]
        for chat, reason in hits:
            with self.subTest(hit=chat):
                kind, val, _, recs = self._run(f"{base} --chat {chat}", env_extra=env)
                self.assertEqual(kind, "allow", val)
                self.assertTrue(self._has(recs, "broadcast_item_host_gate", action="shadow_hit", mode="SHADOW", decision="allow", would_block=True, chat_id=chat, reason=reason), recs)
                kind, val, _, recs = self._run(f"{base} --chat {chat}", guard={"broadcast_item_host_gate": "ENFORCE"}, env_extra=env)
                self.assertEqual(kind, "deny", val)
                self.assertIn("--chat new", val)
                self.assertTrue(self._has(recs, "broadcast_item_host_gate", action="enforce_block", mode="ENFORCE", decision="deny", chat_id=chat, reason=reason))
        allowed = [
            f"{base} --chat chat-ok", f"{base} --chat new", f"{base} --chat chat-bc --for bot:Lead",
            f"{base} --chat chat-bc --chat new", f"{base} --chat chat-bc --chat chat-ok",
            f"{base} --chat=chat-ok", f"{base} --chat chat:chat-ok", f"{base} --chat orca_session_id:chat-ok",
            f"{base} --chat chat:orca_session_id:chat-ok", f"{base} --chat chat-person",
            f"{base} --help --chat chat-bc", "orca bot item list --chat chat-bc",
        ]
        for command in allowed:
            with self.subTest(allow=command):
                kind, val, _, recs = self._run(command, env_extra=env)
                self.assertEqual(kind, "allow", val)
                self.assertFalse(self._has(recs, "broadcast_item_host_gate"), recs)
        for command, chat_id, expected_hit in (
            (f"{base} --chat chat:chat-bc", "chat-bc", True),
            (f"{base} --chat orca_session_id:chat-bc", "chat-bc", True),
            (f"{base} --chat chat:orca_session_id:chat-bc", "chat-bc", True),
            (f"{base} --chat orca_session_id:chat:chat-bc", "chat-bc", True),
            (f"{base} --chat=chat-bc", "chat-bc", True),
            (f"{base} --chat chat-ok --chat chat-bc", "chat-bc", True),
            (f"{base} --chat chat-bc --chat chat-ok", "chat-ok", False),
            (f"{base} --for bot:Lead --chat chat-bc", "chat-bc", False),
        ):
            with self.subTest(prefix=command):
                kind, val, _, recs = self._run(command, env_extra=env)
                self.assertEqual(kind, "allow", val)
                self.assertEqual(self._has(recs, "broadcast_item_host_gate", action="shadow_hit", chat_id=chat_id), expected_hit, recs)
        kind, val, _, recs = self._run(base, env_extra={**env, "ORCA_AGENT_SESSION_ID": "chat-bc"})
        self.assertEqual(kind, "allow", val)
        self.assertTrue(self._has(recs, "broadcast_item_host_gate", action="shadow_hit", chat_id="chat-bc", reason="hourly_broadcast_state"))
        kind, val, _, recs = self._run(base, env_extra={**env, "ORCA_AGENT_SESSION_ID": "chat-ok"})
        self.assertEqual(kind, "allow", val)
        self.assertFalse(self._has(recs, "broadcast_item_host_gate"))

    def test_broadcast_item_host_gate_fail_open_and_owner_override(self):
        cmd = "orca bot item add --title t --chat chat-x"
        env = self._seed_broadcast_host_root(raw_state="{broken")
        kind, val, _, recs = self._run(cmd, guard={"broadcast_item_host_gate": "ENFORCE"}, env_extra=env)
        self.assertEqual(kind, "allow", val)
        errs = [r for r in recs if r.get("rule") == "broadcast_item_host_gate" and r.get("action") == "shadow_error"]
        self.assertEqual(len(errs), 1)
        self.assertEqual((errs[0].get("decision"), errs[0].get("would_block")), ("allow", False))
        env = self._seed_broadcast_host_root(state={"chatId": "other"}, records={"chat-x": "{not-json"})
        kind, val, _, recs = self._run(cmd, guard={"broadcast_item_host_gate": "ENFORCE"}, env_extra=env)
        self.assertEqual(kind, "allow", val)
        self.assertEqual(len([r for r in recs if r.get("rule") == "broadcast_item_host_gate" and r.get("action") == "shadow_error"]), 1)
        env = self._seed_broadcast_host_root(state={"chatId": "other"}, raw_worktree="{broken")
        kind, val, _, recs = self._run(cmd, guard={"broadcast_item_host_gate": "ENFORCE"}, env_extra=env)
        self.assertEqual((kind, len([r for r in recs if r.get("rule") == "broadcast_item_host_gate" and r.get("action") == "shadow_error"])), ("allow", 1))
        env = self._seed_broadcast_host_root(state={"chatId": "other"})
        Path(env["ORCA_AGENT_SESSION_DB"]).unlink()
        kind, val, _, recs = self._run(cmd, env_extra=env)
        self.assertEqual(kind, "allow", val)
        self.assertEqual(len([r for r in recs if r.get("rule") == "broadcast_item_host_gate" and r.get("action") == "shadow_error"]), 1)
        env = self._seed_broadcast_host_root(state={"chatId": "chat-x"})
        for command, extra in ((cmd, {"ORCA_OWNER_OVERRIDE": "1"}), ("ORCA_OWNER_OVERRIDE=1 " + cmd, {})):
            with self.subTest(override=command):
                kind, val, _, recs = self._run(command, guard={"broadcast_item_host_gate": "ENFORCE"}, env_extra={**env, **extra})
                self.assertEqual(kind, "allow", val)
                self.assertFalse(self._has(recs, "broadcast_item_host_gate"), recs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
