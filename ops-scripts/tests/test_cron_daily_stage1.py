#!/usr/bin/env python3
"""Unit tests for cron_daily_stage1.py (stdlib unittest, all CLI mocked)."""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))
os.environ["ORCA_LOCAL_PROFILE"] = "/nonexistent/orca-local-profile.json"

import cron_daily_stage1 as stage1  # noqa: E402

CST = dt.timezone(dt.timedelta(hours=8))
NOW_CST = dt.datetime(2026, 12, 27, 23, 20, 0, tzinfo=CST)
DATE = "2026-12-27"


def ok_orca(result: dict) -> tuple[int, str, str]:
    return 0, json.dumps({"ok": True, "result": result}, ensure_ascii=False), ""


def stalled_payload(findings: list[dict] | None = None) -> str:
    flist = findings or []
    return json.dumps(
        {
            "ok": True,
            "nowMs": int(NOW_CST.timestamp() * 1000),
            "scannedWaitingItems": 9,
            "findingCount": len(flist),
            "findings": flist,
            "errors": [],
        },
        ensure_ascii=False,
    )


def relay_payload() -> dict:
    return {
        "bridge": {
            "heartbeat_at": "2026-12-27T15:19:57Z",
            "phase": "running",
        },
        "channels": {
            "project-sync": {
                "hub_to_peer": {"status": "stale", "unacked_count": 0},
                "local_to_hub": {"status": "ok"},
            }
        },
        "tunnel": {"alive": True, "state": "running"},
        "updated_at": "2026-12-27T15:19:57Z",
        "updated_at_ts": NOW_CST.timestamp() - 10,
    }


