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
import cron_cleanup_chats as cleanup  # noqa: E402
import cron_sync_setups  # noqa: E402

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
        "cleanup_state_file": os.path.join(tmp, "cleanup-state.json"),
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
                    "lastActivityAt": now_ms - 30 * 3600 * 1000,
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
            by_id["eeeeeeee-1111-2222-3333-444444444444"]["idle_hours"], 30.0, places=1
        )
        self.assertIn("suspected_protection", by_id["eeeeeeee-1111-2222-3333-444444444444"])
        self.assertNotIn("cccccccc-1111-2222-3333-444444444444", by_id)
        self.assertNotIn("ffffffff-1111-2222-3333-444444444444", by_id)
        self.assertIn("stale_residual", res["issue_codes"])

    def test_cleanup_excludes_protected_under24h_and_orca_refused(self):
        log_file = self._write_log(
            [
                "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=3",
                "- Utility: open=5 protected=3 kept=1 close_candidates=1 closed=1 refused=0",
                "  CLOSE [rule3_idle_over_24h] aaaaaaaa (30.0h) Old closed chat",
                "- Lead: open=2 protected=1 kept=0 close_candidates=1 closed=0 refused=1",
                "  CLOSE [rule2_bot_internal_collab_15m] rrrrrrrr (40.0h) Planner: unanswered handoff",
                "      REFUSED_SUMMARY: [x1] It has running workers, unread mail or an unanswered request. (ids: rrrrrrrr)",
            ]
        )
        runtime, spec = make_cleanup_runtime(self.tmp, log_file, ["Utility", "Lead"])
        now_ms = int(NOW_TS * 1000)
        chats = {
            "Utility": [
                {
                    "id": "11111111-1111-2222-3333-444444444444",
                    "title": "好奇问一下这个工具能接入吗？",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 30 * 3600 * 1000,
                },
                {
                    "id": "22222222-1111-2222-3333-444444444444",
                    "title": "General owner bot topic under 24h",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 18 * 3600 * 1000,
                },
                {
                    "id": "33333333-1111-2222-3333-444444444444",
                    "title": "Daily recurring review run 3",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 14 * 3600 * 1000,
                },
                {
                    "id": "55555555-1111-2222-3333-444444444444",
                    "title": "Daily recurring review run 1",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 50 * 3600 * 1000,
                },
                {
                    "id": "66666666-1111-2222-3333-444444444444",
                    "title": "One-off audit run 1",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 40 * 3600 * 1000,
                },
                {
                    "id": "77777777-1111-2222-3333-444444444444",
                    "title": "Home",
                    "home": True,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 100 * 3600 * 1000,
                },
            ],
            "Lead": [
                {
                    "id": "rrrrrrrr-1111-2222-3333-444444444444",
                    "title": "Planner: unanswered handoff",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 40 * 3600 * 1000,
                },
                {
                    "id": "44444444-1111-2222-3333-444444444444",
                    "title": "MR13974 review work",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 10 * 3600 * 1000,
                },
                {
                    "id": "88888888-1111-2222-3333-444444444444",
                    "title": "Open item #153 old direct chat",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": now_ms - 50 * 3600 * 1000,
                },
            ],
        }
        items = {
            "Utility": [],
            "Lead": [
                {
                    "number": 153,
                    "title": "Fix MR !13974",
                    "status": "in_progress",
                    "chat": {
                        "id": "88888888-1111-2222-3333-444444444444",
                        "kind": "subchat",
                        "title": "Open item #153 old direct chat",
                    },
                    "links": [],
                }
            ],
        }

        def runner(cmd, timeout=60, env=None):
            if cmd[1:3] == ["worktree", "ps"]:
                return ok_json({"worktrees": []})
            if cmd[1:3] == ["automations", "list"]:
                return ok_json(
                    {
                        "automations": [
                            {
                                "id": "auto-1",
                                "name": "Daily recurring review",
                                "enabled": True,
                                "schedule": "30 23 * * *",
                            }
                        ]
                    }
                )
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
        self.assertEqual(res["status"], "WARN")
        self.assertAlmostEqual(res["recall_pct"], 33.3, places=1)
        self.assertEqual(res["miss_count"], 2)
        self.assertEqual(res["details"]["stale_residual"], 2)
        self.assertEqual(res["details"]["refused_stale"], 1)
        self.assertEqual(res["details"]["protected_stale"], 3)
        stale_ids = {
            s.get("chat_id")
            for s in res["samples"]
            if s.get("type") == "stale_residual"
        }
        self.assertEqual(
            stale_ids,
            {
                "55555555-1111-2222-3333-444444444444",
                "66666666-1111-2222-3333-444444444444",
            },
        )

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

    def _run_probe(
        self,
        log_lines: list[str],
        *,
        chats: dict[str, list[dict]] | None = None,
        items: dict[str, list[dict]] | None = None,
        item_show: dict[int, object] | None = None,
        now_ts: float = NOW_TS,
        bots: list[str] | None = None,
        state_content: object = None,
    ) -> tuple[dict, list[list[str]]]:
        bots = bots or ["Utility"]
        log_file = self._write_log(log_lines)
        runtime, spec = make_cleanup_runtime(self.tmp, log_file, bots)
        state_path = os.path.join(self.tmp, "cleanup-state.json")
        if state_content is not None:
            Path(state_path).write_text(
                state_content
                if isinstance(state_content, str)
                else json.dumps(state_content, ensure_ascii=False),
                encoding="utf-8",
            )
        else:
            try:
                os.unlink(state_path)
            except FileNotFoundError:
                pass
        runtime["settings"]["cleanup_state_file"] = state_path
        chats = chats or {b: [] for b in bots}
        items = items or {b: [] for b in bots}
        item_show = item_show or {}
        show_calls: list[list[str]] = []
        show_page_idx: dict[int, int] = {}

        def runner(cmd, timeout=60, env=None):
            if cmd[1:3] == ["worktree", "ps"]:
                return ok_json({"worktrees": []})
            if cmd[1:3] == ["automations", "list"]:
                return ok_json({"automations": []})
            if cmd[1:3] == ["bot", "chats"]:
                bot = cmd[cmd.index("--bot") + 1]
                return ok_json({"bot": bot, "chats": chats.get(bot, [])})
            if cmd[1:4] == ["bot", "item", "list"]:
                bot = cmd[cmd.index("--bot") + 1]
                return ok_json({"items": items.get(bot, [])})
            if cmd[1:4] == ["bot", "item", "show"]:
                num = int(cmd[4])
                show_calls.append(list(cmd))
                idx = show_page_idx.get(num, 0)
                show_page_idx[num] = idx + 1
                val = item_show.get(num)
                if isinstance(val, list):
                    val = val[idx] if idx < len(val) else {"item": {}, "events": []}
                elif idx > 0 and isinstance(val, dict):
                    val = {"item": {}, "events": []}
                if isinstance(val, tuple):
                    return val
                if val is None:
                    return 1, "", "item show failed"
                return ok_json(val)
            raise AssertionError(f"unexpected cmd: {cmd}")

        res = audit.probe_cleanup(
            runtime, spec, runtime["settings"], now_ts, now_ts - 3600, runner, {}
        )
        return res, show_calls

    def test_cleanup_mis_kill_item_timeline_filters_only_closed_at_round(self):
        round_ms = int(NOW_TS * 1000) - 3600 * 1000
        cid = "dddddddd-1111-2222-3333-444444444444"
        log_lines = [
            "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=1",
            "- Utility: open=0 protected=0 kept=0 close_candidates=1 closed=1 refused=0",
            "  CLOSE [rule2_bot_internal_collab_15m] dddddddd (0.5h) Planner: direct item work",
        ]
        items = {
            "Utility": [
                {
                    "number": 181,
                    "title": "Direct item",
                    "status": "in_progress",
                    "chat": {"id": cid, "kind": "subchat", "title": "Planner: direct item work"},
                    "links": [],
                }
            ]
        }
        def status_ev(eid: str, at: int, src: str, dst: str) -> dict:
            return {"id": eid, "kind": "status", "at": at, "data": {"from": src, "to": dst}}

        def made_ev(eid: str, at: int, status: str = "planned") -> dict:
            return {"id": eid, "kind": "made", "at": at, "data": {"status": status}}

        def commented_ev(idx: int, at: int) -> dict:
            return {"id": f"c{idx}", "kind": "commented", "at": at, "data": {"text": "x"}}

        made = made_ev("e1", round_ms - 3 * 3600 * 1000)
        in_progress = status_ev("e2", round_ms - 2 * 3600 * 1000, "planned", "in_progress")
        done_before = status_ev("e3", round_ms - 10 * 60 * 1000, "in_progress", "done")
        done_after = status_ev("e4", round_ms + 10 * 60 * 1000, "in_progress", "done")
        waiting_before = status_ev("e5", round_ms - 10 * 60 * 1000, "planned", "waiting")
        reopen_after = status_ev("e6", round_ms + 10 * 60 * 1000, "done", "in_progress")
        created_ev = made_ev("e7", round_ms + 1000)
        unknown_ev = made_ev("e8", round_ms - 1000, "mystery")
        first_page_50 = [
            made_ev("p0", round_ms - 4 * 3600 * 1000),
            status_ev("p1", round_ms - 3 * 3600 * 1000, "planned", "in_progress"),
            *[commented_ev(i, round_ms - 2 * 3600 * 1000) for i in range(47)],
            status_ev("p2", round_ms - 3600 * 1000, "in_progress", "done"),
        ]
        reopen_before = status_ev("p3", round_ms - 5 * 60 * 1000, "done", "in_progress")
        active_page_50 = [
            made_ev("q0", round_ms - 4 * 3600 * 1000),
            status_ev("q1", round_ms - 3 * 3600 * 1000, "planned", "in_progress"),
            *[commented_ev(100 + i, round_ms - 2 * 3600 * 1000) for i in range(48)],
        ]
        done_in_page2 = status_ev("q2", round_ms - 10 * 60 * 1000, "in_progress", "done")
        reopen_after_round = status_ev("q3", round_ms + 10 * 60 * 1000, "done", "in_progress")
        done_page = [
            made_ev("r0", round_ms - 2 * 3600 * 1000),
            status_ev("r1", round_ms - 10 * 60 * 1000, "planned", "done"),
        ]
        cases = [
            (
                "closed_then_reopened",
                {"item": {"lastEventId": "e6"}, "events": [made, in_progress, done_before, reopen_after]},
                False,
                1,
            ),
            (
                "unsorted_events_still_closed",
                {"item": {"lastEventId": "e3"}, "events": [done_before, made, in_progress]},
                False,
                1,
            ),
            (
                "created_after_round",
                {"item": {"createdAt": round_ms + 1000, "lastEventId": "e7"}, "events": [created_ev]},
                False,
                1,
            ),
            (
                "active_in_progress",
                {"item": {"lastEventId": "e4"}, "events": [made, in_progress, done_after]},
                True,
                1,
            ),
            (
                "active_waiting",
                {"item": {"lastEventId": "e4"}, "events": [made, waiting_before, done_after]},
                True,
                1,
            ),
            ("planned_only", {"item": {"lastEventId": "e1"}, "events": [made]}, True, 1),
            ("cli_failure", (1, "", "boom"), True, 1),
            ("no_valid_events", {"item": {"createdAt": round_ms - 1000}, "events": []}, True, 1),
            (
                "unknown_state",
                {"item": {"lastEventId": "e8"}, "events": [unknown_ev]},
                True,
                1,
            ),
            (
                "first_page_50_done_after_page_reopen_before_round",
                [
                    {"item": {"lastEventId": "p3"}, "events": first_page_50},
                    {"item": {}, "events": [reopen_before]},
                ],
                True,
                2,
            ),
            (
                "first_page_active_after_page_done_then_reopen_after_round",
                [
                    {"item": {"lastEventId": "q3"}, "events": active_page_50},
                    {"item": {}, "events": [done_in_page2, reopen_after_round]},
                ],
                False,
                2,
            ),
            (
                "empty_tail_before_last_event",
                [
                    {"item": {"lastEventId": "r9"}, "events": done_page},
                    {"item": {}, "events": []},
                ],
                True,
                2,
            ),
            (
                "cursor_no_progress",
                [
                    {"item": {"lastEventId": "s9"}, "events": [
                        made_ev("s0", round_ms - 2 * 3600 * 1000),
                        status_ev("s1", round_ms - 10 * 60 * 1000, "planned", "done"),
                    ]},
                    {"item": {}, "events": [
                        status_ev("s1", round_ms - 10 * 60 * 1000, "planned", "done"),
                    ]},
                ],
                True,
                2,
            ),
            (
                "max_pages_cap",
                [
                    {"item": {"lastEventId": "z99"}, "events": [commented_ev(0, round_ms - 1000)]},
                    *[
                        {"item": {}, "events": [commented_ev(i, round_ms - 1000)]}
                        for i in range(1, 12)
                    ],
                ],
                True,
                10,
            ),
            (
                "after_page_cli_failure",
                [
                    {"item": {"lastEventId": "u9"}, "events": [
                        made_ev("u0", round_ms - 2 * 3600 * 1000),
                        status_ev("u1", round_ms - 10 * 60 * 1000, "planned", "done"),
                    ]},
                    (1, "", "boom"),
                ],
                True,
                2,
            ),
        ]
        for name, show_result, expect_mis_kill, expected_calls in cases:
            with self.subTest(name=name):
                res, show_calls = self._run_probe(
                    log_lines, items=items, item_show={181: show_result}
                )
                self.assertEqual([c[4] for c in show_calls], ["181"] * expected_calls, name)
                if expected_calls > 1:
                    self.assertTrue(all("--after" in c for c in show_calls[1:]), name)
                    first_events = show_result[0].get("events", [])
                    self.assertEqual(
                        show_calls[1][show_calls[1].index("--after") + 1],
                        first_events[-1]["id"],
                        name,
                    )
                self.assertEqual(res["details"]["mis_kill"], 1 if expect_mis_kill else 0, name)
                mis = [s for s in res["samples"] if s.get("type") == "mis_kill"]
                if expect_mis_kill:
                    self.assertEqual(res["status"], "FAIL", name)
                    self.assertEqual([s["reason"] for s in mis], ["closed_open_item_chat"], name)
                else:
                    self.assertEqual(res["status"], "PASS", name)
                    self.assertEqual(mis, [], name)

        two_round_log = [
            "[2026-12-27 12:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=1",
            "- Utility: open=0 protected=0 kept=0 close_candidates=1 closed=1 refused=0",
            "  CLOSE [rule2_bot_internal_collab_15m] dddddddd (0.5h) Planner: direct item work",
            "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=1",
            "- Utility: open=0 protected=0 kept=0 close_candidates=1 closed=1 refused=0",
            "  CLOSE [rule2_bot_internal_collab_15m] dddddddd (0.5h) Planner: direct item work",
        ]
        round1_ms = round_ms - 3600 * 1000
        cache_pages = [
            {
                "item": {"lastEventId": "m3"},
                "events": [
                    made_ev("m0", round1_ms - 3 * 3600 * 1000),
                    status_ev("m1", round1_ms - 2 * 3600 * 1000, "planned", "in_progress"),
                    status_ev("m2", round1_ms - 10 * 60 * 1000, "in_progress", "done"),
                ],
            },
            {
                "item": {},
                "events": [
                    status_ev("m3", round1_ms + 30 * 60 * 1000, "done", "in_progress"),
                ],
            },
        ]
        res, show_calls = self._run_probe(two_round_log, items=items, item_show={181: cache_pages})
        self.assertEqual(len(show_calls), 2)
        self.assertTrue(all("--after" in c for c in show_calls[1:]))
        mis = [s for s in res["samples"] if s.get("type") == "mis_kill"]
        self.assertEqual(res["details"]["mis_kill"], 1)
        self.assertEqual([s["round_ts"] for s in mis], ["2026-12-27 13:00:00"])
        self.assertEqual(res["status"], "FAIL")

    def test_cleanup_mis_kill_ignores_dry_run_refused_and_scans_live_fallback(self):
        live_header = "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=2"
        dry_run_header = "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=dry-run ok=True stalled=0 alert_sent=False candidates=1"
        cases = [
            (
                "dry_run_only",
                [
                    dry_run_header,
                    "- Utility: open=0 protected=0 kept=0 close_candidates=1 closed=1 refused=0",
                    "  CLOSE [old_periodic_run] bbbbbbbb (30.0h) Home",
                ],
                [],
            ),
            (
                "refused_in_live_round",
                [
                    live_header,
                    "- Utility: open=0 protected=0 kept=0 close_candidates=2 closed=2 refused=1",
                    "  CLOSE [rule2_bot_notify_or_cron_30m] rrrrrrrr (40.0h) Home",
                    "  CLOSE [rule2_bot_notify_or_cron_30m] hhhhhhhh (40.0h) Home",
                    "      REFUSED_SUMMARY: [x1] It has running workers, unread mail or an unanswered request. (ids: rrrrrrrr)",
                ],
                ["hhhhhhhh"],
            ),
            (
                "incomplete_live_round_fallback",
                [
                    "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False",
                    "- Utility: open=0 protected=0 kept=0 close_candidates=1 closed=1 refused=0",
                    "  CLOSE [old_periodic_run] hhhhhhhh (30.0h) Home",
                ],
                ["hhhhhhhh"],
            ),
        ]
        for name, log_lines, expected_prefixes in cases:
            with self.subTest(name=name):
                res, show_calls = self._run_probe(log_lines)
                self.assertEqual(show_calls, [], name)
                prefixes = [
                    s["chat_id_prefix"]
                    for s in res["samples"]
                    if s.get("type") == "mis_kill"
                ]
                self.assertEqual(prefixes, expected_prefixes, name)
                self.assertEqual(res["details"]["mis_kill"], len(expected_prefixes), name)

    def test_cleanup_stale_residual_anchors_fast_rule_to_last_round_threshold(self):
        notify_cid = "43e0c898-1111-2222-3333-444444444444"
        created_ts = dt.datetime(2026, 12, 27, 23, 41, 0, tzinfo=CST).timestamp()

        def notify_chat():
            return {
                "id": notify_cid,
                "title": "Utility: 2026-12-27 全员正向表扬通报（无需回复）",
                "home": False,
                "self": False,
                "closed": False,
                "lastActivityAt": int(created_ts * 1000),
            }

        cases = [
            (
                "previous_round_under_30m",
                dt.datetime(2026, 12, 28, 0, 30, 1, tzinfo=CST).timestamp(),
                [
                    "[2026-12-28 00:00:01] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=1",
                    "- Utility: open=1 protected=0 kept=1 close_candidates=0 closed=0 refused=0",
                ],
                False,
            ),
            (
                "last_round_past_30m",
                dt.datetime(2026, 12, 28, 0, 35, 0, tzinfo=CST).timestamp(),
                [
                    "[2026-12-28 00:30:01] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=1",
                    "- Utility: open=1 protected=0 kept=0 close_candidates=1 closed=0 refused=0",
                ],
                True,
            ),
        ]
        for name, now_ts, log_lines, expect_stale in cases:
            with self.subTest(name=name):
                res, _ = self._run_probe(
                    log_lines, chats={"Utility": [notify_chat()]}, now_ts=now_ts
                )
                stale = [s for s in res["samples"] if s.get("type") == "stale_residual"]
                self.assertEqual(res["details"]["stale_residual"], 1 if expect_stale else 0, name)
                self.assertEqual([s["chat_id"] for s in stale], [notify_cid] if expect_stale else [], name)
                self.assertEqual(res["status"], "WARN" if expect_stale else "PASS", name)

    def test_cleanup_stale_anchor_fallback_when_cleanup_stalled_or_missing(self):
        notify_cid = "db26bdd9-1111-2222-3333-444444444444"
        general_cid = "eeeeeeee-1111-2222-3333-444444444444"
        notify_created = dt.datetime(2026, 12, 27, 23, 41, 0, tzinfo=CST).timestamp()
        fresh_notify = dt.datetime(2026, 12, 27, 23, 50, 0, tzinfo=CST).timestamp()
        general_28h = dt.datetime(2026, 12, 26, 10, 0, 0, tzinfo=CST).timestamp()
        general_31h = dt.datetime(2026, 12, 26, 7, 0, 0, tzinfo=CST).timestamp()
        stale_live = [
            "[2026-12-27 22:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=1",
            "- Utility: open=1 protected=0 kept=1 close_candidates=0 closed=0 refused=0",
        ]

        def notify_chat(cid: str, ts: float) -> dict:
            return {
                "id": cid,
                "title": "Utility: 2026-12-27 全员正向表扬通报（无需回复）",
                "home": False,
                "self": False,
                "closed": False,
                "lastActivityAt": int(ts * 1000),
            }

        def general_chat(ts: float) -> dict:
            return {
                "id": general_cid,
                "title": "General owner bot topic",
                "home": False,
                "self": False,
                "closed": False,
                "lastActivityAt": int(ts * 1000),
            }

        def live_round(ts_str: str) -> list[str]:
            return [
                f"[{ts_str}] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=1",
                "- Utility: open=1 protected=0 kept=1 close_candidates=0 closed=0 refused=0",
            ]

        cases = [
            (
                "stale_anchor_past_threshold",
                dt.datetime(2026, 12, 28, 0, 35, 0, tzinfo=CST).timestamp(),
                stale_live,
                notify_chat(notify_cid, notify_created),
                True,
            ),
            (
                "stale_anchor_fresh_cross_day_notify",
                dt.datetime(2026, 12, 28, 0, 10, 0, tzinfo=CST).timestamp(),
                stale_live,
                notify_chat(notify_cid, fresh_notify),
                False,
            ),
            (
                "missing_anchor_past_threshold",
                dt.datetime(2026, 12, 28, 0, 35, 0, tzinfo=CST).timestamp(),
                [
                    "[2026-12-27 22:00:00] [cron_cleanup_chats] mode=dry-run ok=True stalled=0 alert_sent=False candidates=0",
                    "- Utility: open=0 protected=0 kept=0 close_candidates=0 closed=0 refused=0",
                ],
                notify_chat(notify_cid, notify_created),
                True,
            ),
            (
                "general_24h_old_proof_stale_anchor",
                NOW_TS,
                live_round("2026-12-27 12:00:00"),
                general_chat(general_28h),
                True,
            ),
            (
                "general_24h_old_proof_anchor_89m",
                NOW_TS,
                live_round("2026-12-27 12:31:00"),
                general_chat(general_28h),
                True,
            ),
            (
                "general_24h_old_proof_anchor_91m",
                NOW_TS,
                live_round("2026-12-27 12:29:00"),
                general_chat(general_28h),
                True,
            ),
            (
                "general_24h_missing_anchor_fallback",
                NOW_TS,
                [
                    "[2026-12-27 12:00:00] [cron_cleanup_chats] mode=dry-run ok=True stalled=0 alert_sent=False candidates=0",
                    "- Utility: open=0 protected=0 kept=0 close_candidates=0 closed=0 refused=0",
                ],
                general_chat(general_31h),
                True,
            ),
        ]
        for name, now_ts, log_lines, chat, expect_stale in cases:
            with self.subTest(name=name):
                res, _ = self._run_probe(
                    log_lines, chats={"Utility": [chat]}, now_ts=now_ts
                )
                stale_ids = [
                    s["chat_id"]
                    for s in res["samples"]
                    if s.get("type") == "stale_residual"
                ]
                self.assertEqual(res["details"]["stale_residual"], 1 if expect_stale else 0, name)
                self.assertEqual(stale_ids, [chat["id"]] if expect_stale else [], name)
                self.assertEqual(res["status"], "WARN" if expect_stale else "PASS", name)

        state = {
            "version": 1,
            "refused_chats": {
                general_cid: {
                    "bot": "Utility",
                    "first_refused_at": int(NOW_TS * 1000) - 30 * 3600 * 1000,
                    "last_refused_at": int(NOW_TS * 1000) - 1000,
                    "reason": "It has running workers, unread mail or an unanswered request.",
                    "title": "General owner bot topic",
                }
            },
        }
        res, _ = self._run_probe(
            live_round("2026-12-27 12:00:00"),
            chats={"Utility": [general_chat(general_28h)]},
            now_ts=NOW_TS,
            state_content=state,
        )
        self.assertEqual(res["details"]["stale_residual"], 0)
        self.assertEqual(res["details"]["refused_zombie_24h"], 1)
        self.assertEqual(res["details"]["refused_zombies"], 1)
        self.assertEqual(res["details"]["refused_stale"], 1)
        self.assertIn("refused_zombie_24h", res["issue_codes"])
        self.assertNotIn("stale_residual", res["issue_codes"])
        zombies = [s for s in res["samples"] if s.get("type") == "refused_zombie_24h"]
        self.assertEqual([z["chat_id"] for z in zombies], [general_cid])
        self.assertEqual(res["status"], "WARN")


