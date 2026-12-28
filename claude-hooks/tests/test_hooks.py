#!/usr/bin/env python3
"""Table-driven contract tests for Item 197 candidate Claude Code hooks.

Covers Read rendered-`cat -n` slice/unsliced accounting, suggestion
self-consistency, anti-deadlock/duplicate/whitelist boundaries, and Bash
env-shell orca/for-loop/compound, cat/sed/rg, git/orca/JSON-CLI/trailing-2>&1/
injection boundaries through the real subprocess PreToolUse JSON contract.
Also executes wrapped commands in a temp directory to verify bash syntax,
stderr merge, exit codes (including rg 0/1/2), byte-budget preview, full small
output, and absence of shell injection side effects.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if (ROOT / "candidate" / "pre_read_guard.py").is_file():
    HOOK_DIR = ROOT / "candidate"
else:
    HOOK_DIR = ROOT.parent
READ_HOOK = str(HOOK_DIR / "pre_read_guard.py")
BASH_HOOK = str(HOOK_DIR / "pre_bash_guard.py")
OMIT = object()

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


def run_hook(script: str, payload, raw_input: bytes | None = None, timeout: float = 10.0):
    data = raw_input if raw_input is not None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    start = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, script],
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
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
    m = re.search(r"_log=(?:'([^']+)'|([^\s;]+))", command)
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

        zh = self.write("中文文档.md", ("中文内容测试" * 1000 + "\n").encode("utf-8"))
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
        big_text = ("x" * 100 + "\n").encode() * 300
        for name in ("SKILL.md", "SOUL.md", "MEMORY.md", "AGENTS.md", "CLAUDE.md"):
            self.assert_allow(self.write(name, big_text))
        for ext in (
            ".png", ".jpg", ".jpeg", ".pdf", ".ipynb", ".zip", ".so",
            ".parquet", ".mp4", ".woff2", ".PNG",
        ):
            self.assert_allow(self.write("asset" + ext, big_text))
        self.assert_deny(self.write("normal.md", big_text), contains="拦截无切片整读")

        # Whitelist wins even for raw<=16KB files whose rendered output >20KB.
        short_skill = self.write("short_doc/SKILL.md", (b"x" * 12 + b"\n") * 1200)
        self.assertEqual(short_skill.stat().st_size, 15600)
        self.assert_allow(short_skill)
        self.assert_deny(
            self.write("short_many.md", (b"x" * 12 + b"\n") * 1200),
            contains="行号前缀",
        )

        binary = self.write("data.dat", b"\x00\n" + (b"a" * 100 + b"\n") * 200)
        self.assert_allow(binary)
        self.assert_allow(binary, offset=1, limit=200)

    def test_special_paths(self):
        big = ("x" * 100 + "\n").encode() * 300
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
        self._td = tempfile.TemporaryDirectory(prefix="item192_bash_")
        self.addCleanup(self._td.cleanup)
        self.dir = Path(self._td.name)
        self.fakebin = self.dir / "fakebin"
        self.fakebin.mkdir()
        self._write_fake_pytest()
        self._write_fake_cli()
        self._write_fake_rg()
        self.marker = self.dir / "injection_marker"
        self.created_logs: list[str] = []
        self.addCleanup(self._cleanup_logs)

    def _cleanup_logs(self):
        for log in self.created_logs:
            try:
                os.unlink(log)
            except FileNotFoundError:
                pass

    def _write_fake_pytest(self):
        script = self.fakebin / "pytest"
        script.write_text(
            "#!/bin/sh\n"
            "echo \"FAKE_PYTEST_ARGS:$*\"\n"
            "echo \"FAKE_PYTEST_FOO:${FOO:-}\"\n"
            "echo \"FAKE_PYTEST_STDERR:${FAKE_STDERR:-err}\" >&2\n"
            "if [ -n \"${FAKE_LINES:-}\" ]; then\n"
            "  i=1\n"
            "  while [ \"$i\" -le \"$FAKE_LINES\" ]; do\n"
            "    echo \"FAKE_LINE_$i\"\n"
            "    i=$((i+1))\n"
            "  done\n"
            "fi\n"
            "exit \"${FAKE_EXIT:-0}\"\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def _write_fake_cli(self):
        script = self.fakebin / "cli-tool"
        script.write_text(
            "#!/bin/sh\n"
            "echo \"FAKE_CLI_ARGS:$*\" >&2\n"
            "echo \"FAKE_CLI_STDERR:${FAKE_STDERR:-cli-err}\" >&2\n"
            "if [ -n \"${FAKE_JSON_BYTES:-}\" ]; then\n"
            "  printf '{\"data\":\"'\n"
            "  head -c \"$FAKE_JSON_BYTES\" /dev/zero | tr '\\0' 'x'\n"
            "  printf '\"}'\n"
            "fi\n"
            "if [ -n \"${FAKE_CLI_LINES:-}\" ]; then\n"
            "  i=1\n"
            "  while [ \"$i\" -le \"$FAKE_CLI_LINES\" ]; do\n"
            "    echo \"CLI_LINE_$i\"\n"
            "    i=$((i+1))\n"
            "  done\n"
            "fi\n"
            "exit \"${FAKE_EXIT:-0}\"\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def _write_fake_rg(self):
        script = self.fakebin / "rg"
        real = shutil.which("rg")
        if real:
            script.symlink_to(real)
            return
        script.write_text(
            "#!/bin/sh\n"
            "pattern=''\n"
            "file=''\n"
            "number=''\n"
            "for arg in \"$@\"; do\n"
            "  case \"$arg\" in\n"
            "    -n) number=1 ;;\n"
            "    -*) ;;\n"
            "    *) if [ -z \"$pattern\" ]; then pattern=\"$arg\"; else file=\"$arg\"; fi ;;\n"
            "  esac\n"
            "done\n"
            "if [ -z \"$file\" ] || [ ! -e \"$file\" ]; then\n"
            "  echo \"rg: ${file}: No such file or directory (os error 2)\" >&2\n"
            "  exit 2\n"
            "fi\n"
            "if [ -n \"$number\" ]; then\n"
            "  grep -n -- \"$pattern\" \"$file\"\n"
            "else\n"
            "  grep -- \"$pattern\" \"$file\"\n"
            "fi\n"
            "rc=$?\n"
            "if [ \"$rc\" -eq 0 ] || [ \"$rc\" -eq 1 ]; then\n"
            "  exit \"$rc\"\n"
            "fi\n"
            "exit 2\n",
            encoding="utf-8",
        )
        script.chmod(0o755)

    def _env_with_fakebin(self, **extra):
        env = os.environ.copy()
        env["PATH"] = str(self.fakebin) + ":" + env.get("PATH", "")
        env.update({k: str(v) for k, v in extra.items()})
        return env

    def _run_wrapped(self, cmd: str, env_extra=None):
        kind, val = bash_outcome(cmd)
        self.assertEqual(kind, "rewrite", f"expected rewrite for {cmd!r}, got {kind}: {val!r}")
        updated = val["command"]
        syntax = subprocess.run(
            ["bash", "-n", "-c", updated], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self.assertEqual(
            syntax.returncode,
            0,
            f"bash -n failed for {cmd!r}: {syntax.stderr.decode('utf-8', 'replace')}",
        )
        env = self._env_with_fakebin(**(env_extra or {}))
        proc = subprocess.run(
            ["bash", "-c", updated],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            timeout=20,
        )
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        log_path = log_path_from_command(updated)
        log_text = ""
        if log_path and os.path.exists(log_path):
            self.created_logs.append(log_path)
            log_text = Path(log_path).read_text(encoding="utf-8", errors="replace")
        return proc.returncode, out, err, log_path, log_text, updated

    def test_simple_high_noise_rewritten_and_bash_syntax(self):
        cases = [
            "pytest",
            "pytest -q",
            "python3 -m pytest tests",
            "python3 -m unittest discover",
            "python3 -W error -m pytest",
            "pip install requests",
            "pip3 install -e .",
            "python3 -m pip install requests",
            "make",
            "make test",
            "cmake --build build",
            "cargo test",
            "cargo build --release",
            "cargo check",
            "cargo clippy",
            "go test ./...",
            "go build ./...",
            "go vet ./...",
            "npm test",
            "npm install",
            "npm ci",
            "npm run test",
            "npm run build",
            "pnpm install",
            "yarn test",
            "yarn ci",
            "git diff",
            "git log",
            "git log --oneline",
            "git show",
            "git show HEAD",
            "git -C /tmp/repo diff",
            "git -C /tmp/repo log",
            "git -C/tmp/repo diff",
            "git -C /tmp/r show HEAD:file.txt",
            "${ORCA_CLI_COMMAND:-orca} bot item show 123",
            "${ORCA_CLI_COMMAND:-orca} worktree ps",
            "$ORCA_CLI_COMMAND bot item show 123",
            "${ORCA_CLI_COMMAND} skills get x",
            '"$ORCA_CLI_COMMAND" bot item show 123',
            "orca skills get orchestration --reference references/x.md",
            "cat file.txt",
            "sed -n '1,20p' file.txt",
            "rg pattern .",
            "pytest -q 2>&1",
            "git diff 2>&1",
            "orca worktree ps 2>&1",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                obj, _ = run_hook(BASH_HOOK, bash_payload(cmd))
                kind, val = outcome(obj)
                self.assertEqual(kind, "rewrite", f"{cmd!r} -> {kind}: {val!r}")
                updated = val["command"]
                expected_base = cmd[:-4].rstrip() if cmd.endswith("2>&1") else cmd
                self.assertIn("[pre_bash_guard]", updated)
                self.assertIn("tail -n 80", updated)
                self.assertIn(f"{{ {expected_base}; }}", updated)
                syntax = subprocess.run(
                    ["bash", "-n", "-c", updated],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self.assertEqual(
                    syntax.returncode,
                    0,
                    f"bash -n failed: {syntax.stderr.decode('utf-8', 'replace')}",
                )

        # updatedInput preserves unrelated tool_input fields.
        obj, _ = run_hook(
            BASH_HOOK,
            bash_payload("pytest -q", description="run tests", timeout=123),
        )
        kind, val = outcome(obj)
        self.assertEqual(kind, "rewrite")
        self.assertEqual(val.get("description"), "run tests")
        self.assertEqual(val.get("timeout"), 123)

    def test_small_and_compact_commands_not_rewritten(self):
        cases = [
            "ls -la",
            "grep -n foo file",
            "git status",
            "git status 2>&1",
            "git log -n 5",
            "git log --max-count=3",
            "git log --max-count 3",
            "git log -3",
            "git log -n5",
            "git log --oneline -n 5",
            "git log --oneline --max-count=3",
            "git diff --stat",
            "git diff --name-only",
            "git diff --name-status",
            "git diff --shortstat",
            "git diff --numstat",
            "git diff --quiet",
            "git diff --stat=120",
            "git show --stat",
            "git show --no-patch",
            "git show -s",
            "git show --stat HEAD",
            "git --no-pager log -n 5",
            "git",
            "python3 script.py",
            "python3 -c 'print(1)'",
            "python3 -W error script.py",
            "python3 -m json.tool",
            "python3 -m pip install --dry-run x",
            "python3 -m pytest --help",
            "pip list",
            "pip show x",
            "pip install --dry-run x",
            "pip install --dry-run -r x",
            "make -n",
            "make -n test",
            "make --dry-run",
            "make -q",
            "make -t",
            "cmake -S . -B build",
            "cargo --version",
            "cargo run",
            "go run main.go",
            "npm run lint",
            "npm --version",
            "npm",
            "pytest --help",
            "pytest -h",
            "pytest --version",
            "pytest -V",
            "git log -h",
            "cli-tool",
            "cli-tool --json ci-platform mr get 1 --jq .x",
            "cli-tool --jq .x ci-platform mr get 1",
            "orca bot item show --after 5 --json",
            "FOO=1",
            "FOO=1 python3 script.py",
            "echo 2>&1",
            "echo hi",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                obj, _ = run_hook(BASH_HOOK, bash_payload(cmd))
                self.assertEqual(outcome(obj), ("allow", None), f"{cmd!r} -> {obj!r}")

    def test_git_global_options_and_compact_flags(self):
        wrap_cases = [
            "git -C /tmp/r diff",
            "git -C/tmp/r diff",
            "git --git-dir=/tmp/r/.git diff",
            "git --git-dir /tmp/r/.git diff",
            "git --work-tree=/tmp/w diff",
            "git --work-tree /tmp/w diff",
            "git -c core.pager=cat diff",
            "git --no-pager diff",
            "git -P diff",
            "git --literal-pathspecs diff",
            "git -C /tmp/r --no-pager -c a=b log",
            "git -C /tmp/r show HEAD:file",
            "git -C /tmp/r log --oneline",
            "git -C /tmp/r diff --no-index a b",
        ]
        for cmd in wrap_cases:
            with self.subTest(wrap=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "rewrite", f"{cmd!r} -> {kind}: {val!r}")
        allow_cases = [
            "git -C /tmp/r diff --stat",
            "git -C /tmp/r diff --name-only",
            "git -C /tmp/r diff --name-status",
            "git -C /tmp/r diff --shortstat",
            "git -C /tmp/r diff --numstat",
            "git -C /tmp/r diff --quiet",
            "git -C /tmp/r diff --stat=120",
            "git -C /tmp/r log -n 5",
            "git -C /tmp/r log -n5",
            "git -C /tmp/r log -5",
            "git -C /tmp/r log --max-count=3",
            "git -C /tmp/r log --max-count 3",
            "git -C /tmp/r log --oneline -n 5",
            "git -C /tmp/r log --oneline --max-count=3",
            "git -C /tmp/r show --stat",
            "git -C /tmp/r show --no-patch",
            "git -C /tmp/r show -s",
            "git --no-pager diff --stat",
            "git -P log -n 1",
            "git --literal-pathspecs diff --name-only",
            "git -c a=b diff --stat",
            "git --exec-path",
            "git diff --help",
            "git log --help",
            "git show -h",
        ]
        for cmd in allow_cases:
            with self.subTest(allow=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "allow", f"{cmd!r} -> {kind}: {val!r}")

    def test_orca_patterns_and_literal_env_prefix(self):
        wrap_cases = [
            "orca bot item show 123",
            "orca bot item show 123 --json",
            '"${ORCA_CLI_COMMAND:-orca}" bot item show 123',
            '"${ORCA_CLI_COMMAND:-orca}" bot item show 123 --json',
            "orca worktree ps",
            "orca worktree ps --json",
            '"${ORCA_CLI_COMMAND:-orca}" worktree ps',
            "$ORCA_CLI_COMMAND worktree ps",
            "${ORCA_CLI_COMMAND} worktree ps",
            '"$ORCA_CLI_COMMAND" worktree ps',
            "orca --json worktree ps",
            "orca skills get orchestration",
            "orca skills get orchestration --reference references/recovery.md",
            '"${ORCA_CLI_COMMAND:-orca}" skills get orchestration',
            "${ORCA_CLI_COMMAND} skills get orchestration",
            '"$ORCA_CLI_COMMAND" skills get orchestration',
            "orca bot work list",
            "orca bot work list --json",
            "orca repo list --json",
            "orca automations list --json",
            '"${ORCA_CLI_COMMAND:-orca}" automations list --json',
            "FOO=1 orca worktree ps",
        ]
        for cmd in wrap_cases:
            with self.subTest(wrap=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "rewrite", f"{cmd!r} -> {kind}: {val!r}")
        allow_cases = [
            "orca bot item show 123 --after 5",
            "orca bot item show --after=5 123",
            "orca bot item show --help",
            "orca worktree ps --help",
            "orca worktree ps --version",
            "orca skills get orchestration --list",
            "orca skills get --list=1 orchestration",
            "orca bot work list --bot foo",
            "orca bot work list --bot=foo --json",
            "orca repo list",
            "orca repo list --json-file x",
            "orca automations list",
            "orca automations list --bot x",
            "orca automations list --json-file x",
            "orca",
            "${ORCA_CLI_COMMAND:-other} worktree ps",
            "env orca worktree ps",
        ]
        for cmd in allow_cases:
            with self.subTest(allow=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "allow", f"{cmd!r} -> {kind}: {val!r}")

    def test_cat_sed_rg_patterns(self):
        wrap_cases = [
            "cat file.txt",
            "cat -n file.txt",
            "cat -A file1 file2",
            "cat -- file.txt",
            "cat --number file.txt",
            "cat file.txt 2>&1",
            "sed -n '1,20p' file.txt",
            "sed -n '1,240p' scripts/run.py",
            "sed -En '1,20p' file.txt",
            "sed -rn '1,20p' file.txt",
            "sed --quiet '1,20p' file.txt",
            "sed --silent '1,20p' file.txt",
            "sed -n -e '1,20p' file.txt",
            "sed -n -f script.sed file.txt",
            "sed -n --expression='1,20p' file.txt",
            "sed -n --line-length 10 '1,20p' file.txt",
            "sed -n '1,20p' -- file.txt",
            "sed -n '1,20p' file1 file2",
            "rg pattern .",
            "rg -n pattern file.txt",
            "rg -i --glob '*.py' pattern dir",
            "rg -c pattern .",
            "rg -l pattern .",
            "rg --files",
            "rg --stats pattern .",
            "rg pattern file.txt 2>&1",
        ]
        for cmd in wrap_cases:
            with self.subTest(wrap=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "rewrite", f"{cmd!r} -> {kind}: {val!r}")
        allow_cases = [
            "cat",
            "cat -n",
            "cat -",
            "cat -- -",
            "cat -n -",
            "cat --help",
            "cat --version",
            "cat file.txt | head",
            "cat file.txt > /tmp/out.txt",
            "cat <<EOF\nhello\nEOF",
            "sed -n '1,20p'",
            "sed -n '1,20p' -",
            "sed '1,20p' file.txt",
            "sed -i 's/a/b/' file.txt",
            "sed -i.bak -n '1p' file.txt",
            "sed -n -i '1p' file.txt",
            "sed --in-place -n '1p' file.txt",
            "sed --in-place=.bak -n '1p' file.txt",
            "sed -Eni '1p' file.txt",
            "sed -n -e '1p'",
            "sed -n -f s.sed",
            "sed -n '1p' file.txt | head",
            "sed -n '1p' file.txt > /tmp/out.txt",
            "sed -n '1p' file.txt 2>/dev/null",
            "rg",
            "rg -q pattern .",
            "rg --quiet pattern .",
            "rg --help",
            "rg -h",
            "rg --version",
            "rg -V",
            "rg pattern . | head",
            "rg pattern . > /tmp/out.txt",
            "rg pattern . 2>/dev/null",
        ]
        for cmd in allow_cases:
            with self.subTest(allow=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "allow", f"{cmd!r} -> {kind}: {val!r}")

    def test_json_cli_patterns(self):
        wrap_cases = [
            "cli-tool --json ci-platform mr get 1",
            "cli-tool ci-platform mr get --json",
            "cli-tool --no-auto-upgrade --json ci-platform mr get 1",
            "cli-tool --json=true ci-platform mr get 1",
            "FOO=1 cli-tool --json ci-platform mr get 1",
            "PATH=/usr/bin cli-tool --json ci-platform mr get 1",
        ]
        for cmd in wrap_cases:
            with self.subTest(wrap=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "rewrite", f"{cmd!r} -> {kind}: {val!r}")
        allow_cases = [
            "cli-tool ci-platform mr get 1",
            "cli-tool --help",
            "cli-tool --json --help",
            "cli-tool --json ci-platform mr get 1 --jq .result",
            "cli-tool --jq .result --json ci-platform mr get 1",
            "cli-tool --json-file x ci-platform mr get 1",
        ]
        for cmd in allow_cases:
            with self.subTest(allow=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "allow", f"{cmd!r} -> {kind}: {val!r}")

    def test_trailing_2gt1_strip_and_execution_semantics(self):
        # Hook contract: trailing unquoted 2>&1 is stripped from the base
        # because the wrapper already merges stderr into the log.
        obj, _ = run_hook(BASH_HOOK, bash_payload("pytest -q 2>&1"))
        kind, val = outcome(obj)
        self.assertEqual(kind, "rewrite")
        updated = val["command"]
        self.assertIn("{ pytest -q; }", updated)
        self.assertNotIn("{ pytest -q 2>&1; }", updated)
        syntax = subprocess.run(["bash", "-n", "-c", updated], capture_output=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr.decode("utf-8", "replace"))

        # Real execution: exit code 7, stderr merged, stdout preserved; small
        # output is returned in full (no truncation or metadata prefix).
        rc, out, err, log_path, log_text, _ = self._run_wrapped(
            "pytest -q 2>&1", {"FAKE_EXIT": 7, "FAKE_STDERR": "boom"}
        )
        self.assertEqual(rc, 7)
        self.assertIn("FAKE_PYTEST_ARGS:-q", out)
        self.assertIn("FAKE_PYTEST_STDERR:boom", out)
        self.assertIn("FAKE_PYTEST_STDERR:boom", log_text)
        self.assertEqual(out, log_text)
        self.assertIsNotNone(log_path)

        # Unwrapped command has identical exit code and stderr content.
        raw = subprocess.run(
            ["bash", "-c", "pytest -q 2>&1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self._env_with_fakebin(FAKE_EXIT=7, FAKE_STDERR="boom"),
        )
        self.assertEqual(raw.returncode, rc)
        raw_out = raw.stdout.decode("utf-8", "replace")
        self.assertIn("FAKE_PYTEST_STDERR:boom", raw_out)
        self.assertIn("FAKE_PYTEST_ARGS:-q", raw_out)

        # <=16KB and >80 lines: full output preserves head and tail.
        rc, out, err, log_path, log_text, _ = self._run_wrapped(
            "cli-tool --json ci-platform mr get 1",
            {"FAKE_CLI_LINES": 120, "FAKE_STDERR": "cli-err"},
        )
        self.assertEqual(rc, 0)
        self.assertIn("CLI_LINE_1\n", out)
        self.assertIn("CLI_LINE_120\n", out)
        self.assertNotIn("bounded preview", out)
        self.assertNotIn("preview truncated", out)
        self.assertEqual(out, log_text)
        self.assertIsNotNone(log_path)

        # >20KB single-line JSON: bounded byte preview + metadata, full log.
        rc, out, err, log_path, log_text, _ = self._run_wrapped(
            "cli-tool --json ci-platform mr get 1",
            {"FAKE_JSON_BYTES": 30000, "FAKE_STDERR": "cli-boom"},
        )
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(log_text.encode("utf-8")), 30000)
        self.assertIn('{"data":"', log_text)
        self.assertIn("FAKE_CLI_STDERR:cli-boom", log_text)
        self.assertIn("[pre_bash_guard] exit=0 bytes=", out)
        self.assertIn("lines=", out)
        self.assertIn(f"log={log_path}", out)
        self.assertIn("bounded preview", out)
        self.assertIn("preview truncated", out)
        self.assertLessEqual(len(out.encode("utf-8")), 13 * 1024)
        self.assertLess(len(out.encode("utf-8")), len(log_text.encode("utf-8")))
        self.assertIsNotNone(log_path)

    def test_cat_sed_rg_wrapped_execution(self):
        small = self.dir / "small.txt"
        small.write_text("".join(f"row {i}\n" for i in range(1, 61)), encoding="utf-8")
        small_q = shlex.quote(str(small))

        # <=16KB: exact lossless passthrough for cat/sed/rg.
        env = self._env_with_fakebin()
        for cmd in (f"cat {small_q}", f"sed -n '1,20p' {small_q}"):
            with self.subTest(small=cmd):
                raw = subprocess.run(
                    ["bash", "-c", cmd],
                    capture_output=True,
                    timeout=20,
                    env=env,
                )
                rc, out, err, log_path, log_text, updated = self._run_wrapped(cmd)
                self.assertEqual(rc, 0)
                self.assertEqual(rc, raw.returncode)
                self.assertEqual(out, raw.stdout.decode("utf-8", "replace"))
                self.assertEqual(out, log_text)
                self.assertIn("[pre_bash_guard]", updated)
                self.assertIsNotNone(log_path)

        rg_small = f"rg -n row {small_q}"
        raw = subprocess.run(
            ["bash", "-c", rg_small], capture_output=True, timeout=20, env=env
        )
        rc, out, err, log_path, log_text, _ = self._run_wrapped(rg_small)
        self.assertEqual(rc, 0)
        self.assertEqual(out, raw.stdout.decode("utf-8", "replace"))
        self.assertEqual(out, log_text)
        self.assertIn("1:row 1\n", out)

        # rg no-match exit code 1 passes through faithfully.
        no_match = f"rg -n absent_token {small_q}"
        raw = subprocess.run(
            ["bash", "-c", no_match], capture_output=True, timeout=20, env=env
        )
        rc, out, err, log_path, log_text, _ = self._run_wrapped(no_match)
        self.assertEqual(raw.returncode, 1)
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertEqual(out, log_text)

        # rg error exit code 2 passes through faithfully with merged stderr.
        missing = self.dir / "missing_dir_xyz"
        rg_err = f"rg -n row {shlex.quote(str(missing))}"
        raw = subprocess.run(
            ["bash", "-c", rg_err], capture_output=True, timeout=20, env=env
        )
        rc, out, err, log_path, log_text, _ = self._run_wrapped(rg_err)
        self.assertEqual(raw.returncode, 2)
        self.assertEqual(rc, 2)
        self.assertIn(raw.stderr.decode("utf-8", "replace").strip().splitlines()[0], out)
        self.assertEqual(out, log_text)

        # >16KB (300 * 100 B): bounded preview + full log preserves raw output.
        large = self.dir / "large.txt"
        large.write_text(
            "".join(f"needle {i:03d} " + "x" * 88 + "\n" for i in range(1, 301)),
            encoding="utf-8",
        )
        large_q = shlex.quote(str(large))
        for cmd in (
            f"cat {large_q}",
            f"sed -n '1,300p' {large_q}",
            f"rg -n needle {large_q}",
        ):
            with self.subTest(large=cmd):
                raw = subprocess.run(
                    ["bash", "-c", cmd], capture_output=True, timeout=20, env=env
                )
                self.assertEqual(raw.returncode, 0)
                rc, out, err, log_path, log_text, _ = self._run_wrapped(cmd)
                self.assertEqual(rc, 0)
                self.assertGreaterEqual(len(log_text.encode("utf-8")), 30000)
                self.assertEqual(log_text, raw.stdout.decode("utf-8", "replace"))
                self.assertIn("[pre_bash_guard] exit=0 bytes=", out)
                self.assertIn("bounded preview", out)
                self.assertIn("preview truncated", out)
                self.assertIn(f"log={log_path}", out)
                self.assertLessEqual(len(out.encode("utf-8")), 13 * 1024)
                self.assertLess(
                    len(out.encode("utf-8")), len(log_text.encode("utf-8"))
                )

    def test_git_wrapped_execution_real_temp_repo(self):
        repo = self.dir / "repo"
        home = self.dir / "home"
        home.mkdir()
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
        )
        subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, env=env)
        (repo / "a.txt").write_text("".join(f"line {i}\n" for i in range(1, 101)), encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=env)
        (repo / "a.txt").write_text("".join(f"changed {i}\n" for i in range(1, 101)), encoding="utf-8")

        cmd = f"git -C {shlex.quote(str(repo))} diff"
        kind, val = bash_outcome(cmd)
        self.assertEqual(kind, "rewrite", f"{cmd!r} -> {kind}: {val!r}")
        updated = val["command"]
        syntax = subprocess.run(["bash", "-n", "-c", updated], capture_output=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr.decode("utf-8", "replace"))
        proc = subprocess.run(["bash", "-c", updated], capture_output=True, env=env, timeout=20)
        out = proc.stdout.decode("utf-8", "replace")
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        self.assertIn("-line 1", out)
        self.assertIn("+changed 1", out)
        self.assertIn("changed 100", out)
        log_path = log_path_from_command(updated)
        self.assertIsNotNone(log_path)
        self.created_logs.append(log_path)
        log_text = Path(log_path).read_text(encoding="utf-8", errors="replace")
        self.assertIn("-line 1", log_text)
        self.assertIn("+changed 1", log_text)

        # Non-zero exit + stderr merge with trailing 2>&1.
        cmd = f"git -C {shlex.quote(str(repo))} show HEAD:missing.txt 2>&1"
        kind, val = bash_outcome(cmd)
        self.assertEqual(kind, "rewrite", f"{cmd!r} -> {kind}: {val!r}")
        updated = val["command"]
        self.assertIn("show HEAD:missing.txt; }", updated)
        syntax = subprocess.run(["bash", "-n", "-c", updated], capture_output=True)
        self.assertEqual(syntax.returncode, 0, syntax.stderr.decode("utf-8", "replace"))
        proc = subprocess.run(["bash", "-c", updated], capture_output=True, env=env, timeout=20)
        out = proc.stdout.decode("utf-8", "replace")
        raw = subprocess.run(
            ["bash", "-c", cmd], capture_output=True, env=env, timeout=20
        )
        raw_out = (raw.stdout + raw.stderr).decode("utf-8", "replace")
        self.assertEqual(proc.returncode, raw.returncode)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("fatal:", out)
        self.assertIn("fatal:", raw_out)
        log_path = log_path_from_command(updated)
        self.assertIsNotNone(log_path)
        self.created_logs.append(log_path)

    def test_compound_bounded_allow(self):
        cases = [
            "pytest -q | head -n 20",
            "printf '%s\\n' 1 | while read -r id; do orca bot item show \"$id\"; done | while read -r line; do printf '%s\\n' \"$line\"; done | head -n 80",
            "pytest -q | wc -l",
            "pytest -q | grep -c FAIL",
            "pytest -q > /tmp/out.txt",
            "pytest -q > /tmp/out.txt 2>&1",
            "pytest -q &> /tmp/out.txt",
            "pytest -q 2>&1 | head",
            "pytest -q 2>&1 | head -n 5; echo done",
            "orca worktree ps | head -n 80",
            "orca worktree ps | tail -n 80",
            "orca worktree ps | wc -l",
            "orca worktree ps | grep -c foo",
            "orca worktree ps | rg foo",
            "orca worktree ps | python3 -c 'import sys; print(len(sys.stdin.read()))'",
            "orca worktree ps | jq .",
            "orca worktree ps > /tmp/x",
            "orca worktree ps > /tmp/x 2>&1",
            "orca worktree ps &> /tmp/x",
            "orca worktree ps >> /tmp/x",
            "orca worktree ps >/dev/null",
            "orca worktree ps 2>&1 | head",
            "orca worktree ps | head; echo done",
            "orca worktree ps | head && echo done",
            "cd /tmp && orca worktree ps | head",
            '"${ORCA_CLI_COMMAND:-orca}" worktree ps | head',
            'for id in 1 2; do "${ORCA_CLI_COMMAND:-orca}" bot item show "$id"; done | head -n 80',
            'while read id; do orca bot item show "$id"; done < /tmp/ids > /tmp/out.txt',
            'if true; then orca worktree ps; fi | head -n 20',
            '{ orca worktree ps; echo done; } > /tmp/out.txt',
            'for id in 1 2; do if true; then orca bot item show "$id"; fi; done > /tmp/out.txt',
            "git diff | head -n 20",
            "cli-tool --json x | jq .",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                obj, _ = run_hook(BASH_HOOK, bash_payload(cmd))
                self.assertEqual(outcome(obj), ("allow", None), f"{cmd!r} -> {obj!r}")

    def test_compound_unbounded_worktree_ps_denied_static(self):
        cases = [
            "orca worktree ps; echo done",
            "orca worktree ps && echo done",
            "echo hi && orca worktree ps",
            'for id in 1 2; do orca bot item show "$id"; done | head -n 80; orca worktree ps',
            "orca worktree ps || echo failed",
            "orca worktree ps | cat",
            "orca worktree ps | tee /tmp/x",
            "orca worktree ps 2>/dev/null",
            "orca worktree ps 2> /tmp/err",
            "cd /tmp && orca worktree ps",
            '"${ORCA_CLI_COMMAND:-orca}" worktree ps; echo done',
            "PATH=/usr/bin orca worktree ps; echo done",
            "FOO=1 orca worktree ps && echo done",
            "orca worktree ps 2>&1; echo done",
            "printf '%s\\n' 1 | while read -r id; do orca bot item show \"$id\"; done | head -n 80; orca worktree ps",
            "orca worktree ps >&2",
            "orca bot item show 1; echo done",
            "orca skills get orchestration; echo done",
            "orca bot work list; echo done",
            "orca repo list --json; echo done",
            "orca automations list --json && echo done",
            "printf x | { cat; } > /tmp/out.txt; orca worktree ps",
            '"$ORCA_CLI_COMMAND" bot item show 1; echo done',
            "${ORCA_CLI_COMMAND} worktree ps && echo done",
            'for id in 1 2; do "${ORCA_CLI_COMMAND:-orca}" bot item show "$id"; done',
            'for id in 1 2; do\n  "$ORCA_CLI_COMMAND" bot item show "$id"\ndone',
            'for id in 1 2; do "${ORCA_CLI_COMMAND:-orca}" bot item show "$id" | tee /tmp/x; done',
            "for id in 1 2; do orca worktree ps; done",
        ]
        reasons = set()
        for cmd in cases:
            with self.subTest(cmd=cmd):
                kind, reason = bash_outcome(cmd)
                self.assertEqual(kind, "deny", f"{cmd!r} -> {kind}: {reason!r}")
                self.assertIn("orca worktree ps", reason)
                self.assertIn("| head -n 80", reason)
                self.assertIn("> /tmp/out.txt", reason)
                reasons.add(reason)
        # Static reason: no command interpolation anywhere.
        self.assertEqual(len(reasons), 1)
        self.assertNotIn("touch", next(iter(reasons)))

        marker = self.marker
        for cmd in (
            f"orca worktree ps; touch {marker}",
            f"orca worktree ps && echo {marker}",
            f"orca skills get orchestration; touch {marker}",
        ):
            with self.subTest(injection=cmd):
                kind, reason = bash_outcome(cmd)
                self.assertEqual(kind, "deny")
                self.assertNotIn(str(marker), reason)

    def test_compound_other_high_noise_allowed_no_false_positive(self):
        cases = [
            "pytest -q; echo done",
            "pytest -q && echo done",
            "pytest -q || echo failed",
            "git diff && echo done",
            "git log; echo done",
            "cli-tool --json x; echo done",
            "git show HEAD; echo done",
            "make; echo done",
            "orca bot item show 1 --after 5; echo done",
            "orca bot item show 1 --after=5 | cat",
            "orca skills get --list; echo done",
            "orca repo list; echo done",
            "orca automations list; echo done",
            "for id in 1 2; do orca bot item show \"$id\" --after 5; done",
            "for id in 1 2; do\n  \"${ORCA_CLI_COMMAND:-orca}\" bot item show \"$id\" --after 5\ndone",
            "for id in 1 2; do orca worktree ps --help; done",
            "for id in 1 2; do orca skills get --list; done",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                obj, _ = run_hook(BASH_HOOK, bash_payload(cmd))
                self.assertEqual(outcome(obj), ("allow", None), f"{cmd!r} -> {obj!r}")

    def test_dangerous_metacharacters_no_rewrite_no_injection(self):
        marker = self.marker
        allow_cases = [
            f"pytest -q $(touch {marker})",
            f"pytest -q `touch {marker}`",
            f"pytest -q; touch {marker}",
            f"pytest -q && touch {marker}",
            f"pytest -q || touch {marker}",
            "pytest -q | sh",
            f"pytest -q > {marker}",
            f"pytest -q >> {marker}",
            f"pytest -q < {marker}",
            "pytest -q <<< x",
            "cat <<EOF\nx\nEOF",
            f"pytest -q\n touch {marker}",
            f"pytest -q\r touch {marker}",
            f"pytest -q & touch {marker}",
            "pytest -q # comment",
            "pytest -q 'unterminated",
            "pytest -q \\",
            "pytest -q (echo hi)",
            "pytest -q {",
            "pytest -q }",
            f"cli-tool --json $(touch {marker})",
            f"git diff $(touch {marker})",
            f"FOO=$(touch {marker}) pytest -q",
            f"orca worktree ps $(touch {marker})",
            f"orca worktree ps `touch {marker}`",
            f"pytest -q 2>&1; touch {marker}",
            f"pytest -q 2>&1 && touch {marker}",
            f"pytest -q 2>&1\n touch {marker}",
            f"pytest -q \"foo $(touch {marker})\"",
            f"FOO=a;b pytest -q; touch {marker}",
            "pytest -q $((1 + 2))",
            "pytest -q <(echo hi)",
        ]
        for cmd in allow_cases:
            with self.subTest(cmd=cmd):
                obj, _ = run_hook(BASH_HOOK, bash_payload(cmd))
                self.assertEqual(outcome(obj), ("allow", None), f"{cmd!r} -> {obj!r}")

    def test_quoted_safe_metachars_wrapped_and_no_side_effect(self):
        marker = self.marker
        cases = [
            "pytest -k 'a; touch " + str(marker) + "'",
            "FOO='x; touch " + str(marker) + "' pytest -q",
            "pytest -q 'literal $(touch " + str(marker) + ")'",
            "git -C '/tmp/a;b' diff",
        ]
        for cmd in cases:
            with self.subTest(cmd=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "rewrite", f"{cmd!r} -> {kind}: {val!r}")
                updated = val["command"]
                syntax = subprocess.run(["bash", "-n", "-c", updated], capture_output=True)
                self.assertEqual(syntax.returncode, 0, syntax.stderr.decode("utf-8", "replace"))
                if cmd.startswith("pytest") or cmd.startswith("FOO="):
                    proc = subprocess.run(
                        ["bash", "-c", updated],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=self._env_with_fakebin(),
                        timeout=20,
                    )
                    out = proc.stdout.decode("utf-8", "replace")
                    log_path = log_path_from_command(updated)
                    if log_path and os.path.exists(log_path):
                        self.created_logs.append(log_path)
                    self.assertEqual(proc.returncode, 0)
                    self.assertFalse(marker.exists(), cmd)

    def test_env_assignments_safe_and_preserved(self):
        for cmd in (
            "FOO=1 pytest -q",
            'FOO="a b" pytest -q',
            "FOO='a;b' pytest -q",
            "A=1 B=2 pytest -q",
            "PATH=/usr/bin orca worktree ps",
            "FOO=1 cli-tool --json x",
            "FOO=1 git diff",
        ):
            with self.subTest(cmd=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "rewrite", f"{cmd!r} -> {kind}: {val!r}")
                self.assertIn(f"{{ {cmd}; }}", val["command"])

        rc, out, err, log_path, log_text, _ = self._run_wrapped(
            "FOO=bar pytest -q", {"FAKE_EXIT": 0}
        )
        self.assertEqual(rc, 0)
        self.assertIn("FAKE_PYTEST_FOO:bar", out)
        self.assertIn("FAKE_PYTEST_ARGS:-q", out)

        marker = self.marker
        rc, out, err, log_path, log_text, _ = self._run_wrapped(
            "FOO='x; touch " + str(marker) + "' pytest -q", {"FAKE_EXIT": 0}
        )
        self.assertEqual(rc, 0)
        self.assertFalse(marker.exists())
        self.assertIn("FAKE_PYTEST_ARGS:-q", out)

    def test_background_and_invalid_payloads(self):
        for cmd in ("pytest -q", "orca worktree ps", "orca worktree ps; echo done"):
            obj, _ = run_hook(BASH_HOOK, bash_payload(cmd, run_in_background=True))
            self.assertEqual(outcome(obj), ("allow", None), cmd)

        for payload in (
            {"tool_name": "Read", "tool_input": {"file_path": "x"}},
            {"tool_name": "Bash", "tool_input": {}},
            {"tool_name": "Bash", "tool_input": {"command": 123}},
            {"tool_name": "Bash", "tool_input": []},
            {"tool_name": "Bash"},
        ):
            obj, _ = run_hook(BASH_HOOK, payload)
            self.assertEqual(obj, {}, payload)
        # Baseline contract treats missing tool_name as matching Bash.
        obj, _ = run_hook(BASH_HOOK, {"tool_input": {"command": "pytest -q"}})
        self.assertEqual(outcome(obj)[0], "rewrite")
        for raw in (b"", b"   ", b"{", b"[]", b"null", b"not-json"):
            obj, _ = run_hook(BASH_HOOK, None, raw_input=raw)
            self.assertEqual(obj, {}, raw)

    def test_no_double_wrap_guard(self):
        for cmd in (
            "pytest /tmp/claude-out/foo.log",
            "pytest '[pre_bash_guard]'",
            "git diff /tmp/claude-out/x",
            "cat /tmp/claude-out/foo.log",
            "sed -n '1,5p' /tmp/claude-out/foo.log",
            "rg foo /tmp/claude-out/foo.log",
        ):
            with self.subTest(cmd=cmd):
                kind, val = bash_outcome(cmd)
                self.assertEqual(kind, "allow", f"{cmd!r} -> {kind}: {val!r}")

    def test_latency_in_process_millisecond_scale(self):
        read_mod = load_module("item192_candidate_read", READ_HOOK)
        bash_mod = load_module("item192_candidate_bash", BASH_HOOK)
        small = self.dir / "small.txt"
        small.write_bytes(b"x" * 1000 + b"\n")
        huge_line = self.dir / "huge.txt"
        huge_line.write_bytes(b"x" * 500_000 + b"\n")

        def measure(fn, payload, n=80):
            times = []
            for _ in range(n):
                t0 = time.perf_counter()
                out = call_main_inproc(fn, payload)
                times.append((time.perf_counter() - t0) * 1000.0)
            self.assertIsInstance(out, dict)
            times.sort()
            return times

        cases = {
            "bash_rewrite": (
                bash_mod,
                bash_payload("pytest -q"),
            ),
            "bash_allow": (
                bash_mod,
                bash_payload("ls -la"),
            ),
            "read_allow": (
                read_mod,
                read_payload(small),
            ),
            "read_deny": (
                read_mod,
                read_payload(huge_line),
            ),
            "read_limit1_allow": (
                read_mod,
                read_payload(huge_line, offset=1, limit=1),
            ),
        }
        for name, (mod, payload) in cases.items():
            with self.subTest(case=name):
                times = measure(mod, payload)
                p50 = times[len(times) // 2]
                p95 = times[int(len(times) * 0.95)]
                p99 = times[min(len(times) - 1, int(len(times) * 0.99))]
                print(
                    f"[latency] {name}: p50={p50:.3f}ms p95={p95:.3f}ms p99={p99:.3f}ms",
                    file=sys.stderr,
                )
                self.assertLess(p95, 2.0, f"{name} p95={p95:.3f}ms")


if __name__ == "__main__":
    unittest.main(verbosity=2)
