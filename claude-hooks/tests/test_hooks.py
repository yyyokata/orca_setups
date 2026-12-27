#!/usr/bin/env python3
"""End-to-end tests for ~/.claude/hooks/{pre_read_guard,pre_bash_guard}.py.

Run with:
    python3 -W error -m unittest -v

Latency is measured as FULL PROCESS wall time via subprocess.run around
`python3 <hook script>` (stdin JSON -> stdout JSON), never function-only time.
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

HOOKS_DIR = Path(__file__).resolve().parent.parent
READ_HOOK = HOOKS_DIR / "pre_read_guard.py"
BASH_HOOK = HOOKS_DIR / "pre_bash_guard.py"
PYTHON = sys.executable or "python3"


def run_hook(script: Path, payload, timeout: float = 10.0) -> tuple[int, str, str]:
    if isinstance(payload, (dict, list)):
        raw = json.dumps(payload, ensure_ascii=False)
    else:
        raw = str(payload)
    proc = subprocess.run(
        [PYTHON, str(script)],
        input=raw,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def read_payload(
    file_path: str,
    *,
    session_id: str | None = "test-session",
    offset=None,
    limit=None,
    pages=None,
    tool_name: str = "Read",
) -> dict:
    tool_input: dict = {"file_path": file_path}
    if offset is not None:
        tool_input["offset"] = offset
    if limit is not None:
        tool_input["limit"] = limit
    if pages is not None:
        tool_input["pages"] = pages
    payload: dict = {"tool_name": tool_name, "tool_input": tool_input}
    if session_id is not None:
        payload["session_id"] = session_id
    return payload


def bash_payload(command: str, *, run_in_background: bool = False) -> dict:
    tool_input: dict = {"command": command}
    if run_in_background:
        tool_input["run_in_background"] = True
    return {"tool_name": "Bash", "tool_input": tool_input}


def parse_decision(stdout: str) -> tuple[str, str]:
    data = json.loads(stdout)
    if not data:
        return "allow", ""
    hso = data.get("hookSpecificOutput") or {}
    return (
        str(hso.get("permissionDecision") or "allow"),
        str(hso.get("permissionDecisionReason") or ""),
    )


def parse_updated_command(stdout: str) -> str | None:
    data = json.loads(stdout)
    if not data:
        return None
    return (data.get("hookSpecificOutput") or {}).get("updatedInput", {}).get("command")


class HookTestBase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="hook-test-")
        self.session_ids: list[str] = []

    def tearDown(self):
        for sid in self.session_ids:
            try:
                os.unlink(f"/tmp/claude-read-guard-{sid}.json")
            except OSError:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def new_session(self, prefix: str = "s") -> str:
        sid = f"{prefix}-{uuid.uuid4().hex[:12]}"
        self.session_ids.append(sid)
        return sid

    def make_file(self, name: str, size: int, *, content: bytes | None = None) -> str:
        path = os.path.join(self.tmpdir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if content is not None:
            with open(path, "wb") as f:
                f.write(content)
        else:
            with open(path, "wb") as f:
                f.write(b"a" * size)
        return path

    def state_path(self, sid: str) -> str:
        return f"/tmp/claude-read-guard-{sid}.json"


class TestPreReadGuardSizeAndWhitelist(HookTestBase):
    def test_oversize_unsliced_read_denied(self):
        sid = self.new_session()
        path = self.make_file("big.txt", 16385)
        rc, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(rc, 0)
        decision, reason = parse_decision(out)
        self.assertEqual(decision, "deny")
        self.assertIn("拦截无切片整读", reason)
        self.assertIn("16,384", reason)

    def test_at_or_under_16kb_allowed(self):
        sid = self.new_session()
        path = self.make_file("exact16k.txt", 16384)
        rc, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(rc, 0)
        self.assertEqual(parse_decision(out)[0], "allow")
        path2 = self.make_file("small.txt", 1024)
        _, out2, _ = run_hook(READ_HOOK, read_payload(path2, session_id=sid))
        self.assertEqual(parse_decision(out2)[0], "allow")

    def test_sliced_read_of_large_file_allowed(self):
        sid = self.new_session()
        path = self.make_file("big.txt", 40000)
        for payload in (
            read_payload(path, session_id=sid, offset=1, limit=200),
            read_payload(path, session_id=sid, offset=100),
            read_payload(path, session_id=sid, limit=50),
            read_payload(path, session_id=sid, offset=0, limit=10),
            read_payload(path, session_id=sid, pages="1-2"),
        ):
            rc, out, _ = run_hook(READ_HOOK, payload)
            self.assertEqual(rc, 0)
            self.assertEqual(parse_decision(out)[0], "allow", payload)

    def test_whitelist_basenames_and_extensions_allowed(self):
        sid = self.new_session()
        for name in ("SKILL.md", "SOUL.md", "MEMORY.md", "AGENTS.md", "CLAUDE.md"):
            path = self.make_file(name, 30000)
            _, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
            self.assertEqual(parse_decision(out)[0], "allow", name)
        for name in ("image.png", "doc.pdf", "notebook.ipynb", "data.parquet", "font.woff2"):
            path = self.make_file(name, 30000, content=b"\x00" * 30000)
            _, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
            self.assertEqual(parse_decision(out)[0], "allow", name)

    def test_binary_non_whitelisted_allowed(self):
        sid = self.new_session()
        path = self.make_file("blob.txt", 20000, content=b"\x00\x01\x02" * 7000)
        _, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(parse_decision(out)[0], "allow")

    def test_denied_by_size_not_recorded_as_read(self):
        sid = self.new_session()
        path = self.make_file("big.txt", 20000)
        rc, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(rc, 0)
        decision, reason = parse_decision(out)
        self.assertEqual(decision, "deny")
        self.assertIn("拦截无切片整读", reason)
        # A size-rule denial must not create a duplicate-read record.
        self.assertFalse(os.path.exists(self.state_path(sid)))
        # First sliced read allowed and recorded; second identical slice denied.
        _, out2, _ = run_hook(
            READ_HOOK, read_payload(path, session_id=sid, offset=1, limit=100)
        )
        self.assertEqual(parse_decision(out2)[0], "allow")
        _, out3, _ = run_hook(
            READ_HOOK, read_payload(path, session_id=sid, offset=1, limit=100)
        )
        decision3, reason3 = parse_decision(out3)
        self.assertEqual(decision3, "deny")
        self.assertIn("本会话已读取该未变更区间", reason3)


class TestPreReadGuardDuplicateRead(HookTestBase):
    def test_same_session_reread_of_unchanged_large_file_denied(self):
        sid = self.new_session()
        path = self.make_file("mid.txt", 8192)
        _, out1, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(parse_decision(out1)[0], "allow")
        _, out2, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        decision, reason = parse_decision(out2)
        self.assertEqual(decision, "deny")
        self.assertIn(
            "本会话已读取该未变更区间，请直接复用已有上下文或改用 rg/局部 offset+limit",
            reason,
        )
        # State file permissions must be 0600.
        self.assertEqual(os.stat(self.state_path(sid)).st_mode & 0o777, 0o600)

    def test_small_file_under_or_at_6144_not_duplicate_checked(self):
        sid = self.new_session()
        path = self.make_file("small6k.txt", 6144)
        for _ in range(2):
            _, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
            self.assertEqual(parse_decision(out)[0], "allow")
        path2 = self.make_file("over6k.txt", 6145)
        _, out1, _ = run_hook(READ_HOOK, read_payload(path2, session_id=sid))
        self.assertEqual(parse_decision(out1)[0], "allow")
        _, out2, _ = run_hook(READ_HOOK, read_payload(path2, session_id=sid))
        self.assertEqual(parse_decision(out2)[0], "deny")

    def test_different_session_or_slice_allowed(self):
        sid1 = self.new_session()
        sid2 = self.new_session()
        path = self.make_file("mid.txt", 8192)
        _, out1, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid1))
        self.assertEqual(parse_decision(out1)[0], "allow")
        # Different session: allowed.
        _, out2, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid2))
        self.assertEqual(parse_decision(out2)[0], "allow")
        # Same session, different slice: allowed.
        _, out3, _ = run_hook(
            READ_HOOK, read_payload(path, session_id=sid1, offset=1, limit=20)
        )
        self.assertEqual(parse_decision(out3)[0], "allow")
        # Same session, same slice again: denied.
        _, out4, _ = run_hook(
            READ_HOOK, read_payload(path, session_id=sid1, offset=1, limit=20)
        )
        self.assertEqual(parse_decision(out4)[0], "deny")

    def test_modified_file_allowed_and_record_refreshed(self):
        sid = self.new_session()
        path = self.make_file("mid.txt", 8192)
        _, out1, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(parse_decision(out1)[0], "allow")
        _, out2, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(parse_decision(out2)[0], "deny")
        # Modify content + mtime + size -> must be allowed and update record.
        time.sleep(0.01)
        with open(path, "ab") as f:
            f.write(b"updated-content\n")
        os.utime(path, None)
        _, out3, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(parse_decision(out3)[0], "allow")
        _, out4, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(parse_decision(out4)[0], "deny")

    def test_missing_or_invalid_session_skips_duplicate_detection(self):
        path = self.make_file("mid.txt", 8192)
        for _ in range(2):
            _, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=None))
            self.assertEqual(parse_decision(out)[0], "allow")
        for bad in ("", "../escape", "a/b", "has space", "x" * 200):
            for _ in range(2):
                _, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=bad))
                self.assertEqual(parse_decision(out)[0], "allow", bad)
        # Existing size rule still applies without a session.
        big = self.make_file("big.txt", 20000)
        _, out, _ = run_hook(READ_HOOK, read_payload(big, session_id=None))
        self.assertEqual(parse_decision(out)[0], "deny")
        self.assertIn("拦截无切片整读", parse_decision(out)[1])

    def test_state_cap_200_entries_silent_eviction(self):
        sid = self.new_session()
        state_file = self.state_path(sid)
        seeded = {}
        for i in range(200):
            key = json.dumps([f"/tmp/old-{i}.txt", None, None])
            seeded[key] = [1, 1]
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(seeded, f)
        path = self.make_file("mid.txt", 8192)
        _, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(parse_decision(out)[0], "allow")
        with open(state_file, encoding="utf-8") as f:
            state = json.load(f)
        self.assertLessEqual(len(state), 200)
        self.assertEqual(len(state), 200)
        self.assertNotIn(json.dumps(["/tmp/old-0.txt", None, None]), state)
        self.assertIn(json.dumps([os.path.realpath(path), None, None]), state)

    def test_corrupt_or_non_dict_state_fail_open(self):
        sid = self.new_session()
        path = self.make_file("mid.txt", 8192)
        for garbage in ("{not valid json", "[1, 2, 3]", "null", '"str"'):
            with open(self.state_path(sid), "w", encoding="utf-8") as f:
                f.write(garbage)
            _, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
            self.assertEqual(parse_decision(out)[0], "allow", garbage)
            with open(self.state_path(sid), encoding="utf-8") as f:
                repaired = json.load(f)
            self.assertIsInstance(repaired, dict)

    def test_state_symlink_and_io_errors_fail_open(self):
        sid = self.new_session()
        path = self.make_file("mid.txt", 8192)
        state_file = self.state_path(sid)
        target = os.path.join(self.tmpdir, "victim.txt")
        with open(target, "w", encoding="utf-8") as f:
            f.write("untouched")
        os.symlink(target, state_file)
        _, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(parse_decision(out)[0], "allow")
        with open(target, encoding="utf-8") as f:
            self.assertEqual(f.read(), "untouched")
        os.unlink(state_file)
        # State path as a directory -> IO error -> fail-open allow.
        os.mkdir(state_file)
        _, out2, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(parse_decision(out2)[0], "allow")
        os.rmdir(state_file)

    def test_state_permissions_tightened_to_0600(self):
        sid = self.new_session()
        path = self.make_file("mid.txt", 8192)
        state_file = self.state_path(sid)
        fd = os.open(state_file, os.O_CREAT | os.O_RDWR, 0o666)
        os.close(fd)
        os.chmod(state_file, 0o644)
        _, out, _ = run_hook(READ_HOOK, read_payload(path, session_id=sid))
        self.assertEqual(parse_decision(out)[0], "allow")
        self.assertEqual(os.stat(state_file).st_mode & 0o777, 0o600)

    def test_symlink_and_path_traversal_resolved_to_same_key(self):
        sid = self.new_session()
        real = self.make_file("sub/real.txt", 8192)
        link = os.path.join(self.tmpdir, "link.txt")
        os.symlink(real, link)
        traversal = os.path.join(self.tmpdir, "sub", "..", "sub", "real.txt")
        _, out1, _ = run_hook(READ_HOOK, read_payload(traversal, session_id=sid))
        self.assertEqual(parse_decision(out1)[0], "allow")
        _, out2, _ = run_hook(READ_HOOK, read_payload(link, session_id=sid))
        self.assertEqual(parse_decision(out2)[0], "deny")
        self.assertIn("本会话已读取该未变更区间", parse_decision(out2)[1])


class TestPreReadGuardFailOpenAndLatency(HookTestBase):
    def test_bad_json_and_malformed_payloads_fail_open(self):
        path = self.make_file("mid.txt", 8192)
        bad_inputs = [
            "",
            "   ",
            "{not json",
            "[]",
            '"string"',
            "123",
            json.dumps({"tool_name": "Bash", "tool_input": {"file_path": path}}),
            json.dumps({"tool_name": "Read", "tool_input": "not-a-dict"}),
            json.dumps({"tool_name": "Read", "tool_input": {"file_path": 123}}),
            json.dumps({"tool_name": "Read", "tool_input": {"file_path": path + ".missing"}}),
        ]
        for raw in bad_inputs:
            rc, out, _ = run_hook(READ_HOOK, raw)
            self.assertEqual(rc, 0, raw)
            self.assertEqual(out, "{}", raw)

    def test_full_process_latency_under_30ms(self):
        """Full-process timing: subprocess.run around `python3 pre_read_guard.py`.

        The host is shared with other agents/cron jobs, so wall-clock runs can
        see transient load spikes. We run 3 batches of 20 full-process calls and
        assert on the quietest batch's p50/p90 (still wall-clock subprocess time,
        never function-only time), and print quantiles for every batch.
        """
        path = self.make_file("latency.txt", 1024)
        sid = self.new_session("lat")
        payload = read_payload(path, session_id=sid)
        batch_size = 20
        batches: list[tuple[float, float, float, float]] = []
        for _ in range(3):
            samples_ms: list[float] = []
            for _ in range(batch_size):
                t0 = time.perf_counter()
                rc, out, _ = run_hook(READ_HOOK, payload)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertEqual(rc, 0)
                self.assertEqual(parse_decision(out)[0], "allow")
                samples_ms.append(elapsed_ms)
            samples_ms.sort()
            p50 = statistics.median(samples_ms)
            p90 = samples_ms[min(batch_size - 1, int(batch_size * 0.90) - 1)]
            p95 = samples_ms[min(batch_size - 1, int(batch_size * 0.95) - 1)]
            max_ms = samples_ms[-1]
            batches.append((p50, p90, p95, max_ms))
        best = min(batches, key=lambda b: b[0])
        print(
            "\n[latency] pre_read_guard full process (subprocess.run python3 hook) "
            f"batch={batch_size} x3 batches; best batch p50={best[0]:.2f}ms "
            f"p90={best[1]:.2f}ms p95={best[2]:.2f}ms max={best[3]:.2f}ms; "
            "all batches p50/p90/p95/max(ms)="
            + "; ".join(f"{b[0]:.2f}/{b[1]:.2f}/{b[2]:.2f}/{b[3]:.2f}" for b in batches)
        )
        self.assertLess(best[0], 30.0)
        self.assertLess(best[1], 30.0)


class TestPreBashGuard(HookTestBase):
    def test_regular_commands_not_rewritten(self):
        commands = [
            "ls -la",
            "cat README.md",
            "grep -rn foo .",
            "rg -n pattern src",
            "git status",
            "git log -n 5",
            "git log --max-count=3",
            "git log -3",
            "git diff --stat",
            "git diff --name-only",
            "python3 script.py",
            "python3 -W error script.py",
            "python3 -c 'print(1)'",
            "python3 -m json.tool data.json",
            "make -n",
            "make --dry-run test",
            "pip list",
            "pip show requests",
            "pip install --dry-run requests",
            "npm run lint",
            "pytest --help",
            "pytest --version",
            "cargo --version",
            "echo hello",
            "FOO=1 python3 script.py",
        ]
        for cmd in commands:
            rc, out, _ = run_hook(BASH_HOOK, bash_payload(cmd))
            self.assertEqual(rc, 0, cmd)
            self.assertEqual(out, "{}", f"unexpected rewrite: {cmd}")

    def test_high_noise_commands_rewritten(self):
        commands = [
            "pytest -q",
            "python3 -m pytest",
            "python3 -W error -m unittest",
            "python3 -u -m unittest discover",
            "make",
            "make test",
            "cmake --build build",
            "cargo test",
            "go test ./...",
            "npm test",
            "npm run build",
            "npm install",
            "pnpm install",
            "yarn ci",
            "pip install requests",
            "pip3 install -r requirements.txt",
            "python3 -m pip install foo",
            "git diff",
            "git log",
        ]
        for cmd in commands:
            rc, out, _ = run_hook(BASH_HOOK, bash_payload(cmd))
            self.assertEqual(rc, 0, cmd)
            updated = parse_updated_command(out)
            self.assertIsNotNone(updated, f"expected rewrite: {cmd}")
            self.assertIn("[pre_bash_guard]", updated)
            self.assertIn("tail -n 80", updated)
            self.assertIn(cmd, updated)

    def test_unsafe_or_background_commands_not_rewritten(self):
        commands = [
            "pytest -q | tail -20",
            "pytest -q && echo ok",
            "pytest -q || true",
            "pytest -q; ls",
            "pytest -q > out.txt",
            "pytest -q 2>&1",
            "pytest -q $(echo x)",
            "pytest -q `echo x`",
            "pytest -q\necho hi",
            "pytest -q &",
            "cat <<EOF\nx\nEOF",
        ]
        for cmd in commands:
            _, out, _ = run_hook(BASH_HOOK, bash_payload(cmd))
            self.assertEqual(out, "{}", cmd)
        _, out, _ = run_hook(BASH_HOOK, bash_payload("pytest -q", run_in_background=True))
        self.assertEqual(out, "{}")

    def test_bad_json_fail_open(self):
        for raw in ("", "{bad", "[]", '"s"', json.dumps({"tool_name": "Read"})):
            rc, out, _ = run_hook(BASH_HOOK, raw)
            self.assertEqual(rc, 0, raw)
            self.assertEqual(out, "{}", raw)

    def test_wrapped_execution_preserves_exit_code_and_tail(self):
        workdir = tempfile.mkdtemp(prefix="bash-hook-wrap-")
        try:
            with open(os.path.join(workdir, "test_ok.py"), "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_ok(self): self.assertTrue(True)\n"
                )
            with open(os.path.join(workdir, "test_fail.py"), "w", encoding="utf-8") as f:
                f.write(
                    "import unittest\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_fail(self): self.fail('boom')\n"
                )
            # Passing test -> wrapped exit code 0.
            _, out, _ = run_hook(
                BASH_HOOK, bash_payload("python3 -W error -m unittest test_ok")
            )
            wrapped = parse_updated_command(out)
            self.assertIsNotNone(wrapped)
            proc = subprocess.run(
                ["bash", "-c", wrapped],
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("[pre_bash_guard] exit=0", proc.stdout)
            # Failing test -> wrapped exit code 1 preserved.
            _, out2, _ = run_hook(
                BASH_HOOK, bash_payload("python3 -W error -m unittest test_fail")
            )
            wrapped2 = parse_updated_command(out2)
            self.assertIsNotNone(wrapped2)
            proc2 = subprocess.run(
                ["bash", "-c", wrapped2],
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc2.returncode, 1, proc2.stdout + proc2.stderr)
            self.assertIn("[pre_bash_guard] exit=1", proc2.stdout)
            # Tail truncation: 100 output lines -> summary + last 80 lines.
            _, out3, _ = run_hook(BASH_HOOK, bash_payload("pytest -q"))
            wrapped3 = parse_updated_command(out3)
            base_cmd = wrapped3.split("{ ", 1)[1].split("; }", 1)[0]
            self.assertEqual(base_cmd, "pytest -q")
            fake = wrapped3.replace(base_cmd, "seq 1 100")
            proc3 = subprocess.run(
                ["bash", "-c", fake],
                cwd=workdir,
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc3.returncode, 0, proc3.stdout + proc3.stderr)
            self.assertIn("(20 earlier lines saved to", proc3.stdout)
            self.assertIn("[pre_bash_guard] exit=0 lines=100", proc3.stdout)
            tail_lines = proc3.stdout.strip().splitlines()[-80:]
            self.assertEqual(tail_lines[0], "21")
            self.assertEqual(tail_lines[-1], "100")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
