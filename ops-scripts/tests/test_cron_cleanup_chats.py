#!/usr/bin/env python3
"""Table-driven unit tests for ops-scripts/cron_cleanup_chats.py (stdlib only)."""

from __future__ import annotations

import importlib.util
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["ORCA_LOCAL_PROFILE"] = "/nonexistent/orca-local-profile.json"
SPEC = importlib.util.spec_from_file_location(
    "cron_cleanup_chats", Path(__file__).resolve().parents[1] / "cron_cleanup_chats.py"
)
cc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cc)

NOW = 1_800_000_000_000
MIN = 60 * 1000
HOUR = 60 * MIN


def mk_chat(cid: str, title, age_ms: int, **extra):
    chat = {
        "id": cid,
        "title": title,
        "lastActivityAt": NOW - age_ms,
        "home": False,
        "closed": False,
    }
    chat.update(extra)
    return chat


def find_entry(plan: dict, cid: str):
    for bucket in ("protected", "kept", "candidates"):
        for entry in plan[bucket]:
            if entry.get("id") == cid:
                return bucket, entry
    return None, None


def classify(chats, *, items=None, working=None, person=None, automation=None,
             targeted=None, bot_initiated=None, human=None, broadcast_state_chat_id="",
             self_session_id="", bot="utility", time_scale=1.0):
    items = items or []
    return cc.classify_bot_chats(
        bot,
        chats,
        items,
        now_ms=NOW,
        working_session_ids=working or set(),
        person_session_ids=person or set(),
        automation_session_ids=automation or set(),
        targeted_auto_chat_ids=targeted or set(),
        all_open_item_numbers={i["number"] for i in items if isinstance(i.get("number"), int)},
        self_session_id=self_session_id,
        broadcast_state_chat_id=broadcast_state_chat_id,
        bot_initiated_chat_ids=bot_initiated or set(),
        human_participated_chat_ids=human or set(),
        time_scale=time_scale,
    )


def make_journal_db(path: str, rows) -> None:
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE journal_items (session_id TEXT, payload_json TEXT, hidden INTEGER, "
        "kind TEXT, message_role TEXT, sequence INTEGER, sequence_index INTEGER, ordinal INTEGER)"
    )
    for idx, (sid, body) in enumerate(rows):
        con.execute(
            "INSERT INTO journal_items VALUES (?,?,?,?,?,?,?,?)",
            (sid, json.dumps({"body": body}), 0, "message", "user", idx, 0, idx),
        )
    con.commit()
    con.close()


def base_snapshot(**overrides):
    snap = {
        "ok": True,
        "errors": [],
        "liveSessions": {},
        "launchDirs": {},
        "openTurnSessions": {},
        "globalOpenSessions": {},
        "runToCoord": {},
        "detachedRuns": {},
        "openReqs": [],
        "openTasks": [],
        "activeDc": [],
        "unread": [],
        "sessions": {},
        "resources": {},
        "contexts": {},
        "itemChatIds": [],
        "itemLinks": [],
        "textHashes": [],
        "actorChatIds": [],
        "activeBotIds": {},
        "pausedBotIds": [],
    }
    snap.update(overrides)
    return snap


def ok_payload(result):
    return 0, json.dumps({"ok": True, "result": result}), ""


