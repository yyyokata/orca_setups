#!/usr/bin/env python3
"""Unit tests for audit_cron_effectiveness.py (stdlib unittest, all CLI mocked)."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import audit_cron_effectiveness as audit  # noqa: E402

CST = dt.timezone(dt.timedelta(hours=8))
NOW_CST = dt.datetime(2026, 12, 27, 14, 0, 0, tzinfo=CST)
NOW_TS = NOW_CST.timestamp()


def ok_json(result: dict) -> tuple[int, str, str]:
    return 0, json.dumps({"ok": True, "result": result}, ensure_ascii=False), ""


def make_cleanup_runtime(tmp: str, log_file: str, bots: list[str]) -> tuple[dict, dict]:
    profile = {
        "home": tmp,
        "orca_root": os.path.join(tmp, ".orca"),
        "utility_bot_dir": os.path.join(tmp, "bot-4"),
        "bots": {"planner": "Planner", "lead": "Lead", "utility": "Utility", "worker": "Worker"},
        "cleanup": {
            "default_bots": bots,
            "log_file": log_file,
            "bot_prefix_names": ["Utility", "Planner", "Lead"],
            "owner_bots": ["Utility"],
            "internal_collab_bots": ["Lead"],
            "notify_prefix_names": ["Utility"],
        },
        "effectiveness_audit": {
            "state_file": os.path.join(tmp, "state.json"),
            "log_file": os.path.join(tmp, "effectiveness.log"),
            "lock_file": os.path.join(tmp, "lock"),
            "archive_dir": tmp,
        },
    }
    runtime = audit.resolve_runtime(profile, None)
    spec = next(s for s in runtime["scripts"] if s["probe"] == "cleanup")
    return runtime, spec


def make_min_runtime(
    tmp: str,
    *,
    kind: str = "hourly",
    policy: dict | None = None,
) -> dict:
    script_path = os.path.join(tmp, "demo_script.py")
    if not os.path.exists(script_path):
        Path(script_path).write_text("print('demo')\n", encoding="utf-8")
    if policy is None:
        policy = (
            {"min_pass_hours": 0, "min_live_runs": 3}
            if kind == "daily"
            else {"min_pass_hours": 24, "min_live_runs": 2}
        )
    settings = {
        "home": tmp,
        "orca_root": os.path.join(tmp, ".orca"),
        "utility_bot_dir": os.path.join(tmp, "bot-4"),
        "planner_bot_dir": os.path.join(tmp, "bot"),
        "archive_dir": os.path.join(tmp, "archive"),
        "claude_projects_dir": os.path.join(tmp, "projects"),
        "hooks_dir": os.path.join(tmp, "hooks"),
        "shared_rules_dir": os.path.join(tmp, "shared"),
        "utility_bot": "Utility",
        "alert_target": "bot:Utility",
        "orca_bin": os.path.join(tmp, "orca"),
        "cleanup_bots": ["Utility"],
        "cleanup_cfg": {},
        "cleanup_idle_hours": 6.0,
        "hook_window_hours": 1.0,
        "hook_threshold_bytes": 20480,
        "hook_warn_pct": 5.0,
        "hook_fail_pct": 20.0,
        "ci_watch_stale_hours": 2.0,
        "ci_watch_log_stale_minutes": 30.0,
        "canary_windows": [10, 14, 18, 22],
        "canary_grace_minutes": 30.0,
        "canary_window_hours": 4.0,
        "canary_max_usd": 15.0,
        "canary_magpie": "",
        "canary_stall_script": "",
        "canary_primary_pool_match": "primary",
        "patrol_schedules": {},
        "stage1_receipt_bots": ["Planner", "Lead", "Utility"],
        "stage1_schedule_hour": 23,
        "stage1_schedule_minute": 20,
        "stage1_grace_minutes": 30.0,
        "sync_repo": "",
        "sync_config": "",
        "sync_script": "",
        "alert_cooldown_hours": 2.0,
        "max_alert_samples": 12,
        "state_file": os.path.join(tmp, "state.json"),
        "log_file": os.path.join(tmp, "effectiveness.log"),
        "lock_file": os.path.join(tmp, "lock"),
    }
    spec = {
        "key": "demo",
        "name": "demo_script",
        "probe": "fake",
        "kind": kind,
        "paths": [script_path],
        "log_file": "",
        "state_file": "",
        "policy": policy,
        "schedule": None,
    }
    return {"settings": settings, "scripts": [spec], "profile": {}}


class CleanupProbeTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = self.td.name

    def tearDown(self):
        self.td.cleanup()

    def _write_log(self, lines: list[str]) -> str:
        path = os.path.join(self.tmp, "cron-cleanup.log")
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def test_cleanup_recall_and_miss_samples(self):
        log_file = self._write_log(
            [
                "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=2",
                "- Utility: open=4 protected=1 kept=0 close_candidates=2 closed=2 refused=0",
                "  CLOSE [old_periodic_run] aaaaaaaa (30.0h) Planner: old done task A",
                "  CLOSE [old_periodic_run] dddddddd (28.0h) Planner: old done task",
                "- Lead: open=2 protected=0 kept=0 close_candidates=0 closed=0 refused=0",
            ]
        )
        runtime, spec = make_cleanup_runtime(self.tmp, log_file, ["Utility", "Lead"])
        now_ms = int(NOW_TS * 1000)
        chats = {
            "Utility": [
                {
                    "id": "bbbbbbbb-1111-2222-3333-444444444444",
                    "title": "Home",
                    "home": True,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 100 * 3600 * 1000,
                },
                {
                    "id": "cccccccc-1111-2222-3333-444444444444",
                    "title": "Planner: item direct work",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 12 * 3600 * 1000,
                },
                {
                    "id": "eeeeeeee-1111-2222-3333-444444444444",
                    "title": "Planner: stale residual work",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 10 * 3600 * 1000,
                },
                {
                    "id": "ffffffff-1111-2222-3333-444444444444",
                    "title": "Planner: fresh work",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 3600 * 1000,
                },
            ],
            "Lead": [
                {
                    "id": "99999999-1111-2222-3333-444444444444",
                    "title": "Old random subchat",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 7 * 3600 * 1000,
                }
            ],
        }
        items = {
            "Utility": [
                {
                    "number": 11,
                    "title": "Direct item",
                    "status": "in_progress",
                    "chat": {
                        "id": "cccccccc-1111-2222-3333-444444444444",
                        "kind": "subchat",
                        "title": "Planner: item direct work",
                    },
                    "links": [],
                }
            ],
            "Lead": [],
        }

        def runner(cmd, timeout=60, env=None):
            if cmd[1:3] == ["worktree", "ps"]:
                return ok_json({"worktrees": []})
            if cmd[1:3] == ["automations", "list"]:
                return ok_json({"automations": []})
            if cmd[1:3] == ["bot", "chats"]:
                bot = cmd[cmd.index("--bot") + 1]
                return ok_json({"bot": bot, "chats": chats[bot]})
            if cmd[1:4] == ["bot", "item", "list"]:
                bot = cmd[cmd.index("--bot") + 1]
                return ok_json({"items": items[bot]})
            raise AssertionError(f"unexpected cmd: {cmd}")

        res = audit.probe_cleanup(
            runtime, spec, runtime["settings"], NOW_TS, NOW_TS - 3600, runner, {}
        )
        self.assertEqual(res["details"]["closed"], 2)
        self.assertEqual(res["details"]["stale_residual"], 2)
        self.assertEqual(res["miss_count"], 2)
        self.assertEqual(res["recall_pct"], 50.0)
        self.assertEqual(res["status"], "WARN")
        self.assertEqual(res["run_ok_rate"], 1.0)
        stale_samples = [s for s in res["samples"] if s.get("type") == "stale_residual"]
        self.assertEqual(len(stale_samples), 2)
        by_id = {s["chat_id"]: s for s in stale_samples}
        self.assertIn("eeeeeeee-1111-2222-3333-444444444444", by_id)
        self.assertAlmostEqual(
            by_id["eeeeeeee-1111-2222-3333-444444444444"]["idle_hours"], 10.0, places=1
        )
        self.assertIn("suspected_protection", by_id["eeeeeeee-1111-2222-3333-444444444444"])
        self.assertNotIn("cccccccc-1111-2222-3333-444444444444", by_id)
        self.assertNotIn("ffffffff-1111-2222-3333-444444444444", by_id)
        self.assertIn("stale_residual", res["issue_codes"])

    def test_cleanup_zero_closed_zero_stale_is_100pct(self):
        log_file = self._write_log(
            [
                "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=0",
                "- Utility: open=1 protected=1 kept=0 close_candidates=0 closed=0 refused=0",
            ]
        )
        runtime, spec = make_cleanup_runtime(self.tmp, log_file, ["Utility"])
        now_ms = int(NOW_TS * 1000)
        chats = {
            "Utility": [
                {
                    "id": "bbbbbbbb-1111-2222-3333-444444444444",
                    "title": "Home",
                    "home": True,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 100 * 3600 * 1000,
                }
            ]
        }

        def runner(cmd, timeout=60, env=None):
            if cmd[1:3] == ["worktree", "ps"]:
                return ok_json({"worktrees": []})
            if cmd[1:3] == ["automations", "list"]:
                return ok_json({"automations": []})
            if cmd[1:3] == ["bot", "chats"]:
                return ok_json({"bot": "Utility", "chats": chats["Utility"]})
            if cmd[1:4] == ["bot", "item", "list"]:
                return ok_json({"items": []})
            raise AssertionError(f"unexpected cmd: {cmd}")

        res = audit.probe_cleanup(
            runtime, spec, runtime["settings"], NOW_TS, NOW_TS - 3600, runner, {}
        )
        self.assertEqual(res["recall_pct"], 100.0)
        self.assertEqual(res["miss_count"], 0)
        self.assertEqual(res["status"], "PASS")

    def test_cleanup_mis_kill_detection_fails(self):
        log_file = self._write_log(
            [
                "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=1",
                "- Utility: open=1 protected=0 kept=0 close_candidates=1 closed=1 refused=0",
                "  CLOSE [old_periodic_run] bbbbbbbb (30.0h) Home",
            ]
        )
        runtime, spec = make_cleanup_runtime(self.tmp, log_file, ["Utility"])
        now_ms = int(NOW_TS * 1000)
        chats = {
            "Utility": [
                {
                    "id": "bbbbbbbb-1111-2222-3333-444444444444",
                    "title": "Home",
                    "home": True,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 10 * 3600 * 1000,
                }
            ]
        }

        def runner(cmd, timeout=60, env=None):
            if cmd[1:3] == ["worktree", "ps"]:
                return ok_json({"worktrees": []})
            if cmd[1:3] == ["automations", "list"]:
                return ok_json({"automations": []})
            if cmd[1:3] == ["bot", "chats"]:
                return ok_json({"bot": "Utility", "chats": chats["Utility"]})
            if cmd[1:4] == ["bot", "item", "list"]:
                return ok_json({"items": []})
            raise AssertionError(f"unexpected cmd: {cmd}")

        res = audit.probe_cleanup(
            runtime, spec, runtime["settings"], NOW_TS, NOW_TS - 3600, runner, {}
        )
        self.assertEqual(res["status"], "FAIL")
        self.assertIn("mis_kill", res["issue_codes"])
        self.assertEqual(res["details"]["mis_kill"], 1)
        mis = [s for s in res["samples"] if s.get("type") == "mis_kill"]
        self.assertEqual(len(mis), 1)
        self.assertEqual(mis[0]["reason"], "closed_home_title")


class HookProbeTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = self.td.name
        self.projects = os.path.join(self.tmp, "projects")
        self.session_dir = os.path.join(self.projects, "project-a")
        os.makedirs(self.session_dir, exist_ok=True)
        self.now_ts = time.time()

    def tearDown(self):
        self.td.cleanup()

    def _ts(self, offset_seconds: float) -> str:
        val = dt.datetime.fromtimestamp(self.now_ts - offset_seconds, tz=dt.timezone.utc)
        return val.strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_hook_escape_stats_and_top_samples(self):
        path = os.path.join(self.session_dir, "session-1.jsonl")
        lines = [
            json.dumps(
                {
                    "timestamp": self._ts(120),
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cat big.txt"}}
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": self._ts(110),
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t1", "content": "x" * 25000}
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": self._ts(100),
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "/tmp/a.txt"}}
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": self._ts(90),
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t2", "content": "y" * 5000}
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": self._ts(80),
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "t3", "name": "Write", "input": {"file_path": "/tmp/out.txt"}}
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": self._ts(70),
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t3", "content": "z" * 30000}
                        ]
                    },
                }
            ),
            # Outside the 1h window: must be ignored.
            json.dumps(
                {
                    "timestamp": self._ts(7200),
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t4", "content": "w" * 90000}
                        ]
                    },
                }
            ),
        ]
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")

        scan = audit.scan_hook_transcripts(self.projects, 1.0, 20480, self.now_ts)
        self.assertEqual(scan["files_scanned"], 1)
        self.assertEqual(scan["total_results"], 3)
        self.assertEqual(scan["escape_count"], 2)
        self.assertAlmostEqual(scan["escape_rate_pct"], 66.67, places=1)
        self.assertAlmostEqual(scan["coverage_pct"], 33.33, places=1)
        self.assertEqual(len(scan["top_escapes"]), 2)
        self.assertEqual(scan["top_escapes"][0]["tool"], "Write")
        self.assertEqual(scan["top_escapes"][0]["size_bytes"], 30000)
        self.assertIn("/tmp/out.txt", scan["top_escapes"][0]["feature"])
        self.assertEqual(scan["top_escapes"][1]["tool"], "Bash")
        self.assertEqual(scan["top_escapes"][1]["size_bytes"], 25000)

        settings = {
            "claude_projects_dir": self.projects,
            "hook_window_hours": 1.0,
            "hook_threshold_bytes": 20480,
            "hook_warn_pct": 5.0,
            "hook_fail_pct": 20.0,
        }
        res = audit.probe_hooks({}, {}, settings, self.now_ts, self.now_ts - 3600, lambda *a, **kw: (0, "", ""), {})
        self.assertEqual(res["status"], "FAIL")
        self.assertEqual(res["miss_count"], 2)
        self.assertAlmostEqual(res["recall_pct"], 33.33, places=1)
        self.assertEqual(len(res["samples"]), 2)
        self.assertIn("hook_escape_spike", res["issue_codes"])
        self.assertEqual(res["live_runs_new"], 1)


class StateMachineTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = self.td.name

    def tearDown(self):
        self.td.cleanup()

    def _pass_probe(self, live_runs: int = 1):
        calls = {"n": 0}

        def probe(runtime, spec, settings, now_ts, since_ts, runner, env):
            calls["n"] += 1
            return audit._result(
                status="PASS",
                recall_pct=100.0,
                miss_count=0,
                samples=[],
                effectiveness_metric="ok",
                run_ok_rate=1.0,
                issue_codes=[],
                issues=[],
                live_runs_new=live_runs,
            )

        return probe, calls

    def test_default_policies_hourly_and_daily(self):
        profile = {
            "home": self.tmp,
            "orca_root": os.path.join(self.tmp, ".orca"),
            "utility_bot_dir": os.path.join(self.tmp, "bot-4"),
            "bots": {"planner": "Planner", "lead": "Lead", "utility": "Utility"},
            "effectiveness_audit": {"state_file": os.path.join(self.tmp, "s.json")},
        }
        runtime = audit.resolve_runtime(profile, None)
        by_probe = {s["probe"]: s for s in runtime["scripts"]}
        for key in ("cleanup", "ci_watch", "canary", "patrol_health", "patrol_gate", "hooks"):
            self.assertEqual(by_probe[key]["policy"]["min_pass_hours"], 24, key)
            self.assertEqual(by_probe[key]["policy"]["min_live_runs"], 2, key)
        for key in ("daily_stage1", "sync_setups"):
            self.assertEqual(by_probe[key]["policy"]["min_pass_hours"], 0, key)
            self.assertEqual(by_probe[key]["policy"]["min_live_runs"], 3, key)

    def test_sha_change_reenters_observing_and_unchanged_graduated_is_skipped(self):
        runtime = make_min_runtime(self.tmp)
        settings = runtime["settings"]
        script_path = runtime["scripts"][0]["paths"][0]
        current_sha = audit.compute_script_sha256([script_path])
        probe, calls = self._pass_probe(live_runs=1)
        with mock.patch.dict(audit.PROBES, {"fake": probe}):
            # 1) Graduated with unchanged sha -> probe skipped entirely.
            state = {
                "version": 1,
                "scripts": {
                    "demo_script": {
                        "status": "graduated",
                        "file_sha256": current_sha,
                        "consecutive_pass_hours": 24,
                        "observed_live_runs": 2,
                        "observing_since_ts": NOW_TS - 86400,
                        "last_observed_log_ts": None,
                        "last_audit_at": None,
                        "last_status": "PASS",
                        "last_metrics": {
                            "status": "PASS",
                            "recall_pct": 100.0,
                            "miss_count": 0,
                            "run_ok_rate": 1.0,
                            "effectiveness_metric": "ok",
                        },
                        "graduated_at": "2026-12-27 12:00:00",
                        "policy": runtime["scripts"][0]["policy"],
                        "history": [],
                    }
                },
                "alert_cooldowns": {},
                "events": [],
            }
            Path(settings["state_file"]).write_text(json.dumps(state), encoding="utf-8")
            report = audit.run_audit(runtime, live=True, now_ts=NOW_TS, cmd_runner=lambda *a, **kw: (0, "", ""))
            self.assertEqual(calls["n"], 0)
            self.assertTrue(report["scripts"][0]["skipped"])
            self.assertEqual(report["scripts"][0]["state"], "graduated")
            saved = json.loads(Path(settings["state_file"]).read_text(encoding="utf-8"))
            self.assertEqual(saved["scripts"]["demo_script"]["status"], "graduated")

            # 2) Graduated but sha changed -> auto re-enter observing + probe runs.
            state["scripts"]["demo_script"]["file_sha256"] = "0" * 64
            Path(settings["state_file"]).write_text(json.dumps(state), encoding="utf-8")
            report = audit.run_audit(
                runtime, live=True, now_ts=NOW_TS + 3600, cmd_runner=lambda *a, **kw: (0, "", "")
            )
            self.assertEqual(calls["n"], 1)
            res = report["scripts"][0]
            self.assertEqual(res["state"], "observing")
            self.assertFalse(res["skipped"])
            self.assertEqual(res["sha256"], current_sha)
            saved = json.loads(Path(settings["state_file"]).read_text(encoding="utf-8"))
            st = saved["scripts"]["demo_script"]
            self.assertEqual(st["status"], "observing")
            self.assertEqual(st["consecutive_pass_hours"], 1)
            self.assertEqual(st["observed_live_runs"], 1)
            self.assertEqual(st["file_sha256"], current_sha)
            self.assertTrue(
                any(e.get("type") == "sha_changed_observe" for e in report["events"])
            )

    def test_consecutive_pass_auto_graduates_and_removes_hourly_probe(self):
        runtime = make_min_runtime(
            self.tmp, policy={"min_pass_hours": 2, "min_live_runs": 1}
        )
        probe, calls = self._pass_probe(live_runs=1)
        with mock.patch.dict(audit.PROBES, {"fake": probe}):
            r1 = audit.run_audit(runtime, live=True, now_ts=NOW_TS, cmd_runner=lambda *a, **kw: (0, "", ""))
            self.assertEqual(r1["scripts"][0]["state"], "observing")
            self.assertEqual(r1["newly_graduated"], [])
            saved = json.loads(Path(runtime["settings"]["state_file"]).read_text(encoding="utf-8"))
            st = saved["scripts"]["demo_script"]
            self.assertEqual(st["consecutive_pass_hours"], 1)
            self.assertEqual(st["observed_live_runs"], 1)

            r2 = audit.run_audit(
                runtime, live=True, now_ts=NOW_TS + 3600, cmd_runner=lambda *a, **kw: (0, "", "")
            )
            self.assertEqual(r2["scripts"][0]["state"], "graduated")
            self.assertTrue(r2["scripts"][0].get("graduated_now"))
            self.assertEqual(r2["newly_graduated"], ["demo_script"])
            self.assertTrue(r2["alert_required"])
            saved = json.loads(Path(runtime["settings"]["state_file"]).read_text(encoding="utf-8"))
            st = saved["scripts"]["demo_script"]
            self.assertEqual(st["status"], "graduated")
            self.assertIsNotNone(st["graduated_at"])
            self.assertTrue(any(e.get("type") == "graduated" for e in r2["events"]))
            self.assertIn("已稳定毕业、撤除小时观察，转入每日复盘抽检", r2["alert_preview"])

            # Third hour: graduated + unchanged sha -> zero probe overhead.
            r3 = audit.run_audit(
                runtime, live=True, now_ts=NOW_TS + 7200, cmd_runner=lambda *a, **kw: (0, "", "")
            )
            self.assertEqual(calls["n"], 2)
            self.assertTrue(r3["scripts"][0]["skipped"])
            self.assertEqual(r3["scripts"][0]["state"], "graduated")
            self.assertFalse(r3["alert_required"])

    def test_daily_script_graduates_after_three_live_runs(self):
        runtime = make_min_runtime(self.tmp, kind="daily")
        probe, calls = self._pass_probe(live_runs=1)
        with mock.patch.dict(audit.PROBES, {"fake": probe}):
            states = []
            for idx in range(3):
                report = audit.run_audit(
                    runtime,
                    live=True,
                    now_ts=NOW_TS + idx * 3600,
                    cmd_runner=lambda *a, **kw: (0, "", ""),
                )
                states.append(report["scripts"][0]["state"])
            self.assertEqual(states, ["observing", "observing", "graduated"])
            self.assertEqual(calls["n"], 3)
            saved = json.loads(Path(runtime["settings"]["state_file"]).read_text(encoding="utf-8"))
            st = saved["scripts"]["demo_script"]
            self.assertEqual(st["status"], "graduated")
            self.assertEqual(st["observed_live_runs"], 3)


class AlertAndDryRunTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = self.td.name

    def tearDown(self):
        self.td.cleanup()

    def test_alert_dedupe_cooldown_and_new_signature(self):
        runtime = make_min_runtime(self.tmp)
        state = {"codes": ["stale_residual"]}
        send_calls: list[dict] = []

        def probe(runtime_, spec, settings, now_ts, since_ts, runner, env):
            return audit._result(
                status="WARN",
                recall_pct=43.1,
                miss_count=3,
                samples=[{"type": "stale_residual", "chat_id": "c1"}],
                effectiveness_metric="recall=43.1%",
                run_ok_rate=0.75,
                issue_codes=list(state["codes"]),
                issues=["test issue"],
            )

        def fake_runner(cmd, timeout=60, env=None):
            if cmd[1:3] == ["orchestration", "send"]:
                body_file = cmd[cmd.index("--body-file") + 1]
                body = Path(body_file).read_text(encoding="utf-8")
                send_calls.append({"cmd": list(cmd), "body": body})
                return 0, json.dumps({"ok": True}), ""
            raise AssertionError(f"unexpected cmd: {cmd}")

        with mock.patch.dict(audit.PROBES, {"fake": probe}):
            r0 = audit.run_audit(runtime, live=True, now_ts=NOW_TS, cmd_runner=fake_runner)
            self.assertTrue(r0["alert_sent"])
            self.assertFalse(r0["alert_deduped"])
            self.assertEqual(len(send_calls), 1)
            cmd = send_calls[0]["cmd"]
            self.assertEqual(cmd[cmd.index("--from") + 1], "cron-effectiveness-audit")
            self.assertEqual(cmd[cmd.index("--to") + 1], "bot:Utility")
            self.assertEqual(cmd[cmd.index("--chat") + 1], "new")
            self.assertEqual(cmd[cmd.index("--type") + 1], "handoff")
            body = send_calls[0]["body"]
            self.assertIn("recall=43.1%", body)
            self.assertIn("建议修复方向", body)
            self.assertIn("c1", body)

            # Within 2h, same signature -> suppressed.
            r1 = audit.run_audit(
                runtime, live=True, now_ts=NOW_TS + 1800, cmd_runner=fake_runner
            )
            self.assertFalse(r1["alert_sent"])
            self.assertTrue(r1["alert_deduped"])
            self.assertEqual(len(send_calls), 1)

            # Different issue signature -> immediate send despite cooldown.
            state["codes"] = ["hook_escape_spike"]
            r2 = audit.run_audit(
                runtime, live=True, now_ts=NOW_TS + 2400, cmd_runner=fake_runner
            )
            self.assertTrue(r2["alert_sent"])
            self.assertNotEqual(r2["alert_signature"], r0["alert_signature"])
            self.assertEqual(len(send_calls), 2)

            # Original signature after 2h cooldown expires -> send again.
            state["codes"] = ["stale_residual"]
            r3 = audit.run_audit(
                runtime, live=True, now_ts=NOW_TS + 7200 + 60, cmd_runner=fake_runner
            )
            self.assertTrue(r3["alert_sent"])
            self.assertEqual(len(send_calls), 3)

    def test_dry_run_zero_side_effects_and_cli(self):
        runtime = make_min_runtime(self.tmp)
        settings = runtime["settings"]
        send_calls: list = []

        def probe(runtime_, spec, settings_, now_ts, since_ts, runner, env):
            return audit._result(
                status="WARN",
                recall_pct=50.0,
                miss_count=1,
                samples=[{"type": "stale_residual", "chat_id": "c1"}],
                effectiveness_metric="recall=50.0%",
                run_ok_rate=1.0,
                issue_codes=["stale_residual"],
                issues=["stale residual"],
            )

        def fake_runner(cmd, timeout=60, env=None):
            send_calls.append(list(cmd))
            return 0, json.dumps({"ok": True}), ""

        with mock.patch.dict(audit.PROBES, {"fake": probe}):
            report = audit.run_audit(
                runtime, live=False, now_ts=NOW_TS, cmd_runner=fake_runner
            )
            self.assertEqual(report["mode"], "dry-run")
            self.assertTrue(report["alert_required"])
            self.assertFalse(report["alert_sent"])
            self.assertIn("脚本效果审查报告", report["alert_preview"])
            self.assertEqual(send_calls, [])
            self.assertFalse(os.path.exists(settings["state_file"]))
            self.assertFalse(os.path.exists(settings["log_file"]))
            self.assertFalse(os.path.exists(settings["lock_file"]))

        # CLI-level dry-run: only one probe enabled, patched profile, zero writes.
        profile = {
            "home": self.tmp,
            "orca_root": os.path.join(self.tmp, ".orca"),
            "utility_bot_dir": os.path.join(self.tmp, "bot-4"),
            "bots": {"planner": "Planner", "lead": "Lead", "utility": "Utility"},
            "effectiveness_audit": {
                "state_file": os.path.join(self.tmp, "cli-state.json"),
                "log_file": os.path.join(self.tmp, "cli-effectiveness.log"),
                "lock_file": os.path.join(self.tmp, "cli-lock"),
                "scripts": {
                    "cron_cleanup_chats": {},
                    "ci_watch": {"enabled": False},
                    "cron_canary_gate": {"enabled": False},
                    "cron_health_patrol": {"enabled": False},
                    "cron_patrol_gate": {"enabled": False},
                    "claude_hooks": {"enabled": False},
                    "cron_daily_stage1": {"enabled": False},
                    "cron_sync_setups": {"enabled": False},
                },
            },
        }
        buf = io.StringIO()
        with mock.patch.object(audit, "load_profile", return_value=profile), mock.patch.dict(
            audit.PROBES, {"cleanup": probe}
        ), contextlib.redirect_stdout(buf):
            rc = audit.main(["--dry-run", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["mode"], "dry-run")
        self.assertEqual(payload["overall"], "ALERT")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "cli-state.json")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "cli-effectiveness.log")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "cli-lock")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
