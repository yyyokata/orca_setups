#!/usr/bin/env python3
"""Unit tests for cron_cleanup_chats.py and cron_canary_gate.py (stdlib unittest)."""

from __future__ import annotations

import datetime as dt
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPTS_DIR))
os.environ["ORCA_LOCAL_PROFILE"] = "/nonexistent/orca-local-profile.json"

import cron_canary_gate as canary  # noqa: E402
import cron_cleanup_chats as cleanup  # noqa: E402

canary.OBS_END_CST = dt.datetime(2026, 12, 29, 22, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8)))

CST = dt.timezone(dt.timedelta(hours=8))
NOW_MS = 1_798_340_000_000  # 2026-12-27 ~11:00 CST
MIN_MS = 60 * 1000
HOUR_MS = 60 * MIN_MS


def ok_orca(result: dict) -> tuple[int, str, str]:
    return 0, json.dumps({"ok": True, "result": result}, ensure_ascii=False), ""


def ok_stalled(findings: list[dict] | None = None) -> tuple[int, str, str]:
    flist = findings or []
    payload = {
        "ok": True,
        "nowMs": NOW_MS,
        "scannedWaitingItems": 12,
        "findingCount": len(flist),
        "findings": flist,
        "errors": [],
    }
    return 0, json.dumps(payload, ensure_ascii=False), ""


SAMPLE_CLEAN_CANARY_OUT = """\
STATUS=OK
NOW=2026-12-27 10:33:59 WINDOW_4H_CALLS=1518 HIT=94.31%

BY_MODEL_EFFORT_4H:
- fast-model [max]: calls=597 err=0 sess=26 hit=97.2% ttft_p50=0.6s
- reasoning-model [xhigh]: calls=331 err=1 sess=13 hit=91.6% ttft_p50=8.3s
- code-model [max]: calls=238 err=0 sess=9 hit=93.4% ttft_p50=12.5s
- legacy-fast [max]: calls=4 err=4 sess=1 hit=0.0% ttft_p50=0.0s

CANARY_TAGS:
- [tier:T1|bucket:G1|m:fast-high]: 2
- [tier:T1|bucket:G1|m:reasoning-med]: 2
- patrol:[tier:T1|bucket:G1|m:reasoning-med]: 2
- patrol:[tier:T1|bucket:G1|m:fast-high]: 2
- [tier:T2|bucket:G1|m:reasoning-high]: 1
- [tier:T2|bucket:G3|m:code-max]: 2
- patrol:[tier:T2|bucket:G3|m:code-max]: 1
- [tier:T2|bucket:G3|m:fast-high]: 1
- [tier:T3|bucket:G4|m:code-max]: 3
- [tier:T3|bucket:G4|m:reasoning-high]: 1

MAGPIE_4H:
7.8M tokens last 4 hours · 1521 calls · ≈$47.35
  models
  provider-secondary/reasoning-model      63% 4.9M    506 calls  ≈$29.69
  primary-pool/fast-model                 31% 2.4M    603 calls  ≈$0.809

  accounts
  provider-secondary / key-account         69% 5.3M    918 calls  ≈$46.54
  primary-pool / primary-account           31% 2.4M    603 calls  ≈$0.809

MAGPIE_QUOTAS:
(empty)
"""