class HelperRulesTests(unittest.TestCase):
    def test_fast_notify_prefix_table(self):
        cases = [
            ("orca:background-tasks: [scope:medium] 整改烟测", True),
            ("Orca:Background-Tasks:[x]", True),
            ("utility: cron note", True),
            ("[cron-canary] note", True),
            ("orca:background-tasks 无冒号", False),
            ("normal chat title", False),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertIs(cc.is_fast_notify_chat(title), expected)

    def test_untitled_chat_table(self):
        cases = [
            ("", True),
            ("   ", True),
            ("(untitled)", True),
            (" (UNTITLED) ", True),
            (None, True),
            ("untitled", False),
            ("(untitled) extra", False),
            ("hello", False),
        ]
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertIs(cc.is_untitled_chat(title), expected)

    def test_journal_message_kind_table(self):
        cases = [
            ({"typedBy": {"by": "device"}, "blocks": [{"text": "hi"}]}, "human"),
            ({"origin": "restart-continuation", "blocks": [{"text": "x"}]}, "housekeeping"),
            ({"from": {"kind": "agent", "senders": [{"name": "agent-a"}]}}, "bot_agent"),
            ({"from": {"kind": "agent", "senders": [{"name": "fei" + "shu-bridge"}]}}, "human"),
            ({"origin": "automation-run"}, "automation"),
            ({"from": {"kind": "agent", "senders": []}}, "unknown"),
            (None, "invalid"),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(cc._journal_message_kind(body), expected)

    def test_owner_participation_evidence_table(self):
        cases = [
            ("utility", {"id": "c-human-auto", "title": "本地工作区清理"}, set(), {"c-human-auto"}, {"c-human-auto"}, True),
            ("utility", {"id": "c-auto", "title": "本地工作区清理"}, set(), {"c-auto"}, set(), False),
            ("utility", {"id": "c-item", "title": "Item 297 Stage 3 预整理", "lastAsked": "Item 297 Stage 3：验收"}, set(), {"c-item"}, set(), False),
            ("utility", {"id": "c-item", "title": "Item 297 Stage 3 预整理", "lastAsked": "Item 297 Stage 3：验收"}, set(), {"c-item"}, {"c-item"}, True),
            ("utility", {"id": "c-human-generic", "title": "abc", "lastAsked": "执行自动化巡检"}, set(), set(), {"c-human-generic"}, True),
            ("utility", {"id": "c-prefix", "title": "utility: 帮我一下"}, set(), {"c-prefix"}, {"c-prefix"}, False),
            ("utility", {"id": "c-notify", "title": "orca:background-tasks: 帮我一下"}, set(), {"c-notify"}, {"c-notify"}, False),
            ("utility", {"id": "c-sync", "title": "规范同步 帮我一下"}, set(), {"c-sync"}, {"c-sync"}, False),
            ("utility", {"id": "c-periodic", "title": "每日全天效率与质量复盘 run 7"}, set(), {"c-periodic"}, {"c-periodic"}, False),
            ("lead", {"id": "c-non-owner", "title": "帮我一下"}, set(), {"c-non-owner"}, {"c-non-owner"}, False),
            # Item 413: bridge-title chats with real bridge-sender human journal evidence
            # relax the non-OWNER_BOTS early return to the 6h Owner rule.
            ("惊舟", {"id": "c-jz-bridge-human", "title": "fei" + "shu-bridge: project-a team group"}, set(), set(), {"c-jz-bridge-human"}, True),
            ("惊舟", {"id": "c-jz-bridge-upper", "title": " FEI" + "SHU-BRIDGE: CoWork "}, set(), set(), {"c-jz-bridge-upper"}, True),
            ("惊舟", {"id": "c-jz-bridge-person", "title": "fei" + "shu-bridge: x"}, {"c-jz-bridge-person"}, set(), set(), True),
            ("惊舟", {"id": "c-jz-bridge-no-human", "title": "fei" + "shu-bridge: CoWork"}, set(), set(), set(), False),
            ("惊舟", {"id": "c-jz-bridge-auto-only", "title": "fei" + "shu-bridge: CoWork"}, set(), {"c-jz-bridge-auto-only"}, set(), False),
            ("惊舟", {"id": "c-jz-nonbridge-human", "title": "普通群聊"}, set(), set(), {"c-jz-nonbridge-human"}, False),
            ("惊舟", {"id": "c-jz-nonbridge-person", "title": "普通群聊"}, {"c-jz-nonbridge-person"}, set(), set(), True),
            # OWNER_BOTS existing behavior unchanged.
            ("utility", {"id": "c-util-bridge-human", "title": "fei" + "shu-bridge: x"}, set(), set(), {"c-util-bridge-human"}, True),
            ("utility", {"id": "c-util-bridge-no-human", "title": "fei" + "shu-bridge: weekly report"}, set(), set(), set(), False),
            ("utility", {"id": "c-util-bridge-auto", "title": "fei" + "shu-bridge: weekly report"}, set(), {"c-util-bridge-auto"}, set(), False),
            ("utility", {"id": "c-util-bridge-prose", "title": "fei" + "shu-bridge: weekly report", "lastAsked": "帮我看下"}, set(), set(), set(), True),
            ("planner", {"id": "c-plan-bridge-human", "title": "fei" + "shu-bridge: x"}, set(), set(), {"c-plan-bridge-human"}, True),
        ]
        for bot, chat, person, automation, human, expected in cases:
            with self.subTest(chat=chat["id"]):
                self.assertIs(
                    cc.is_owner_participated_chat(bot, chat, person, automation, human), expected
                )

    def test_zombie_constants_and_time_scale_gate(self):
        self.assertEqual(cc.ZOMBIE_SETTLE_BODY, "超2h无活动且无在途Worker，自动归档销账")
        self.assertEqual(cc.REPLYABLE_SETTLE_GRACE_H, 2.0)
        self.assertEqual(cc.ORPHAN_WAKE_GRACE_H, 2.0)
        cases = [
            (["测试员"], ["c1"], None, 0.5, True),
            (["测试员"], ["c1"], "chats", 0.5, True),
            (["测试员"], ["c1"], None, 1.0, True),
            (["utility"], ["c1"], "chats", 0.5, False),
            (["测试员", "utility"], ["c1"], None, 0.5, False),
            (["测试员"], None, None, 0.5, False),
            (["测试员"], [], None, 0.5, False),
            (["测试员"], ["  "], None, 0.5, False),
            (["测试员"], ["c1"], None, 0.0, False),
        ]
        for bots, only_chats, only_phase, ts, expected in cases:
            with self.subTest(bots=bots, only_chats=only_chats, only_phase=only_phase, ts=ts):
                if expected:
                    self.assertEqual(
                        cc.validate_time_scale(bots=bots, only_chats=only_chats, only_phase=only_phase, time_scale=ts),
                        float(ts),
                    )
                else:
                    with self.assertRaises(ValueError):
                        cc.validate_time_scale(bots=bots, only_chats=only_chats, only_phase=only_phase, time_scale=ts)


class ClassifyRulesTests(unittest.TestCase):
    def test_fast_notify_30m_boundary(self):
        cases = [
            ("orca:background-tasks: [scope:medium] 整改烟测", 30 * MIN - 1, "kept", "notify_under_30m"),
            ("orca:background-tasks: [scope:medium] 整改烟测", 30 * MIN, "candidates", "rule2_bot_notify_or_cron_30m"),
            ("Orca:Background-Tasks:[x]", 3 * HOUR, "candidates", "rule2_bot_notify_or_cron_30m"),
            ("utility: cron note", 30 * MIN, "candidates", "rule2_bot_notify_or_cron_30m"),
            ("orca:background-tasks 无冒号", 3 * HOUR, "kept", "under_24h"),
        ]
        for title, age, bucket, expected in cases:
            with self.subTest(title=title, age=age):
                plan = classify([mk_chat("c-bg", title, age)])
                got_bucket, entry = find_entry(plan, "c-bg")
                self.assertEqual(got_bucket, bucket)
                self.assertEqual(entry.get("rule") or entry.get("reason"), expected)

    def test_untitled_2h_boundary_and_owner_6h(self):
        cases = [
            ("", 2 * HOUR - 1, {}, "kept", "untitled_under_2h"),
            ("(untitled)", 2 * HOUR, {}, "candidates", "rule2_untitled_idle_2h"),
            ("  (UNTITLED)  ", 3 * HOUR, {}, "candidates", "rule2_untitled_idle_2h"),
            (None, 2 * HOUR, {}, "candidates", "rule2_untitled_idle_2h"),
            ("(untitled)", 3 * HOUR, {"home": True}, "protected", "home"),
            ("(untitled)", 3 * HOUR, {"self": True}, "protected", "self"),
            ("untitled", 3 * HOUR, {}, "kept", "under_24h"),
            ("(untitled) extra", 3 * HOUR, {}, "kept", "under_24h"),
            ("", 4 * MIN, {}, "protected", "active_under_5m"),
        ]
        for title, age, extra, bucket, expected in cases:
            with self.subTest(title=title, age=age, extra=extra):
                plan = classify([mk_chat("c-untitled", title, age, **extra)])
                got_bucket, entry = find_entry(plan, "c-untitled")
                self.assertEqual(got_bucket, bucket)
                self.assertEqual(entry.get("rule") or entry.get("reason"), expected)

        plan = classify([mk_chat("c-work", "(untitled)", 3 * HOUR)], working={"c-work"})
        bucket, entry = find_entry(plan, "c-work")
        self.assertEqual((bucket, entry["reason"]), ("protected", "working"))

        # Owner participation keeps the 6h rule instead of the 2h untitled rule.
        for age, bucket, expected in [
            (3 * HOUR, "protected", "owner_participated_under_6h"),
            (6 * HOUR, "candidates", "rule3_owner_chat_idle_6h"),
        ]:
            with self.subTest(owner_person_age=age):
                plan = classify([mk_chat("c-owner", "(untitled)", age)], person={"c-owner"})
                got_bucket, entry = find_entry(plan, "c-owner")
                self.assertEqual(got_bucket, bucket)
                self.assertEqual(entry.get("rule") or entry.get("reason"), expected)

        # Prose lastAsked still counts as owner evidence on untitled chats.
        plan = classify([mk_chat("c-prose", "(untitled)", 3 * HOUR, lastAsked="帮我看看这个")])
        bucket, entry = find_entry(plan, "c-prose")
        self.assertEqual((bucket, entry["reason"]), ("protected", "owner_participated_under_6h"))

    def test_existing_protections_unchanged(self):
        item = {"number": 42, "title": "开放条目", "status": "open", "chat": {"id": "c-item", "kind": "sub"}}
        cases = [
            ("c-home", mk_chat("c-home", "orca:background-tasks: x", 3 * HOUR, home=True), {}, {}, {}, {}, {}, "", "home"),
            ("c-self", mk_chat("c-self", "orca:background-tasks: x", 3 * HOUR, self=True), {}, {}, {}, {}, {}, "", "self"),
            ("c-work", mk_chat("c-work", "orca:background-tasks: x", 3 * HOUR), {}, {"c-work"}, {}, {}, {}, "", "working"),
            ("c-active", mk_chat("c-active", "orca:background-tasks: x", 4 * MIN), {}, {}, {}, {}, {}, "", "active_under_5m"),
            ("c-auto", mk_chat("c-auto", "orca:background-tasks: x", 3 * HOUR), {}, {}, {}, {"c-auto"}, {}, "", "automation_target"),
            ("c-item", mk_chat("c-item", "orca:background-tasks: x", 3 * HOUR), {}, {}, {}, {}, {}, "", "open_item_direct_chat"),
            ("c-owner", mk_chat("c-owner", "帮我看下", 3 * HOUR), {"c-owner"}, {}, {}, {}, {}, "", "owner_participated_under_6h"),
            ("c-bcast", mk_chat("c-bcast", "orca:background-tasks: x", 3 * HOUR), {}, {}, {}, {}, {}, "c-bcast", "latest_broadcast_state"),
        ]
        for cid, chat, person, working, automation, targeted, human, bcast, expected in cases:
            with self.subTest(cid=cid):
                plan = classify(
                    [chat],
                    items=[item] if cid == "c-item" else None,
                    person=person,
                    working=working,
                    automation=automation,
                    targeted=targeted,
                    human=human,
                    broadcast_state_chat_id=bcast,
                )
                bucket, entry = find_entry(plan, cid)
                self.assertEqual(bucket, "protected")
                self.assertIn(expected, entry["reason"])

    def test_jingzhou_bridge_chat_owner_6h_protection_and_reclaim(self):
        title = "fei" + "shu-bridge: project-a team group"
        cases = [
            ("c-jz-fresh", title, 5 * HOUR + 59 * MIN, {"c-jz-fresh"}, "protected", "owner_participated_under_6h"),
            ("c-jz-just-under", title, 6 * HOUR - 1, {"c-jz-just-under"}, "protected", "owner_participated_under_6h"),
            ("c-jz-at-6h", title, 6 * HOUR, {"c-jz-at-6h"}, "candidates", "rule3_owner_chat_idle_6h"),
            ("c-jz-over-6h", title, 7 * HOUR, {"c-jz-over-6h"}, "candidates", "rule3_owner_chat_idle_6h"),
            ("c-jz-upper", "FEI" + "SHU-BRIDGE: CoWork", 6 * HOUR, {"c-jz-upper"}, "candidates", "rule3_owner_chat_idle_6h"),
            ("c-jz-no-human", title, 6 * HOUR, set(), "kept", "under_24h"),
            ("c-jz-nonbridge", "普通项目群", 6 * HOUR, {"c-jz-nonbridge"}, "kept", "under_24h"),
        ]
        for cid, chat_title, age, human, bucket, expected in cases:
            with self.subTest(cid=cid):
                plan = classify(
                    [mk_chat(cid, chat_title, age)],
                    human=human,
                    bot="惊舟",
                )
                got_bucket, entry = find_entry(plan, cid)
                self.assertEqual(got_bucket, bucket)
                self.assertEqual(entry.get("rule") or entry.get("reason"), expected)

        owner_cases = [
            ("utility", "c-u-fresh", title, 3 * HOUR, {"c-u-fresh"}, {}, "protected", "owner_participated_under_6h"),
            ("utility", "c-u-old", title, 6 * HOUR, {"c-u-old"}, {}, "candidates", "rule3_owner_chat_idle_6h"),
            ("utility", "c-u-no-human", title, 3 * HOUR, set(), {}, "kept", "under_24h"),
            ("utility", "c-u-prose", title, 3 * HOUR, set(), {"lastAsked": "帮我看下"}, "protected", "owner_participated_under_6h"),
            ("planner", "c-p-human", title, 3 * HOUR, {"c-p-human"}, {}, "protected", "owner_participated_under_6h"),
            ("planner", "c-p-old", title, 6 * HOUR, {"c-p-old"}, {}, "candidates", "rule3_owner_chat_idle_6h"),
        ]
        for bot, cid, chat_title, age, human, extra, bucket, expected in owner_cases:
            with self.subTest(bot=bot, cid=cid):
                plan = classify(
                    [mk_chat(cid, chat_title, age, **extra)],
                    human=human,
                    bot=bot,
                )
                got_bucket, entry = find_entry(plan, cid)
                self.assertEqual(got_bucket, bucket)
                self.assertEqual(entry.get("rule") or entry.get("reason"), expected)

    def test_zombie_category_table(self):
        base = {
            "liveSessions": {"sid-from": 1},
            "globalOpenSessions": {},
            "runToCoord": {},
            "activeBotIds": {"bot-a": "utility"},
            "pausedBotIds": [],
        }
        task = {"id": "task-1", "run_id": "run-1", "c": "c-1", "h": "term-coord"}
        reply_req = {
            "mf": "orca_session_id:sid-from", "mt": "orca_session_id:c-1",
            "mid": "msg-1", "mread": 0, "tbi": "bot-a",
        }
        outbound_req = {
            "mf": "orca_session_id:c-1", "mt": "orca_session_id:sid-other",
            "mid": "msg-out", "mread": 0, "tbi": "",
        }
        cases = [
            ("active_worker", {"openTasks": [task], "activeDc": [{"c": "c-1", "n": 1}]}, "active_worker"),
            ("virtual", {"openReqs": [{"mf": "orca_session_id:sid-missing", "mt": "orca_session_id:c-1", "mid": "msg-v", "mread": 0, "tbi": ""}]}, "virtual_handle_terminal_not_found"),
            ("orphan", {"openTasks": [task]}, "orphan_blocked_task_fenced"),
            ("task_outbound", {"openTasks": [task], "openReqs": [outbound_req]}, "outbound_waiting_open_recipient"),
            ("task_inbound_replyable", {"openTasks": [task], "openReqs": [reply_req]}, "open_bot_request_replyable"),
            ("decomm", {"openReqs": [{"mf": "orca_session_id:sid-from", "mt": "orca_session_id:c-1", "mid": "msg-d", "mread": 0, "tbi": "bot-gone"}], "activeBotIds": {"bot-a": "utility"}}, "decommissioned_bot_recipient"),
            ("outbound", {"openReqs": [outbound_req]}, "outbound_waiting_open_recipient"),
            ("replyable", {"openReqs": [reply_req]}, "open_bot_request_replyable"),
            ("clear", {}, "clear"),
        ]
        for name, extra, expected in cases:
            with self.subTest(name=name):
                snap = base_snapshot(**dict(base, **extra))
                self.assertEqual(cc.classify_zombie_blocker("c-1", snap)["category"], expected)


class JournalLoaderTests(unittest.TestCase):
    def test_journal_participation_loader(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "session.db")
            human = {"typedBy": {"by": "device"}, "blocks": [{"text": "hello"}]}
            bot = {"from": {"kind": "agent", "senders": [{"name": "agent-a"}]}, "blocks": [{"text": "bot"}]}
            auto = {"origin": "automation-run", "blocks": [{"text": "auto"}]}
            house = {"origin": "restart-continuation", "blocks": [{"text": "Tidy-up: tidy your memory"}]}
            bridge = {"from": {"kind": "agent", "senders": [{"name": "fei" + "shu-bridge"}]}, "blocks": [{"text": "bridge"}]}
            rows = [
                ("c-human", human),
                ("c-bot", bot),
                ("c-mixed", bot),
                ("c-mixed", human),
                ("c-auto", auto),
                ("c-house", house),
                ("c-bridge", bridge),
                ("c-closed", human),
            ]
            make_journal_db(db, rows)
            chats = [
                {"id": cid}
                for cid in ("c-human", "c-bot", "c-mixed", "c-auto", "c-house", "c-bridge", "c-closed")
            ]
            chats[-1]["closed"] = True
            bot_ids, human_ids = cc.load_chat_journal_participation(chats, session_db_path=db)
            self.assertEqual(bot_ids, {"c-bot", "c-auto"})
            self.assertEqual(human_ids, {"c-human", "c-mixed", "c-bridge"})
            self.assertEqual(
                cc.load_chat_journal_participation(chats, session_db_path=os.path.join(tmp, "missing.db")),
                (set(), set()),
            )


class SettleAndWakeHelperTests(unittest.TestCase):
    def test_settle_replyable_requests_command_and_body(self):
        calls = []

        def runner(cmd, timeout=30, env=None):
            calls.append(cmd)
            return 0, json.dumps({"ok": True, "result": {"id": "msg-1"}}), ""

        env = {"HOME": "/tmp/fake", "PATH": "/usr/bin:/bin"}
        ok, errs = cc.settle_replyable_requests("orca", ["msg-1"], env=env, cmd_runner=runner)
        self.assertTrue(ok)
        self.assertEqual(errs, [])
        self.assertEqual(
            calls,
            [["orca", "orchestration", "reply", "--id", "msg-1", "--body", cc.ZOMBIE_SETTLE_BODY, "--json"]],
        )
        self.assertNotIn("--from", calls[0])

    def test_settle_replyable_requests_failure_and_exception(self):
        def runner(cmd, timeout=30, env=None):
            if "--id" in cmd and cmd[cmd.index("--id") + 1] == "msg-exc":
                raise RuntimeError("boom")
            if "--id" in cmd and cmd[cmd.index("--id") + 1] == "msg-okfalse":
                return 0, json.dumps({"ok": False}), ""
            return 2, "", "denied"

        ok, errs = cc.settle_replyable_requests(
            "orca", ["msg-rc", "msg-okfalse", "msg-exc", " "], env={}, cmd_runner=runner
        )
        self.assertFalse(ok)
        self.assertEqual(len(errs), 4)
        self.assertTrue(any("msg-rc" in e and "rc=2" in e for e in errs))
        self.assertTrue(any("msg-okfalse" in e and "ok=false" in e for e in errs))
        self.assertTrue(any("msg-exc" in e and "exception" in e for e in errs))
        self.assertTrue(any("empty message id" in e for e in errs))

    def test_orphan_wake_send_uses_real_home_sender_and_message_id(self):
        calls = []

        def runner(cmd, timeout=30, env=None):
            calls.append((cmd, env))
            if cmd[1:3] == ["bot", "chats"]:
                return ok_payload({"chats": [{"id": "sender-home", "home": True, "closed": False}]})
            return ok_payload({"messageId": "msg-wake-1"})

        env = {"HOME": "/tmp/fake", "PATH": "/usr/bin:/bin", "ORCA_TERMINAL_HANDLE": "term-other"}
        ok, info = cc.send_orphan_self_clean_wake(
            "orca", "测试员", "c-src", ["task-1", "task-2"],
            [{"id": "task-1", "runId": "run-1"}, {"id": "task-2", "runId": "run-2"}],
            env=env, cmd_runner=runner,
        )
        self.assertTrue(ok, info)
        self.assertEqual(info["messageId"], "msg-wake-1")
        self.assertEqual(info["sender"], "orca_session_id:sender-home")
        send_cmd, send_env = calls[-1]
        self.assertEqual(send_cmd[1:3], ["orchestration", "send"])
        self.assertNotIn("--from", send_cmd)
        self.assertEqual(send_env["ORCA_AGENT_SESSION_ID"], "sender-home")
        self.assertNotIn("ORCA_TERMINAL_HANDLE", send_env)
        self.assertNotIn("ORCA_AGENT_SESSION_ID", env)
        self.assertEqual(send_cmd[send_cmd.index("--to") + 1], "bot:测试员")
        self.assertEqual(send_cmd[send_cmd.index("--chat") + 1], "c-src")
        self.assertEqual(send_cmd[send_cmd.index("--type") + 1], "handoff")
        body = send_cmd[send_cmd.index("--body") + 1]
        self.assertIn("task-1", body)
        self.assertIn("task-2", body)
        self.assertIn("task-update", body)
        self.assertNotIn("orca_session_id:c-src", send_cmd)

    def test_orphan_wake_send_rejects_missing_message_id_and_failure(self):
        def runner(cmd, timeout=30, env=None):
            if cmd[1:3] == ["bot", "chats"]:
                return ok_payload({"chats": [{"id": "sender-home", "home": True, "closed": False}]})
            return ok_payload({"message": {"id": "msg-nested"}})

        ok, info = cc.send_orphan_self_clean_wake(
            "orca", "测试员", "c-src", ["task-1"], [], env={}, cmd_runner=runner
        )
        self.assertTrue(ok, info)
        self.assertEqual(info["messageId"], "msg-nested")

        ok, info = cc.send_orphan_self_clean_wake(
            "orca", "测试员", "c-src", ["task-1"], [], env={},
            cmd_runner=lambda cmd, timeout=30, env=None: (1, "", "denied"),
        )
        self.assertFalse(ok)
        self.assertIn("rc=1", info["error"])

        ok, info = cc.send_orphan_self_clean_wake(
            "orca", "测试员", "sender-home", ["task-1"], [], env={}, cmd_runner=runner
        )
        self.assertFalse(ok)
        self.assertIn("equals target", info["error"])


class ExecuteCleanupHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.orca_root = self.root / "orca"
        self.scratch = self.orca_root / "chat-scratch"
        self.scratch.mkdir(parents=True)
        self.telemetry = self.root / "telemetry.jsonl"
        self.session_db = str(self.root / "session.db")
        self.state_file = str(self.root / "state.json")
        self.broadcast_file = str(self.root / "broadcast.json")
        self.registry_file = str(self.root / "registry.json")
        self.calls = []
        patcher = mock.patch.dict(os.environ, {"OPS_TELEMETRY_PATH": str(self.telemetry)}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (
            ("ORCA_ROOT", str(self.orca_root)),
            ("CHAT_SCRATCH", str(self.scratch)),
            ("HANDOFF_CARD_SCRIPT", str(self.root / "missing_extract.py")),
            ("_UTILITY_BOT_NAME", "sender-bot"),
        ):
            p = mock.patch.object(cc, name, value)
            p.start()
            self.addCleanup(p.stop)
        for target in ("subprocess.run", "subprocess.Popen", "socket.create_connection"):
            p = mock.patch(
                target,
                side_effect=AssertionError(f"real external call blocked in cron cleanup tests: {target}"),
            )
            p.start()
            self.addCleanup(p.stop)
        connect_patcher = mock.patch.object(
            socket.socket,
            "connect",
            side_effect=AssertionError("real network blocked in cron cleanup tests: socket.connect"),
        )
        connect_patcher.start()
        self.addCleanup(connect_patcher.stop)

    def run_cleanup(self, chats, *, live=False, snapshot=None, worktrees=None, items=None,
                    wake_responses=None, reply_responses=None, close_status=None,
                    env_extra=None, journal_rows=None, state_obj=None, now=NOW,
                    only_chats=None, only_phase="chats", time_scale=1.0, bots=None):
        if journal_rows is None:
            journal_rows = []
        if state_obj is not None:
            Path(self.state_file).write_text(json.dumps(state_obj), encoding="utf-8")
        if os.path.exists(self.session_db):
            os.unlink(self.session_db)
        make_journal_db(self.session_db, journal_rows)
        if worktrees is None:
            worktrees = []
        bots = bots or ["测试员"]
        snapshot = snapshot or base_snapshot()
        items = items or []
        wake_responses = wake_responses or {}
        reply_responses = reply_responses or {}
        close_status = close_status or {}
        calls = self.calls

        def runner(cmd, timeout=30, env=None):
            cmd = [str(x) for x in cmd]
            calls.append((cmd, timeout, env))
            if len(cmd) >= 3 and cmd[1] == "worktree" and cmd[2] == "ps":
                return ok_payload({"worktrees": worktrees})
            if cmd[1:3] == ["automations", "list"]:
                return ok_payload({"automations": []})
            if cmd[1:4] == ["bot", "chats", "close"]:
                ids = cmd[4:cmd.index("--bot")]
                return ok_payload({"chats": [
                    {"chatId": cid, "status": close_status.get(cid, "closed"), "title": ""} for cid in ids
                ]})
            if cmd[1:3] == ["bot", "chats"] and "--all" in cmd:
                return ok_payload({"chats": chats})
            if cmd[1:3] == ["bot", "chats"]:
                bot = cmd[cmd.index("--bot") + 1]
                if bot == cc._UTILITY_BOT_NAME:
                    return ok_payload({"chats": [{"id": "sender-home", "home": True, "closed": False}]})
                return ok_payload({"chats": chats})
            if cmd[1:3] == ["bot", "item"]:
                return ok_payload({"items": items})
            if cmd[1:3] == ["bot", "list"]:
                return ok_payload({"bots": [{"name": b} for b in bots]})
            if cmd[1:3] == ["orchestration", "worker-list"]:
                return ok_payload({"workers": [], "scope": {"source": "all"}})
            if cmd[1:3] == ["orchestration", "send"]:
                chat_id = cmd[cmd.index("--chat") + 1]
                if chat_id in wake_responses:
                    return wake_responses[chat_id]
                return ok_payload({"messageId": "msg-wake-" + chat_id})
            if cmd[1:3] == ["orchestration", "reply"]:
                mid = cmd[cmd.index("--id") + 1]
                return reply_responses.get(mid, (0, json.dumps({"ok": True, "result": {"id": mid}}), ""))
            if cmd[1:3] == ["orchestration", "task-update"]:
                raise AssertionError("task-update must never be called by cleanup")
            raise AssertionError("unexpected command: " + " ".join(cmd))

        env = {
            "HOME": str(self.root),
            "PATH": "/usr/bin:/bin",
            "TZ": "Asia/Shanghai",
            "ORCA_CLI_COMMAND": "orca",
        }
        env.update(env_extra or {})
        with mock.patch.object(cc, "load_orchestration_blocker_snapshot", return_value=snapshot):
            summary = cc.execute_cleanup(
                bots=bots,
                live=live,
                now_ms=now,
                env=env,
                state_file=self.state_file,
                stage2_registry_file=self.registry_file,
                broadcast_state_file=self.broadcast_file,
                session_db_path=self.session_db,
                profile_db_path=str(self.root / "missing-profile.db"),
                orch_db_path=str(self.root / "missing-orch.db"),
                cmd_runner=runner,
                only_chats=set(only_chats) if only_chats is not None else None,
                only_phase=only_phase,
                time_scale=time_scale,
            )
        return summary

    def diag_by_id(self, summary):
        return {d["id"]: d for d in summary.get("zombieDiagnostics") or []}

    def test_dry_run_orphan_would_wake_and_zero_side_effects(self):
        c_orphan, c_young, c_home, c_work, c_item, c_active = (
            "c-orphan", "c-young", "c-home", "c-work", "c-item", "c-active",
        )
        chats = [
            mk_chat(c_orphan, "(untitled)", 3 * HOUR),
            mk_chat(c_young, "orca:background-tasks: young", 1 * HOUR),
            mk_chat(c_home, "orca:background-tasks: home", 3 * HOUR, home=True),
            mk_chat(c_work, "orca:background-tasks: work", 3 * HOUR),
            mk_chat(c_item, "orca:background-tasks: item", 3 * HOUR),
            mk_chat(c_active, "orca:background-tasks: active", 3 * HOUR),
        ]
        worktrees = [{"agents": [{"orcaSessionId": c_work, "state": "working"}]}]
        items = [{"number": 9, "title": "open item", "status": "open", "chat": {"id": c_item, "kind": "sub"}}]
        snapshot = base_snapshot(
            activeDc=[{"c": c_active, "n": 1}],
            openTasks=[
                {"id": "task-orphan", "run_id": "run-o", "c": c_orphan, "h": "term-coord"},
                {"id": "task-young", "run_id": "run-y", "c": c_young, "h": "term-coord"},
                {"id": "task-home", "run_id": "run-h", "c": c_home, "h": "term-coord"},
                {"id": "task-work", "run_id": "run-w", "c": c_work, "h": "term-coord"},
                {"id": "task-item", "run_id": "run-i", "c": c_item, "h": "term-coord"},
                {"id": "task-active", "run_id": "run-a", "c": c_active, "h": "term-coord"},
            ],
        )
        Path(self.state_file).write_text('{"version":1,"refused_chats":{},"owner_participated_chats":{},"orphan_task_wakes":{}}\n', encoding="utf-8")
        before_state = Path(self.state_file).read_bytes()
        summary = self.run_cleanup(
            chats, live=False, snapshot=snapshot, worktrees=worktrees, items=items,
            env_extra={"ORCA_AGENT_SESSION_ID": "worker-sid", "ORCA_TERMINAL_HANDLE": "term-worker"},
        )
        self.assertTrue(summary["ok"], summary["errors"])
        diags = self.diag_by_id(summary)
        self.assertEqual((diags[c_orphan]["category"], diags[c_orphan]["action"]), ("orphan_blocked_task_fenced", "would-wake"))
        self.assertEqual(diags[c_orphan]["taskIds"], ["task-orphan"])
        self.assertEqual(diags[c_young]["action"], "wait_2h")
        self.assertEqual((diags[c_active]["category"], diags[c_active]["action"]), ("active_worker", "skip_active_worker"))
        for cid in (c_home, c_work, c_item):
            self.assertNotIn(cid, diags)
        self.assertEqual(summary["zombieWakesSent"], 0)
        self.assertEqual(summary["zombieWakesFailed"], 0)
        self.assertFalse(any(cmd[1:3] in (["orchestration", "send"], ["orchestration", "task-update"], ["orchestration", "reply"]) for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:3] == ["bot", "chats"] and cmd[cmd.index("--bot") + 1] == "sender-bot" for cmd, _, _ in self.calls))
        self.assertEqual(Path(self.state_file).read_bytes(), before_state)
        log = cc.format_log_entry(summary)
        self.assertIn("ZOMBIE [orphan_blocked_task_fenced:would-wake]", log)
        self.assertIn("wakes_sent=0", log)

    def test_live_orphan_single_wake_and_dedup_no_close(self):
        cid = "c-orphan-live"
        chats = [mk_chat(cid, "orca:background-tasks: orphan", 3 * HOUR)]
        snapshot = base_snapshot(openTasks=[
            {"id": "task-1", "run_id": "run-1", "c": cid, "h": "term-coord"},
            {"id": "task-2", "run_id": "run-2", "c": cid, "h": "term-coord"},
        ])
        summary = self.run_cleanup(
            chats, live=True, snapshot=snapshot,
            env_extra={"ORCA_AGENT_SESSION_ID": "worker-sid", "ORCA_TERMINAL_HANDLE": "term-worker"},
        )
        self.assertTrue(summary["ok"], summary["errors"])
        diag = self.diag_by_id(summary)[cid]
        self.assertEqual(diag["action"], "woken")
        self.assertEqual(diag["messageId"], "msg-wake-" + cid)
        self.assertEqual(diag["taskIds"], ["task-1", "task-2"])
        self.assertEqual(summary["zombieWakesSent"], 1)
        self.assertEqual(summary["zombieWakesFailed"], 0)
        send_calls = [(cmd, env) for cmd, _, env in self.calls if cmd[1:3] == ["orchestration", "send"]]
        self.assertEqual(len(send_calls), 1)
        send_cmd, send_env = send_calls[0]
        self.assertNotIn("--from", send_cmd)
        self.assertEqual(send_env.get("ORCA_AGENT_SESSION_ID"), "sender-home")
        self.assertNotIn("ORCA_TERMINAL_HANDLE", send_env)
        self.assertEqual(send_cmd[send_cmd.index("--to") + 1], "bot:测试员")
        self.assertEqual(send_cmd[send_cmd.index("--chat") + 1], cid)
        body = send_cmd[send_cmd.index("--body") + 1]
        self.assertIn("task-1", body)
        self.assertIn("task-2", body)
        self.assertNotIn("ORCA_TERMINAL_HANDLE", send_env)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "task-update"] for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))
        state = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        marker = state["orphan_task_wakes"][cid]
        self.assertEqual((marker["status"], marker["messageId"], marker["taskIds"]), ("sent", "msg-wake-" + cid, ["task-1", "task-2"]))

        self.calls.clear()
        summary2 = self.run_cleanup(
            chats, live=True, snapshot=snapshot,
            state_obj=state,
            env_extra={"ORCA_AGENT_SESSION_ID": "worker-sid", "ORCA_TERMINAL_HANDLE": "term-worker"},
        )
        self.assertTrue(summary2["ok"], summary2["errors"])
        diag2 = self.diag_by_id(summary2)[cid]
        self.assertEqual(diag2["action"], "already_woken")
        self.assertEqual(diag2["messageId"], "msg-wake-" + cid)
        self.assertEqual(summary2["zombieWakesSent"], 0)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))

    def test_live_orphan_send_failure_isolated_and_other_chat_still_closes(self):
        c_fail, c_ok, c_bg = "c-fail", "c-ok", "c-bg"
        chats = [
            mk_chat(c_fail, "orca:background-tasks: fail", 3 * HOUR),
            mk_chat(c_ok, "orca:background-tasks: ok", 3 * HOUR),
            mk_chat(c_bg, "orca:background-tasks: ordinary", 45 * MIN),
        ]
        snapshot = base_snapshot(openTasks=[
            {"id": "task-fail", "run_id": "run-f", "c": c_fail, "h": "term-coord"},
            {"id": "task-ok", "run_id": "run-o", "c": c_ok, "h": "term-coord"},
        ])
        summary = self.run_cleanup(
            chats, live=True, snapshot=snapshot,
            wake_responses={c_fail: (1, "", "send boom")},
        )
        self.assertFalse(summary["ok"])
        self.assertTrue(any("zombie_wake(测试员:c-fail" in e and "send boom" in e for e in summary["errors"]))
        diags = self.diag_by_id(summary)
        self.assertEqual(diags[c_fail]["action"], "wake_failed")
        self.assertEqual(diags[c_ok]["action"], "woken")
        self.assertEqual(summary["zombieWakesSent"], 1)
        self.assertEqual(summary["zombieWakesFailed"], 1)
        close_cmds = [cmd for cmd, _, _ in self.calls if cmd[1:4] == ["bot", "chats", "close"]]
        self.assertEqual(close_cmds, [["orca", "bot", "chats", "close", c_bg, "--bot", "测试员", "--json"]])
        self.assertFalse(any(cmd[1:3] == ["orchestration", "task-update"] for cmd, _, _ in self.calls))
        state = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        self.assertEqual(state["orphan_task_wakes"][c_fail]["status"], "failed")
        self.assertEqual(state["orphan_task_wakes"][c_ok]["status"], "sent")

        self.calls.clear()
        summary2 = self.run_cleanup(
            chats, live=True, snapshot=snapshot, state_obj=state,
            wake_responses={c_fail: (0, json.dumps({"ok": True, "result": {"messageId": "msg-wake-" + c_fail}}), "")},
        )
        diag2 = self.diag_by_id(summary2)
        self.assertEqual(diag2[c_fail]["action"], "wake_failed_previously")
        self.assertEqual(diag2[c_ok]["action"], "already_woken")
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))

    def test_live_outbound_and_replyable_tasks_never_woken_or_task_updated(self):
        c_out, c_in = "c-task-out", "c-task-in"
        snap_out = base_snapshot(
            openTasks=[{"id": "task-out", "run_id": "run-out", "c": c_out, "h": "term-coord"}],
            openReqs=[{
                "rf": "orca_session_id:" + c_out, "mf": "orca_session_id:" + c_out,
                "mt": "orca_session_id:sid-peer-open", "mid": "msg-out", "mread": 0, "tbi": "", "brec": "",
            }],
        )
        summary_out = self.run_cleanup(
            [mk_chat(c_out, "orca:background-tasks: out", 3 * HOUR)],
            live=True, snapshot=snap_out,
        )
        self.assertTrue(summary_out["ok"], summary_out["errors"])
        diag_out = self.diag_by_id(summary_out)[c_out]
        self.assertEqual((diag_out["category"], diag_out["action"]), ("outbound_waiting_open_recipient", "skip_retry"))
        self.assertEqual(diag_out["taskIds"], ["task-out"])
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))

        self.calls.clear()
        launch_dir = self.root / "caller-bot-task"
        launch_dir.mkdir()
        (launch_dir / "bot.json").write_text(json.dumps({"id": "bot-tester-id", "name": "测试员"}), encoding="utf-8")
        snap_in = base_snapshot(
            liveSessions={"sid-live": 1},
            launchDirs={"caller-sid": str(launch_dir)},
            activeBotIds={"bot-tester-id": "测试员"},
            openTasks=[{"id": "task-in", "run_id": "run-in", "c": c_in, "h": "term-coord"}],
            openReqs=[{
                "rf": "orca_session_id:sid-live", "mf": "orca_session_id:sid-live",
                "mt": "orca_session_id:" + c_in, "mid": "msg-in", "mread": 0,
                "tbi": "bot-tester-id", "brec": json.dumps({"toBotName": "测试员"}),
            }],
        )
        summary_in = self.run_cleanup(
            [mk_chat(c_in, "orca:background-tasks: in", 3 * HOUR)],
            live=True, snapshot=snap_in,
            env_extra={"ORCA_SESSION_ID": "caller-sid", "ORCA_TERMINAL_HANDLE": "term-coord"},
        )
        self.assertTrue(summary_in["ok"], summary_in["errors"])
        self.assertEqual(summary_in["zombieSettled"], 1)
        self.assertEqual(summary_in["zombieWakesSent"], 0)
        diag_in = self.diag_by_id(summary_in)[c_in]
        self.assertEqual((diag_in["category"], diag_in["action"]), ("open_bot_request_replyable", "settled_tasks_remain"))
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:3] == ["orchestration", "task-update"] for cmd, _, _ in self.calls))
        reply_cmds = [cmd for cmd, _, _ in self.calls if cmd[1:3] == ["orchestration", "reply"]]
        self.assertEqual(len(reply_cmds), 1)
        self.assertIn("msg-in", reply_cmds[0])

    def test_live_replyable_grace_identity_and_cross_bot(self):
        c_young, c_exact, c_cross = "c-young", "c-exact", "c-cross"
        chats = [
            mk_chat(c_young, "orca:background-tasks: young", 114 * MIN),
            mk_chat(c_exact, "orca:background-tasks: exact", 2 * HOUR),
            mk_chat(c_cross, "orca:background-tasks: cross", 3 * HOUR),
        ]
        launch_dir = self.root / "caller-bot"
        launch_dir.mkdir()
        (launch_dir / "bot.json").write_text(json.dumps({"id": "bot-tester-id", "name": "测试员"}), encoding="utf-8")
        snapshot = base_snapshot(
            liveSessions={"sid-live": 1},
            launchDirs={"caller-sid": str(launch_dir)},
            activeBotIds={"bot-tester-id": "测试员", "bot-other-id": "other"},
            openReqs=[
                {"mf": "orca_session_id:sid-live", "mt": "orca_session_id:" + c_young,
                 "mid": "msg-young", "mread": 0, "tbi": "bot-tester-id", "brec": json.dumps({"toBotName": "测试员"})},
                {"mf": "orca_session_id:sid-live", "mt": "orca_session_id:" + c_exact,
                 "mid": "msg-exact", "mread": 0, "tbi": "bot-tester-id", "brec": json.dumps({"toBotName": "测试员"})},
                {"mf": "orca_session_id:sid-live", "mt": "orca_session_id:" + c_cross,
                 "mid": "msg-cross", "mread": 0, "tbi": "bot-other-id", "brec": json.dumps({"toBotName": "other"})},
            ],
        )
        summary = self.run_cleanup(
            chats, live=True, snapshot=snapshot,
            env_extra={"ORCA_AGENT_SESSION_ID": "caller-sid"},
        )
        self.assertTrue(summary["ok"], summary["errors"])
        self.assertEqual(summary["zombieSettled"], 1)
        diags = self.diag_by_id(summary)
        self.assertEqual(diags[c_young]["action"], "wait_2h")
        self.assertEqual(diags[c_exact]["action"], "settled_and_close")
        self.assertEqual(diags[c_cross]["action"], "needs_owner_bot_reply")
        self.assertEqual(diags[c_cross]["ownerBots"], ["other"])
        reply_cmds = [cmd for cmd, _, _ in self.calls if cmd[1:3] == ["orchestration", "reply"]]
        self.assertEqual(
            reply_cmds,
            [["orca", "orchestration", "reply", "--id", "msg-exact", "--body", cc.ZOMBIE_SETTLE_BODY, "--json"]],
        )
        self.assertFalse(any("--from" in cmd for cmd in reply_cmds))
        close_cmds = [cmd for cmd, _, _ in self.calls if cmd[1:4] == ["bot", "chats", "close"]]
        self.assertEqual(close_cmds, [["orca", "bot", "chats", "close", c_exact, "--bot", "测试员", "--json"]])

    def test_live_replyable_without_caller_identity_diagnoses_honestly(self):
        cid = "c-owner-reply"
        chats = [mk_chat(cid, "orca:background-tasks: owner", 3 * HOUR)]
        snapshot = base_snapshot(
            liveSessions={"sid-live": 1},
            activeBotIds={"bot-tester-id": "测试员"},
            openReqs=[{
                "mf": "orca_session_id:sid-live", "mt": "orca_session_id:" + cid,
                "mid": "msg-owner", "mread": 0, "tbi": "bot-tester-id",
                "brec": json.dumps({"toBotName": "测试员"}),
            }],
        )
        summary = self.run_cleanup(chats, live=True, snapshot=snapshot)
        self.assertTrue(summary["ok"], summary["errors"])
        diags = self.diag_by_id(summary)
        self.assertEqual(diags[cid]["action"], "needs_owner_bot_reply")
        self.assertEqual(summary["zombieSettled"], 0)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "reply"] for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))


    def test_external_process_and_network_fail_fast_if_touched(self):
        with self.assertRaises(AssertionError):
            subprocess.run(["true"])
        with self.assertRaises(AssertionError):
            subprocess.Popen(["true"])
        with self.assertRaises(AssertionError):
            socket.create_connection(("127.0.0.1", 1), timeout=0.1)
        sock = socket.socket()
        try:
            with self.assertRaises(AssertionError):
                sock.connect(("127.0.0.1", 1))
        finally:
            sock.close()

    def test_live_jingzhou_bridge_chat_6h_protection_and_reclaim(self):
        bridge_body = {
            "from": {"kind": "agent", "senders": [{"name": "fei" + "shu-bridge"}]},
            "blocks": [{"text": "CoWork message"}],
        }
        human_body = {"typedBy": {"by": "device"}, "blocks": [{"text": "human message"}]}
        title = "fei" + "shu-bridge: project-a team group"
        chats = [
            mk_chat("c-jz-fresh", title, 5 * HOUR),
            mk_chat("c-jz-old", title, 6 * HOUR),
            mk_chat("c-jz-noev", title, 6 * HOUR),
            mk_chat("c-jz-human-nonbridge", "普通项目群", 6 * HOUR),
        ]
        summary = self.run_cleanup(
            chats,
            live=True,
            bots=["惊舟"],
            journal_rows=[
                ("c-jz-fresh", bridge_body),
                ("c-jz-old", bridge_body),
                ("c-jz-human-nonbridge", human_body),
            ],
        )
        self.assertTrue(summary["ok"], summary["errors"])
        plan = summary["bots"]["惊舟"]
        buckets = {}
        for bucket in ("protected", "kept", "candidates"):
            for entry in plan[bucket]:
                buckets[entry["id"]] = (bucket, entry.get("rule") or entry.get("reason"))
        self.assertEqual(buckets["c-jz-fresh"], ("protected", "owner_participated_under_6h"))
        self.assertEqual(buckets["c-jz-old"], ("candidates", "rule3_owner_chat_idle_6h"))
        self.assertEqual(buckets["c-jz-noev"], ("kept", "under_24h"))
        self.assertEqual(buckets["c-jz-human-nonbridge"], ("kept", "under_24h"))
        close_calls = [
            cmd for cmd, _, _ in self.calls
            if len(cmd) >= 4 and cmd[1:4] == ["bot", "chats", "close"]
        ]
        self.assertEqual(len(close_calls), 1)
        self.assertEqual(close_calls[0][4:close_calls[0].index("--bot")], ["c-jz-old"])
        self.assertEqual(close_calls[0][close_calls[0].index("--bot") + 1], "惊舟")

    def test_live_owner_bot_bridge_existing_behavior_unchanged(self):
        bridge_body = {
            "from": {"kind": "agent", "senders": [{"name": "fei" + "shu-bridge"}]},
            "blocks": [{"text": "CoWork message"}],
        }
        human_body = {"typedBy": {"by": "device"}, "blocks": [{"text": "human message"}]}
        title = "fei" + "shu-bridge: project-a team group"
        chats = [
            mk_chat("c-u-bridge-human", title, 3 * HOUR),
            mk_chat("c-u-bridge-old", title, 6 * HOUR),
            mk_chat("c-u-bridge-noev", title, 3 * HOUR),
            mk_chat("c-u-bridge-prose", title, 3 * HOUR, lastAsked="帮我看下"),
            mk_chat("c-u-nonbridge-human", "weekly report", 3 * HOUR),
            mk_chat("c-u-nonbridge-noev", "weekly report", 3 * HOUR),
        ]
        summary = self.run_cleanup(
            chats,
            live=True,
            bots=["utility"],
            journal_rows=[
                ("c-u-bridge-human", bridge_body),
                ("c-u-bridge-old", bridge_body),
                ("c-u-nonbridge-human", human_body),
            ],
        )
        self.assertTrue(summary["ok"], summary["errors"])
        plan = summary["bots"]["utility"]
        buckets = {}
        for bucket in ("protected", "kept", "candidates"):
            for entry in plan[bucket]:
                buckets[entry["id"]] = (bucket, entry.get("rule") or entry.get("reason"))
        self.assertEqual(buckets["c-u-bridge-human"], ("protected", "owner_participated_under_6h"))
        self.assertEqual(buckets["c-u-bridge-old"], ("candidates", "rule3_owner_chat_idle_6h"))
        self.assertEqual(buckets["c-u-bridge-noev"], ("kept", "under_24h"))
        self.assertEqual(buckets["c-u-bridge-prose"], ("protected", "owner_participated_under_6h"))
        self.assertEqual(buckets["c-u-nonbridge-human"], ("protected", "owner_participated_under_6h"))
        self.assertEqual(buckets["c-u-nonbridge-noev"], ("kept", "under_24h"))
        close_calls = [
            cmd for cmd, _, _ in self.calls
            if len(cmd) >= 4 and cmd[1:4] == ["bot", "chats", "close"]
        ]
        self.assertEqual(len(close_calls), 1)
        self.assertEqual(close_calls[0][4:close_calls[0].index("--bot")], ["c-u-bridge-old"])