class Stage1TestBase(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = self.td.name
        self.archive = os.path.join(self.root, "utility", "memory", "archive")
        os.makedirs(self.archive, exist_ok=True)
        self.relay_path = os.path.join(self.root, "health.json")
        with open(self.relay_path, "w", encoding="utf-8") as f:
            json.dump(relay_payload(), f)
        # temp bot dirs with a today review doc
        self.bot_dirs = []
        for label, dirname in (("planner", "planner"), ("lead", "lead"), ("utility", "utility")):
            bdir = os.path.join(self.root, dirname)
            adir = os.path.join(bdir, "memory", "archive")
            os.makedirs(adir, exist_ok=True)
            self.bot_dirs.append((label, bdir))
        self.bot_dirs = tuple(self.bot_dirs)
        self.today_review = os.path.join(self.root, "utility", "memory", "archive", "review-misses-2026-12-27.md")
        with open(self.today_review, "w", encoding="utf-8") as f:
            f.write("today review")
        noon = dt.datetime(2026, 12, 27, 12, 0, 0, tzinfo=CST).timestamp()
        os.utime(self.today_review, (noon, noon))
        self.old_review = os.path.join(self.root, "utility", "memory", "archive", "review-old-2026-12-26.md")
        with open(self.old_review, "w", encoding="utf-8") as f:
            f.write("old review")
        prev = dt.datetime(2026, 12, 26, 12, 0, 0, tzinfo=CST).timestamp()
        os.utime(self.old_review, (prev, prev))
        self.non_review = os.path.join(self.root, "utility", "memory", "archive", "notes-2026-12-27.md")
        with open(self.non_review, "w", encoding="utf-8") as f:
            f.write("not a review")
        os.utime(self.non_review, (noon, noon))
        self.facts_path = os.path.join(self.archive, f"daily-facts-{DATE}.md")
        self.collect_script = os.path.join(self.root, "collect_daily_facts.py")
        with open(self.collect_script, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env python3\n")
        self.stall_script = os.path.join(self.root, "detect_stalled_loops.py")
        with open(self.stall_script, "w", encoding="utf-8") as f:
            f.write("#!/usr/bin/env python3\n")

    def tearDown(self):
        self.td.cleanup()

    def make_runner(
        self,
        *,
        collect_rc: int = 0,
        collect_write: bool = True,
        collect_empty: bool = False,
        stall_rc: int = 0,
        stall_out: str | None = None,
        stall_err: str = "",
        send_fail_bots: set[str] | None = None,
        parallel_probe: bool = False,
    ):
        state = {
            "collect_calls": [],
            "stall_calls": [],
            "send_calls": [],
            "send_bodies": {},
            "max_active_sends": 0,
            "_active": 0,
        }
        lock = threading.Lock()
        two_active = threading.Event()
        send_fail_bots = send_fail_bots or set()

        def runner(cmd, timeout=90, env=None):
            joined = " ".join(cmd)
            if "collect_daily_facts.py" in joined:
                with lock:
                    state["collect_calls"].append(cmd)
                if collect_rc != 0:
                    return collect_rc, "", "collect exploded"
                if collect_write:
                    out_path = cmd[cmd.index("--out") + 1]
                    os.makedirs(os.path.dirname(out_path), exist_ok=True)
                    with open(out_path, "w", encoding="utf-8") as f:
                        if not collect_empty:
                            f.write("# Daily Facts\n\n## 1. Header\nsome facts\n")
                return 0, f"WROTE {cmd[cmd.index('--out') + 1]}", ""
            if "detect_stalled_loops.py" in joined:
                with lock:
                    state["stall_calls"].append(cmd)
                return stall_rc, stall_out if stall_out is not None else stalled_payload(), stall_err
            if "orchestration" in cmd and "send" in cmd:
                to_addr = cmd[cmd.index("--to") + 1]
                body_path = cmd[cmd.index("--body-file") + 1]
                with open(body_path, "r", encoding="utf-8") as f:
                    body = f.read()
                with lock:
                    state["_active"] += 1
                    state["max_active_sends"] = max(state["max_active_sends"], state["_active"])
                    if state["_active"] >= 2:
                        two_active.set()
                    if parallel_probe:
                        # wait briefly for the sibling send to enter the runner
                        pass
                if parallel_probe:
                    two_active.wait(timeout=1.5)
                with lock:
                    state["send_calls"].append(cmd)
                    state["send_bodies"][to_addr] = body
                    state["_active"] -= 1
                if to_addr.replace("bot:", "") in send_fail_bots:
                    return 1, "", "send failed"
                return ok_orca({"sent": True})
            raise AssertionError(f"Unexpected cmd: {cmd}")

        return runner, state

    def run_exec(self, runner, *, live=True, env=None, relay_path=None, bot_dirs=None):
        return stage1.execute_stage1(
            live=live,
            env=env if env is not None else stage1.build_cron_env(),
            date_str=DATE,
            now_cst=NOW_CST,
            archive_dir=self.archive,
            collect_script=self.collect_script,
            stall_script=self.stall_script,
            relay_health_path=relay_path or self.relay_path,
            bot_dirs=bot_dirs or self.bot_dirs,
            cmd_runner=runner,
        )


class TestDryRunAndArgs(Stage1TestBase):
    def test_dry_run_no_side_effects_and_zero_sends(self):
        runner, state = self.make_runner()
        summary = self.run_exec(runner, live=False)
        self.assertEqual(summary["mode"], "dry-run")
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["sendCount"], 0)
        self.assertEqual(summary["collectStatus"], "skipped_dry_run")
        self.assertEqual(state["collect_calls"], [])
        self.assertEqual(state["stall_calls"], [])
        self.assertEqual(state["send_calls"], [])
        self.assertFalse(os.path.exists(self.facts_path))
        self.assertEqual(len(summary["plannedRecipients"]), 2)
        self.assertEqual(
            [p["to"] for p in summary["plannedRecipients"]], ["bot:planner", "bot:lead"]
        )
        self.assertEqual(summary["plannedRecipients"][0]["subject"], f"{DATE} 每日复盘事实征集 [Stage1]")
        self.assertEqual(summary["plannedRecipients"][0]["chat"], "new")
        self.assertEqual(
            summary["plannedRecipients"][0]["replyPath"],
            stage1.reply_path_for(DATE, "planner"),
        )
        self.assertEqual([d["path"] for d in summary["reviewDocs"]], [self.today_review])

    def test_dry_run_preserves_existing_facts_file(self):
        with open(self.facts_path, "w", encoding="utf-8") as f:
            f.write("EXISTING SENTINEL")
        runner, state = self.make_runner()
        summary = self.run_exec(runner, live=False)
        self.assertTrue(summary["factsExistsBefore"])
        with open(self.facts_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "EXISTING SENTINEL")
        self.assertEqual(state["send_calls"], [])

    def test_main_default_dry_run_and_mutual_exclusion(self):
        with tempfile.TemporaryDirectory() as td:
            lock_path = os.path.join(td, "t.lock")
            log_path = os.path.join(td, "t.log")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "cron_daily_stage1.py"),
                    "--date",
                    "1999-01-01",
                    "--lock-file",
                    lock_path,
                    "--log-file",
                    log_path,
                    "--json",
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["mode"], "dry-run")
            self.assertEqual(data["sendCount"], 0)
            self.assertEqual(data["plannedRecipients"][0]["to"], "bot:planner")
            self.assertFalse(os.path.exists(log_path))
            self.assertFalse(
                os.path.exists(os.path.join(self.archive, "daily-facts-1999-01-01.md"))
            )
            # mutually exclusive flags rejected by argparse
            proc2 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "cron_daily_stage1.py"),
                    "--dry-run",
                    "--live",
                    "--lock-file",
                    lock_path,
                    "--log-file",
                    log_path,
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc2.returncode, 2)
            self.assertIn("not allowed with argument", proc2.stderr)

    def test_main_dry_run_log_format(self):
        with tempfile.TemporaryDirectory() as td:
            lock_path = os.path.join(td, "t.lock")
            log_path = os.path.join(td, "t.log")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "cron_daily_stage1.py"),
                    "--dry-run",
                    "--date",
                    "1999-01-01",
                    "--lock-file",
                    lock_path,
                    "--log-file",
                    log_path,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("mode=dry-run ok=True", proc.stdout)
            self.assertIn("sendCount=0", proc.stdout)
            self.assertIn("PLAN (dry-run, not sent) to=bot:planner", proc.stdout)
            self.assertIn("PLAN (dry-run, not sent) to=bot:lead", proc.stdout)
            self.assertFalse(os.path.exists(log_path))