class TestCleanupClassification(unittest.TestCase):
    def test_all_five_protection_redlines_zero_false_kills(self):
        chats = [
            # Redline 1: Home
            {"id": "c_home", "title": "Home", "home": True, "self": False, "closed": False, "lastActivityAt": NOW_MS - 72 * HOUR_MS},
            # Redline 2: Self
            {"id": "c_self", "title": "tmp-self-check", "home": False, "self": True, "closed": False, "lastActivityAt": NOW_MS - 48 * HOUR_MS},
            # Redline 3a: Working directly
            {"id": "c_work", "title": "tmp-working", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 48 * HOUR_MS},
            # Redline 3b: Active < 5m
            {"id": "c_fresh", "title": "tmp-just-now", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 4 * MIN_MS},
            # Redline 3c: Targeted by enabled automation
            {"id": "c_auto", "title": "tmp-auto", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 48 * HOUR_MS},
            # Redline 4a: Linked directly to open Item
            {"id": "c_item_direct", "title": "某项目任务", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 48 * HOUR_MS},
            # Redline 4b: Referenced by stalled-loop finding
            {"id": "c_stalled", "title": "tmp-stalled", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 48 * HOUR_MS},
            # Redline 5a: Owner participated via worktree person flag
            {"id": "c_owner_person", "title": "随口讨论下架构", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 48 * HOUR_MS},
            # Redline 5b: Owner participated via plain human lastAsked (>24h)
            {"id": "c_owner_text", "title": "排查环境", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 48 * HOUR_MS, "lastAsked": "再帮我看下这个日志"},
            # Malformed metadata fail-safe
            {"id": "c_bad_ts", "title": "tmp-bad", "home": False, "self": False, "closed": False, "lastActivityAt": None},
        ]
        items = [
            {"number": 201, "status": "waiting", "title": "某项目任务", "chat": {"id": "c_item_direct", "kind": "sub"}},
        ]
        plan = cleanup.classify_bot_chats(
            "planner",
            chats,
            items,
            now_ms=NOW_MS,
            working_session_ids={"c_work"},
            person_session_ids={"c_owner_person"},
            automation_session_ids=set(),
            targeted_auto_chat_ids={"c_auto"},
            stalled_chat_ids={"c_stalled"},
            all_open_item_numbers={201},
        )
        self.assertEqual(plan["candidates"], [], f"Expected 0 candidates, got {plan['candidates']}")
        self.assertEqual(len(plan["protected"]), len(chats))

    def test_periodic_run_and_broadcast_grouping_keeps_latest_only(self):
        chats = [
            {"id": "r15", "title": "成本盯防 [tier:T0|m:dpsk-max] run 15", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 1 * HOUR_MS},
            {"id": "r13", "title": "成本盯防 [tier:T0|m:dpsk-max] run 13", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 3 * HOUR_MS},
            {"id": "r12", "title": "成本盯防 [tier:T0|m:dpsk-low] run 12", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 4 * HOUR_MS},
            {"id": "b10", "title": "10:00 全队事务播报", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 1 * HOUR_MS},
            {"id": "b09", "title": "09:00 全队事务播报", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 2 * HOUR_MS},
            {"id": "b08", "title": "08:00 全队事务播报", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 3 * HOUR_MS},
        ]
        plan = cleanup.classify_bot_chats(
            "planner",
            chats,
            [],
            now_ms=NOW_MS,
            working_session_ids=set(),
            person_session_ids=set(),
            automation_session_ids=set(),
            targeted_auto_chat_ids=set(),
            stalled_chat_ids=set(),
            all_open_item_numbers=set(),
        )
        cand_ids = {c["id"] for c in plan["candidates"]}
        kept_ids = {c["id"] for c in plan["kept"]}
        self.assertEqual(kept_ids, {"r15", "b10"})
        self.assertEqual(cand_ids, {"r13", "r12", "b09", "b08"})
        for c in plan["candidates"]:
            self.assertEqual(c["rule"], "rule1_old_periodic_run")

    def test_rule2_bot_collab_and_rule3_over_24h(self):
        # utility sync/tmp >=15m closes; <15m kept; normal bot chat >24h closes; <24h kept
        jiling_chats = [
            {"id": "sync_20m", "title": "planner: 规范同步 v2.0", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 20 * MIN_MS},
            {"id": "tmp_20m", "title": "tmp-smoke-test", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 20 * MIN_MS},
            {"id": "tmp_10m", "title": "tmp-too-recent", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 10 * MIN_MS},
            {"id": "bot_old", "title": "planner: 某一次性调研", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 25 * HOUR_MS},
            {"id": "bot_mid", "title": "planner: 某一次性调研2", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 6 * HOUR_MS},
        ]
        plan_j = cleanup.classify_bot_chats(
            "utility",
            jiling_chats,
            [],
            now_ms=NOW_MS,
            working_session_ids=set(),
            person_session_ids=set(),
            automation_session_ids=set(),
            targeted_auto_chat_ids=set(),
            stalled_chat_ids=set(),
            all_open_item_numbers=set(),
        )
        cand_map = {c["id"]: c["rule"] for c in plan_j["candidates"]}
        self.assertEqual(
            cand_map,
            {
                "sync_20m": "rule2_bot_sync_or_tmp_15m",
                "tmp_20m": "rule2_bot_sync_or_tmp_15m",
                "bot_old": "rule3_idle_over_24h",
            },
        )
        self.assertEqual({k["id"] for k in plan_j["kept"]}, {"tmp_10m", "bot_mid"})

        # lead internal collab >=15m without open item closes; active rollover protected
        zhongjian_chats = [
            {"id": "zj_done", "title": "planner: 已完结任务", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 30 * MIN_MS},
            {"id": "zj_roll", "title": "ProjectX四组换新接力：R2", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 30 * MIN_MS},
            {"id": "zj_orig", "title": "planner: ProjectX 四组确定缺陷修复", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 3 * HOUR_MS},
        ]
        zj_items = [
            {"number": 158, "status": "in_progress", "title": "ProjectX 四组确定缺陷修复与 L2 验收", "chat": {"id": "zj_orig", "kind": "sub"}},
        ]
        plan_z = cleanup.classify_bot_chats(
            "lead",
            zj_chats := zhongjian_chats,
            zj_items,
            now_ms=NOW_MS,
            working_session_ids=set(),
            person_session_ids=set(),
            automation_session_ids=set(),
            targeted_auto_chat_ids=set(),
            stalled_chat_ids=set(),
            all_open_item_numbers={158},
        )
        self.assertEqual([c["id"] for c in plan_z["candidates"]], ["zj_done"])
        self.assertEqual({p["id"] for p in plan_z["protected"]}, {"zj_roll", "zj_orig"})

    def test_working_child_worker_protects_parent_chat(self):
        wt_res = {
            "worktrees": [
                {
                    "bot": "lead",
                    "botOwner": {"originChatSessionId": "11111111-1111-1111-1111-111111111111"},
                    "agents": [
                        {
                            "orcaSessionId": "22222222-2222-2222-2222-222222222222",
                            "parentPaneKey": "structured-agent-session-33333333-3333-3333-3333-333333333333:abc",
                            "state": "working",
                        }
                    ],
                }
            ]
        }
        working_ids, _, _ = cleanup.extract_worktree_sessions(wt_res)
        self.assertIn("11111111-1111-1111-1111-111111111111", working_ids)
        self.assertIn("22222222-2222-2222-2222-222222222222", working_ids)
        self.assertIn("33333333-3333-3333-3333-333333333333", working_ids)