class TimeScaleAndIsolationTests(unittest.TestCase):
    def test_active_and_idle_boundaries_default_and_scaled(self):
        bg = "orca:background-tasks: [scope:small] 边界"
        plan = classify([mk_chat("c1", bg, 5 * MIN - 1)], bot="测试员")
        self.assertEqual(find_entry(plan, "c1")[0], "protected")
        self.assertIn("active_under_5m", find_entry(plan, "c1")[1]["reason"])
        plan = classify([mk_chat("c2", bg, 5 * MIN)], bot="测试员")
        self.assertEqual(find_entry(plan, "c2")[0], "kept")
        plan = classify([mk_chat("c3", bg, 30 * MIN)], bot="测试员")
        self.assertEqual(find_entry(plan, "c3")[0], "candidates")
        ts = 1.0 / 360.0
        plan = classify([mk_chat("c4", bg, 832)], bot="测试员", time_scale=ts)
        self.assertEqual(find_entry(plan, "c4")[0], "protected")
        self.assertIn("active_under_5m", find_entry(plan, "c4")[1]["reason"])
        plan = classify([mk_chat("c5", bg, 834)], bot="测试员", time_scale=ts)
        self.assertEqual(find_entry(plan, "c5")[0], "kept")
        self.assertIn("notify_under_30m", find_entry(plan, "c5")[1]["reason"])
        plan = classify([mk_chat("c6", bg, 5001)], bot="测试员", time_scale=ts)
        self.assertEqual(find_entry(plan, "c6")[0], "candidates")
        self.assertEqual(find_entry(plan, "c6")[1]["rule"], "rule2_bot_notify_or_cron_30m")
        plan = classify([mk_chat("c7", "", 19999)], bot="测试员", time_scale=ts)
        self.assertEqual(find_entry(plan, "c7")[0], "kept")
        plan = classify([mk_chat("c8", "", 20001)], bot="测试员", time_scale=ts)
        self.assertEqual(find_entry(plan, "c8")[0], "candidates")
        self.assertEqual(find_entry(plan, "c8")[1]["rule"], "rule2_untitled_idle_2h")

    def test_only_chats_isolation_without_only_phase_and_state_preserve(self):
        h = ExecuteCleanupHarness()
        h.setUp()
        try:
            bg = "orca:background-tasks: [scope:small] isolation"
            chats = [mk_chat("c-in", bg, 40 * MIN), mk_chat("c-out", bg, 40 * MIN)]
            state_obj = {
                "version": 1, "refused_chats": {}, "owner_participated_chats": {},
                "orphan_task_wakes": {"c-out": {"bot": "测试员", "taskIds": ["t"], "status": "sent", "messageId": "m"}},
            }
            summary = h.run_cleanup(
                chats, bots=["测试员"], only_chats=["c-in"], only_phase=None,
                time_scale=1.0 / 360.0, state_obj=state_obj, live=True,
            )
            self.assertTrue(summary["ok"], summary["errors"])
            plan = summary["bots"]["测试员"]
            ids = [e["id"] for b in ("protected", "kept", "candidates") for e in plan[b]]
            self.assertEqual(ids, ["c-in"])
            self.assertNotIn("workerReap", summary)
            self.assertNotIn("chatScratch", summary)
            saved = json.loads(Path(h.state_file).read_text(encoding="utf-8"))
            self.assertIn("c-out", saved["orphan_task_wakes"])
        finally:
            h.doCleanups()

    def test_main_rejects_bad_time_scale_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock_file = root / "lock"
            state_file = root / "state.json"
            log_file = root / "cleanup.log"
            bad_argvs = [
                ["cron_cleanup_chats.py", "--dry-run", "--bots", "测试员", "--time-scale", "0.5", "--lock-file", str(lock_file), "--state-file", str(state_file), "--log-file", str(log_file)],
                ["cron_cleanup_chats.py", "--dry-run", "--bots", "utility", "--only-chats", "c1", "--time-scale", "0.5", "--lock-file", str(lock_file), "--state-file", str(state_file), "--log-file", str(log_file)],
                ["cron_cleanup_chats.py", "--dry-run", "--bots", "测试员", "--only-chats", " ", "--time-scale", "0.5", "--lock-file", str(lock_file), "--state-file", str(state_file), "--log-file", str(log_file)],
            ]
            for argv in bad_argvs:
                with self.subTest(argv=argv):
                    with mock.patch.object(sys, "argv", argv):
                        with self.assertRaises(SystemExit) as cm:
                            cc.main()
                    self.assertNotEqual(cm.exception.code, 0)
                    self.assertFalse(lock_file.exists())
                    self.assertFalse(state_file.exists())
                    self.assertFalse(log_file.exists())


if __name__ == "__main__":
    unittest.main()