class RefusedZombieAuditTests(unittest.TestCase):
    HOUR_MS = 3600 * 1000

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = self.td.name
        self.now_ms = int(NOW_TS * 1000)
        self.chat_id = "rrrrrrrr-1111-2222-3333-444444444444"
        self.state_file = os.path.join(self.tmp, "cleanup-state.json")

    def tearDown(self):
        self.td.cleanup()

    def _write_log(
        self,
        refused_ids: list[str],
        extra_lines: list[str] | None = None,
        tail_lines: list[str] | None = None,
    ) -> str:
        path = os.path.join(self.tmp, "cron-cleanup.log")
        lines = [
            "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=1",
            "- Lead: open=1 protected=0 kept=0 close_candidates=1 closed=0 refused=1",
        ]
        if extra_lines:
            lines.extend(extra_lines)
        if refused_ids:
            ids = ", ".join(cid[:8] for cid in refused_ids)
            lines.append(
                "      REFUSED_SUMMARY: [x1] It has running workers, unread mail or an unanswered request. "
                f"(ids: {ids})"
            )
        if tail_lines:
            lines.extend(tail_lines)
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def _write_state(self, content) -> str:
        if isinstance(content, str):
            Path(self.state_file).write_text(content, encoding="utf-8")
        else:
            Path(self.state_file).write_text(json.dumps(content, ensure_ascii=False), encoding="utf-8")
        return self.state_file

    def _probe(
        self,
        *,
        state_content,
        refused_ids: list[str] | None = None,
        chats_by_bot: dict[str, list[dict]] | None = None,
        items_by_bot: dict[str, list[dict]] | None = None,
        automations: list[dict] | None = None,
        bots: list[str] | None = None,
        trailing_lines: list[str] | None = None,
    ) -> dict:
        bots = bots or ["Lead"]
        refused_ids = refused_ids if refused_ids is not None else [self.chat_id]
        log_file = self._write_log(refused_ids, tail_lines=trailing_lines)
        runtime, spec = make_cleanup_runtime(self.tmp, log_file, bots)
        if state_content is not None:
            self._write_state(state_content)
        else:
            try:
                os.unlink(self.state_file)
            except FileNotFoundError:
                pass
        runtime["settings"]["cleanup_state_file"] = self.state_file
        if chats_by_bot is None:
            chats_by_bot = {
                "Lead": [{
                    "id": self.chat_id,
                    "title": "Planner: unanswered handoff",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": self.now_ms - 40 * self.HOUR_MS,
                }]
            }
        items_by_bot = items_by_bot or {b: [] for b in bots}
        automations = automations or []

        def runner(cmd, timeout=60, env=None):
            if cmd[1:3] == ["worktree", "ps"]:
                return ok_json({"worktrees": []})
            if cmd[1:3] == ["automations", "list"]:
                return ok_json({"automations": automations})
            if cmd[1:3] == ["bot", "chats"]:
                bot = cmd[cmd.index("--bot") + 1]
                return ok_json({"bot": bot, "chats": chats_by_bot.get(bot, [])})
            if cmd[1:4] == ["bot", "item", "list"]:
                bot = cmd[cmd.index("--bot") + 1]
                return ok_json({"items": items_by_bot.get(bot, [])})
            raise AssertionError(f"unexpected cmd: {cmd}")

        return audit.probe_cleanup(
            runtime, spec, runtime["settings"], NOW_TS, NOW_TS - 3600, runner, {}
        )

    def _state_entry(self, *, first_refused_at, bot="Lead", chat_id=None, **extra):
        entry = {
            "bot": bot,
            "first_refused_at": first_refused_at,
            "last_refused_at": self.now_ms - 1000,
            "reason": "It has running workers, unread mail or an unanswered request.",
            "title": "Planner: unanswered handoff",
        }
        entry.update(extra)
        return {"version": 1, "refused_chats": {chat_id or self.chat_id: entry}}

    def test_refused_over_24h_becomes_zombie_and_emits_issue_sample_alert_detail(self):
        state = self._state_entry(
            first_refused_at=self.now_ms - 30 * self.HOUR_MS,
            reason="",
        )
        res = self._probe(
            state_content=state,
            trailing_lines=[
                "[2026-12-27 13:05:00] [cron_cleanup_chats] mode=dry-run ok=True stalled=0 alert_sent=False candidates=0",
                "- Lead: open=0 protected=0 kept=0 close_candidates=0 closed=0 refused=0",
                "[2026-12-27 13:10:00] [cron_cleanup_chats] skipped: another instance holds /tmp/cleanup.lock",
            ],
        )
        self.assertEqual(res["status"], "WARN")
        self.assertIn("refused_zombie_24h", res["issue_codes"])
        self.assertEqual(res["details"]["refused_zombie_24h"], 1)
        self.assertEqual(res["details"]["refused_zombies"], 1)
        self.assertEqual(res["details"]["refused_stale"], 1)
        self.assertEqual(res["details"]["cleanup_state_error"], "")
        self.assertEqual(res["details"]["last_round_ts"], "2026-12-27 13:00:00")
        self.assertTrue(res["details"]["last_round_ok"])
        zombies = [s for s in res["samples"] if s.get("type") == "refused_zombie_24h"]
        self.assertEqual(len(zombies), 1)
        z = zombies[0]
        self.assertEqual(z["bot"], "Lead")
        self.assertEqual(z["chat_id"], self.chat_id)
        self.assertAlmostEqual(z["refused_hours"], 30.0, places=1)
        self.assertEqual(z["first_refused_at"], self.now_ms - 30 * self.HOUR_MS)
        self.assertIn("unanswered request", z["reason"])
        self.assertEqual(res["alert_detail"], f"zombies:{self.chat_id}")
        self.assertIn("24h", audit.suggest_fix(res))

        # Persistent state independently drives zombie classification even without
        # a refused_summary in the live log round.
        res_state_only = self._probe(state_content=state, refused_ids=[])
        self.assertEqual(res_state_only["details"]["refused_zombies"], 1)
        self.assertIn("refused_zombie_24h", res_state_only["issue_codes"])

    def test_under_24h_exact_boundary_invalid_and_bot_mismatch_not_zombie(self):
        cases = [
            ("under_24h", self._state_entry(first_refused_at=self.now_ms - 1 * self.HOUR_MS)),
            ("exact_24h", self._state_entry(first_refused_at=self.now_ms - 24 * self.HOUR_MS)),
            ("invalid_first", self._state_entry(first_refused_at=True)),
            (
                "bot_mismatch",
                self._state_entry(first_refused_at=self.now_ms - 30 * self.HOUR_MS, bot="Utility"),
            ),
            ("no_state_file", None),
        ]
        for name, state in cases:
            with self.subTest(name=name):
                res = self._probe(state_content=state)
                self.assertNotIn("refused_zombie_24h", res["issue_codes"], name)
                self.assertNotIn("cleanup_state_error", res["issue_codes"], name)
                self.assertEqual(res["details"]["refused_zombies"], 0, name)
                self.assertEqual(res["details"]["refused_stale"], 1, name)
                self.assertEqual(
                    [s for s in res["samples"] if s.get("type") == "refused_zombie_24h"],
                    [],
                    name,
                )

    def test_corrupt_or_ambiguous_state_never_guesses_zombie(self):
        bad_states = [
            "{corrupt",
            "[]",
            json.dumps({"refused_chats": []}),
            json.dumps({"version": 1}),
        ]
        for raw in bad_states:
            with self.subTest(raw=raw[:20]):
                res = self._probe(state_content=raw)
                self.assertEqual(res["status"], "WARN")
                self.assertIn("cleanup_state_error", res["issue_codes"])
                self.assertTrue(any("cleanup_state_corrupt" in i for i in res["issues"]))
                self.assertEqual(res["details"]["refused_zombies"], 0)
                self.assertEqual(res["details"]["refused_stale"], 1)
                self.assertNotIn("refused_zombie_24h", res["issue_codes"])
                self.assertNotEqual(res["details"]["cleanup_state_error"], "")

        ambiguous = {
            "version": 1,
            "refused_chats": {
                "rrrrrrrr-aaaa-2222-3333-444444444444": {
                    "bot": "Lead",
                    "first_refused_at": self.now_ms - 30 * self.HOUR_MS,
                },
                "rrrrrrrr-bbbb-2222-3333-444444444444": {
                    "bot": "Lead",
                    "first_refused_at": self.now_ms - 30 * self.HOUR_MS,
                },
            },
        }
        res_amb = self._probe(state_content=ambiguous)
        self.assertEqual(res_amb["details"]["refused_zombies"], 0)
        self.assertEqual(res_amb["details"]["refused_stale"], 1)
        self.assertNotIn("refused_zombie_24h", res_amb["issue_codes"])

    def test_excludes_active_home_owner_open_item_and_automation_protected_chats(self):
        old = self.now_ms - 30 * self.HOUR_MS
        active_id = "aaaaaaaa-1111-2222-3333-444444444444"
        home_id = "bbbbbbbb-1111-2222-3333-444444444444"
        owner_id = "cccccccc-1111-2222-3333-444444444444"
        item_id = "dddddddd-1111-2222-3333-444444444444"
        auto_id = "eeeeeeee-1111-2222-3333-444444444444"
        zombie_id = "ffffffff-1111-2222-3333-444444444444"
        refused_ids = [active_id, home_id, owner_id, item_id, auto_id, zombie_id]
        chats = {
            "Utility": [
                {
                    "id": active_id,
                    "title": "Planner: active work",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": self.now_ms - 1 * self.HOUR_MS,
                },
                {
                    "id": home_id,
                    "title": "Home",
                    "home": True,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": old,
                },
                {
                    "id": owner_id,
                    "title": "好奇问一下这个工具能接入吗？",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": old,
                },
                {
                    "id": item_id,
                    "title": "Open item direct work",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": old,
                },
                {
                    "id": auto_id,
                    "title": "Planner: auto target",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": old,
                },
                {
                    "id": zombie_id,
                    "title": "Planner: zombie",
                    "home": False,
                    "self": False,
                    "closed": False,
                    "lastActivityAt": old,
                },
            ],
        }
        items = {
            "Utility": [{
                "number": 301,
                "title": "Open item",
                "status": "in_progress",
                "chat": {"id": item_id, "kind": "subchat", "title": "Open item direct work"},
                "links": [],
            }]
        }
        automations = [{
            "id": "auto-1",
            "name": "Targeted automation",
            "enabled": True,
            "bot": {"runsIn": f"chat:{auto_id}"},
        }]
        state = {
            "version": 1,
            "refused_chats": {
                cid: {"bot": "Utility", "first_refused_at": old, "last_refused_at": old}
                for cid in refused_ids
            },
        }
        res = self._probe(
            state_content=state,
            refused_ids=refused_ids,
            chats_by_bot=chats,
            items_by_bot=items,
            automations=automations,
            bots=["Utility"],
        )
        zombies = [s for s in res["samples"] if s.get("type") == "refused_zombie_24h"]
        self.assertEqual([z["chat_id"] for z in zombies], [zombie_id])
        self.assertEqual(res["details"]["refused_zombies"], 1)
        self.assertEqual(res["alert_detail"], f"zombies:{zombie_id}")
        self.assertGreaterEqual(res["details"]["protected_stale"], 2)

    def test_alert_dedupe_cooldown_new_zombie_set_and_recovery(self):
        runtime = make_min_runtime(self.tmp)
        state = {"detail": "zombies:id1", "codes": ["refused_zombie_24h"]}
        send_calls: list[dict] = []

        def probe(runtime_, spec, settings, now_ts, since_ts, runner, env):
            if not state["codes"]:
                return audit._result(
                    status="PASS",
                    recall_pct=100.0,
                    miss_count=0,
                    samples=[],
                    effectiveness_metric="recall=100.0%",
                    run_ok_rate=1.0,
                    issue_codes=[],
                    issues=[],
                    alert_detail="",
                )
            return audit._result(
                status="WARN",
                recall_pct=100.0,
                miss_count=0,
                samples=[{"type": "refused_zombie_24h", "chat_id": state["detail"].split(":", 1)[1]}],
                effectiveness_metric="zombies=1",
                run_ok_rate=1.0,
                issue_codes=list(state["codes"]),
                issues=["1 refused chat(s) remain open for >24h"],
                alert_detail=state["detail"],
            )

        def fake_runner(cmd, timeout=60, env=None):
            if cmd[1:3] == ["orchestration", "send"]:
                body_file = cmd[cmd.index("--body-file") + 1]
                send_calls.append({"cmd": list(cmd), "body": Path(body_file).read_text(encoding="utf-8")})
                return 0, json.dumps({"ok": True}), ""
            raise AssertionError(f"unexpected cmd: {cmd}")

        with mock.patch.dict(audit.PROBES, {"fake": probe}):
            r0 = audit.run_audit(runtime, live=True, now_ts=NOW_TS, cmd_runner=fake_runner)
            self.assertTrue(r0["alert_sent"])
            self.assertIn("zombies:id1", "|".join(r0["alert_components"]))
            self.assertEqual(len(send_calls), 1)

            r1 = audit.run_audit(runtime, live=True, now_ts=NOW_TS + 1800, cmd_runner=fake_runner)
            self.assertFalse(r1["alert_sent"])
            self.assertTrue(r1["alert_deduped"])
            self.assertEqual(len(send_calls), 1)

            state["detail"] = "zombies:id2"
            r2 = audit.run_audit(runtime, live=True, now_ts=NOW_TS + 2400, cmd_runner=fake_runner)
            self.assertTrue(r2["alert_sent"])
            self.assertNotEqual(r2["alert_signature"], r0["alert_signature"])
            self.assertEqual(len(send_calls), 2)

            state["detail"] = ""
            state["codes"] = []
            r3 = audit.run_audit(runtime, live=True, now_ts=NOW_TS + 3000, cmd_runner=fake_runner)
            self.assertFalse(r3["alert_required"])
            self.assertEqual(len(send_calls), 2)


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
            # 1) Bash escape (>16KB)
            json.dumps(
                {
                    "timestamp": self._ts(180),
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cat big.txt"}}
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": self._ts(175),
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t1", "content": "x" * 25000}
                        ]
                    },
                }
            ),
            # 2) Bash truncated by pre_bash_guard: exit=0 AND non-zero `Exit code 1\n` prefix (F1) + unknown recovery
            json.dumps(
                {
                    "timestamp": self._ts(170),
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "t_btrunc", "name": "Bash", "input": {"command": "rg foo ."}}
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": self._ts(165),
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "t_btrunc",
                                "content": "[pre_bash_guard] exit=0 bytes=40000 lines=900 log=/tmp/claude-out/a.log\npreview",
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "t_unknown_nz",
                                "content": "Exit code 1\n[pre_bash_guard] exit=1 bytes=25000 lines=400 log=/tmp/claude-out/b.log\nerr",
                            },
                        ]
                    },
                }
            ),
            # 3) Bash >16KB escapes: incidental mention AND oversized deny-marker body (G2) must still count as escape
            json.dumps(
                {
                    "timestamp": self._ts(160),
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "t_binc", "name": "Bash", "input": {"command": "cat pre_bash_guard.py"}},
                            {"type": "tool_use", "id": "t_bdeny_big", "name": "Bash", "input": {"command": "cat old.log"}},
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": self._ts(155),
                    "message": {
                        "content": [
                            {"type": "tool_result", "tool_use_id": "t_binc", "content": "hdr [pre_bash_guard] " + ("b" * 18000)},
                            {"type": "tool_result", "tool_use_id": "t_bdeny_big", "content": "[pre_bash_guard] 拦截 " + ("d" * 18000)},
                        ]
                    },
                }
            ),
            # 4) Read oversized deny + Read duplicate-read deny (excluded from >16KB denominator) + small Read
            json.dumps(
                {
                    "timestamp": self._ts(140),
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "t_rdeny", "name": "Read", "input": {"file_path": "/tmp/big.py"}},
                            {"type": "tool_use", "id": "t_rdup", "name": "Read", "input": {"file_path": "/tmp/dup.py"}},
                            {"type": "tool_use", "id": "t2", "name": "Read", "input": {"file_path": "/tmp/a.txt"}},
                        ]
                    },
                }
            ),
            json.dumps(
                {
                    "timestamp": self._ts(130),
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "t_rdeny",
                                "content": "PreToolUse:Read hook error: [pre_read_guard] 拦截无切片整读：`big.py` 大小 30,000 B",
                            },
                            {
                                "type": "tool_result",
                                "tool_use_id": "t_rdup",
                                "content": "PreToolUse:Read hook error: [pre_read_guard] 拦截同会话重复读取：`dup.py` 大小 8,000 B",
                            },
                            {"type": "tool_result", "tool_use_id": "t2", "content": "y" * 5000},
                        ]
                    },
                }
            ),
            # 5) 20 small Bash calls to ensure tiny commands CANNOT dilute Bash oversized recall!
            *[
                json.dumps(
                    {
                        "timestamp": self._ts(120 - i),
                        "message": {
                            "content": [
                                {"type": "tool_use", "id": f"tsmall_{i}", "name": "Bash", "input": {"command": "echo ok"}},
                                {"type": "tool_result", "tool_use_id": f"tsmall_{i}", "content": "ok\n"},
                            ]
                        },
                    }
                )
                for i in range(20)
            ],
            # 6) Other tool (Write) >16KB escape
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

        scan = audit.scan_hook_transcripts(self.projects, 1.0, 16384, self.now_ts)
        self.assertEqual(scan["files_scanned"], 1)
        self.assertEqual(scan["total_results"], 29)
        # Read: 1 oversized deny / 1 oversized total = 100.0% (dup_denied=1 excluded from denominator)
        self.assertEqual(scan["read"]["denied"], 1)
        self.assertEqual(scan["read"]["dup_denied"], 1)
        self.assertEqual(scan["read"]["escaped"], 0)
        self.assertEqual(scan["read"]["oversized_total"], 1)
        self.assertAlmostEqual(scan["read"]["recall_pct"], 100.0, places=1)
        # Bash: 2 truncated (exit=0 + recovered Exit code 1), 3 escaped (t1 + incidental + >16KB deny body) => 2/5 = 40.0%
        self.assertEqual(scan["bash"]["denied"], 0)
        self.assertEqual(scan["bash"]["truncated"], 2)
        self.assertEqual(scan["bash"]["escaped"], 3)
        self.assertEqual(scan["bash"]["oversized_total"], 5)
        self.assertAlmostEqual(scan["bash"]["recall_pct"], 40.0, places=1)
        self.assertAlmostEqual(scan["bash"]["escape_rate_pct"], 60.0, places=1)
        # Effective coverage is worst across Read, Bash, and other = 40.0%
        self.assertEqual(scan["escape_count"], 4)
        self.assertEqual(scan["other_escape_count"], 1)
        self.assertAlmostEqual(scan["coverage_pct"], 40.0, places=1)
        self.assertAlmostEqual(scan["escape_rate_pct"], 60.0, places=1)
        self.assertEqual(len(scan["top_escapes"]), 4)
        self.assertEqual(scan["top_escapes"][0]["tool"], "Write")
        self.assertEqual(scan["top_escapes"][0]["size_bytes"], 30000)

        settings = {
            "claude_projects_dir": self.projects,
            "hook_window_hours": 1.0,
            "hook_threshold_bytes": 16384,
            "hook_warn_pct": 5.0,
            "hook_fail_pct": 20.0,
        }
        res = audit.probe_hooks({}, {}, settings, self.now_ts, self.now_ts - 3600, lambda *a, **kw: (0, "", ""), {})
        self.assertEqual(res["status"], "FAIL")
        self.assertEqual(res["miss_count"], 4)
        self.assertAlmostEqual(res["recall_pct"], 40.0, places=1)
        self.assertIn("hook_escape_spike", res["issue_codes"])
        self.assertIn("bash_recall=40.0%", res["effectiveness_metric"])
        self.assertIn("read_recall=100.0%", res["effectiveness_metric"])
        self.assertEqual(res["live_runs_new"], 1)
        # F7: same window with since_ts >= latest oversized sample must not double-count live_runs_new.
        res_dup = audit.probe_hooks({}, {}, settings, self.now_ts, self.now_ts, lambda *a, **kw: (0, "", ""), {})
        self.assertEqual(res_dup["live_runs_new"], 0)

        # F6: active Bash=100% + 2 Write escapes out of 3 results => top-level recall/status must agree (33.33% FAIL).
        Path(path).write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "timestamp": self._ts(60),
                            "message": {
                                "content": [
                                    {"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "rg x"}},
                                    {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": "/tmp/1"}},
                                    {"type": "tool_use", "id": "w2", "name": "Write", "input": {"file_path": "/tmp/2"}},
                                    {"type": "tool_result", "tool_use_id": "b1", "content": "[pre_bash_guard] exit=0 bytes=30000 lines=500 log=/tmp/a.log\nok"},
                                    {"type": "tool_result", "tool_use_id": "w1", "content": "w" * 20000},
                                    {"type": "tool_result", "tool_use_id": "w2", "content": "w" * 20000},
                                ]
                            },
                        }
                    )
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        res_other = audit.probe_hooks({}, {}, settings, self.now_ts, self.now_ts - 3600, lambda *a, **kw: (0, "", ""), {})
        self.assertEqual(res_other["status"], "FAIL")
        self.assertAlmostEqual(res_other["recall_pct"], 33.33, places=1)
        self.assertAlmostEqual(res_other["details"]["escape_rate_pct"], 66.67, places=1)

        # F7: silent small-only window (oversized_total=0) must PASS with live_runs_new=0.
        Path(path).write_text(
            json.dumps(
                {
                    "timestamp": self._ts(30),
                    "message": {
                        "content": [
                            {"type": "tool_use", "id": "s1", "name": "Bash", "input": {"command": "echo hi"}},
                            {"type": "tool_result", "tool_use_id": "s1", "content": "hi\n"},
                        ]
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        res_quiet = audit.probe_hooks({}, {}, settings, self.now_ts, self.now_ts - 3600, lambda *a, **kw: (0, "", ""), {})
        self.assertEqual(res_quiet["status"], "PASS")
        self.assertEqual(res_quiet["live_runs_new"], 0)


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

    def _graduated_state(self, spec, sha: str, **entry_overrides) -> dict:
        entry = {
            "status": "graduated",
            "file_sha256": sha,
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
            "policy": spec["policy"],
            "history": [],
        }
        entry.update(entry_overrides)
        return {
            "version": 1,
            "scripts": {spec["name"]: entry},
            "alert_cooldowns": {},
            "events": [],
        }

    def _write_state(self, settings, state) -> None:
        Path(settings["state_file"]).write_text(json.dumps(state), encoding="utf-8")

    def _run_audit(self, runtime, now_ts=NOW_TS, *, live=True, runner=None):
        return audit.run_audit(
            runtime,
            live=live,
            now_ts=now_ts,
            cmd_runner=runner or (lambda *a, **kw: (0, "", "")),
        )

    def test_default_policies_hourly_and_daily(self):
        profile = {
            "home": self.tmp,
            "orca_root": os.path.join(self.tmp, ".orca"),
            "utility_bot_dir": os.path.join(self.tmp, "bot-4"),
            "bots": {"planner": "Planner", "lead": "Lead", "utility": "Utility"},
            "effectiveness_audit": {"state_file": os.path.join(self.tmp, "s.json")},
        }
        runtime = audit.resolve_runtime(profile, None)
        self.assertEqual(
            runtime["settings"]["cleanup_state_file"],
            os.path.join(self.tmp, ".orca", "state", "cron-cleanup-state.json"),
        )
        profile_path = os.path.join(self.tmp, "custom-state.json")
        profile["cleanup"] = {"state_file": profile_path}
        runtime_custom = audit.resolve_runtime(profile, None)
        self.assertEqual(runtime_custom["settings"]["cleanup_state_file"], profile_path)
        env_path = os.path.join(self.tmp, "env-state.json")
        with mock.patch.dict(os.environ, {"ORCA_CLEANUP_STATE": env_path}):
            runtime_env = audit.resolve_runtime(profile, None)
        self.assertEqual(runtime_env["settings"]["cleanup_state_file"], env_path)
        by_probe = {s["probe"]: s for s in runtime["scripts"]}
        for key in ("cleanup", "ci_watch", "canary", "patrol_health", "patrol_gate", "hooks"):
            self.assertEqual(by_probe[key]["policy"]["min_pass_hours"], 24, key)
            self.assertEqual(by_probe[key]["policy"]["min_live_runs"], 2, key)
        for key in ("daily_stage1", "sync_setups"):
            self.assertEqual(by_probe[key]["policy"]["min_pass_hours"], 0, key)
            self.assertEqual(by_probe[key]["policy"]["min_live_runs"], 3, key)

    def test_sha_change_reenters_observing_and_unchanged_graduated_is_skipped(self):
        runtime = make_min_runtime(self.tmp)
        spec = runtime["scripts"][0]
        settings = runtime["settings"]
        current_sha = audit.compute_script_sha256(spec["paths"])
        probe, calls = self._pass_probe(live_runs=1)
        with mock.patch.dict(audit.PROBES, {"fake": probe}):
            # 1) Graduated with unchanged sha -> probe skipped entirely.
            self._write_state(settings, self._graduated_state(spec, current_sha))
            report = self._run_audit(runtime, NOW_TS)
            self.assertEqual(calls["n"], 0)
            self.assertTrue(report["scripts"][0]["skipped"])
            self.assertEqual(report["scripts"][0]["state"], "graduated")
            saved = json.loads(Path(settings["state_file"]).read_text(encoding="utf-8"))
            self.assertEqual(saved["scripts"]["demo_script"]["status"], "graduated")

            # 2) Graduated but sha changed -> auto re-enter observing + probe runs.
            self._write_state(settings, self._graduated_state(spec, "0" * 64))
            report = self._run_audit(runtime, NOW_TS + 3600)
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
            r1 = self._run_audit(runtime, NOW_TS)
            self.assertEqual(r1["scripts"][0]["state"], "observing")
            self.assertEqual(r1["newly_graduated"], [])
            saved = json.loads(Path(runtime["settings"]["state_file"]).read_text(encoding="utf-8"))
            st = saved["scripts"]["demo_script"]
            self.assertEqual(st["consecutive_pass_hours"], 1)
            self.assertEqual(st["observed_live_runs"], 1)

            r2 = self._run_audit(runtime, NOW_TS + 3600)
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
            r3 = self._run_audit(runtime, NOW_TS + 7200)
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
                report = self._run_audit(runtime, NOW_TS + idx * 3600)
                states.append(report["scripts"][0]["state"])
            self.assertEqual(states, ["observing", "observing", "graduated"])
            self.assertEqual(calls["n"], 3)
            saved = json.loads(Path(runtime["settings"]["state_file"]).read_text(encoding="utf-8"))
            st = saved["scripts"]["demo_script"]
            self.assertEqual(st["status"], "graduated")
            self.assertEqual(st["observed_live_runs"], 3)

    def test_graduated_cleanup_health_precheck_skips_clean_and_rechecks_zombie_or_corrupt(self):
        runtime = make_min_runtime(self.tmp)
        spec = runtime["scripts"][0]
        spec["key"] = "cron_cleanup_chats"
        spec["name"] = "cron_cleanup_chats"
        spec["probe"] = "cleanup"
        settings = runtime["settings"]
        cleanup_state_file = settings["cleanup_state_file"]
        sha = audit.compute_script_sha256(spec["paths"])
        probe_state = {
            "calls": 0,
            "status": "WARN",
            "issue_codes": ["refused_zombie_24h"],
            "issues": ["1 refused chat(s) remain open for >24h"],
            "alert_detail": "zombies:z1",
        }

        def probe(runtime_, spec_, settings_, now_ts, since_ts, runner, env):
            probe_state["calls"] += 1
            if probe_state["status"] == "PASS":
                return audit._result(
                    status="PASS",
                    recall_pct=100.0,
                    miss_count=0,
                    samples=[],
                    effectiveness_metric="ok",
                    run_ok_rate=1.0,
                    issue_codes=[],
                    issues=[],
                )
            return audit._result(
                status=probe_state["status"],
                recall_pct=100.0,
                miss_count=0,
                samples=[{"type": "refused_zombie_24h", "chat_id": "z1"}],
                effectiveness_metric="zombies=1",
                run_ok_rate=1.0,
                issue_codes=list(probe_state["issue_codes"]),
                issues=list(probe_state["issues"]),
                alert_detail=probe_state["alert_detail"],
            )

        send_calls: list[list[str]] = []

        def fake_runner(cmd, timeout=60, env=None):
            if cmd[1:3] == ["orchestration", "send"]:
                send_calls.append(list(cmd))
                return 0, json.dumps({"ok": True}), ""
            raise AssertionError(f"unexpected cmd: {cmd}")

        def reset_state() -> None:
            self._write_state(settings, self._graduated_state(spec, sha))

        def write_refused(entries: dict) -> None:
            Path(cleanup_state_file).write_text(
                json.dumps({"version": 1, "refused_chats": entries}),
                encoding="utf-8",
            )

        def refused_entry(bot: str, first_ms: int) -> dict:
            return {"bot": bot, "first_refused_at": first_ms}

        now_ms = int(NOW_TS * 1000)
        with mock.patch.dict(audit.PROBES, {"cleanup": probe}):
            # Missing / healthy / <=24h / non-managed entries keep the zero-CLI skip.
            skip_cases = [
                ("missing", None),
                ("healthy", {}),
                ("under24h", {"under24": refused_entry("Utility", now_ms - 3600 * 1000)}),
                ("exact24h", {
                    "exact": refused_entry("Utility", now_ms - audit.REFUSED_ZOMBIE_MS),
                }),
                ("non_cleanup_bot", {
                    "other": refused_entry("OtherBot", now_ms - 30 * 3600 * 1000),
                }),
            ]
            for case_name, entries in skip_cases:
                with self.subTest(case=case_name):
                    reset_state()
                    if entries is None:
                        if os.path.exists(cleanup_state_file):
                            os.unlink(cleanup_state_file)
                    else:
                        write_refused(entries)
                    r_skip = self._run_audit(runtime, NOW_TS, runner=fake_runner)
                    self.assertTrue(r_skip["scripts"][0]["skipped"], case_name)
                    self.assertEqual(r_skip["scripts"][0]["state"], "graduated")
                    self.assertEqual(probe_state["calls"], 0)
                    self.assertFalse(r_skip["alert_required"])
                    saved = json.loads(Path(settings["state_file"]).read_text(encoding="utf-8"))
                    self.assertEqual(
                        saved["scripts"]["cron_cleanup_chats"]["status"], "graduated"
                    )

            # Local >24h managed-Bot entry triggers live probe; WARN downgrades and alerts.
            reset_state()
            write_refused({"z1": refused_entry("Utility", now_ms - 30 * 3600 * 1000)})
            r_zombie = self._run_audit(runtime, NOW_TS + 3600, runner=fake_runner)
            self.assertEqual(probe_state["calls"], 1)
            self.assertFalse(r_zombie["scripts"][0]["skipped"])
            self.assertEqual(r_zombie["scripts"][0]["state"], "observing")
            self.assertTrue(r_zombie["alert_required"])
            self.assertTrue(r_zombie["alert_sent"])
            self.assertEqual(
                [i["name"] for i in r_zombie["issues"]],
                ["cron_cleanup_chats"],
            )
            self.assertTrue(
                any(e.get("type") == "cleanup_health_recheck" for e in r_zombie["events"])
            )
            saved = json.loads(Path(settings["state_file"]).read_text(encoding="utf-8"))
            st = saved["scripts"]["cron_cleanup_chats"]
            self.assertEqual(st["status"], "observing")
            self.assertIsNone(st["graduated_at"])
            self.assertEqual(st["consecutive_pass_hours"], 0)
            self.assertEqual(st["observed_live_runs"], 0)
            self.assertTrue(saved["alert_cooldowns"])

            # Corrupt local state triggers live verification; FAIL also downgrades and alerts.
            reset_state()
            probe_state["status"] = "FAIL"
            probe_state["issue_codes"] = ["cleanup_state_error"]
            probe_state["issues"] = ["cleanup refused state unreadable"]
            probe_state["alert_detail"] = ""
            Path(cleanup_state_file).write_text("{corrupt", encoding="utf-8")
            r_corrupt = self._run_audit(runtime, NOW_TS + 7200, runner=fake_runner)
            self.assertEqual(probe_state["calls"], 2)
            self.assertEqual(r_corrupt["scripts"][0]["state"], "observing")
            self.assertTrue(r_corrupt["alert_required"])
            self.assertTrue(r_corrupt["alert_sent"])
            self.assertEqual(
                [i["name"] for i in r_corrupt["issues"]],
                ["cron_cleanup_chats"],
            )
            saved = json.loads(Path(settings["state_file"]).read_text(encoding="utf-8"))
            st = saved["scripts"]["cron_cleanup_chats"]
            self.assertEqual(st["status"], "observing")
            self.assertIsNone(st["graduated_at"])
            self.assertTrue(saved["alert_cooldowns"])

            # Live PASS proves a false alarm: returned and persisted graduation stay intact.
            reset_state()
            probe_state["status"] = "PASS"
            write_refused({"stale": refused_entry("Utility", now_ms - 30 * 3600 * 1000)})
            sends_before = len(send_calls)
            r_pass = self._run_audit(runtime, NOW_TS + 10800, runner=fake_runner)
            self.assertEqual(probe_state["calls"], 3)
            self.assertFalse(r_pass["scripts"][0]["skipped"])
            self.assertEqual(r_pass["scripts"][0]["state"], "graduated")
            self.assertEqual(r_pass["newly_graduated"], [])
            self.assertFalse(r_pass["alert_required"])
            self.assertEqual(r_pass["issues"], [])
            self.assertEqual(len(send_calls), sends_before)
            saved = json.loads(Path(settings["state_file"]).read_text(encoding="utf-8"))
            st = saved["scripts"]["cron_cleanup_chats"]
            self.assertEqual(st["status"], "graduated")
            self.assertEqual(st["consecutive_pass_hours"], 24)
            self.assertEqual(st["observed_live_runs"], 2)
            self.assertEqual(st["graduated_at"], "2026-12-27 12:00:00")

            # Dry-run precheck positive sends no alert and leaves on-disk graduated state.
            reset_state()
            probe_state["status"] = "WARN"
            probe_state["issue_codes"] = ["refused_zombie_24h"]
            probe_state["issues"] = ["1 refused chat(s) remain open for >24h"]
            probe_state["alert_detail"] = "zombies:z1"
            write_refused({"z1": refused_entry("Utility", now_ms - 30 * 3600 * 1000)})
            state_before = Path(settings["state_file"]).read_text(encoding="utf-8")
            sends_before = len(send_calls)
            r_dry = self._run_audit(
                runtime, NOW_TS + 14400, live=False, runner=fake_runner
            )
            self.assertEqual(probe_state["calls"], 4)
            self.assertEqual(r_dry["scripts"][0]["state"], "observing")
            self.assertTrue(r_dry["alert_required"])
            self.assertFalse(r_dry["alert_sent"])
            self.assertEqual(len(send_calls), sends_before)
            self.assertEqual(
                Path(settings["state_file"]).read_text(encoding="utf-8"), state_before
            )
            saved = json.loads(state_before)
            st = saved["scripts"]["cron_cleanup_chats"]
            self.assertEqual(st["status"], "graduated")
            self.assertEqual(st["consecutive_pass_hours"], 24)
            self.assertEqual(st["observed_live_runs"], 2)
            self.assertEqual(st["graduated_at"], "2026-12-27 12:00:00")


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


class DailyStage1ProbeTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = self.td.name

    def tearDown(self):
        self.td.cleanup()

    def _make_stage1_runtime(self, script_mtime: float, log_exists: bool = False):
        archive_dir = os.path.join(self.tmp, "archive")
        os.makedirs(archive_dir, exist_ok=True)
        script_path = os.path.join(self.tmp, "cron_daily_stage1.py")
        Path(script_path).write_text("# stage1\n", encoding="utf-8")
        os.utime(script_path, (script_mtime, script_mtime))
        log_path = os.path.join(archive_dir, "cron-stage1.log")
        if log_exists:
            Path(log_path).write_text(
                "[2026-12-27 23:20:10] [cron_daily_stage1] mode=live ok=True date=2026-12-27 collect=ok sendCount=2\n",
                encoding="utf-8",
            )
        profile = {
            "home": self.tmp,
            "orca_root": os.path.join(self.tmp, ".orca"),
            "utility_bot_dir": os.path.join(self.tmp, "bot-4"),
            "bots": {"planner": "Planner", "lead": "Lead", "utility": "Utility"},
            "stage1": {
                "log_file": log_path,
                "archive_dir": archive_dir,
                "target_roles": ["planner", "lead"],
            },
            "collect": {
                "bots": ["Planner", "Lead", "Utility"],
            },
            "effectiveness_audit": {
                "state_file": os.path.join(self.tmp, "state.json"),
                "log_file": os.path.join(self.tmp, "effectiveness.log"),
                "lock_file": os.path.join(self.tmp, "lock"),
                "archive_dir": archive_dir,
                "scripts": {
                    "cron_daily_stage1": {"path": script_path, "log_file": log_path}
                },
            },
        }
        runtime = audit.resolve_runtime(profile, None)
        spec = next(s for s in runtime["scripts"] if s["probe"] == "daily_stage1")
        return runtime, spec, archive_dir

    def test_stage1_receipt_bots_follow_target_roles_and_pre_cutover_passes(self):
        # Installed on 2026-12-27 11:20 (after 2026-12-26 23:20 slot); audited at 2026-12-27 14:00
        installed_ts = dt.datetime(2026, 12, 27, 11, 20, 0, tzinfo=CST).timestamp()
        runtime, spec, archive_dir = self._make_stage1_runtime(installed_ts, log_exists=False)
        self.assertEqual(runtime["settings"]["stage1_receipt_bots"], ["Planner", "Lead"])
        Path(os.path.join(archive_dir, "daily-facts-2026-12-26.md")).write_text("facts\n", encoding="utf-8")

        res = audit.probe_daily_stage1(
            runtime, spec, runtime["settings"], NOW_TS, NOW_TS - 3600, lambda *a, **kw: (0, "", ""), {}
        )
        self.assertEqual(res["status"], "pending")
        self.assertEqual(res["recall_pct"], 100.0)
        self.assertEqual(res["miss_count"], 0)
        self.assertEqual(res["live_runs_new"], 0)
        self.assertTrue(res["details"]["awaiting_first_run"])

    def test_stage1_warns_after_first_scheduled_slot_if_log_or_receipt_missing(self):
        # Installed on 2026-12-27 11:20; audited after 2026-12-27 23:55 (past 23:20 + 30m grace)
        installed_ts = dt.datetime(2026, 12, 27, 11, 20, 0, tzinfo=CST).timestamp()
        after_slot_ts = dt.datetime(2026, 12, 27, 23, 55, 0, tzinfo=CST).timestamp()
        runtime, spec, archive_dir = self._make_stage1_runtime(installed_ts, log_exists=False)
        Path(os.path.join(archive_dir, "daily-facts-2026-12-26.md")).write_text("facts\n", encoding="utf-8")

        res = audit.probe_daily_stage1(
            runtime, spec, runtime["settings"], after_slot_ts, after_slot_ts - 3600, lambda *a, **kw: (0, "", ""), {}
        )
        self.assertEqual(res["status"], "WARN")
        self.assertIn("log_missing", res["issue_codes"])
        self.assertIn("missing_receipt", res["issue_codes"])
        self.assertEqual(res["details"]["missing_receipts"], ["Planner", "Lead"])

    def test_stage1_passes_with_two_target_role_receipts_only(self):
        installed_ts = dt.datetime(2026, 12, 27, 11, 20, 0, tzinfo=CST).timestamp()
        after_slot_ts = dt.datetime(2026, 12, 27, 23, 55, 0, tzinfo=CST).timestamp()
        runtime, spec, archive_dir = self._make_stage1_runtime(installed_ts, log_exists=True)
        Path(os.path.join(archive_dir, "daily-facts-2026-12-27.md")).write_text("facts\n", encoding="utf-8")
        Path(os.path.join(archive_dir, "stage1-reply-2026-12-27-Planner.md")).write_text("p\n", encoding="utf-8")
        Path(os.path.join(archive_dir, "stage1-reply-2026-12-27-Lead.md")).write_text("l\n", encoding="utf-8")

        res = audit.probe_daily_stage1(
            runtime, spec, runtime["settings"], after_slot_ts, after_slot_ts - 3600, lambda *a, **kw: (0, "", ""), {}
        )
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["recall_pct"], 100.0)
        self.assertEqual(res["miss_count"], 0)
        self.assertEqual(res["live_runs_new"], 1)


class AuditHardeningTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = self.td.name

    def tearDown(self):
        self.td.cleanup()

    def _sync_spec(self, lines=None, *, write_log=True):
        log_path = os.path.join(self.tmp, "cron-sync.log")
        if write_log:
            if lines is None:
                lines = [
                    f"[2026-12-27 13:00:00] [{cron_sync_setups.SOURCE_TAG}] "
                    f"pushed {'a' * 40} to origin/main"
                ]
            Path(log_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        elif os.path.exists(log_path):
            os.unlink(log_path)
        return {
            "name": "cron_sync_setups",
            "probe": "sync_setups",
            "kind": "daily",
            "paths": [],
            "log_file": log_path,
            "state_file": "",
            "policy": {},
            "schedule": None,
        }

    def _run_sync_probe(self, lines=None, *, write_log=True):
        runtime = make_min_runtime(self.tmp)
        sync_script = os.path.join(self.tmp, "sync-from-local.py")
        Path(sync_script).write_text("# stub\n", encoding="utf-8")
        settings = dict(runtime["settings"])
        settings.update(
            {
                "sync_repo": self.tmp,
                "sync_config": os.path.join(self.tmp, "sync.config.local.json"),
                "sync_script": sync_script,
            }
        )
        drift = json.dumps({"summary": {"untracked": 0, "missing": 0, "changed": 0}})
        return audit.probe_sync_setups(
            runtime,
            self._sync_spec(lines, write_log=write_log),
            settings,
            NOW_TS,
            NOW_TS - 7200,
            lambda cmd, timeout=60, env=None: (0, drift, ""),
            {},
        )

    def test_sync_probe_real_log_contract(self):
        tag = cron_sync_setups.SOURCE_TAG
        self.assertEqual(tag, "cron-sync-setups")

        def line(message, source_tag=tag):
            return f"[2026-12-27 13:00:00] [{source_tag}] {message}"

        cases = [
            ("pushed", [line(f"pushed {'a' * 40} to origin/main")], "PASS", 1, 1.0, 0, "present"),
            ("no_changes", [line("no changes detected; exiting silently")], "PASS", 1, 1.0, 0, "present"),
            (
                "manual_review_handoff",
                [line("manual-review handoff sent to bot:Utility (untracked=3 diff_only_changed=0 missing=0)")],
                "PASS", 1, 1.0, 0, "present",
            ),
            (
                "failed_at_rollback",
                [
                    line("FAILED at tests: unittest discover failed"),
                    line("rollback reset failed: boom"),
                ],
                "FAIL", 1, 0.0, 2, "present",
            ),
            (
                "repo_not_ready_multiline",
                [
                    line("ok=False reason=repo_not_ready detail=worktree is not clean; skipping"),
                    line("repo-not-ready alert sent to bot:utility (worktree is not clean; skipping)"),
                ],
                "FAIL", 1, 0.0, 1, "present",
            ),
            (
                "success_plus_multiline_failure",
                [
                    line(f"pushed {'c' * 40} to origin/main"),
                    line("ok=False reason=repo_not_ready detail=worktree is not clean; skipping"),
                    line("repo-not-ready alert suppressed by 24h dedupe"),
                ],
                "FAIL", 2, 0.5, 1, "present",
            ),
            (
                "failure_variants",
                [
                    line("ok=False reason=drift_check_failed detail=boom"),
                    line("rollback reset failed: boom"),
                    line("push verification failed: local=x remote=y"),
                    line("failed to send manual-review handoff: boom"),
                    line("cannot open lock file /tmp/x.lock: denied"),
                ],
                "FAIL", 4, 0.0, 5, "present",
            ),
            (
                "dry_run_only",
                [
                    line("[dry-run] would wake bot:Utility with repo-not-ready alert (worktree is not clean; skipping)"),
                    line("[dry-run] ok=False reason=drift_check_failed detail=boom"),
                    line("[dry-run] no changes detected; exiting silently"),
                ],
                "PASS", 0, 0.0, 0, "missing",
            ),
            (
                "dry_run_mixed_with_live",
                [
                    line(f"pushed {'b' * 40} to origin/main"),
                    line("[dry-run] ok=False reason=drift_check_failed detail=boom"),
                ],
                "PASS", 1, 1.0, 0, "present",
            ),
            (
                "legacy_underscore_tag",
                [line("mode=live ok=True reason=clean", source_tag="cron_sync_setups")],
                "PASS", 1, 1.0, 0, "present",
            ),
            (
                "lock_skip",
                [line("another instance holds lock /tmp/cron-sync.lock; skipping")],
                "PASS", 0, 0.0, 0, "present",
            ),
            ("log_missing", None, "PASS", 0, 0.0, 0, "missing"),
        ]
        for label, lines, status, live_runs, ok_rate, failures, log_state in cases:
            with self.subTest(case=label):
                res = self._run_sync_probe(lines, write_log=lines is not None)
                self.assertEqual(res["status"], status, label)
                self.assertEqual(res["live_runs_new"], live_runs, label)
                self.assertEqual(res["run_ok_rate"], ok_rate, label)
                self.assertEqual(res["details"]["log_failures"], failures, label)
                self.assertIn(f"log={log_state}", res["effectiveness_metric"], label)
                sample_types = [s.get("type") for s in res["samples"]]
                self.assertEqual("log_missing" in sample_types, log_state == "missing", label)
                if log_state == "present":
                    self.assertIsNotNone(res["last_log_ts"], label)
                if failures:
                    self.assertIn("rollback_or_push_failure", res["issue_codes"], label)
                    self.assertEqual(
                        sum(1 for s in res["samples"] if s.get("type") == "sync_failure"),
                        failures,
                        label,
                    )

    def test_canary_live_probe_failures_degrade_and_recall_none(self):
        runtime = make_min_runtime(self.tmp)
        log_path = os.path.join(self.tmp, "cron-canary.log")
        Path(log_path).write_text(
            "[2026-12-27 10:00:10] [cron_canary_gate] mode=live ok=True stalled=0 "
            "stalled_alert_sent=False triggers=0 canary_alert_sent=False spend=$0.20\n",
            encoding="utf-8",
        )
        stall = os.path.join(self.tmp, "detect_stalled_loops.py")
        Path(stall).write_text("print('{}')\n", encoding="utf-8")
        settings = dict(runtime["settings"])
        settings.update(
            {
                "canary_stall_script": stall,
                "canary_magpie": "magpie-cli",
                "canary_primary_pool_match": "primary",
            }
        )
        spec = {
            "name": "cron_canary_gate",
            "probe": "canary",
            "kind": "hourly",
            "paths": [],
            "log_file": log_path,
            "state_file": "",
            "policy": {},
            "schedule": None,
        }

        def stall_ok(cmd, timeout=60, env=None):
            return 0, json.dumps({"ok": True, "findings": []}), ""

        def magpie_ok(cmd, timeout=60, env=None):
            return 0, "accounts\nprimary $0.10\nmodels\nprimary/m $0.02\n", ""

        def mixed(stall_resp, magpie_resp, stall_raises=False):
            def runner(cmd, timeout=60, env=None):
                if "magpie-cli" in cmd:
                    return magpie_resp
                if stall_raises:
                    raise TimeoutError("stall timeout")
                return stall_resp

            return runner

        clean = audit.probe_canary(
            runtime, spec, settings, NOW_TS, NOW_TS - 3600, mixed(stall_ok(None), magpie_ok(None)), {}
        )
        self.assertEqual(clean["status"], "PASS")
        self.assertEqual(clean["recall_pct"], 100.0)

        cases = [
            ("stall_rc", mixed((-1, "", "timeout(60s)"), magpie_ok(None))),
            ("stall_bad_json", mixed((0, "not json", ""), magpie_ok(None))),
            ("stall_ok_false", mixed((0, json.dumps({"ok": False}), ""), magpie_ok(None))),
            ("stall_timeout_exc", mixed(None, magpie_ok(None), stall_raises=True)),
            ("magpie_rc", mixed(stall_ok(None), (1, "", "usage failed"))),
            ("magpie_unparseable", mixed(stall_ok(None), (0, "garbage output", ""))),
        ]
        for label, runner in cases:
            with self.subTest(label=label):
                res = audit.probe_canary(
                    runtime, spec, settings, NOW_TS, NOW_TS - 3600, runner, {}
                )
                self.assertIn(res["status"], ("WARN", "FAIL"), label)
                self.assertIn("live_probe_failed", res["issue_codes"], label)
                self.assertIsNone(res["recall_pct"], label)

    def test_sync_missing_config_warns_not_pass_and_env_deps_in_watch_files(self):
        runtime = make_min_runtime(self.tmp)
        settings = dict(runtime["settings"])
        settings.update({"sync_repo": "", "sync_config": "", "sync_script": ""})
        res = audit.probe_sync_setups(
            runtime, self._sync_spec(), settings, NOW_TS, NOW_TS - 3600, lambda *a, **kw: (0, "", ""), {}
        )
        self.assertEqual(res["status"], "WARN")
        self.assertIn("config_missing", res["issue_codes"])
        self.assertIsNone(res["recall_pct"])

        orca = os.path.join(self.tmp, ".orca")
        util = os.path.join(self.tmp, "bot-4")
        planner = os.path.join(self.tmp, "bot")
        shared = os.path.join(orca, "bots", "shared-rules")
        plugins = os.path.join(orca, "local-providers")
        for d in (os.path.join(util, "scripts"), os.path.join(planner, "patrol", "scripts"), shared, plugins):
            os.makedirs(d, exist_ok=True)
        files = [
            os.path.join(shared, "ci_watch.py"),
            os.path.join(plugins, "ci_watch_local.py"),
            os.path.join(planner, "patrol", "scripts", "cron_health_patrol.py"),
            os.path.join(planner, "patrol", "scripts", "patrol_common.py"),
            os.path.join(util, "scripts", "cron_daily_stage1.py"),
            os.path.join(util, "scripts", "collect_daily_facts.py"),
        ]
        for f in files:
            Path(f).write_text("# dep\n", encoding="utf-8")
        profile = {
            "home": self.tmp,
            "orca_root": orca,
            "utility_bot_dir": util,
            "planner_bot_dir": planner,
            "bots": {"planner": "Planner", "lead": "Lead", "utility": "Utility"},
            "stage1": {
                "target_roles": ["planner", "lead"],
                "bot_dirs": [["Planner", planner], ["Lead", os.path.join(self.tmp, "bot-3")]],
            },
            "ci_watch": {"provider_plugins_dir": plugins},
            "effectiveness_audit": {
                "shared_rules_dir": shared,
                "state_file": os.path.join(self.tmp, "s.json"),
            },
        }
        rt = audit.resolve_runtime(profile, None)
        by_probe = {s["probe"]: s for s in rt["scripts"]}
        self.assertIn(os.path.join(plugins, "ci_watch_local.py"), by_probe["ci_watch"]["paths"])
        self.assertIn(
            os.path.join(planner, "patrol", "scripts", "patrol_common.py"),
            by_probe["patrol_health"]["paths"],
        )
        self.assertIn(
            os.path.join(util, "scripts", "collect_daily_facts.py"),
            by_probe["daily_stage1"]["paths"],
        )
        self.assertEqual(rt["settings"]["stage1_receipt_bots"], ["Planner", "Lead"])

    def test_alert_error_sets_ok_false_and_main_returns_nonzero(self):
        runtime = make_min_runtime(self.tmp)

        def warn_probe(runtime_, spec, settings_, now_ts, since_ts, runner, env):
            return audit._result(
                status="WARN",
                recall_pct=50.0,
                miss_count=1,
                samples=[],
                effectiveness_metric="recall=50%",
                run_ok_rate=1.0,
                issue_codes=["stale_residual"],
                issues=["stale"],
            )

        def failing_runner(cmd, timeout=60, env=None):
            return 1, "", "send boom"

        with mock.patch.dict(audit.PROBES, {"fake": warn_probe}):
            report = audit.run_audit(
                runtime, live=True, now_ts=NOW_TS, cmd_runner=failing_runner
            )
            self.assertIn("send boom", report["alert_error"])
            self.assertFalse(report["ok"])

            buf = io.StringIO()
            with mock.patch.object(audit, "load_profile", return_value={}), mock.patch.object(
                audit, "resolve_runtime", return_value=runtime
            ), mock.patch.object(
                audit, "send_handoff", return_value=(False, "send boom")
            ), contextlib.redirect_stdout(buf):
                rc = audit.main(["--live", "--json"])
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertFalse(payload["ok"])
            self.assertIn("send boom", payload["alert_error"])

    def _ci_watch_fixture(self, provider_name="localci", limit=10):
        state_path = os.path.join(self.tmp, "ci-watch.json")
        log_path = os.path.join(self.tmp, "ci-watch.log")
        Path(state_path).write_text(
            json.dumps(
                {
                    "watches": {
                        "acme/app#1": {
                            "last_status_summary": "ready",
                            "last_polled_at": "2026-12-27T13:50:00+08:00",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        CW = audit._load_shared_ci_watch_module()

        def status(
            *,
            sha: str,
            mr_status: str = "open",
            conflict: bool = False,
            mergeability: dict | None = None,
            checks: list[dict] | None = None,
        ) -> dict:
            return {
                "mergeability": mergeability if mergeability is not None else {
                    "failed_gates": [], "failed_checks": []
                },
                "merge_request": {"status": mr_status, "head_sha": sha},
                "conflict": conflict,
                "checks": checks or [],
            }

        def check_row(cid: str, row_status: str, conclusion: str, updated_at: str) -> dict:
            return {
                "id": cid,
                "name": "Unit Tests",
                "status": row_status,
                "conclusion": conclusion,
                "required": True,
                "updated_at": updated_at,
            }

        current_statuses = {
            "13984": status(
                sha="aaaa1111",
                checks=[{
                    "name": "LineChecker",
                    "status": "completed",
                    "conclusion": "success",
                    "required": True,
                }],
            ),
            "13985": status(
                sha="bbbb2222",
                mergeability={
                    "failed_gates": [
                        {"name": "checkAutomaticCheckPassed", "reason": "checks_failed"}
                    ],
                    "failed_checks": [],
                },
            ),
            "13986": status(sha="cccc3333"),
            "13990": status(sha="9999aaaa"),
            "13991": status(sha="1111aaaa", mr_status="merged"),
            "13992": status(
                sha="2222bbbb",
                checks=[check_row("run-new", "in_progress", "", "2026-12-27T13:30:00Z")],
            ),
        }
        log_statuses = {
            "13984": current_statuses["13984"],
            "13985": current_statuses["13985"],
            "13986": current_statuses["13986"],
            "13988": status(
                sha="dddd4444",
                mergeability={
                    "failed_gates": [
                        {"name": "checkAutomaticCheckPassed", "reason": "checks_failed"}
                    ],
                    "failed_checks": [],
                },
            ),
            "13989": status(
                sha="eeee5555",
                mergeability={
                    "failed_gates": [
                        {"name": "checkAutomaticCheckPassed", "reason": "checks_failed"}
                    ],
                    "failed_checks": [],
                },
            ),
            "13990": status(sha="ffff6666"),
            "13991": current_statuses["13991"],
            "13992": status(
                sha="2222bbbb",
                checks=[check_row("run-old", "completed", "succeeded", "2026-12-27T13:00:00Z")],
            ),
        }
        log_sigs = {
            mr: str(CW.analyze_status(st).get("fingerprint") or "")
            for mr, st in log_statuses.items()
        }
        self._ci_watch_removed_statuses = current_statuses
        self._ci_watch_removed_log_sigs = log_sigs

        def poll_row(
            mr: str,
            event: str,
            *,
            sha: str = "",
            cause: str = "",
            run_sig: str = "",
        ) -> dict:
            return {
                "key": f"acme/app#{mr}",
                "event": event,
                "summary": event,
                "remove": True,
                "woke_bot": False,
                "would_wake": True,
                "sha": sha,
                "cause": cause,
                "run_sig": run_sig,
                "extra_runs": "",
                "error": None,
            }

        poll_results = [
            poll_row("13984", "ci_failed", sha="aaaa1111", cause="mr_checks", run_sig=log_sigs["13984"]),
            poll_row("13985", "ci_passed_ready", sha="bbbb2222", cause="mr_checks", run_sig=log_sigs["13985"]),
            poll_row("13986", "conflict_detected", sha="cccc3333", cause="conflict", run_sig=log_sigs["13986"]),
            poll_row("13987", "ci_failed"),
            poll_row("13988", "ci_failed", sha="dddd4444", cause="extra_run", run_sig=log_sigs["13988"]),
            poll_row("13989", "ci_failed", sha="eeee5555", cause="required_check", run_sig=log_sigs["13989"]),
            poll_row("13990", "ci_failed", sha="ffff6666", cause="mr_checks", run_sig=log_sigs["13990"]),
            poll_row("13991", "ci_passed_ready", sha="1111aaaa", cause="mr_checks", run_sig=log_sigs["13991"]),
            poll_row("13992", "ci_failed", sha="2222bbbb", cause="mr_checks", run_sig=log_sigs["13992"]),
        ]
        Path(log_path).write_text(
            CW.format_poll_log(
                {
                    "timestamp": "2026-12-27 13:50:00",
                    "mode": "live",
                    "checked": len(poll_results),
                    "woke": 0,
                    "would_wake": 0,
                    "removed": len(poll_results),
                    "errors": 0,
                    "results": poll_results,
                }
            ),
            encoding="utf-8",
        )
        runtime = make_min_runtime(self.tmp)
        settings = dict(runtime["settings"])
        settings.update(
            {
                "ci_watch_provider": provider_name,
                "ci_watch_provider_plugins_dir": os.path.join(self.tmp, "no-plugins"),
                "ci_watch_removed_sample_limit": limit,
                "ci_watch_log_stale_minutes": 30.0,
            }
        )
        spec = {
            "name": "ci_watch",
            "probe": "ci_watch",
            "kind": "hourly",
            "paths": [],
            "log_file": log_path,
            "state_file": state_path,
            "policy": {},
            "schedule": None,
        }
        return runtime, spec, settings

    def test_ci_watch_removed_sampling_flags_false_failure_ready_conflict(self):
        runtime, spec, settings = self._ci_watch_fixture()
        fetched: list[str] = []

        current_statuses = self._ci_watch_removed_statuses

        class FakeProvider:
            def fetch_status(self, repo, mr, *, env, cmd_runner):
                fetched.append(mr)
                return current_statuses[mr]

        def runner(cmd, timeout=60, env=None):
            return ok_json({"automations": []})

        with mock.patch.object(
            audit, "_load_local_ci_watch_provider", return_value=(FakeProvider(), "")
        ):
            res = audit.probe_ci_watch(
                runtime, spec, settings, NOW_TS, NOW_TS - 3600, runner, {}
            )
        self.assertEqual(res["details"]["removed_sampled"], 3)
        self.assertEqual(res["details"]["removed_mismatches"], 3)
        self.assertEqual(res["details"]["removed_skipped"], 6)
        self.assertEqual(
            res["details"]["removed_skip_reasons"],
            ["skipped_lifecycle_changed", "skipped_non_mr_cause", "skipped_unverifiable"],
        )
        self.assertIn("removed_mr_mismatch", res["issue_codes"])
        sample_types = {s.get("type") for s in res["samples"]}
        self.assertIn("removed_false_failure", sample_types)
        self.assertIn("removed_false_ready", sample_types)
        self.assertIn("removed_false_conflict", sample_types)
        skip_reasons = {
            s.get("skip_reason")
            for s in res["samples"]
            if s.get("type") == "removed_sample_skipped"
        }
        self.assertEqual(
            skip_reasons,
            {"skipped_lifecycle_changed", "skipped_non_mr_cause", "skipped_unverifiable"},
        )
        self.assertEqual(fetched, ["13984", "13985", "13986", "13990", "13991", "13992"])
        for mr in ("13984", "13985", "13986"):
            self.assertEqual(
                audit._status_version_sig(self._ci_watch_removed_statuses[mr]),
                self._ci_watch_removed_log_sigs[mr],
            )
        for mr in ("13984", "13985", "13986", "13988", "13989", "13990", "13991", "13992"):
            self.assertRegex(self._ci_watch_removed_log_sigs[mr], r"^[0-9a-f]{24}$")
        self.assertNotEqual(
            audit._status_version_sig(self._ci_watch_removed_statuses["13992"]),
            self._ci_watch_removed_log_sigs["13992"],
        )

    def test_ci_watch_removed_sampling_graceful_without_recent_removals_or_local_provider(self):
        runtime, spec, settings = self._ci_watch_fixture(provider_name="github")
        log_path = spec["log_file"]
        Path(log_path).write_text(
            "[2026-12-27 13:50:00] [ci_watch] mode=live ok=True watches=1 errors=0\n",
            encoding="utf-8",
        )
        called = []

        class FakeProvider:
            def fetch_status(self, *a, **kw):
                called.append(True)
                return {}

        with mock.patch.object(
            audit, "_load_local_ci_watch_provider", return_value=(FakeProvider(), "")
        ):
            clean = audit.probe_ci_watch(
                runtime, spec, settings, NOW_TS, NOW_TS - 3600, lambda *a, **kw: ok_json({"automations": []}), {}
            )
        self.assertEqual(called, [])
        self.assertEqual(clean["status"], "PASS")

        Path(log_path).write_text(
            "\n".join(
                [
                    "[2026-12-27 13:50:00] [ci_watch] mode=live ok=True watches=1 errors=0",
                    "- acme/app#13984: remove=true event=ci_failed",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        non_local = audit.probe_ci_watch(
            runtime, spec, settings, NOW_TS, NOW_TS - 3600, lambda *a, **kw: ok_json({"automations": []}), {}
        )
        self.assertEqual(called, [])
        self.assertEqual(non_local["details"]["removed_sampled"], 0)
        self.assertTrue(non_local["details"]["removed_skip_reason"])
        self.assertNotIn("removed_mr_mismatch", non_local["issue_codes"])
        self.assertEqual(non_local["status"], "PASS")


class CanaryWindowAnchorTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = self.td.name
        self.runtime = make_min_runtime(self.tmp)
        self.log_path = os.path.join(self.tmp, "cron-canary.log")
        self.stall_script = os.path.join(self.tmp, "detect_stalled_loops.py")
        Path(self.stall_script).write_text("print('{}')\n", encoding="utf-8")

    def tearDown(self):
        self.td.cleanup()

    @staticmethod
    def _ts(text: str) -> float:
        return dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST).timestamp()

    @staticmethod
    def _line(
        ts_text: str,
        *,
        mode: str = "live",
        ok: bool = True,
        stalled: int = 0,
        alert_sent: bool = False,
        deduped: bool | None = None,
        triggers: int = 0,
        canary_alert_sent: bool = False,
        spend: float = 0.20,
    ) -> str:
        dedup = "" if deduped is None else f" stalled_alert_deduped={deduped}"
        return (
            f"[{ts_text}] [cron_canary_gate] mode={mode} ok={ok} calls=100 hit=95.0% "
            f"provider=${spend:.2f} buckets=(G1=1) triggers={triggers} "
            f"canary_alert_sent={canary_alert_sent} stalled={stalled} "
            f"stalled_alert_sent={alert_sent}{dedup}"
        )

    def _probe(
        self,
        lines: list[str],
        now_text: str,
        *,
        findings: list | None = None,
        spend_live: float | None = None,
        settings_extra: dict | None = None,
    ) -> dict:
        Path(self.log_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
        settings = dict(self.runtime["settings"])
        settings.update(
            {
                "canary_stall_script": self.stall_script if findings is not None else "",
                "canary_magpie": "magpie-cli" if spend_live is not None else "",
                "canary_primary_pool_match": "primary",
            }
        )
        if settings_extra:
            settings.update(settings_extra)

        def runner(cmd, timeout=60, env=None):
            if "magpie-cli" in cmd:
                return 0, f"accounts\nprimary ${spend_live:.2f}\nmodels\n", ""
            return 0, json.dumps({"ok": True, "findings": findings or []}), ""

        now_ts = self._ts(now_text)
        spec = {"name": "cron_canary_gate", "probe": "canary", "log_file": self.log_path}
        return audit.probe_canary(self.runtime, spec, settings, now_ts, now_ts - 3600, runner, {})

    def test_stalled_finding_due_at_last_run_rule_boundaries(self):
        last = "2026-12-27 10:00:01"
        fresh_now, stale_now = "2026-12-27 10:35:01", "2026-12-27 11:35:01"
        mon_last, mon_now = "2026-12-28 10:00:01", "2026-12-28 11:35:01"
        expired = "结构化等待标签 `[wait:x until={0}]` 的 until 已到期（{0}），需重新确认/推进。"
        external = "外部审批等待标签已有效打标，但工作日累计等待 {0}h / 距上次跟进 {1}h 超过 3.0h SLA，建议催审或切串栈。"
        ready = "下游等待上游 MR 合入后动作，但关联本方上游 MR 已 Ready 且无冲突超过 4.0h（org-a/x!1）；Item 已滞留 {0}h，疑似假阻塞，需拆解推进。"
        rows = [
            ("fresh_window_just_crossed_deferred", last, fresh_now, {
                "rule": "stagnant_untagged_waiting", "stagnant_hours": 2.2,
                "reason": "已滞留 2.2h（阈值 2.0h）",
            }, False),
            ("stale_window_real_miss_due_warn", last, stale_now, {
                "rule": "stagnant_untagged_waiting", "stagnant_hours": 16.6,
                "reason": "已滞留 16.6h（阈值 2.0h）",
            }, True),
            ("repeated_poll_low_age_due_warn", last, fresh_now, {
                "rule": "repeated_poll_loop", "stagnant_hours": 0.3,
                "reason": "Linked 4 timers.",
            }, True),
            ("repeated_poll_stale_window_deferred_pass", last, stale_now, {
                "rule": "repeated_poll_loop", "stagnant_hours": 0.3,
                "reason": "Linked 4 timers.",
            }, False),
            ("wait_tag_expired_before_last_due_warn", last, fresh_now, {
                "rule": "wait_tag_expired", "stagnant_hours": 0.3,
                "reason": expired.format("2026-12-27T09:50:00+08:00"),
            }, True),
            ("wait_tag_expired_after_last_deferred_pass", last, fresh_now, {
                "rule": "wait_tag_expired", "stagnant_hours": 0.3,
                "reason": expired.format("2026-12-27T10:20:00+08:00"),
            }, False),
            ("external_approval_both_anchors_due_warn", mon_last, mon_now, {
                "rule": "external_approval_sla_exceeded", "stagnant_hours": 5.0,
                "workday_hours": 5.0, "workday_since_update": 5.0,
                "reason": external.format("5.0", "5.0"),
            }, True),
            ("external_approval_single_anchor_not_over_pass", mon_last, mon_now, {
                "rule": "external_approval_sla_exceeded", "stagnant_hours": 5.0,
                "workday_hours": 4.0, "workday_since_update": 5.0,
                "reason": external.format("4.0", "5.0"),
            }, False),
            ("external_approval_weekend_last_pass", "2026-12-27 10:00:01", fresh_now, {
                "rule": "external_approval_sla_exceeded", "stagnant_hours": 5.0,
                "workday_hours": 5.0, "workday_since_update": 5.0,
                "reason": external.format("5.0", "5.0"),
            }, False),
            ("external_approval_mon_220001_last_pass", "2026-12-28 22:00:01", "2026-12-29 10:35:00", {
                "rule": "external_approval_sla_exceeded", "stagnant_hours": 24.6,
                "workday_hours": 24.6, "workday_since_update": 24.6,
                "reason": external.format("24.6", "24.6"),
            }, False),
            ("external_approval_mon_0300_last_pass", "2026-12-28 03:00:00", "2026-12-29 10:35:00", {
                "rule": "external_approval_sla_exceeded", "stagnant_hours": 36.0,
                "workday_hours": 36.0, "workday_since_update": 36.0,
                "reason": external.format("36.0", "36.0"),
            }, False),
            ("external_approval_mon_0900_last_pass", "2026-12-28 09:00:00", "2026-12-29 10:35:00", {
                "rule": "external_approval_sla_exceeded", "stagnant_hours": 30.0,
                "workday_hours": 30.0, "workday_since_update": 30.0,
                "reason": external.format("30.0", "30.0"),
            }, False),
            ("external_approval_cross_night_delta_due_warn", "2026-12-28 18:00:01", "2026-12-29 10:35:00", {
                "rule": "external_approval_sla_exceeded", "stagnant_hours": 12.6,
                "workday_hours": 12.6, "workday_since_update": 12.6,
                "reason": external.format("12.6", "12.6"),
            }, True),
            ("external_approval_no_explicit_threshold_disabled_pass", mon_last, mon_now, {
                "rule": "external_approval_sla_exceeded", "stagnant_hours": 5.0,
                "workday_hours": 5.0, "workday_since_update": 5.0,
                "reason": "外部审批等待（无显式阈值）",
            }, False),
            ("external_approval_rounded_zero_explicit_threshold_due_warn", mon_last, mon_now, {
                "rule": "external_approval_sla_exceeded", "stagnant_hours": 4.0,
                "workday_hours": 4.0, "workday_since_update": 4.0,
                "reason": "外部审批等待超过 0.0h SLA，建议催审或切串栈。",
            }, True),
            ("ready_upstream_stale_due_warn", mon_last, mon_now, {
                "rule": "stale_waiting_on_ready_upstream", "stagnant_hours": 6.0,
                "reason": ready.format("6.0"),
            }, True),
            ("ready_upstream_below_threshold_pass", mon_last, mon_now, {
                "rule": "stale_waiting_on_ready_upstream", "stagnant_hours": 4.5,
                "reason": ready.format("4.5"),
            }, False),
        ]
        for label, last_text, now_text, finding, expected in rows:
            with self.subTest(label=label):
                self.assertEqual(
                    audit._stalled_finding_due_at_last_run(
                        finding, self._ts(last_text), self._ts(now_text), 3600.0
                    ),
                    expected,
                )

    def test_workday_hours_between_window_boundaries(self):
        cases = [
            ("cross_weekend_open", "2026-12-25 20:00:00", "2026-12-28 11:05:00", 2.0 + 65 / 60.0),
            ("overnight_off_hours", "2026-12-28 18:00:01", "2026-12-29 10:35:00", (4 * 3600 - 1 + 35 * 60) / 3600.0),
            ("before_window_truncated", "2026-12-28 09:00:00", "2026-12-28 10:30:00", 0.5),
            ("after_window_truncated", "2026-12-28 21:30:00", "2026-12-28 23:00:00", 0.5),
            ("weekend_only_zero", "2026-12-26 10:00:00", "2026-12-27 16:00:00", 0.0),
        ]
        for name, start_text, end_text, expected in cases:
            with self.subTest(case=name):
                self.assertAlmostEqual(
                    audit._workday_hours_between(self._ts(start_text), self._ts(end_text)),
                    expected,
                    places=4,
                )

    def test_canary_public_contracts_are_anchored_and_filtered(self):
        def row(label, lines, now, status, details, **extra):
            base = {
                "label": label, "lines": lines, "now": now,
                "status": status, "details": details,
            }
            base.update(extra)
            return base

        night_lines = [self._line("2026-12-27 22:00:01", stalled=0, spend=9.6)]
        night_finding = [{
            "rule": "stagnant_untagged_waiting", "stagnant_hours": 2.0,
            "reason": "已滞留 2.0h（阈值 2.0h）",
        }]
        rows = [
            row("night_quiet_window_deferred", night_lines, "2026-12-28 01:35:01", "PASS", {
                "anomalies": 0, "due_stalled": 0, "deferred_stalled": 1,
                "last_log_age_minutes": 215.0, "live_compare_fresh": False,
            }, findings=night_finding),
            row("live_stalled_low_age_polling_due_warn",
                [self._line("2026-12-27 10:00:01", stalled=0)],
                "2026-12-27 10:35:01", "WARN", {
                    "anomalies": 1, "due_stalled": 1, "deferred_stalled": 0,
                    "last_log_age_minutes": 35.0, "live_compare_fresh": True,
                }, findings=[{
                    "rule": "repeated_poll_loop", "stagnant_hours": 0.3,
                    "reason": "Linked 4 timers.",
                }], issue="unreported_anomaly", reason="live_stalled_unreported"),
            row("log_internal_stalled_unhandled_legacy",
                [self._line("2026-12-27 22:00:01", stalled=1, alert_sent=False)],
                "2026-12-28 01:35:01", "WARN", {
                    "anomalies": 1, "due_stalled": 0, "deferred_stalled": 0,
                }, issue="unreported_anomaly", reason="log_stalled_unhandled"),
            row("legit_dedupe_handled",
                [self._line("2026-12-27 10:05:00", stalled=1, alert_sent=False, deduped=True)],
                "2026-12-27 10:35:01", "PASS", {
                    "anomalies": 0, "due_stalled": 0, "deferred_stalled": 0,
                    "last_log_age_minutes": 30.0, "live_compare_fresh": True,
                }, findings=night_finding),
            row("spend_cross_window_drift_deferred", night_lines, "2026-12-28 01:35:01",
                "PASS", {
                    "anomalies": 0, "deferred_spend_usd": 16.5,
                    "last_log_age_minutes": 215.0, "live_compare_fresh": False,
                }, spend_live=16.5),
            row("spend_fresh_window_unreported_due",
                [self._line("2026-12-27 22:00:01", triggers=0, canary_alert_sent=False, spend=9.6)],
                "2026-12-27 22:35:01", "WARN", {
                    "anomalies": 1, "deferred_spend_usd": None,
                    "last_log_age_minutes": 35.0, "live_compare_fresh": True,
                }, issue="unreported_anomaly", reason="live_spend_unreported",
                sample_type="unreported_spend", spend_live=16.5),
            row("spend_log_internal_unreported",
                [self._line("2026-12-27 22:00:01", triggers=0, canary_alert_sent=False, spend=18.0)],
                "2026-12-28 01:35:01", "WARN", {
                    "anomalies": 1, "deferred_spend_usd": None,
                }, issue="unreported_anomaly", reason="log_spend_unreported",
                sample_type="unreported_spend"),
            row("spend_reported_suppressed",
                [self._line("2026-12-27 22:00:01", triggers=1, canary_alert_sent=True, spend=18.0)],
                "2026-12-28 01:35:01", "PASS", {
                    "anomalies": 0, "deferred_spend_usd": None,
                }, spend_live=16.5),
            row("dry_run_does_not_pollute_last_or_recent", [
                self._line("2026-12-27 10:00:01", stalled=0),
                self._line("2026-12-27 11:00:00", mode="dry-run", ok=False, stalled=1,
                           spend=18.0, triggers=1, canary_alert_sent=True),
            ], "2026-12-27 11:35:01", "PASS", {
                "anomalies": 0, "latest_log_ts": "2026-12-27 10:00:01",
                "last_log_age_minutes": 95.0, "live_compare_fresh": False,
            }, run_ok_rate=1.0, last_log_ts=self._ts("2026-12-27 10:00:01")),
            row("dry_run_does_not_cover_schedule_slot", [
                self._line("2026-12-27 10:00:01", stalled=0),
                self._line("2026-12-27 14:00:00", mode="dry-run", stalled=0),
            ], "2026-12-27 14:35:01", "WARN", {
                "anomalies": 0, "latest_log_ts": "2026-12-27 10:00:01",
            }, issue="missed_run"),
            row("dry_run_only_log_is_missing",
                [self._line("2026-12-27 10:00:00", mode="dry-run", stalled=0)],
                "2026-12-27 10:35:01", "WARN", {
                    "anomalies": 0, "latest_log_ts": None,
                    "last_log_age_minutes": None, "live_compare_fresh": False,
                }, issue="log_missing", last_log_ts=None),
            row("stale_log_missed_run_never_silently_passed",
                [self._line("2026-12-27 22:00:01", stalled=0)],
                "2026-12-28 14:35:01", "WARN", {
                    "anomalies": 0, "last_log_age_minutes": 995.0,
                    "live_compare_fresh": False,
                }, details_min={"missed_slots": 1}, issue="missed_run"),
        ]
        for item in rows:
            with self.subTest(label=item["label"]):
                res = self._probe(
                    item["lines"], item["now"],
                    findings=item.get("findings"), spend_live=item.get("spend_live"),
                )
                self.assertEqual(res["status"], item["status"])
                if item.get("issue"):
                    self.assertIn(item["issue"], res["issue_codes"])
                else:
                    self.assertEqual(res["issue_codes"], [])
                for key, value in item["details"].items():
                    self.assertEqual(res["details"][key], value, key)
                for key, minimum in item.get("details_min", {}).items():
                    self.assertGreaterEqual(res["details"][key], minimum, key)
                if item.get("reason"):
                    sample_type = item.get("sample_type", "unreported_stalled")
                    reasons = [
                        s.get("reason") for s in res["samples"]
                        if s.get("type") == sample_type
                    ]
                    self.assertIn(item["reason"], reasons)
                if "run_ok_rate" in item:
                    self.assertEqual(res["run_ok_rate"], item["run_ok_rate"])
                if "last_log_ts" in item:
                    self.assertEqual(res["last_log_ts"], item["last_log_ts"])

    def test_canary_live_compare_max_age_setting_default_and_override(self):
        profile = {
            "home": self.tmp,
            "effectiveness_audit": {
                "state_file": os.path.join(self.tmp, "state.json"),
                "log_file": os.path.join(self.tmp, "effectiveness.log"),
                "lock_file": os.path.join(self.tmp, "lock"),
            },
        }
        rt = audit.resolve_runtime(profile, None)
        self.assertEqual(rt["settings"]["canary_live_compare_max_age_minutes"], 60.0)
        profile["effectiveness_audit"]["canary_live_compare_max_age_minutes"] = 15
        rt = audit.resolve_runtime(profile, None)
        self.assertEqual(rt["settings"]["canary_live_compare_max_age_minutes"], 15.0)
        profile["effectiveness_audit"]["canary_live_compare_max_age_minutes"] = -5
        rt = audit.resolve_runtime(profile, None)
        self.assertEqual(rt["settings"]["canary_live_compare_max_age_minutes"], 0.0)

class CleanupReminderLogContractTests(unittest.TestCase):
    def test_new_reminder_and_zombie_log_lines_keep_audit_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_file = os.path.join(tmp, "cron-cleanup.log")
            summary = {
                "timestamp": "2026-12-27 13:55:00",
                "mode": "live",
                "ok": True,
                "stalledFindings": 0,
                "stalledAlertSent": False,
                "totalCandidates": 1,
                "bots": {
                    "Utility": {
                        "totalOpen": 2,
                        "protected": [],
                        "kept": [],
                        "candidates": [{"id": "aaaaaaaa-1111", "rule": "rule3_idle_over_24h",
                                        "ageHours": 30.0, "title": "old chat"}],
                        "closeResults": [{
                            "closed": 0,
                            "refused": 1,
                            "refusedByReason": {"busy": 1},
                            "refusedChats": [{"id": "zzzzzzzz-2222", "reason": "busy", "title": "zombie"}],
                        }],
                        "refusedZombies": [{"id": "zzzzzzzz-2222", "bot": "Utility",
                                            "refusedHours": 30.0, "reason": "busy", "title": "zombie"}],
                    }
                },
                "refusedZombieCount": 1,
                "refusedZombies": [{"id": "zzzzzzzz-2222", "bot": "Utility",
                                    "refusedHours": 30.0, "reason": "busy", "title": "zombie"}],
                "reminderDate": "2026-12-27",
                "reminderWorkHours": True,
                "reminderCandidates": [{
                    "bot": "Utility", "chatId": "bbbbbbbb-3333", "title": "long active",
                    "isHome": False, "sizeBytes": 6 * 1024 * 1024, "sizeMB": 6.0,
                    "compacts": 2, "lastActivityAt": 1, "lastActivityAgoHours": 0.2,
                    "hitRule": "jsonl_gt_5mb", "dedupeKey": "Utility|bbbbbbbb-3333",
                    "alreadyReminded": False,
                }],
                "reminderSelected": {
                    "bot": "Utility", "chatId": "bbbbbbbb-3333", "title": "long active",
                    "isHome": False, "sizeBytes": 6 * 1024 * 1024, "sizeMB": 6.0,
                    "compacts": 2, "lastActivityAt": 1, "lastActivityAgoHours": 0.2,
                    "hitRule": "jsonl_gt_5mb", "dedupeKey": "Utility|bbbbbbbb-3333",
                    "alreadyReminded": False,
                },
                "reminderPreview": "[长会话轻提醒] 本会话 .jsonl 当前体积 6.00MB，压缩次数 2 次。",
                "reminderSent": True,
                "reminderSuppressed": "",
                "warnings": [],
                "errors": [],
            }
            Path(log_file).write_text(cleanup.format_log_entry(summary, verbose=False), encoding="utf-8")
            runtime, spec = make_cleanup_runtime(tmp, log_file, ["Utility"])

            def runner(cmd, timeout=60, env=None):
                if cmd[1:3] == ["worktree", "ps"]:
                    return ok_json({"worktrees": []})
                if cmd[1:3] == ["automations", "list"]:
                    return ok_json({"automations": []})
                if cmd[1:3] == ["bot", "chats"]:
                    return ok_json({"chats": []})
                if cmd[1:4] == ["bot", "item", "list"]:
                    return ok_json({"items": []})
                raise AssertionError(f"unexpected cmd: {cmd}")

            entries = audit.parse_log_entries(log_file)
            self.assertEqual(len(entries), 1)
            self.assertTrue(entries[0]["head"].startswith("[cron_cleanup_chats]"))
            self.assertEqual(audit.parse_fields(entries[0]["head"]).get("mode"), "live")
            self.assertEqual(audit._parse_refused_map(entries[0]["lines"]), {"zzzzzzzz": "busy"})

            res = audit.probe_cleanup(
                runtime, spec, runtime["settings"], NOW_TS, NOW_TS - 3600, runner, {}
            )
            details = res["details"]
            for key in (
                "closed", "stale_residual", "refused_stale", "refused_zombie_24h",
                "refused_zombies", "protected", "protected_stale", "mis_kill",
                "total_open_chats", "total_open_items", "last_round_ok",
                "last_round_ts", "refused_count", "cleanup_state_error", "internal_bots",
            ):
                self.assertIn(key, details)
            self.assertTrue(details["last_round_ok"])
            self.assertEqual(details["refused_count"], 1)


class ReminderOwnerEvidenceTests(unittest.TestCase):
    def test_reminder_prefix_excluded_from_person_evidence_without_hiding_real_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = make_min_runtime(tmp)["settings"]
            settings["cleanup_cfg"] = {
                "owner_bots": ["Utility"],
                "bot_prefix_names": ["Utility", "Planner"],
                "notify_prefix_names": ["Utility"],
            }
            wt = {"worktrees": [{"agents": [
                {"orcaSessionId": "sid-rem", "state": "idle",
                 "botLatestRequest": {"from": "person",
                                      "text": "[长会话轻提醒] 本会话 .jsonl 体积偏大"}},
                {"orcaSessionId": "sid-real", "state": "idle",
                 "botLatestRequest": {"from": "person", "text": "帮我看下这个日志"}},
                {"orcaSessionId": "sid-auto", "state": "idle",
                 "botLatestRequest": {"from": "automation", "text": "定时任务"}},
            ]}]}
            working, person, auto = audit._extract_worktree_sessions(wt)
            self.assertEqual(working, set())
            self.assertEqual(person, {"sid-real"})
            self.assertEqual(auto, {"sid-auto"})
            reminder = "[长会话轻提醒] 本会话 .jsonl 当前体积 8.00MB"
            self.assertFalse(audit._is_owner_participated_chat(
                "Utility", {"id": "c_rem", "title": "排查环境", "lastAsked": reminder},
                set(), set(), settings))
            self.assertTrue(audit._is_owner_participated_chat(
                "Utility", {"id": "c_title", "title": "刚才讨论的架构", "lastAsked": reminder},
                set(), set(), settings))
            self.assertTrue(audit._is_owner_participated_chat(
                "Utility", {"id": "c_real", "title": "排查环境", "lastAsked": "再帮我看下这个日志"},
                set(), set(), settings))
            self.assertTrue(audit._is_owner_participated_chat(
                "Utility", {
                    "id": "c_url",
                    "title": "https://github.com/stablyai/orca/releases/tag/an...",
                    "lastAsked": "手机里是0.0.82",
                },
                set(), set(), settings))
            self.assertFalse(audit._is_owner_participated_chat(
                "Utility", {
                    "id": "c_url",
                    "title": "https://github.com/stablyai/orca/releases/tag/an...",
                    "lastAsked": reminder,
                },
                set(), set(), settings))

    def test_owner_state_read_from_same_cleanup_state_scoped_by_bot_and_open_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            now_ms = int(NOW_TS * 1000)
            old_ms = now_ms - 30 * 3600 * 1000
            reminder = "[长会话轻提醒] 本会话 .jsonl 当前体积 6.00MB"
            log_file = os.path.join(tmp, "cron-cleanup.log")
            Path(log_file).write_text("\n".join([
                "[2026-12-27 13:00:00] [cron_cleanup_chats] mode=live ok=True stalled=0 alert_sent=False candidates=0",
                "- Utility: open=1 protected=1 kept=0 close_candidates=0 closed=0 refused=0",
                "- Lead: open=1 protected=0 kept=0 close_candidates=1 closed=0 refused=0",
            ]) + "\n", encoding="utf-8")
            state_file = os.path.join(tmp, "cleanup-state.json")
            Path(state_file).write_text(json.dumps({
                "version": 1,
                "refused_chats": {},
                "owner_participated_chats": {
                    "owner-open": {"bot": "Utility", "recorded_at": now_ms - 24 * 3600 * 1000},
                    "cross-bot": {"bot": "Utility", "recorded_at": now_ms - 24 * 3600 * 1000},
                    "closed-chat": {"bot": "Utility", "recorded_at": now_ms - 24 * 3600 * 1000},
                },
            }, ensure_ascii=False), encoding="utf-8")
            runtime, spec = make_cleanup_runtime(tmp, log_file, ["Utility", "Lead"])
            runtime["settings"]["cleanup_state_file"] = state_file
            chats = {
                "Utility": [
                    {
                        "id": "owner-open",
                        "title": "https://github.com/stablyai/orca/releases/tag/an...",
                        "home": False, "self": False, "closed": False,
                        "lastAsked": reminder, "lastActivityAt": old_ms,
                    },
                    {
                        "id": "closed-chat",
                        "title": "closed old", "home": False, "self": False,
                        "closed": True, "lastActivityAt": old_ms,
                    },
                ],
                "Lead": [
                    {
                        "id": "cross-bot",
                        "title": "https://github.com/stablyai/orca/releases/tag/an...",
                        "home": False, "self": False, "closed": False,
                        "lastAsked": reminder, "lastActivityAt": old_ms,
                    },
                ],
            }
            worktrees = {"worktrees": [{"agents": [{
                "orcaSessionId": "owner-open", "state": "idle",
                "botLatestRequest": {"from": "person", "text": reminder},
            }]}]}

            def runner(cmd, timeout=60, env=None):
                if cmd[1:3] == ["worktree", "ps"]:
                    return ok_json(worktrees)
                if cmd[1:3] == ["automations", "list"]:
                    return ok_json({"automations": []})
                if cmd[1:3] == ["bot", "chats"]:
                    bot = cmd[cmd.index("--bot") + 1]
                    return ok_json({"bot": bot, "chats": chats[bot]})
                if cmd[1:4] == ["bot", "item", "list"]:
                    return ok_json({"items": []})
                raise AssertionError(f"unexpected cmd: {cmd}")

            res = audit.probe_cleanup(
                runtime, spec, runtime["settings"], NOW_TS, NOW_TS - 3600, runner, {}
            )
            details = res["details"]
            self.assertEqual(details["cleanup_state_error"], "")
            self.assertEqual(details["protected_stale"], 1)
            self.assertEqual(details["stale_residual"], 1)
            stale_ids = {
                s.get("chat_id") for s in res["samples"] if s.get("type") == "stale_residual"
            }
            self.assertEqual(stale_ids, {"cross-bot"})
            refused, error = audit._load_cleanup_refused_state(state_file)
            self.assertEqual(error, "")
            self.assertEqual(refused, {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