class TestLiveFlow(Stage1TestBase):
    def test_live_success_full_contract(self):
        runner, state = self.make_runner(parallel_probe=True)
        summary = self.run_exec(runner, live=True)
        self.assertTrue(summary["ok"], summary)
        self.assertEqual(summary["collectStatus"], "ok")
        self.assertEqual(summary["sendCount"], 2)
        self.assertEqual(summary["warnings"], [])
        self.assertEqual(summary["errors"], [])
        self.assertEqual(len(state["collect_calls"]), 1)
        collect_cmd = state["collect_calls"][0]
        self.assertIn("--out", collect_cmd)
        self.assertEqual(collect_cmd[collect_cmd.index("--out") + 1], self.facts_path)
        self.assertEqual(collect_cmd[collect_cmd.index("--date") + 1], DATE)
        self.assertEqual(len(state["stall_calls"]), 1)
        self.assertEqual(len(state["send_calls"]), 2)
        self.assertGreaterEqual(state["max_active_sends"], 2, "sends must run in parallel")
        for cmd in state["send_calls"]:
            self.assertEqual(cmd[cmd.index("--from") + 1], "cron-daily-stage1")
            self.assertEqual(cmd[cmd.index("--type") + 1], "handoff")
            self.assertEqual(cmd[cmd.index("--subject") + 1], f"{DATE} 每日复盘事实征集 [Stage1]")
            self.assertEqual(cmd[cmd.index("--chat") + 1], "new")
            self.assertIn("--body-file", cmd)
            self.assertIn("--json", cmd)
        self.assertEqual(set(state["send_bodies"].keys()), {"bot:planner", "bot:lead"})
        for bot in ("planner", "lead"):
            body = state["send_bodies"][f"bot:{bot}"]
            self.assertIn(self.facts_path, body)
            self.assertIn(stage1.reply_path_for(DATE, bot), body)
            self.assertIn("≤15 行", body)
            self.assertIn("23:29", body)
            self.assertIn("严禁 0 工具", body)
            self.assertIn("不要发邮件回复", body)
            self.assertIn("关闭本征集子对话", body)
            self.assertIn("不要额外唤醒utility", body)
        with open(self.facts_path, "r", encoding="utf-8") as f:
            facts = f.read()
        self.assertIn("## 10. Stage1 cron 附加摘要", facts)
        self.assertIn("scannedWaitingItems=9", facts)
        self.assertIn("未发现卡死/空转告警", facts)
        self.assertIn("状态：ok；updated_at=2026-12-27T15:19:57Z", facts)
        self.assertIn("bridge.phase=running", facts)
        self.assertIn("channel `project-sync`: local_to_hub=ok hub_to_peer=stale", facts)
        self.assertIn(self.today_review, facts)
        self.assertNotIn(self.old_review, facts)
        self.assertNotIn(self.non_review, facts)

    def test_live_collect_failure_aborts_without_sends(self):
        runner, state = self.make_runner(collect_rc=2)
        summary = self.run_exec(runner, live=True)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["collectStatus"], "failed")
        self.assertEqual(summary["sendCount"], 0)
        self.assertEqual(state["send_calls"], [])
        self.assertEqual(state["stall_calls"], [])
        self.assertTrue(any("collect_failed" in e for e in summary["errors"]))
        self.assertFalse(os.path.exists(self.facts_path))

    def test_live_collect_rc0_but_missing_file_aborts(self):
        runner, state = self.make_runner(collect_write=False)
        summary = self.run_exec(runner, live=True)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["collectStatus"], "failed")
        self.assertEqual(state["send_calls"], [])
        self.assertTrue(any("output missing or empty" in e for e in summary["errors"]))

    def test_live_collect_rc0_but_empty_file_aborts(self):
        runner, state = self.make_runner(collect_empty=True)
        summary = self.run_exec(runner, live=True)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["collectStatus"], "failed")
        self.assertEqual(state["send_calls"], [])

    def test_live_collect_timeout_aborts(self):
        def timeout_runner(cmd, timeout=90, env=None):
            if "collect_daily_facts.py" in " ".join(cmd):
                return -1, "", f"Command timed out after {timeout} seconds"
            raise AssertionError("must not proceed after collect timeout")

        summary = self.run_exec(timeout_runner, live=True)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["sendCount"], 0)
        self.assertTrue(any("timed out" in e for e in summary["errors"]))

    def test_live_one_send_fails_reports_partial(self):
        runner, state = self.make_runner(send_fail_bots={"lead"})
        summary = self.run_exec(runner, live=True)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["sendCount"], 1)
        self.assertEqual(len(state["send_calls"]), 2)
        self.assertTrue(any("handoff_failed[lead]" in e for e in summary["errors"]))

    def test_live_stalled_failure_recorded_not_disguised(self):
        runner, state = self.make_runner(stall_rc=2, stall_out="", stall_err="boom")
        summary = self.run_exec(runner, live=True)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["stalled"]["status"], "error")
        self.assertIn("stalled_scan_failed", summary["warnings"][0])
        with open(self.facts_path, "r", encoding="utf-8") as f:
            facts = f.read()
        self.assertIn("FAILED（error）", facts)
        self.assertIn("rc=2: boom", facts)
        self.assertIn("不包含有效的当日卡死摘要", facts)

    def test_live_stalled_bad_json_recorded(self):
        runner, _ = self.make_runner(stall_out="not json")
        summary = self.run_exec(runner, live=True)
        self.assertEqual(summary["stalled"]["status"], "error")
        self.assertIn("invalid JSON", summary["stalled"]["detail"])
        with open(self.facts_path, "r", encoding="utf-8") as f:
            facts = f.read()
        self.assertIn("FAILED（error）", facts)

    def test_live_stalled_findings_listed(self):
        findings = [
            {
                "bot": "lead",
                "item": 153,
                "title": "MR 13974",
                "rule": "terminal_failure_with_poll",
                "reason": "waiting with failed poll",
            }
        ]
        runner, _ = self.make_runner(stall_out=stalled_payload(findings))
        summary = self.run_exec(runner, live=True)
        self.assertEqual(summary["stalled"]["findingCount"], 1)
        with open(self.facts_path, "r", encoding="utf-8") as f:
            facts = f.read()
        self.assertIn("findingCount=1", facts)
        self.assertIn("bot=lead item=153 rule=terminal_failure_with_poll", facts)

    def test_live_relay_missing_and_corrupt(self):
        missing = os.path.join(self.root, "nope.json")
        runner, _ = self.make_runner()
        summary = self.run_exec(runner, live=True, relay_path=missing)
        self.assertEqual(summary["relay"]["status"], "missing")
        self.assertTrue(any("relay_health_missing" in w for w in summary["warnings"]))
        with open(self.facts_path, "r", encoding="utf-8") as f:
            facts = f.read()
        self.assertIn("状态：**MISSING**", facts)
        self.assertIn("请人工核查", facts)

        corrupt = os.path.join(self.root, "corrupt.json")
        with open(corrupt, "w", encoding="utf-8") as f:
            f.write("{broken")
        runner2, _ = self.make_runner()
        summary2 = self.run_exec(runner2, live=True, relay_path=corrupt)
        self.assertEqual(summary2["relay"]["status"], "corrupt")
        self.assertTrue(any("relay_health_corrupt" in w for w in summary2["warnings"]))
        with open(self.facts_path, "r", encoding="utf-8") as f:
            facts2 = f.read()
        self.assertIn("状态：**CORRUPT**", facts2)

    def test_live_no_review_docs_recorded(self):
        runner, _ = self.make_runner()
        empty_dirs = []
        for label, dirname in (("planner", "b1"), ("lead", "b2"), ("utility", "b3")):
            bdir = os.path.join(self.root, dirname)
            os.makedirs(os.path.join(bdir, "memory", "archive"), exist_ok=True)
            empty_dirs.append((label, bdir))
        summary = self.run_exec(runner, live=True, bot_dirs=tuple(empty_dirs))
        self.assertEqual(summary["reviewDocs"], [])
        with open(self.facts_path, "r", encoding="utf-8") as f:
            facts = f.read()
        self.assertIn(f"当日（{DATE}）未检出新增/更新的 review 文档", facts)

    def test_live_other_bot_review_doc_included(self):
        other = os.path.join(self.root, "planner", "memory", "archive", "review-plan-2026-12-27.md")
        with open(other, "w", encoding="utf-8") as f:
            f.write("plan review")
        noon = dt.datetime(2026, 12, 27, 13, 0, 0, tzinfo=CST).timestamp()
        os.utime(other, (noon, noon))
        runner, _ = self.make_runner()
        summary = self.run_exec(runner, live=True)
        paths = [d["path"] for d in summary["reviewDocs"]]
        self.assertIn(other, paths)
        self.assertIn(self.today_review, paths)
        with open(self.facts_path, "r", encoding="utf-8") as f:
            facts = f.read()
        self.assertIn(other, facts)