class TestCleanupExecutionAndFailSafe(unittest.TestCase):
    def test_stalled_alert_and_protection_plus_batching(self):
        calls: list[list[str]] = []
        sent_bodies: list[str] = []

        # Create 105 stale chats on worker to verify batching <= 100
        worker_chats = [
            {"id": f"w_old_{i}", "title": f"planner: old task {i}", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 30 * HOUR_MS}
            for i in range(105)
        ] + [
            {"id": "w_stalled", "title": "planner: stalled chat", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 30 * HOUR_MS}
        ]

        finding = {
            "bot": "worker",
            "item": 999,
            "title": "Stalled MR CI",
            "chatId": "w_stalled",
            "rule": "terminal_failure_with_poll",
            "activeTimers": [{"id": "abcd1234-0000", "name": "CI回读"}],
            "waitText": "failed 终态，待 12:00 回读",
            "reason": "Waiting note indicates terminal failure while polling.",
        }

        def fake_runner(cmd, timeout=30, env=None):
            calls.append(cmd)
            joined = " ".join(cmd)
            if "detect_stalled_loops.py" in joined:
                return ok_stalled([finding])
            if "worktree ps" in joined:
                return ok_orca({"worktrees": []})
            if "automations list" in joined:
                return ok_orca({"automations": []})
            if "bot chats --bot worker" in joined:
                return ok_orca({"chats": worker_chats})
            if "bot chats --bot" in joined:
                return ok_orca({"chats": []})
            if "bot item list" in joined:
                return ok_orca({"items": []})
            if "orchestration send" in joined:
                bf = cmd[cmd.index("--body-file") + 1]
                sent_bodies.append(Path(bf).read_text(encoding="utf-8"))
                return ok_orca({"sent": True})
            if "bot chats close" in joined:
                return ok_orca({"closed": True})
            raise AssertionError(f"Unexpected cmd: {cmd}")

        # Dry-run sends nothing and closes nothing
        res_dry = cleanup.execute_cleanup(
            bots=["utility", "planner", "lead", "worker"], live=False, now_ms=NOW_MS, cmd_runner=fake_runner
        )
        self.assertTrue(res_dry["ok"])
        self.assertEqual(res_dry["stalledFindings"], 1)
        self.assertFalse(res_dry["stalledAlertSent"])
        self.assertEqual(res_dry["totalCandidates"], 105)
        self.assertFalse(any("chats close" in " ".join(c) or "orchestration send" in " ".join(c) for c in calls))

        # Live mode sends 1 alert to planner and closes 105 chats in 2 batches (100 + 5), sparing w_stalled
        calls.clear()
        res_live = cleanup.execute_cleanup(
            bots=["utility", "planner", "lead", "worker"], live=True, now_ms=NOW_MS, cmd_runner=fake_runner
        )
        self.assertTrue(res_live["ok"])
        self.assertTrue(res_live["stalledAlertSent"])
        self.assertEqual(res_live["totalClosedBatches"], 2)
        self.assertEqual(len(sent_bodies), 1)
        body = sent_bodies[0]
        for token in (
            "cron_cleanup_chats.py",
            "worker",
            "999",
            "Stalled MR CI",
            "w_stalled",
            "terminal_failure_with_poll",
            "abcd1234",
            "failed 终态",
        ):
            self.assertIn(token, body)

        send_cmds = [c for c in calls if "orchestration" in c and "send" in c]
        self.assertEqual(len(send_cmds), 1)
        self.assertIn("--from", send_cmds[0])
        self.assertEqual(send_cmds[0][send_cmds[0].index("--from") + 1], "cron-cleanup-gate")

        close_cmds = [c for c in calls if "chats" in c and "close" in c]
        self.assertEqual(len(close_cmds), 2)
        # Count chat IDs in each batch
        batch_sizes = [c.index("--bot") - (c.index("close") + 1) for c in close_cmds]
        self.assertEqual(batch_sizes, [100, 5])
        all_closed_ids = [x for c in close_cmds for x in c[c.index("close") + 1 : c.index("--bot")]]
        self.assertNotIn("w_stalled", all_closed_ids)

    def test_bot_chats_close_handles_partial_refused_nonzero_rc(self):
        def partial_runner(cmd, timeout=45, env=None):
            payload = {
                "ok": True,
                "result": {
                    "bot": "planner",
                    "chats": [
                        {"chatId": "c1", "status": "closed"},
                        {"chatId": "c2", "status": "refused", "reason": "unread_mail"},
                    ],
                },
            }
            return 1, json.dumps(payload, ensure_ascii=False), ""

        res = cleanup.close_chats_batched("orca", "planner", ["c1", "c2"], env={}, cmd_runner=partial_runner)
        self.assertEqual(len(res), 1)
        self.assertTrue(res[0]["ok"])
        self.assertEqual(res[0]["closed"], 1)
        self.assertEqual(res[0]["refused"], 1)

        def fail_runner(cmd, timeout=45, env=None):
            return 1, json.dumps({"ok": False, "error": "server_error"}), "boom"

        res_fail = cleanup.close_chats_batched("orca", "planner", ["c1"], env={}, cmd_runner=fail_runner)
        self.assertFalse(res_fail[0]["ok"])

    def test_failsafe_on_empty_or_bad_json_closes_zero(self):
        for bad_stage in ("stalled", "worktree", "automations", "items_owner", "items_worker"):
            close_called = []

            def fake_runner(cmd, timeout=30, env=None, stage=bad_stage):
                joined = " ".join(cmd)
                if "detect_stalled_loops.py" in joined:
                    return (0, "{bad json", "") if stage == "stalled" else ok_stalled([])
                if "worktree ps" in joined:
                    return (0, "", "") if stage == "worktree" else ok_orca({"worktrees": []})
                if "automations list" in joined:
                    return (1, "", "boom") if stage == "automations" else ok_orca({"automations": []})
                if "bot chats --bot" in joined:
                    return ok_orca({
                        "chats": [
                            {"id": "stale_1", "title": "tmp-stale", "home": False, "self": False, "closed": False, "lastActivityAt": NOW_MS - 48 * HOUR_MS}
                        ]
                    })
                if "bot item list --bot utility" in joined and stage == "items_owner":
                    return 0, "", ""
                if "bot item list --bot worker" in joined and stage == "items_worker":
                    return 0, "{corrupt", ""
                if "bot item list" in joined:
                    return ok_orca({"items": []})
                if "bot chats close" in joined:
                    close_called.append(cmd)
                    return ok_orca({"closed": True})
                raise AssertionError(f"Unexpected cmd: {cmd}")

            res = cleanup.execute_cleanup(
                bots=["utility", "planner", "lead", "worker"], live=True, now_ms=NOW_MS, cmd_runner=fake_runner
            )
            self.assertFalse(res["ok"], f"stage={bad_stage} should report ok=False")
            if bad_stage != "items_worker":
                self.assertEqual(close_called, [], f"stage={bad_stage} must close 0 chats")
            else:
                # worker failed -> worker must NOT be closed
                for c in close_called:
                    self.assertNotIn("worker", c)


class TestCanaryGate(unittest.TestCase):
    def test_clean_metrics_silent_zero_alerts(self):
        sent = []

        def fake_runner(cmd, timeout=90, env=None):
            joined = " ".join(cmd)
            if "detect_stalled_loops.py" in joined:
                return ok_stalled([])
            if "calibrate_canary.py" in joined:
                return 0, SAMPLE_CLEAN_CANARY_OUT, ""
            if "orchestration send" in joined:
                sent.append(cmd)
                return ok_orca({"sent": True})
            raise AssertionError(f"Unexpected cmd: {cmd}")

        now_before = dt.datetime(2026, 12, 27, 10, 35, 0, tzinfo=CST)
        res = canary.execute_canary_gate(live=True, now_cst=now_before, cmd_runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(res["canaryTriggers"], [])
        self.assertFalse(res["canaryAlertSent"])
        self.assertFalse(res["stalledAlertSent"])
        self.assertEqual(sent, [])
        # Verify deduplication: G1 has max(2,2)+max(2,2)+1 = 5 (NOT 9!)
        self.assertEqual(res["metrics"]["buckets"]["G1"]["total"], 5)
        self.assertEqual(res["metrics"]["primaryPoolUsd4h"], 0.809)

    def test_all_four_redline_categories_trigger_and_route_to_utility_home(self):
        noisy_out = """\
STATUS=ALERT
NOW=2026-12-29 22:00:00 WINDOW_4H_CALLS=120 HIT=88.50%
ALERTS:
- 近4h整体缓存命中率偏低

BY_MODEL_EFFORT_4H:
- code-model [high]: calls=100 err=5 sess=5 hit=88.0% ttft_p50=9.0s

CANARY_TAGS:
- [tier:T1|bucket:G1|m:fast-high]: 4
- [tier:T1|bucket:G1|m:reasoning-med]: 3
- [tier:T2|bucket:G3|m:code-max]: 8
- [tier:T2|bucket:G3|m:fast-high]: 9

MAGPIE_4H:
  accounts
  primary-pool / primary-account      40% 5.0M    500 calls  ≈$18.40

MAGPIE_QUOTAS:
(empty)
"""
        sent_cmds: list[tuple[list[str], str]] = []

        def fake_runner(cmd, timeout=90, env=None):
            joined = " ".join(cmd)
            if "detect_stalled_loops.py" in joined:
                return ok_stalled([])
            if "calibrate_canary.py" in joined:
                return 0, noisy_out, ""
            if "orchestration send" in joined:
                body = Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8")
                sent_cmds.append((cmd, body))
                return ok_orca({"sent": True})
            raise AssertionError(f"Unexpected cmd: {cmd}")

        now_end = dt.datetime(2026, 12, 29, 22, 0, 0, tzinfo=CST)
        res = canary.execute_canary_gate(live=True, now_cst=now_end, cmd_runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertTrue(res["canaryAlertSent"])
        cats = {t["category"] for t in res["canaryTriggers"]}
        self.assertEqual(
            cats,
            {
                "rollback_cache_hit",
                "rollback_error_rate",
                "promotion_G1",
                "promotion_G3",
                "primary_pool_spend",
                "observation_window_ended",
            },
        )
        # Exactly 1 alert sent to bot:utility Home (NO --chat new)
        self.assertEqual(len(sent_cmds), 1)
        cmd, body = sent_cmds[0]
        self.assertIn("bot:utility", cmd)
        self.assertNotIn("--chat", cmd)
        self.assertIn("cron_canary_gate.py", body)

    def test_stalled_only_alerts_planner_not_utility(self):
        sent_targets: list[tuple[str, bool, str]] = []
        finding = {
            "bot": "lead",
            "item": 155,
            "title": "ProjectX Batch 1",
            "chatId": "6258c0a7-0000",
            "rule": "repeated_poll_loop",
            "activeTimers": [{"id": "9999aaaa-0000", "name": "CI回读"}],
            "waitText": "等待 CI",
            "recentAutoLinks": 4,
            "reason": "Linked 4 timers.",
        }

        def fake_runner(cmd, timeout=90, env=None):
            joined = " ".join(cmd)
            if "detect_stalled_loops.py" in joined:
                return ok_stalled([finding])
            if "calibrate_canary.py" in joined:
                return 0, SAMPLE_CLEAN_CANARY_OUT, ""
            if "orchestration send" in joined:
                to_addr = cmd[cmd.index("--to") + 1]
                is_new = "--chat" in cmd and cmd[cmd.index("--chat") + 1] == "new"
                body = Path(cmd[cmd.index("--body-file") + 1]).read_text(encoding="utf-8")
                sent_targets.append((to_addr, is_new, body))
                return ok_orca({"sent": True})
            raise AssertionError(f"Unexpected cmd: {cmd}")

        now_before = dt.datetime(2026, 12, 27, 10, 35, 0, tzinfo=CST)
        res = canary.execute_canary_gate(live=True, now_cst=now_before, cmd_runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertTrue(res["stalledAlertSent"])
        self.assertFalse(res["canaryAlertSent"])
        self.assertEqual(len(sent_targets), 1)
        to_addr, is_new, body = sent_targets[0]
        self.assertEqual(to_addr, "bot:planner")
        self.assertTrue(is_new)
        self.assertIn("cron_canary_gate.py", body)
        self.assertIn("repeated_poll_loop", body)

    def test_canary_failsafe_on_corrupt_or_failed_script(self):
        sent = []

        def fake_runner(cmd, timeout=90, env=None):
            joined = " ".join(cmd)
            if "detect_stalled_loops.py" in joined:
                return ok_stalled([])
            if "calibrate_canary.py" in joined:
                return 0, "garbage output without header", ""
            if "orchestration send" in joined:
                sent.append(cmd)
                return ok_orca({"sent": True})
            raise AssertionError(f"Unexpected cmd: {cmd}")

        res = canary.execute_canary_gate(live=True, cmd_runner=fake_runner)
        self.assertFalse(res["ok"])
        self.assertEqual(sent, [])


class TestCronEnvAndFlock(unittest.TestCase):
    def test_safe_path_injection(self):
        for mod in (cleanup, canary):
            env = mod.build_cron_env()
            parts = env["PATH"].split(":")
            for req in (
                os.path.join(cleanup.ORCA_ROOT, "cli", "bin"),
                os.path.join(cleanup.HOME, ".local", "bin"),
                os.path.join(cleanup.HOME, ".local", "lib", "node", "bin"),
                "/usr/local/bin",
                "/usr/bin",
                "/bin",
            ):
                self.assertIn(req, parts)

    def test_flock_prevents_reentrancy(self):
        with tempfile.TemporaryDirectory() as td:
            lock_path = os.path.join(td, "test.lock")
            fp = open(lock_path, "a+", encoding="utf-8")
            try:
                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                for script in ("cron_cleanup_chats.py", "cron_canary_gate.py"):
                    proc = subprocess.run(
                        [sys.executable, str(SCRIPTS_DIR / script), "--dry-run", "--lock-file", lock_path],
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    self.assertEqual(proc.returncode, 0)
                    self.assertIn("skipped: another instance holds", proc.stdout)
            finally:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
                fp.close()


    def test_cross_script_stalled_alert_dedupe(self):
        with tempfile.TemporaryDirectory() as td:
            dedupe_path = os.path.join(td, "stalled-dedupe.json")
            finding = {
                "bot": "lead",
                "item": 153,
                "title": "MR 13974",
                "chatId": "e3e00864-0000",
                "rule": "terminal_failure_with_poll",
                "activeTimers": [],
                "waitText": "旧seq3 failed",
            }
            sent = []

            def fake_runner(cmd, timeout=90, env=None):
                joined = " ".join(cmd)
                if "detect_stalled_loops.py" in joined:
                    return ok_stalled([finding])
                if "calibrate_canary.py" in joined:
                    return 0, SAMPLE_CLEAN_CANARY_OUT, ""
                if "worktree ps" in joined:
                    return ok_orca({"worktrees": []})
                if "automations list" in joined:
                    return ok_orca({"automations": []})
                if "bot chats --bot" in joined:
                    return ok_orca({"chats": []})
                if "bot item list" in joined:
                    return ok_orca({"items": []})
                if "orchestration send" in joined:
                    sent.append(cmd)
                    return ok_orca({"sent": True})
                raise AssertionError(f"Unexpected cmd: {cmd}")

            t0 = dt.datetime(2026, 12, 27, 18, 0, 0, tzinfo=CST)
            r1 = canary.execute_canary_gate(
                live=True, now_cst=t0, dedupe_file=dedupe_path, cmd_runner=fake_runner
            )
            self.assertTrue(r1["stalledAlertSent"])
            self.assertEqual(len(sent), 1)
            self.assertIn("--from", sent[0])
            self.assertEqual(sent[0][sent[0].index("--from") + 1], "cron-canary-gate")

            # 15m later (18:15) cron_cleanup_chats sees identical finding -> deduped (0 duplicate spam)
            r2 = cleanup.execute_cleanup(
                bots=["utility", "planner", "lead", "worker"],
                live=True,
                now_ms=int((t0 + dt.timedelta(minutes=15)).timestamp() * 1000),
                dedupe_file=dedupe_path,
                cmd_runner=fake_runner,
            )
            self.assertFalse(r2["stalledAlertSent"])
            self.assertTrue(r2["stalledAlertDeduped"])
            self.assertEqual(len(sent), 1)

            # 25m later (>20m window) -> alerts again
            r3 = cleanup.execute_cleanup(
                bots=["utility", "planner", "lead", "worker"],
                live=True,
                now_ms=int((t0 + dt.timedelta(minutes=25)).timestamp() * 1000),
                dedupe_file=dedupe_path,
                cmd_runner=fake_runner,
            )
            self.assertTrue(r3["stalledAlertSent"])
            self.assertEqual(len(sent), 2)

    def test_strip_session_env_vars(self):
        old = {k: os.environ.get(k) for k in (
            "ORCA_AGENT_SESSION_ID",
            "ORCA_TERMINAL_HANDLE",
            "ORCA_STRUCTURED_SESSION",
            "ORCA_BOT_TOOLS_TOKEN",
            "CLAUDE_CODE_TEST_FLAG",
        )}
        try:
            for k in old:
                os.environ[k] = "dummy"
            for mod in (cleanup, canary):
                env = mod.build_cron_env(strip_session_id=True)
                for k in old:
                    self.assertNotIn(k, env)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main(verbosity=2)