class TestHelpersAndSafety(Stage1TestBase):
    def test_cron_env_safe_path_and_session_scrub(self):
        keys = [
            "ORCA_AGENT_SESSION_ID",
            "ORCA_TERMINAL_HANDLE",
            "ORCA_STRUCTURED_SESSION",
            "ORCA_BOT_TOOLS_TOKEN",
            "CLAUDE_CODE_TEST_FLAG",
        ]
        old = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ[k] = "dummy"
            env = stage1.build_cron_env(strip_session_id=True)
            for k in keys:
                self.assertNotIn(k, env)
            parts = env["PATH"].split(":")
            for req in (
                os.path.join(stage1.ORCA_ROOT, "cli", "bin"),
                os.path.join(stage1.HOME, ".local", "bin"),
                os.path.join(stage1.HOME, ".local", "lib", "node", "bin"),
                "/usr/local/bin",
                "/usr/bin",
                "/bin",
            ):
                self.assertIn(req, parts)
            self.assertEqual(env.get("HOME"), os.environ.get("HOME") or os.path.expanduser("~"))
            self.assertIn("ORCA_CLI_COMMAND", env)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_flock_prevents_reentrancy(self):
        with tempfile.TemporaryDirectory() as td:
            lock_path = os.path.join(td, "test.lock")
            log_path = os.path.join(td, "t.log")
            fp = open(lock_path, "a+", encoding="utf-8")
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                for mode_flag in ("--dry-run", "--live"):
                    proc = subprocess.run(
                        [
                            sys.executable,
                            str(SCRIPTS_DIR / "cron_daily_stage1.py"),
                            mode_flag,
                            "--date",
                            "1999-01-01",
                            "--lock-file",
                            lock_path,
                            "--log-file",
                            log_path,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertIn("skipped: another instance holds", proc.stdout)
                    self.assertNotIn("SEND", proc.stdout)
                    self.assertNotIn("PLAN", proc.stdout)
            finally:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
                fp.close()

    def test_parse_stalled_summary_error_shapes(self):
        for rc, out, err in (
            (2, "", "boom"),
            (0, "", ""),
            (0, "not json", ""),
            (0, "[]", ""),
            (0, json.dumps({"ok": False, "errors": ["x"]}), ""),
        ):
            parsed = stage1.parse_stalled_summary(rc, out, err)
            self.assertEqual(parsed["status"], "error", (rc, out, err))
            self.assertFalse(parsed["ok"])

    def test_format_log_entry_live_and_errors(self):
        runner, _ = self.make_runner(collect_rc=1)
        summary = self.run_exec(runner, live=True)
        text = stage1.format_log_entry(summary)
        self.assertIn("mode=live ok=False", text)
        self.assertIn("collect=failed sendCount=0", text)
        self.assertIn("ERROR: collect_failed", text)

    def test_invalid_date_rejected(self):
        with self.assertRaises(ValueError):
            stage1.execute_stage1(
                live=False,
                env=stage1.build_cron_env(),
                date_str="2026/12/27",
                now_cst=NOW_CST,
                archive_dir=self.archive,
                collect_script=self.collect_script,
                stall_script=self.stall_script,
                relay_health_path=self.relay_path,
                bot_dirs=self.bot_dirs,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
