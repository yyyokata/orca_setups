#!/usr/bin/env python3
"""Table-driven unit tests for ops-scripts/cron_cleanup_chats.py (stdlib only)."""

from __future__ import annotations

import importlib.util
import inspect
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
             self_session_id="", bot="utility", time_scale=1.0, blocked=None, gate_ok=True):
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
        long_wait_archive_blocked_ids=blocked,
        long_wait_archive_gate_ok=gate_ok,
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


def mk_req(mf, mt, mid, tbi="bot-util", name="测试员", mread=1):
    return {"mf": mf, "mt": mt, "mid": mid, "mread": mread, "tbi": tbi, "brec": json.dumps({"toBotName": name})}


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
            # relax the non-OWNER_BOTS early return to the 1h Owner rule.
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
        self.assertEqual(cc.MAIL_SETTLE_GRACE_H, 2.0)
        self.assertEqual(cc.MAIL_FENCED_CLOSED_NOTE, "目标已关受 Orca `consumer_fenced` 锁定，需 UI 手动关闭")
        self.assertIn("源发送方会话已关闭", cc.INBOUND_FENCED_CLOSED_NOTE)
        self.assertIn("session_caller_not_live", cc.INBOUND_FENCED_CLOSED_NOTE)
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

    def test_untitled_2h_boundary_and_owner_1h(self):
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

        # Owner participation keeps the 1h rule instead of the 2h untitled rule.
        for age, bucket, expected in [
            (30 * MIN, "protected", "owner_participated_under_1h"),
            (1 * HOUR, "candidates", "rule3_owner_chat_idle_1h"),
        ]:
            with self.subTest(owner_person_age=age):
                plan = classify([mk_chat("c-owner", "(untitled)", age)], person={"c-owner"})
                got_bucket, entry = find_entry(plan, "c-owner")
                self.assertEqual(got_bucket, bucket)
                self.assertEqual(entry.get("rule") or entry.get("reason"), expected)

        # Prose lastAsked still counts as owner evidence on untitled chats.
        plan = classify([mk_chat("c-prose", "(untitled)", 30 * MIN, lastAsked="帮我看看这个")])
        bucket, entry = find_entry(plan, "c-prose")
        self.assertEqual((bucket, entry["reason"]), ("protected", "owner_participated_under_1h"))

    def test_existing_protections_unchanged(self):
        item = {"number": 42, "title": "开放条目", "status": "open", "chat": {"id": "c-item", "kind": "sub"}}
        cases = [
            ("c-home", mk_chat("c-home", "orca:background-tasks: x", 3 * HOUR, home=True), {}, {}, {}, {}, {}, "", "home"),
            ("c-self", mk_chat("c-self", "orca:background-tasks: x", 3 * HOUR, self=True), {}, {}, {}, {}, {}, "", "self"),
            ("c-work", mk_chat("c-work", "orca:background-tasks: x", 3 * HOUR), {}, {"c-work"}, {}, {}, {}, "", "working"),
            ("c-active", mk_chat("c-active", "orca:background-tasks: x", 4 * MIN), {}, {}, {}, {}, {}, "", "active_under_5m"),
            ("c-auto", mk_chat("c-auto", "orca:background-tasks: x", 3 * HOUR), {}, {}, {}, {"c-auto"}, {}, "", "automation_target"),
            ("c-item", mk_chat("c-item", "orca:background-tasks: x", 3 * HOUR), {}, {}, {}, {}, {}, "", "open_item_direct_chat"),
            ("c-owner", mk_chat("c-owner", "帮我看下", 30 * MIN), {"c-owner"}, {}, {}, {}, {}, "", "owner_participated_under_1h"),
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

    def test_jingzhou_bridge_chat_owner_1h_protection_and_reclaim(self):
        title = "fei" + "shu-bridge: project-a team group"
        cases = [
            ("c-jz-fresh", title, 59 * MIN, {"c-jz-fresh"}, "protected", "owner_participated_under_1h"),
            ("c-jz-just-under", title, 1 * HOUR - 1, {"c-jz-just-under"}, "protected", "owner_participated_under_1h"),
            ("c-jz-at-1h", title, 1 * HOUR, {"c-jz-at-1h"}, "candidates", "rule3_owner_chat_idle_1h"),
            ("c-jz-over-1h", title, 7 * HOUR, {"c-jz-over-1h"}, "candidates", "rule3_owner_chat_idle_1h"),
            ("c-jz-upper", "FEI" + "SHU-BRIDGE: CoWork", 1 * HOUR, {"c-jz-upper"}, "candidates", "rule3_owner_chat_idle_1h"),
            ("c-jz-no-human", title, 1 * HOUR, set(), "kept", "under_24h"),
            ("c-jz-nonbridge", "普通项目群", 1 * HOUR, {"c-jz-nonbridge"}, "kept", "under_24h"),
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
            ("utility", "c-u-fresh", title, 30 * MIN, {"c-u-fresh"}, {}, "protected", "owner_participated_under_1h"),
            ("utility", "c-u-old", title, 1 * HOUR, {"c-u-old"}, {}, "candidates", "rule3_owner_chat_idle_1h"),
            ("utility", "c-u-no-human", title, 3 * HOUR, set(), {}, "kept", "under_24h"),
            ("utility", "c-u-prose", title, 30 * MIN, set(), {"lastAsked": "帮我看下"}, "protected", "owner_participated_under_1h"),
            ("planner", "c-p-human", title, 30 * MIN, {"c-p-human"}, {}, "protected", "owner_participated_under_1h"),
            ("planner", "c-p-old", title, 1 * HOUR, {"c-p-old"}, {}, "candidates", "rule3_owner_chat_idle_1h"),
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
        base = {"activeBotIds": {"bot-a": "utility", "bot-plan": "planner", "bot-other": "other"}, "pausedBotIds": []}
        task = {"id": "task-1", "run_id": "run-1", "c": "c-1", "h": "term-coord"}
        inbound_req = {"mf": "orca_session_id:sid-from", "mt": "orca_session_id:c-1", "mid": "msg-in", "mread": 1, "tbi": "bot-a", "brec": json.dumps({"toBotName": "utility"})}
        outbound_req = {"mf": "orca_session_id:c-1", "mt": "orca_session_id:sid-other", "mid": "msg-out", "mread": 0, "tbi": "bot-other", "brec": json.dumps({"toBotName": "other"})}
        fenced_req = {"mf": "orca_session_id:c-1", "mt": "orca_session_id:sid-closed", "mid": "msg-fenced", "mread": 0, "tbi": "bot-plan", "brec": json.dumps({"toBotName": "planner"})}
        cases = [
            ("active_worker", {"openTasks": [task], "activeDc": [{"c": "c-1", "n": 1}]}, "active_worker"),
            ("virtual", {"openReqs": [{"mf": "orca_session_id:sid-missing", "mt": "orca_session_id:c-1", "mid": "msg-v", "mread": 1, "tbi": ""}]}, "virtual_handle_terminal_not_found"),
            ("orphan", {"openTasks": [task]}, "orphan_blocked_task_fenced"),
            ("inbound_mread1", {"liveSessions": {"sid-from": 1}, "globalOpenSessions": {"sid-from": 1}, "sessions": {"SID-FROM": {"conv": "源标题"}}, "openReqs": [inbound_req]}, "inbound_open_request_unreplied"),
            ("outbound", {"openReqs": [outbound_req]}, "outbound_waiting_open_recipient"),
            ("fenced_closed", {"liveSessions": {"sid-closed": 1}, "globalOpenSessions": {}, "openReqs": [fenced_req]}, "outbound_closed_recipient_fenced"),
            ("task_outbound", {"openTasks": [task], "openReqs": [outbound_req]}, "outbound_waiting_open_recipient"),
            ("task_inbound", {"openTasks": [task], "liveSessions": {"sid-from": 1}, "globalOpenSessions": {"sid-from": 1}, "openReqs": [inbound_req]}, "inbound_open_request_unreplied"),
            ("decomm", {"openReqs": [{"mf": "orca_session_id:sid-from", "mt": "orca_session_id:c-1", "mid": "msg-d", "mread": 0, "tbi": "bot-gone"}]}, "decommissioned_bot_recipient"),
            ("clear", {}, "clear"),
        ]
        for name, extra, expected in cases:
            with self.subTest(name=name):
                snap = base_snapshot(**dict(base, **extra))
                self.assertEqual(cc.classify_zombie_blocker("c-1", snap)["category"], expected)
        snap_in = base_snapshot(**dict(base, liveSessions={"sid-from": 1}, globalOpenSessions={"sid-from": 1}, sessions={"SID-FROM": {"conv": "源标题"}}, openReqs=[inbound_req]))
        blk_in = cc.classify_zombie_blocker("c-1", snap_in)
        self.assertEqual(blk_in["inboundOpenReqs"][0]["fromTitle"], "源标题")
        self.assertEqual(blk_in["inboundOpenReqs"][0]["toBotId"], "bot-a")
        blk_out = cc.classify_zombie_blocker("c-1", base_snapshot(**dict(base, openReqs=[outbound_req])))
        self.assertEqual({k: blk_out["outboundOpenReqs"][0][k] for k in ("messageId", "toSessionId", "toBotId", "toBotName")},
                         {"messageId": "msg-out", "toSessionId": "sid-other", "toBotId": "bot-other", "toBotName": "other"})
        blk_f = cc.classify_zombie_blocker("c-1", base_snapshot(**dict(base, liveSessions={"sid-closed": 1}, globalOpenSessions={}, openReqs=[fenced_req])))
        self.assertEqual(blk_f["fencedClosedReqs"][0]["messageId"], "msg-fenced")

    def test_inbound_closed_sender_fence_table(self):
        closed_sid, live_sid = "sid-closed", "sid-live"
        closed_req = mk_req("orca_session_id:" + closed_sid, "orca_session_id:c-1", "msg-closed")
        live_req = mk_req("orca_session_id:" + live_sid, "orca_session_id:c-1", "msg-live")
        out_req = mk_req("orca_session_id:c-1", "orca_session_id:sid-out", "msg-out", tbi="bot-other", name="other", mread=0)
        out_fenced_req = mk_req("orca_session_id:c-1", "orca_session_id:" + closed_sid, "msg-out-fenced", tbi="bot-other", name="other", mread=0)
        run_closed = mk_req("run:run-detached", "orca_session_id:c-1", "msg-run-detached")
        run_coord_closed = mk_req("run:run-closed", "orca_session_id:c-1", "msg-run-closed")
        run_coord_live = mk_req("run:run-live", "orca_session_id:c-1", "msg-run-live")
        run_unknown = mk_req("run:run-unknown", "orca_session_id:c-1", "msg-run-unknown")
        unknown_req = mk_req("orca_session_id:sid-unknown", "orca_session_id:c-1", "msg-unknown")
        base = {
            "activeBotIds": {"bot-util": "测试员", "bot-other": "other"},
            "pausedBotIds": [],
            "liveSessions": {closed_sid: 1, live_sid: 1},
            "globalOpenSessions": {live_sid: 1},
            "sessions": {closed_sid: {"conv": "已关源会话"}, live_sid: {"conv": "活源会话"}},
            "runToCoord": {"run-closed": closed_sid, "run-live": live_sid},
            "detachedRuns": {"run-detached": 1},
        }

        def snap_for(extra):
            data = dict(base)
            data.update(extra)
            drop = data.pop("_drop", ())
            snap = base_snapshot(**data)
            for key in drop:
                snap.pop(key, None)
            return snap

        cases = [
            ("closed_sender", {"openReqs": [closed_req]}, "inbound_closed_sender_fenced", ["msg-closed"], [], []),
            ("live_global_open", {"openReqs": [live_req]}, "inbound_open_request_unreplied", [], ["msg-live"], []),
            ("live_global_open_only", {"liveSessions": {}, "openReqs": [live_req]}, "inbound_open_request_unreplied", [], ["msg-live"], []),
            ("closed_plus_live", {"openReqs": [closed_req, live_req]}, "inbound_open_request_unreplied", ["msg-closed"], ["msg-live"], []),
            ("closed_plus_outbound_open", {"openReqs": [closed_req, out_req]}, "outbound_waiting_open_recipient", ["msg-closed"], [], []),
            ("closed_plus_outbound_fenced", {"openReqs": [closed_req, out_fenced_req]}, "outbound_closed_recipient_fenced", ["msg-closed"], [], []),
            ("closed_plus_virtual", {"openReqs": [closed_req, unknown_req]}, "virtual_handle_terminal_not_found", ["msg-closed"], [], ["msg-unknown"]),
            ("global_open_missing", {"_drop": ["globalOpenSessions"], "openReqs": [closed_req]}, "inbound_open_request_unreplied", [], ["msg-closed"], []),
            ("global_open_none", {"globalOpenSessions": None, "openReqs": [closed_req]}, "inbound_open_request_unreplied", [], ["msg-closed"], []),
            ("global_open_abnormal", {"globalOpenSessions": [live_sid], "openReqs": [closed_req]}, "inbound_open_request_unreplied", [], ["msg-closed"], []),
            ("unknown_sender", {"openReqs": [unknown_req]}, "virtual_handle_terminal_not_found", [], [], ["msg-unknown"]),
            ("detached_run_closed", {"openReqs": [run_closed]}, "inbound_closed_sender_fenced", ["msg-run-detached"], [], []),
            ("detached_run_global_open_missing", {"_drop": ["globalOpenSessions"], "openReqs": [run_closed]}, "inbound_open_request_unreplied", [], ["msg-run-detached"], []),
            ("run_coord_closed", {"openReqs": [run_coord_closed]}, "inbound_closed_sender_fenced", ["msg-run-closed"], [], []),
            ("run_coord_live", {"openReqs": [run_coord_live]}, "inbound_open_request_unreplied", [], ["msg-run-live"], []),
            ("run_unknown", {"openReqs": [run_unknown]}, "virtual_handle_terminal_not_found", [], [], ["msg-run-unknown"]),
        ]
        for name, extra, expected_cat, closed_mids, open_mids, virtual_mids in cases:
            with self.subTest(name=name):
                blk = cc.classify_zombie_blocker("c-1", snap_for(extra))
                self.assertEqual(blk["category"], expected_cat)
                self.assertEqual([r["messageId"] for r in blk["inboundClosedSenderReqs"]], closed_mids)
                self.assertEqual([r["messageId"] for r in blk["inboundOpenReqs"]], open_mids)
                self.assertEqual(blk["replyableMsgIds"], open_mids)
                self.assertEqual([r["messageId"] for r in blk["virtualReqs"]], virtual_mids)
        blk_closed = cc.classify_zombie_blocker("c-1", snap_for({"openReqs": [closed_req]}))
        self.assertEqual(blk_closed["inboundClosedSenderReqs"][0]["fromTitle"], "已关源会话")
        self.assertEqual(blk_closed["replyableOwners"], [])
        self.assertEqual(blk_closed["fencedClosedReqs"], [])

    def test_plan_a_long_wait_classification_boundaries(self):
        def it(num, status, cid="c-item", title=None):
            return {"number": num, "title": title or f"长等事项 {num}", "status": status, "chat": {"id": cid, "kind": "sub"}}
        wait_item = it(1, "waiting")
        long_title = "这是一个很长的项目对话标题用于引用"
        cases = [
            ("waiting_1h", [mk_chat("c-item", "项目对话", HOUR)], [wait_item], {}, "candidates", "rule4_long_wait_archive_1h"),
            ("planned_3h", [mk_chat("c-item", "项目对话", 3 * HOUR)], [it(1, "planned")], {}, "candidates", "rule4_long_wait_archive_1h"),
            ("waiting_59m", [mk_chat("c-item", "项目对话", HOUR - 1)], [wait_item], {}, "protected", "open_item_direct_chat"),
            ("mixed_working", [mk_chat("c-item", "项目对话", 3 * HOUR)], [wait_item, it(2, "working")], {}, "protected", "open_item_direct_chat"),
            ("needs_you", [mk_chat("c-item", "项目对话", 3 * HOUR)], [it(1, "needs_you")], {}, "protected", "open_item_direct_chat"),
            ("in_progress", [mk_chat("c-item", "项目对话", 3 * HOUR)], [it(1, "in_progress")], {}, "protected", "open_item_direct_chat"),
            ("blocked_worker", [mk_chat("c-item", "项目对话", 3 * HOUR)], [wait_item], {"blocked": {"c-item"}}, "protected", "open_item_direct_chat"),
            ("gate_failed", [mk_chat("c-item", "项目对话", 3 * HOUR)], [wait_item], {"gate_ok": False}, "protected", "open_item_direct_chat"),
            ("archive_whitelist", [mk_chat("c-item", "[长等单归档] 静默长等单归档", 3 * HOUR)], [wait_item], {}, "protected", "long_wait_archive_whitelist"),
            ("other_item_title_ref", [mk_chat("c-item", long_title, 3 * HOUR)], [wait_item, it(2, "waiting", cid="c-other", title=long_title)], {}, "protected", "open_item_title:#2"),
            ("stale_mr_ref", [mk_chat("c-item", "MR !123 项目对话", 25 * HOUR)], [wait_item, it(2, "waiting", cid="c-other", title="修复 MR !123")], {}, "protected", "open_item_direct_chat"),
        ]
        for name, chats, items, kw, bucket, expected in cases:
            with self.subTest(name=name):
                plan = classify(chats, items=items, **kw)
                got_bucket, entry = find_entry(plan, "c-item")
                self.assertEqual(got_bucket, bucket, entry)
                self.assertIn(expected, entry.get("rule") or entry.get("reason"))
        bc_chats = [mk_chat("c-bc-latest", "10:00 全队事务播报", 10 * MIN), mk_chat("c-item", "11:00 全队事务播报", 3 * HOUR, unread=True)]
        bucket, entry = find_entry(classify(bc_chats, items=[wait_item]), "c-item")
        self.assertEqual(bucket, "protected")
        self.assertIn("broadcast_unread", entry["reason"])

    def test_zombie_brec_conversation_target_and_to_bot_name(self):
        req = {"mf": "orca_session_id:sid-from", "mt": "", "mid": "msg-conv", "mread": 1, "tbi": "bot-util",
               "brec": json.dumps({"toBotName": "测试员", "conversation": "c-conv"})}
        snap = base_snapshot(activeBotIds={"bot-util": "测试员"}, liveSessions={"sid-from": 1}, globalOpenSessions={"sid-from": 1}, openReqs=[req])
        blk = cc.classify_zombie_blocker("c-conv", snap)
        self.assertEqual(blk["category"], "inbound_open_request_unreplied")
        self.assertEqual(blk["inboundOpenReqs"][0]["toBotName"], "测试员")
        self.assertEqual(cc.classify_zombie_blocker("c-other", snap)["category"], "clear")
        req2 = dict(req, mf="", rf="orca_session_id:sid-from", mid="msg-conv2", brec=json.dumps({"conversation": "orca_session_id:c-conv2"}))
        snap2 = base_snapshot(liveSessions={"sid-from": 1}, globalOpenSessions={"sid-from": 1}, openReqs=[req2])
        blk2 = cc.classify_zombie_blocker("c-conv2", snap2); self.assertEqual((blk2["category"], blk2["inboundOpenReqs"][0]["fromSessionId"]), ("inbound_open_request_unreplied", "sid-from"))

    def test_iter_session_ids_and_mail_gate_signature(self):
        auto = {"enabled": True, "bot": {"chat": {"sessionId": "s-chat"}}, "nested": [{"sessionId": " s-list "}, {"x": 1}]}
        self.assertEqual(cc._iter_session_ids(auto), {"s-chat", "s-list"})
        self.assertEqual(cc._iter_session_ids({"sessionId": ""}), set())
        params = list(inspect.signature(cc._mail_wake_target_gate).parameters)
        for removed in ("person_ids", "automation_ids", "human_ids", "owner_entries"):
            self.assertNotIn(removed, params)
        self.assertIn("time_scale", params)

    def test_relay_eval_archive_gate_and_clear_control(self):
        with tempfile.TemporaryDirectory() as td:
            db = str(Path(td) / "journal.db")
            make_journal_db(db, [])
            old, new = "c-old", "c-new"
            snap = base_snapshot(globalOpenSessions={old: 1, new: 1}, activeBotIds={"bot-util": "测试员"})
            cand = {"bot": "测试员", "old_sid": old, "new_sid": new, "message_id": "m-relay", "created_at": NOW - 10 * MIN, "gate_passed": False}
            kw = dict(snapshot=snap, working_ids=set(), needs_human_ids=set(), targeted_auto_chat_ids=set(), now_ms=NOW, session_db_path=db)
            def chats(old_title):
                return {"测试员": [mk_chat(old, old_title, 6 * MIN), mk_chat(new, "新项目对话", 2 * MIN)]}
            held = cc._relay_eval([dict(cand)], chats_by_bot=chats("[长等单归档] 静默长等单归档"), **kw)
            self.assertEqual((held[0]["status"], held[0]["reason"], held[0]["gate_passed"]), ("held", "old_is_archive_chat", False))
            passed = cc._relay_eval([dict(cand)], chats_by_bot=chats("普通项目对话"), **kw)
            self.assertEqual((passed[0]["status"], passed[0]["reason"], passed[0]["gate_passed"]), ("close_pending", "", True))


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
    def test_mail_wake_body_and_reused_sender_contract(self):
        body = cc._mail_wake_body([
            {"messageId": "m1", "sourceSessionId": "sid-src", "sourceTitle": "源标题"},
            {"messageId": "m2", "sourceSessionId": "sid-2"},
        ])
        self.assertIn("- 阻塞 messageId=m1 (源会话 sid-src; 标题 源标题)", body)
        self.assertIn("messageId=m2", body)
        self.assertIn("orca orchestration reply --id <msg_id> --body '任务已完结，补回执销账' --json", body)
        self.assertIn("orca orchestration reply --id <本条消息ID> --body '已处理' --json", body)
        calls = []

        def runner(cmd, timeout=30, env=None):
            calls.append((cmd, env))
            if cmd[1:3] == ["bot", "chats"]:
                return ok_payload({"chats": [{"id": "sender-home", "home": True, "closed": False}]})
            return ok_payload({"messageId": "msg-mail-wake"})

        ok, info = cc.send_orphan_self_clean_wake(
            "orca", "Planner", "target-chat", [], [],
            subject="[自动清理] 未销账 mail 待收件方自清", body=body,
            env={"HOME": "/tmp/fake", "PATH": "/usr/bin:/bin"}, cmd_runner=runner,
        )
        self.assertTrue(ok, info)
        send_cmd, send_env = calls[-1]
        self.assertEqual(send_cmd[send_cmd.index("--to") + 1], "bot:Planner")
        self.assertEqual(send_cmd[send_cmd.index("--chat") + 1], "target-chat")
        self.assertEqual(send_cmd[send_cmd.index("--subject") + 1], "[自动清理] 未销账 mail 待收件方自清")
        self.assertEqual(send_cmd[send_cmd.index("--body") + 1], body)
        self.assertNotIn("--from", send_cmd)
        self.assertEqual(send_env["ORCA_AGENT_SESSION_ID"], "sender-home")

    def test_mail_target_gate_table(self):
        chats_map = {
            "Planner": [
                mk_chat("t-ok", "普通", 3 * HOUR),
                mk_chat("t-fresh", "普通", 1 * HOUR),
                mk_chat("t-scaled-pass", "普通", 13 * MIN),
                mk_chat("t-scaled-wait", "普通", 11 * MIN),
                mk_chat("t-closed", "普通", 3 * HOUR, closed=True),
                mk_chat("t-home", "普通", 3 * HOUR, home=True),
                mk_chat("t-owner", "普通", 3 * HOUR),
            ],
            "sender-bot": [mk_chat("sender-home", "普通", 3 * HOUR, home=True)],
            "other": [mk_chat("t-other", "普通", 3 * HOUR)],
        }

        def gate(**kw):
            snap = kw.pop("snapshot") if "snapshot" in kw else base_snapshot(
                activeBotIds=kw.pop("active", {"bot-plan": "Planner", "bot-other": "other"}),
                pausedBotIds=kw.pop("paused", []),
            )
            args = dict(
                target_chat_id="t-ok", target_bot_id="bot-plan", snapshot=snap,
                allowed_chat_ids=None, bot_chats_map=chats_map, sender_home_chat_id="sender-home",
                working_ids=set(), targeted_ids=set(), now_ms=NOW, time_scale=1.0,
            )
            args.update(kw)
            return cc._mail_wake_target_gate(**args)

        base_ok = {"bot-plan": "Planner"}
        cases = [
            ("ok", {}, "", ""),
            ("missing_target", {"target_chat_id": ""}, "skip_unsafe_target", "target_session_missing"),
            ("out_of_scope", {"allowed_chat_ids": {"t-other"}}, "skip_unsafe_target", "target_out_of_scope"),
            ("snapshot_missing", {"snapshot": None}, "skip_unsafe_target", "snapshot_unavailable"),
            ("unknown_bot", {"target_bot_id": "bot-missing"}, "skip_unsafe_target", "target_bot_unknown_or_inactive"),
            ("paused_bot", {"paused": ["bot-plan"]}, "skip_unsafe_target", "target_bot_paused"),
            ("name_missing", {"snapshot": base_snapshot(activeBotIds={"bot-plan": ""})}, "skip_unsafe_target", "target_bot_name_missing"),
            ("sender_home_missing", {"sender_home_chat_id": ""}, "skip_unsafe_target", "sender_home_unavailable"),
            ("sender_home_target", {"target_chat_id": "sender-home"}, "skip_unsafe_target", "target_is_sender_home"),
            ("chat_missing", {"target_chat_id": "t-missing"}, "skip_unsafe_target", "target_chat_not_found"),
            ("bot_mismatch", {"target_bot_id": "bot-other"}, "skip_unsafe_target", "target_bot_mismatch"),
            ("closed", {"target_chat_id": "t-closed"}, "skip_unsafe_target", "target_chat_closed"),
            ("home", {"target_chat_id": "t-home"}, "skip_unsafe_target", "target_is_home"),
            ("automation", {"targeted_ids": {"t-ok"}}, "wait_recipient_idle", "target_automation_target"),
            ("working", {"working_ids": {"t-ok"}}, "wait_recipient_idle", "target_working"),
            ("active_dc", {"snapshot": base_snapshot(activeBotIds=base_ok, activeDc=[{"c": "t-ok", "n": 1}])}, "wait_recipient_idle", "target_active_dc"),
            ("open_turn", {"snapshot": base_snapshot(activeBotIds=base_ok, openTurnSessions={"t-ok": 1})}, "wait_recipient_idle", "target_open_turn"),
            ("active_worker", {"snapshot": base_snapshot(activeBotIds=base_ok, contexts={"d1": {"status": "dispatched", "assignee_orca_session_id": "t-ok"}})}, "wait_recipient_idle", "target_active_worker"),
            ("idle_under_2h", {"target_chat_id": "t-fresh"}, "wait_recipient_idle", "target_idle_under_2h"),
            ("owner_participated_passes", {"target_chat_id": "t-owner"}, "", ""),
            ("scaled_pass", {"target_chat_id": "t-scaled-pass", "time_scale": 0.1}, "", ""),
            ("scaled_wait", {"target_chat_id": "t-scaled-wait", "time_scale": 0.1}, "wait_recipient_idle", "target_idle_under_2h"),
        ]
        for name, kw, expected_action, expected_reason in cases:
            with self.subTest(name=name):
                action, reason, _ = gate(**kw)
                self.assertEqual((action, reason), (expected_action, expected_reason))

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
                    only_chats=None, only_phase="chats", time_scale=1.0, bots=None, chats_by_bot=None,
                    automations=None, item_pages=None, reassign_fail=None):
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
                return ok_payload({"automations": automations or []})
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
                return ok_payload({"chats": (chats_by_bot or {}).get(bot, chats)})
            if cmd[1:4] == ["bot", "item", "list"] and item_pages:
                n = sum(1 for c, _, _ in calls if c[1:4] == ["bot", "item", "list"])
                pg = item_pages[n - 1] if n <= len(item_pages) else {"items": []}
                return pg if isinstance(pg, tuple) else ok_payload(pg)
            if cmd[1:3] == ["bot", "item"]:
                if cmd[1:4] == ["bot", "item", "reassign"] and reassign_fail:
                    return reassign_fail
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

    def test_dry_run_mail_would_wake_fenced_note_and_zero_side_effects(self):
        c_in, c_out, c_young, c_fenced, c_combo, c_target = "c-in", "c-out", "c-young", "c-fenced", "c-combo", "c-target"
        src_chats = [
            mk_chat(c_in, "orca:background-tasks: in", 3 * HOUR),
            mk_chat(c_out, "orca:background-tasks: out", 3 * HOUR),
            mk_chat(c_young, "orca:background-tasks: young", 1 * HOUR),
            mk_chat(c_fenced, "orca:background-tasks: fenced", 3 * HOUR),
            mk_chat(c_combo, "orca:background-tasks: combo", 3 * HOUR),
        ]
        target_chats = [mk_chat(c_target, "普通项目会话", 3 * HOUR)]
        snapshot = base_snapshot(
            activeBotIds={"bot-util": "测试员", "bot-plan": "Planner"},
            liveSessions={"sid-live": 1, "sid-closed": 1},
            globalOpenSessions={"sid-live": 1},
            sessions={"sid-live": {"conv": "源会话标题"}},
            openReqs=[
                {"mf": "orca_session_id:sid-live", "mt": "orca_session_id:" + c_in, "mid": "msg-in", "mread": 1, "tbi": "bot-util", "brec": json.dumps({"toBotName": "测试员"})},
                {"mf": "orca_session_id:" + c_out, "mt": "orca_session_id:" + c_target, "mid": "msg-out", "mread": 0, "tbi": "bot-plan", "brec": json.dumps({"toBotName": "Planner"})},
                {"mf": "orca_session_id:sid-live", "mt": "orca_session_id:" + c_young, "mid": "msg-young", "mread": 0, "tbi": "bot-util", "brec": json.dumps({"toBotName": "测试员"})},
                {"mf": "orca_session_id:" + c_fenced, "mt": "orca_session_id:sid-closed", "mid": "msg-fenced", "mread": 0, "tbi": "bot-plan", "brec": json.dumps({"toBotName": "Planner"})},
                {"mf": "orca_session_id:sid-live", "mt": "orca_session_id:" + c_combo, "mid": "msg-combo-in", "mread": 1, "tbi": "bot-util", "brec": json.dumps({"toBotName": "测试员"})},
                {"mf": "orca_session_id:" + c_combo, "mt": "orca_session_id:sid-closed", "mid": "msg-combo-fenced", "mread": 0, "tbi": "bot-plan", "brec": json.dumps({"toBotName": "Planner"})},
            ],
        )
        initial = {"version": 1, "refused_chats": {}, "owner_participated_chats": {}, "orphan_task_wakes": {}, "mail_settle_wakes": {}}
        Path(self.state_file).write_text(json.dumps(initial), encoding="utf-8")
        before = Path(self.state_file).read_bytes()
        summary = self.run_cleanup(src_chats, live=False, snapshot=snapshot, bots=["测试员", "Planner"],
                                   chats_by_bot={"测试员": src_chats, "Planner": target_chats})
        self.assertTrue(summary["ok"], summary["errors"])
        diags = self.diag_by_id(summary)
        self.assertEqual((diags[c_in]["category"], diags[c_in]["action"], diags[c_in]["targetChatId"], diags[c_in]["targetBot"], diags[c_in]["msgIds"]),
                         ("inbound_open_request_unreplied", "would-wake", c_in, "测试员", ["msg-in"]))
        self.assertEqual(diags[c_in]["inboundOpenReqs"][0]["fromTitle"], "源会话标题")
        self.assertEqual((diags[c_out]["category"], diags[c_out]["action"], diags[c_out]["targetChatId"], diags[c_out]["targetBot"], diags[c_out]["msgIds"]),
                         ("outbound_waiting_open_recipient", "would-wake", c_target, "Planner", ["msg-out"]))
        self.assertEqual(diags[c_out]["outboundOpenReqs"][0]["toBotId"], "bot-plan")
        self.assertEqual(diags[c_young]["action"], "wait_2h")
        for cid, mid in ((c_fenced, "msg-fenced"), (c_combo, "msg-combo-fenced")):
            self.assertEqual(diags[cid]["note"], cc.MAIL_FENCED_CLOSED_NOTE)
            self.assertEqual([r["messageId"] for r in diags[cid]["fencedClosedReqs"]], [mid])
        self.assertEqual((diags[c_fenced]["category"], diags[c_fenced]["action"]), ("outbound_closed_recipient_fenced", "skip_fenced_closed_recipient"))
        self.assertEqual((diags[c_combo]["category"], diags[c_combo]["action"]), ("inbound_open_request_unreplied", "would-wake"))
        self.assertEqual(summary["zombieWakesSent"], 0)
        self.assertFalse(any(cmd[1:3] in (["orchestration", "send"], ["orchestration", "reply"], ["orchestration", "task-update"]) for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))
        self.assertEqual(Path(self.state_file).read_bytes(), before)
        log = cc.format_log_entry(summary)
        self.assertIn("ZOMBIE [outbound_closed_recipient_fenced:skip_fenced_closed_recipient]", log)
        self.assertIn(cc.MAIL_FENCED_CLOSED_NOTE, log)
        self.assertIn("target=" + c_target, log)
        self.assertIn("msgIds=msg-out", log)

    def test_live_inbound_closed_sender_fenced_no_wake_no_close(self):
        c_closed, c_mixed = "c-in-closed", "c-in-mixed"
        chats = [
            mk_chat(c_closed, "orca:background-tasks: closed", 3 * HOUR),
            mk_chat(c_mixed, "orca:background-tasks: mixed", 3 * HOUR),
        ]
        snapshot = base_snapshot(
            activeBotIds={"bot-util": "测试员"},
            liveSessions={"sid-closed": 1, "sid-live": 1},
            globalOpenSessions={"sid-live": 1},
            sessions={"sid-closed": {"conv": "已关源会话"}, "sid-live": {"conv": "活源会话"}},
            openReqs=[
                mk_req("orca_session_id:sid-closed", "orca_session_id:" + c_closed, "msg-closed-only"),
                mk_req("orca_session_id:sid-closed", "orca_session_id:" + c_mixed, "msg-mixed-closed"),
                mk_req("orca_session_id:sid-live", "orca_session_id:" + c_mixed, "msg-mixed-live"),
            ],
        )
        summary = self.run_cleanup(
            chats, live=True, snapshot=snapshot,
            wake_responses={c_mixed: ok_payload({"messageId": "msg-wake-mixed"})},
        )
        self.assertTrue(summary["ok"], summary["errors"])
        diags = self.diag_by_id(summary)
        d_closed = diags[c_closed]
        self.assertEqual((d_closed["category"], d_closed["action"]), ("inbound_closed_sender_fenced", "skip_fenced_closed_sender"))
        self.assertEqual([r["messageId"] for r in d_closed["inboundClosedSenderReqs"]], ["msg-closed-only"])
        self.assertEqual(d_closed["inboundClosedSenderReqs"][0]["fromTitle"], "已关源会话")
        self.assertEqual((d_closed.get("replyableMsgIds", []), d_closed["fencedClosedReqs"], d_closed["note"]), ([], [], cc.INBOUND_FENCED_CLOSED_NOTE))
        d_mixed = diags[c_mixed]
        self.assertEqual((d_mixed["category"], d_mixed["action"], d_mixed["msgIds"]),
                         ("inbound_open_request_unreplied", "woken", ["msg-mixed-live"]))
        self.assertEqual([r["messageId"] for r in d_mixed["inboundClosedSenderReqs"]], ["msg-mixed-closed"])
        self.assertEqual((d_mixed["replyableMsgIds"], d_mixed["note"]), (["msg-mixed-live"], cc.INBOUND_FENCED_CLOSED_NOTE))
        sends = [cmd for cmd, _, _ in self.calls if cmd[1:3] == ["orchestration", "send"]]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][sends[0].index("--chat") + 1], c_mixed)
        body = sends[0][sends[0].index("--body") + 1]
        self.assertIn("msg-mixed-live", body)
        self.assertNotIn("msg-mixed-closed", body)
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:3] == ["orchestration", "reply"] for cmd, _, _ in self.calls))
        self.assertEqual(summary["zombieWakesSent"], 1)
        state = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        self.assertEqual(list(state["mail_settle_wakes"]), [c_mixed])
        log = cc.format_log_entry(summary)
        self.assertIn("ZOMBIE [inbound_closed_sender_fenced:skip_fenced_closed_sender]", log)
        self.assertIn("inboundClosed=msg-closed-only->sid-closed", log)
        self.assertIn(cc.INBOUND_FENCED_CLOSED_NOTE, log)

        self.calls.clear()
        refused_cid = "c-in-closed-refused"
        recent_chat = mk_chat(refused_cid, "普通项目会话", 1 * HOUR)
        state_obj = {
            "version": 1,
            "refused_chats": {refused_cid: {
                "bot": "测试员", "first_refused_at": NOW - 25 * HOUR,
                "last_refused_at": NOW - HOUR, "reason": "open_bot_request", "title": "普通项目会话",
            }},
            "owner_participated_chats": {}, "orphan_task_wakes": {}, "mail_settle_wakes": {},
        }
        snap_refused = base_snapshot(
            activeBotIds={"bot-util": "测试员"}, liveSessions={"sid-closed": 1},
            sessions={"sid-closed": {"conv": "已关"}},
            openReqs=[mk_req("orca_session_id:sid-closed", "orca_session_id:" + refused_cid, "msg-refused-closed")],
        )
        s2 = self.run_cleanup([recent_chat], live=True, snapshot=snap_refused, state_obj=state_obj)
        self.assertTrue(s2["ok"], s2["errors"])
        d2 = self.diag_by_id(s2)[refused_cid]
        self.assertEqual((d2["category"], d2["action"]), ("inbound_closed_sender_fenced", "skip_fenced_closed_sender"))
        self.assertEqual([r["messageId"] for r in d2["inboundClosedSenderReqs"]], ["msg-refused-closed"])
        self.assertEqual(d2["note"], cc.INBOUND_FENCED_CLOSED_NOTE)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))

        self.calls.clear()
        c_virtual = "c-in-closed-virtual"
        v_chat = mk_chat(c_virtual, "orca:background-tasks: virtual", 3 * HOUR)
        snap_virtual = base_snapshot(
            activeBotIds={"bot-util": "测试员"}, liveSessions={"sid-closed": 1},
            sessions={"sid-closed": {"conv": "已关"}},
            openReqs=[
                mk_req("orca_session_id:sid-closed", "orca_session_id:" + c_virtual, "msg-v-closed"),
                mk_req("orca_session_id:sid-unknown", "orca_session_id:" + c_virtual, "msg-v-virtual"),
            ],
        )
        s3 = self.run_cleanup([v_chat], live=True, snapshot=snap_virtual)
        self.assertTrue(s3["ok"], s3["errors"])
        d3 = self.diag_by_id(s3)[c_virtual]
        self.assertEqual((d3["category"], d3["action"]), ("virtual_handle_terminal_not_found", "skip_retry"))
        self.assertEqual([r["messageId"] for r in d3["inboundClosedSenderReqs"]], ["msg-v-closed"])
        self.assertEqual(d3["note"], cc.INBOUND_FENCED_CLOSED_NOTE)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))

    def test_live_mail_wake_disk_write_dedup_and_auto_recycle(self):
        cid = "c-in-live"
        chats = [mk_chat(cid, "orca:background-tasks: in", 3 * HOUR)]
        snapshot = base_snapshot(
            activeBotIds={"bot-util": "测试员"},
            liveSessions={"sid-live": 1},
            globalOpenSessions={"sid-live": 1},
            sessions={"sid-live": {"conv": "源会话标题"}},
            openReqs=[{"mf": "orca_session_id:sid-live", "mt": "orca_session_id:" + cid, "mid": "msg-in-live", "mread": 1, "tbi": "bot-util", "brec": json.dumps({"toBotName": "测试员"})}],
        )
        summary = self.run_cleanup(chats, live=True, snapshot=snapshot, env_extra={"ORCA_AGENT_SESSION_ID": "worker-sid", "ORCA_TERMINAL_HANDLE": "term-worker"})
        self.assertTrue(summary["ok"], summary["errors"])
        diag = self.diag_by_id(summary)[cid]
        self.assertEqual((diag["category"], diag["action"], diag["targetChatId"], diag["targetBot"], diag["targetBotId"], diag["msgIds"]),
                         ("inbound_open_request_unreplied", "woken", cid, "测试员", "bot-util", ["msg-in-live"]))
        self.assertEqual(diag["messageId"], "msg-wake-" + cid)
        self.assertEqual((summary["zombieWakesSent"], summary["zombieWakesFailed"]), (1, 0))
        sends = [(cmd, env) for cmd, _, env in self.calls if cmd[1:3] == ["orchestration", "send"]]
        self.assertEqual(len(sends), 1)
        send_cmd, send_env = sends[0]
        self.assertNotIn("--from", send_cmd)
        self.assertEqual(send_cmd[send_cmd.index("--to") + 1], "bot:测试员")
        self.assertEqual(send_cmd[send_cmd.index("--chat") + 1], cid)
        self.assertEqual(send_cmd[send_cmd.index("--type") + 1], "handoff")
        self.assertEqual(send_cmd[send_cmd.index("--subject") + 1], "[自动清理] 未销账 mail 待收件方自清")
        body = send_cmd[send_cmd.index("--body") + 1]
        for needle in ("msg-in-live", "源会话 sid-live", "源会话标题", "任务已完结，补回执销账", "<本条消息ID>", "已处理"):
            self.assertIn(needle, body)
        self.assertEqual(send_env["ORCA_AGENT_SESSION_ID"], "sender-home")
        self.assertNotIn("ORCA_TERMINAL_HANDLE", send_env)
        self.assertFalse(any(cmd[1:3] in (["orchestration", "reply"], ["orchestration", "task-update"]) for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))
        state = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        marker = state["mail_settle_wakes"][cid]
        self.assertEqual((marker["status"], marker["messageId"], marker["sender"], marker["targetBot"], marker["targetBotId"], marker["msgIds"]),
                         ("sent", "msg-wake-" + cid, "orca_session_id:sender-home", "测试员", "bot-util", ["msg-in-live"]))
        self.assertEqual(marker["sources"], [{"bot": "测试员", "chatId": cid, "title": "orca:background-tasks: in"}])
        self.assertNotIn("bot", marker)

        self.calls.clear()
        summary2 = self.run_cleanup(chats, live=True, snapshot=snapshot, state_obj=state,
                                    env_extra={"ORCA_AGENT_SESSION_ID": "worker-sid", "ORCA_TERMINAL_HANDLE": "term-worker"})
        self.assertTrue(summary2["ok"], summary2["errors"])
        diag2 = self.diag_by_id(summary2)[cid]
        self.assertEqual((diag2["action"], diag2["messageId"]), ("already_woken", "msg-wake-" + cid))
        self.assertEqual(summary2["zombieWakesSent"], 0)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))

        self.calls.clear()
        recycled_snap = base_snapshot(activeBotIds={"bot-util": "测试员"}, liveSessions={"sid-live": 1})
        summary3 = self.run_cleanup(chats, live=True, snapshot=recycled_snap,
                                    state_obj=json.loads(Path(self.state_file).read_text(encoding="utf-8")))
        self.assertTrue(summary3["ok"], summary3["errors"])
        self.assertEqual(summary3["zombieWakesSent"], 0)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertTrue(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))
        self.assertEqual(json.loads(Path(self.state_file).read_text(encoding="utf-8"))["mail_settle_wakes"], {})

    def test_live_mail_send_failure_persisted_and_not_retried(self):
        cid = "c-in-fail"
        chats = [mk_chat(cid, "orca:background-tasks: fail", 3 * HOUR)]
        snapshot = base_snapshot(
            activeBotIds={"bot-util": "测试员"}, liveSessions={"sid-live": 1},
            globalOpenSessions={"sid-live": 1},
            openReqs=[{"mf": "orca_session_id:sid-live", "mt": "orca_session_id:" + cid, "mid": "msg-fail", "mread": 0, "tbi": "bot-util", "brec": json.dumps({"toBotName": "测试员"})}],
        )
        summary = self.run_cleanup(chats, live=True, snapshot=snapshot, wake_responses={cid: (1, "", "send denied")})
        self.assertFalse(summary["ok"])
        self.assertTrue(any(f"mail_settle_wake(测试员:{cid[:8]})" in e and "send denied" in e for e in summary["errors"]))
        diag = self.diag_by_id(summary)[cid]
        self.assertEqual((diag["action"], diag["errors"]), ("wake_failed", ["send rc=1: send denied"]))
        self.assertEqual((summary["zombieWakesSent"], summary["zombieWakesFailed"]), (0, 1))
        state = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        marker = state["mail_settle_wakes"][cid]
        self.assertEqual((marker["status"], marker["error"], marker["msgIds"]), ("failed", "send rc=1: send denied", ["msg-fail"]))
        self.calls.clear()
        summary2 = self.run_cleanup(chats, live=True, snapshot=snapshot, state_obj=state)
        diag2 = self.diag_by_id(summary2)[cid]
        self.assertEqual((diag2["action"], diag2["errors"]), ("wake_failed_previously", ["send rc=1: send denied"]))
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))

        self.calls.clear()
        summary3 = self.run_cleanup(chats, live=True, snapshot=base_snapshot(activeBotIds={"bot-util": "测试员"}))
        self.assertTrue(summary3["ok"], summary3["errors"])
        self.assertEqual(summary3["zombieWakesSent"], 0)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertEqual(json.loads(Path(self.state_file).read_text(encoding="utf-8"))["mail_settle_wakes"], {})

    def test_live_outbound_multi_source_one_wake_and_scope_gate(self):
        c1, c2, ct = "c-src-1", "c-src-2", "c-target-open"
        srcs = [mk_chat(c1, "orca:background-tasks: src1", 3 * HOUR), mk_chat(c2, "orca:background-tasks: src2", 3 * HOUR)]
        target = [mk_chat(ct, "普通项目会话", 3 * HOUR)]
        snapshot = base_snapshot(
            activeBotIds={"bot-util": "测试员", "bot-plan": "Planner"},
            liveSessions={"sid-src1": 1, "sid-src2": 1},
            openReqs=[
                {"mf": "orca_session_id:" + c1, "mt": "orca_session_id:" + ct, "mid": "msg-o1", "mread": 1, "tbi": "bot-plan", "brec": json.dumps({"toBotName": "Planner"})},
                {"mf": "orca_session_id:" + c2, "mt": "orca_session_id:" + ct, "mid": "msg-o2", "mread": 0, "tbi": "bot-plan", "brec": json.dumps({"toBotName": "Planner"})},
            ],
        )
        summary = self.run_cleanup(srcs, live=True, snapshot=snapshot, bots=["测试员", "Planner"],
                                   chats_by_bot={"测试员": srcs, "Planner": target})
        self.assertTrue(summary["ok"], summary["errors"])
        self.assertEqual(summary["zombieWakesSent"], 1)
        diags = self.diag_by_id(summary)
        send_calls = [(cmd, env) for cmd, _, env in self.calls if cmd[1:3] == ["orchestration", "send"]]
        self.assertEqual(len(send_calls), 1)
        send_cmd, _ = send_calls[0]
        self.assertEqual((send_cmd[send_cmd.index("--to") + 1], send_cmd[send_cmd.index("--chat") + 1]), ("bot:Planner", ct))
        body = send_cmd[send_cmd.index("--body") + 1]
        for needle in ("msg-o1", "msg-o2", "源会话 c-src-1", "源会话 c-src-2", "任务已完结，补回执销账"):
            self.assertIn(needle, body)
        for cid in (c1, c2):
            self.assertEqual((diags[cid]["category"], diags[cid]["action"], diags[cid]["targetBot"], diags[cid]["targetBotId"]),
                             ("outbound_waiting_open_recipient", "woken", "Planner", "bot-plan"))
        state = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        marker = state["mail_settle_wakes"][ct]
        self.assertEqual(marker["msgIds"], ["msg-o1", "msg-o2"])
        self.assertEqual(marker["sources"], [
            {"bot": "测试员", "chatId": c1, "title": "orca:background-tasks: src1"},
            {"bot": "测试员", "chatId": c2, "title": "orca:background-tasks: src2"},
        ])
        self.calls.clear()
        summary2 = self.run_cleanup(srcs, live=True, snapshot=snapshot, bots=["测试员", "Planner"],
                                    chats_by_bot={"测试员": srcs, "Planner": target}, state_obj=state)
        self.assertEqual({self.diag_by_id(summary2)[x]["action"] for x in (c1, c2)}, {"already_woken"})
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))

        self.calls.clear()
        summary3 = self.run_cleanup(srcs + target, live=True, snapshot=snapshot, bots=["测试员"],
                                    only_chats=[c1], only_phase=None,
                                    state_obj={"version": 1, "refused_chats": {}, "owner_participated_chats": {}, "orphan_task_wakes": {}, "mail_settle_wakes": {}})
        self.assertTrue(summary3["ok"], summary3["errors"])
        diag3 = self.diag_by_id(summary3)[c1]
        self.assertEqual((diag3["action"], diag3["blockedReason"]), ("skip_unsafe_target", "target_out_of_scope"))
        self.assertEqual(summary3["zombieWakesSent"], 0)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertEqual(json.loads(Path(self.state_file).read_text(encoding="utf-8"))["mail_settle_wakes"], {})

    def test_live_orphan_wake_cross_channel_not_remailed_and_new_business(self):
        cid = "c-orphan-cross"
        chats = [mk_chat(cid, "orca:background-tasks: orphan-cross", 3 * HOUR)]
        tasks = [{"id": "task-cross", "run_id": "run-cross", "c": cid, "h": "term-coord"}]
        snap1 = base_snapshot(activeBotIds={"bot-util": "测试员"}, liveSessions={"sender-home": 1}, openTasks=tasks)
        s1 = self.run_cleanup(chats, live=True, snapshot=snap1,
                              wake_responses={cid: ok_payload({"messageId": "msg-orphan-wake-1"})})
        self.assertTrue(s1["ok"], s1["errors"])
        state = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        wake_mid = state["orphan_task_wakes"][cid]["messageId"]
        self.assertEqual(wake_mid, "msg-orphan-wake-1")
        wake_req = mk_req("orca_session_id:sender-home", "orca_session_id:" + cid, wake_mid)

        for label, open_tasks in (("task_open", tasks), ("task_done", [])):
            with self.subTest(boundary=label):
                self.calls.clear()
                snap = base_snapshot(activeBotIds={"bot-util": "测试员"}, liveSessions={"sender-home": 1},
                                     globalOpenSessions={"sender-home": 1},
                                     openReqs=[wake_req], openTasks=open_tasks)
                s2 = self.run_cleanup(chats, live=True, snapshot=snap)
                self.assertTrue(s2["ok"], s2["errors"])
                diag = self.diag_by_id(s2)[cid]
                self.assertEqual((diag["category"], diag["action"], diag.get("messageId")),
                                 ("inbound_open_request_unreplied", "already_woken", wake_mid))
                self.assertEqual(s2["zombieWakesSent"], 0)
                self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
                st = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
                self.assertEqual(st["orphan_task_wakes"][cid]["messageId"], wake_mid)
                self.assertEqual(st["mail_settle_wakes"], {})

        new_req = mk_req("orca_session_id:sid-new", "orca_session_id:" + cid, "msg-new-biz")
        snap_mix = base_snapshot(activeBotIds={"bot-util": "测试员"},
                                 liveSessions={"sender-home": 1, "sid-new": 1},
                                 globalOpenSessions={"sender-home": 1, "sid-new": 1},
                                 sessions={"sid-new": {"conv": "新业务会话"}},
                                 openReqs=[wake_req, new_req])
        self.calls.clear()
        s3 = self.run_cleanup(chats, live=True, snapshot=snap_mix,
                              wake_responses={cid: ok_payload({"messageId": "msg-mail-wake-2"})})
        self.assertTrue(s3["ok"], s3["errors"])
        d3 = self.diag_by_id(s3)[cid]
        self.assertEqual((d3["action"], d3["msgIds"], d3["messageId"]),
                         ("woken", ["msg-new-biz"], "msg-mail-wake-2"))
        sends = [cmd for cmd, _, _ in self.calls if cmd[1:3] == ["orchestration", "send"]]
        self.assertEqual(len(sends), 1)
        body = sends[0][sends[0].index("--body") + 1]
        self.assertIn("msg-new-biz", body)
        self.assertIn("新业务会话", body)
        self.assertNotIn(wake_mid, body)
        st3 = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        self.assertEqual((st3["mail_settle_wakes"][cid]["messageId"], st3["mail_settle_wakes"][cid]["msgIds"]),
                         ("msg-mail-wake-2", ["msg-new-biz"]))
        self.assertEqual(st3["orphan_task_wakes"][cid]["messageId"], wake_mid)

        mail_wake_req = mk_req("orca_session_id:sender-home", "orca_session_id:" + cid, "msg-mail-wake-2")
        snap_next = base_snapshot(activeBotIds={"bot-util": "测试员"},
                                  liveSessions={"sender-home": 1, "sid-new": 1},
                                  globalOpenSessions={"sender-home": 1, "sid-new": 1},
                                  sessions={"sid-new": {"conv": "新业务会话"}},
                                  openReqs=[wake_req, new_req, mail_wake_req])
        self.calls.clear()
        s4 = self.run_cleanup(chats, live=True, snapshot=snap_next)
        self.assertTrue(s4["ok"], s4["errors"])
        d4 = self.diag_by_id(s4)[cid]
        self.assertEqual((d4["action"], d4["msgIds"], d4["messageId"]),
                         ("already_woken", ["msg-new-biz"], "msg-mail-wake-2"))
        self.assertEqual(s4["zombieWakesSent"], 0)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        st4 = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        self.assertEqual((st4["mail_settle_wakes"][cid]["messageId"], st4["orphan_task_wakes"][cid]["messageId"]),
                         ("msg-mail-wake-2", wake_mid))

    def test_live_mail_marker_kept_while_own_wake_open_and_recycled(self):
        empty = {"version": 1, "refused_chats": {}, "owner_participated_chats": {},
                 "orphan_task_wakes": {}, "mail_settle_wakes": {}}
        # A: original inbound mail settled while own wake still open -> marker kept; no chain.
        cid = "c-mail-in-chain"
        chats = [mk_chat(cid, "orca:background-tasks: in-chain", 3 * HOUR)]
        Path(self.state_file).write_text(json.dumps(empty), encoding="utf-8")
        snap1 = base_snapshot(activeBotIds={"bot-util": "测试员"}, liveSessions={"sid-live": 1},
                              globalOpenSessions={"sid-live": 1},
                              openReqs=[mk_req("orca_session_id:sid-live", "orca_session_id:" + cid, "msg-orig-in")])
        self.calls.clear()
        s1 = self.run_cleanup(chats, live=True, snapshot=snap1,
                              wake_responses={cid: ok_payload({"messageId": "msg-in-wake-1"})})
        self.assertTrue(s1["ok"], s1["errors"])
        st = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        self.assertEqual((st["mail_settle_wakes"][cid]["messageId"], st["mail_settle_wakes"][cid]["msgIds"]),
                         ("msg-in-wake-1", ["msg-orig-in"]))
        wake_req = mk_req("orca_session_id:sender-home", "orca_session_id:" + cid, "msg-in-wake-1")
        snap_wake = base_snapshot(activeBotIds={"bot-util": "测试员"}, liveSessions={"sender-home": 1},
                                  globalOpenSessions={"sender-home": 1},
                                  openReqs=[wake_req])
        for phase in ("keep_round_2", "no_remail_round_3"):
            with self.subTest(phase=phase):
                self.calls.clear()
                s = self.run_cleanup(chats, live=True, snapshot=snap_wake)
                self.assertTrue(s["ok"], s["errors"])
                diag = self.diag_by_id(s)[cid]
                self.assertEqual((diag["action"], diag.get("messageId")), ("already_woken", "msg-in-wake-1"))
                self.assertEqual(diag.get("msgIds", []), [])
                self.assertEqual(s["zombieWakesSent"], 0)
                self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
                st = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
                self.assertEqual((st["mail_settle_wakes"][cid]["messageId"], st["mail_settle_wakes"][cid]["msgIds"]),
                                 ("msg-in-wake-1", ["msg-orig-in"]))
        self.calls.clear()
        s4 = self.run_cleanup(chats, live=True, snapshot=base_snapshot(activeBotIds={"bot-util": "测试员"}))
        self.assertTrue(s4["ok"], s4["errors"])
        self.assertEqual(s4["zombieWakesSent"], 0)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertEqual(json.loads(Path(self.state_file).read_text(encoding="utf-8"))["mail_settle_wakes"], {})

        # B: source chat closed while original outbound mail and own wake open -> marker kept; both gone -> recycled.
        src, target = "c-mail-src-chain", "c-mail-target-chain"
        src_chat = mk_chat(src, "orca:background-tasks: src-chain", 3 * HOUR)
        target_chat = mk_chat(target, "orca:background-tasks: target-chain", 3 * HOUR)
        Path(self.state_file).write_text(json.dumps(empty), encoding="utf-8")
        out_req = mk_req("orca_session_id:" + src, "orca_session_id:" + target, "msg-orig-out",
                         tbi="bot-plan", name="Planner", mread=0)
        item = [{"number": 21, "title": "开放项", "status": "open", "chat": {"id": target, "kind": "sub"}}]
        snap1 = base_snapshot(activeBotIds={"bot-util": "测试员", "bot-plan": "Planner"},
                              liveSessions={src: 1}, openReqs=[out_req])
        self.calls.clear()
        s1 = self.run_cleanup([src_chat, target_chat], live=True, snapshot=snap1, items=item,
                              bots=["测试员", "Planner"],
                              chats_by_bot={"测试员": [src_chat], "Planner": [target_chat]},
                              wake_responses={target: ok_payload({"messageId": "msg-out-wake-1"})})
        self.assertTrue(s1["ok"], s1["errors"])
        st = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        self.assertEqual((st["mail_settle_wakes"][target]["messageId"], st["mail_settle_wakes"][target]["sources"][0]["chatId"]),
                         ("msg-out-wake-1", src))
        out_wake_req = mk_req("orca_session_id:sender-home", "orca_session_id:" + target, "msg-out-wake-1",
                              tbi="bot-plan", name="Planner")
        closed_src = mk_chat(src, "orca:background-tasks: src-chain", 3 * HOUR, closed=True)
        snap_src_closed = base_snapshot(
            activeBotIds={"bot-util": "测试员", "bot-plan": "Planner"},
            liveSessions={"sender-home": 1}, globalOpenSessions={"sender-home": 1}, sessions={src: {"conv": "源链"}},
            openReqs=[out_req, out_wake_req],
        )
        self.calls.clear()
        s2 = self.run_cleanup([src_chat, target_chat], live=True, snapshot=snap_src_closed,
                              bots=["测试员", "Planner"],
                              chats_by_bot={"测试员": [closed_src], "Planner": [target_chat]})
        self.assertTrue(s2["ok"], s2["errors"])
        diag2 = self.diag_by_id(s2)[target]
        self.assertEqual((diag2["action"], diag2.get("msgIds")), ("already_woken", ["msg-orig-out"]))
        self.assertEqual(s2["zombieWakesSent"], 0)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        st2 = json.loads(Path(self.state_file).read_text(encoding="utf-8"))
        self.assertEqual(st2["mail_settle_wakes"][target]["messageId"], "msg-out-wake-1")

        snap_orig_gone = base_snapshot(
            activeBotIds={"bot-util": "测试员", "bot-plan": "Planner"},
            liveSessions={"sender-home": 1}, globalOpenSessions={"sender-home": 1}, openReqs=[out_wake_req],
        )
        self.calls.clear()
        s3 = self.run_cleanup([closed_src, target_chat], live=True, snapshot=snap_orig_gone,
                              bots=["测试员", "Planner"],
                              chats_by_bot={"测试员": [closed_src], "Planner": [target_chat]})
        self.assertTrue(s3["ok"], s3["errors"])
        self.assertEqual(self.diag_by_id(s3)[target]["action"], "already_woken")
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertEqual(json.loads(Path(self.state_file).read_text(encoding="utf-8"))["mail_settle_wakes"][target]["messageId"],
                         "msg-out-wake-1")

        self.calls.clear()
        s4 = self.run_cleanup([closed_src, target_chat], live=True,
                              snapshot=base_snapshot(activeBotIds={"bot-util": "测试员", "bot-plan": "Planner"}),
                              bots=["测试员", "Planner"],
                              chats_by_bot={"测试员": [closed_src], "Planner": [target_chat]})
        self.assertTrue(s4["ok"], s4["errors"])
        self.assertEqual(s4["zombieWakesSent"], 0)
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertEqual(json.loads(Path(self.state_file).read_text(encoding="utf-8"))["mail_settle_wakes"], {})

        # C: target closed still evicts marker even while own wake appears open.
        closed_tid = "c-mail-target-closed"
        marker = {"targetChatId": closed_tid, "targetBot": "测试员", "targetBotId": "bot-util",
                  "msgIds": ["msg-closed-orig"], "sources": [{"bot": "测试员", "chatId": closed_tid, "title": "x"}],
                  "status": "sent", "messageId": "msg-closed-wake", "sender": "orca_session_id:sender-home", "sentAt": NOW - HOUR}
        state_c = {**empty, "mail_settle_wakes": {closed_tid: marker}}
        closed_chat = mk_chat(closed_tid, "orca:background-tasks: closed", 3 * HOUR, closed=True)
        closed_req = mk_req("orca_session_id:sender-home", "orca_session_id:" + closed_tid, "msg-closed-wake")
        self.calls.clear()
        sC = self.run_cleanup([closed_chat], live=True, state_obj=state_c,
                              snapshot=base_snapshot(activeBotIds={"bot-util": "测试员"},
                                                     liveSessions={"sender-home": 1}, globalOpenSessions={"sender-home": 1},
                                                     openReqs=[closed_req]))
        self.assertTrue(sC["ok"], sC["errors"])
        self.assertFalse(any(cmd[1:3] == ["orchestration", "send"] for cmd, _, _ in self.calls))
        self.assertEqual(json.loads(Path(self.state_file).read_text(encoding="utf-8"))["mail_settle_wakes"], {})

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

    def test_live_jingzhou_bridge_chat_1h_protection_and_reclaim(self):
        bridge_body = {
            "from": {"kind": "agent", "senders": [{"name": "fei" + "shu-bridge"}]},
            "blocks": [{"text": "CoWork message"}],
        }
        human_body = {"typedBy": {"by": "device"}, "blocks": [{"text": "human message"}]}
        title = "fei" + "shu-bridge: project-a team group"
        chats = [
            mk_chat("c-jz-fresh", title, 50 * MIN),
            mk_chat("c-jz-old", title, 1 * HOUR),
            mk_chat("c-jz-noev", title, 1 * HOUR),
            mk_chat("c-jz-human-nonbridge", "普通项目群", 3 * HOUR),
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
        self.assertEqual(buckets["c-jz-fresh"], ("protected", "owner_participated_under_1h"))
        self.assertEqual(buckets["c-jz-old"], ("candidates", "rule3_owner_chat_idle_1h"))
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
            mk_chat("c-u-bridge-human", title, 50 * MIN),
            mk_chat("c-u-bridge-old", title, 1 * HOUR),
            mk_chat("c-u-bridge-noev", title, 3 * HOUR),
            mk_chat("c-u-bridge-prose", title, 50 * MIN, lastAsked="帮我看下"),
            mk_chat("c-u-nonbridge-human", "weekly report", 50 * MIN),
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
        self.assertEqual(buckets["c-u-bridge-human"], ("protected", "owner_participated_under_1h"))
        self.assertEqual(buckets["c-u-bridge-old"], ("candidates", "rule3_owner_chat_idle_1h"))
        self.assertEqual(buckets["c-u-bridge-noev"], ("kept", "under_24h"))
        self.assertEqual(buckets["c-u-bridge-prose"], ("protected", "owner_participated_under_1h"))
        self.assertEqual(buckets["c-u-nonbridge-human"], ("protected", "owner_participated_under_1h"))
        self.assertEqual(buckets["c-u-nonbridge-noev"], ("kept", "under_24h"))
        close_calls = [
            cmd for cmd, _, _ in self.calls
            if len(cmd) >= 4 and cmd[1:4] == ["bot", "chats", "close"]
        ]
        self.assertEqual(len(close_calls), 1)
        self.assertEqual(close_calls[0][4:close_calls[0].index("--bot")], ["c-u-bridge-old"])

    def test_plan_a_dry_run_and_archive_whitelist_never_closed(self):
        cid, arch = "c-wait", "c-archive"
        chats = [mk_chat(cid, "项目对话", 3 * HOUR), mk_chat(arch, "[长等单归档] 静默长等单归档", 30 * HOUR)]
        items = [{"number": 7, "title": "长等事项", "status": "waiting", "version": 3, "chat": {"id": cid, "kind": "sub"}}]
        s = self.run_cleanup(chats, items=items, live=False)
        self.assertTrue(s["ok"], s["errors"])
        cand = next(c for c in s["bots"]["测试员"]["candidates"] if c["id"] == cid)
        self.assertEqual((cand["rule"], cand["archiveChatId"], cand["archiveReassign"]["planned"]), ("rule4_long_wait_archive_1h", arch, 1))
        self.assertTrue(any("long_wait_archive_whitelist" in p.get("reason", "") for p in s["bots"]["测试员"]["protected"] if p["id"] == arch))
        self.assertFalse(any(cmd[1:4] in (["bot", "item", "reassign"], ["bot", "chats", "close"], ["bot", "chats", "open"]) for cmd, _, _ in self.calls))
        self.calls.clear()
        s = self.run_cleanup([mk_chat(arch, "[长等单归档] 静默长等单归档", 30 * HOUR)], live=True)
        self.assertTrue(s["ok"], s["errors"])
        self.assertFalse(any(cmd[1:4] in (["bot", "chats", "close"], ["bot", "item", "reassign"]) for cmd, _, _ in self.calls))
        snap_rf = base_snapshot(openReqs=[{"mf": "", "rf": "orca_session_id:c-wait", "mt": "", "mid": "msg-rf", "mread": 1, "tbi": "bot-util", "brec": json.dumps({"conversation": "c-conv-other"})}])
        self.calls.clear()
        s = self.run_cleanup(chats, items=items, snapshot=snap_rf, live=True)
        self.assertTrue(s["ok"], s["errors"])
        self.assertEqual((find_entry(s["bots"]["测试员"], cid)[0], any(cmd[1:4] in (["bot", "item", "reassign"], ["bot", "chats", "close"]) for cmd, _, _ in self.calls)), ("protected", False))

    def test_plan_a_live_reassigns_waiting_and_planned_then_closes_old(self):
        cid, arch = "c-wait", "c-archive"
        chats = [mk_chat(cid, "项目对话", 3 * HOUR), mk_chat(arch, "[长等单归档] 静默长等单归档", 30 * HOUR)]
        items = [
            {"number": 7, "title": "长等事项", "status": "waiting", "version": 3, "chat": {"id": cid, "kind": "sub"}},
            {"number": 8, "title": "长等计划", "status": "planned", "version": 4, "chat": {"id": cid, "kind": "sub"}},
        ]
        env_extra = {"ORCA_AGENT_SESSION_SPAWN_TOKEN": "sp", "ORCA_BOT_TOOLS_TOKEN": "bt", "ORCA_STRUCTURED_SESSION": "ss", "ORCA_AGENT_SESSION_ID": "parent-sid"}
        s = self.run_cleanup(chats, items=items, live=True, env_extra=env_extra)
        self.assertTrue(s["ok"], s["errors"])
        re_calls = [(cmd, env) for cmd, _, env in self.calls if cmd[1:4] == ["bot", "item", "reassign"]]
        self.assertEqual([cmd[4] for cmd, _ in re_calls], ["7", "8"])
        for cmd, env in re_calls:
            self.assertEqual(cmd[cmd.index("--to") + 1], "bot:测试员")
            self.assertEqual(cmd[cmd.index("--chat") + 1], arch)
            self.assertEqual(cmd[cmd.index("--note") + 1], "long_wait_archive_1h")
            self.assertEqual(env["ORCA_AGENT_SESSION_ID"], arch)
            for key in ("ORCA_AGENT_SESSION_SPAWN_TOKEN", "ORCA_BOT_TOOLS_TOKEN", "ORCA_STRUCTURED_SESSION"):
                self.assertNotIn(key, env)
        self.assertEqual([c[c.index("--expected-version") + 1] for c, _ in re_calls], ["3", "4"])
        close = [cmd for cmd, _, _ in self.calls if cmd[1:4] == ["bot", "chats", "close"]]
        self.assertEqual(len(close), 1)
        self.assertEqual(close[0][4:close[0].index("--bot")], [cid])
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "open"] for cmd, _, _ in self.calls))

    def test_plan_a_reassign_failure_and_missing_or_ambiguous_target(self):
        cid, arch = "c-wait", "c-archive"
        item = {"number": 7, "title": "长等事项", "status": "waiting", "version": 3, "chat": {"id": cid, "kind": "sub"}}
        chats = [mk_chat(cid, "项目对话", 3 * HOUR), mk_chat(arch, "[长等单归档] 静默", 30 * HOUR)]
        s = self.run_cleanup(chats, items=[item], live=True, reassign_fail=(1, "", "version_conflict"))
        self.assertFalse(s["ok"])
        self.assertTrue(any("long_wait_archive_reassign" in e for e in s["errors"]))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))
        self.assertFalse(next(c for c in s["bots"]["测试员"]["candidates"] if c["id"] == cid)["archiveReassign"]["ok"])
        for name, run_chats in (
            ("missing", [mk_chat(cid, "项目对话", 3 * HOUR)]),
            ("ambiguous", [mk_chat(cid, "项目对话", 3 * HOUR), mk_chat(arch, "[长等单归档] 一", 30 * HOUR), mk_chat("c-arch2", "[长等单归档] 二", 30 * HOUR)]),
        ):
            with self.subTest(name=name):
                self.calls.clear()
                s = self.run_cleanup(run_chats, items=[item], live=True)
                self.assertTrue(s["ok"], s["errors"])
                self.assertTrue(any("archive_chat_missing" in w for w in s["warnings"]))
                self.assertFalse(any(cmd[1:4] in (["bot", "item", "reassign"], ["bot", "chats", "close"]) for cmd, _, _ in self.calls))

    def test_plan_a_mapping_reopens_closed_archive_once_and_blocks_enabled_auto(self):
        cid, arch = "c-wait", "c-archive"
        item = {"number": 7, "title": "长等事项", "status": "waiting", "version": 3, "chat": {"id": cid, "kind": "sub"}}
        s = self.run_cleanup([mk_chat(cid, "项目对话", 3 * HOUR)], items=[item], live=True,
                             state_obj={"version": 1, "archive_chat_ids": {"测试员": arch}})
        self.assertTrue(s["ok"], s["errors"])
        opens = [cmd for cmd, _, _ in self.calls if cmd[1:4] == ["bot", "chats", "open"]]
        self.assertEqual(len(opens), 1)
        self.assertEqual((opens[0][4], opens[0][opens[0].index("--bot") + 1]), (arch, "测试员"))
        self.assertTrue(any(cmd[1:4] == ["bot", "item", "reassign"] for cmd, _, _ in self.calls))
        self.assertTrue(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))
        self.calls.clear()
        auto = {"id": "a1", "enabled": True, "sessionId": cid, "bot": {"runsIn": "new"}}
        s = self.run_cleanup([mk_chat(cid, "项目对话", 3 * HOUR), mk_chat(arch, "[长等单归档] 静默", 30 * HOUR)], items=[item], live=True, automations=[auto])
        self.assertTrue(s["ok"], s["errors"])
        bucket, entry = find_entry(s["bots"]["测试员"], cid)
        self.assertEqual(bucket, "protected")
        self.assertIn("open_item_direct_chat", entry["reason"])
        self.assertFalse(any(cmd[1:4] in (["bot", "item", "reassign"], ["bot", "chats", "close"]) for cmd, _, _ in self.calls))

    def test_plan_a_item_pagination_full_scan_and_page_failure_fail_closed(self):
        cid, arch = "c-wait", "c-archive"
        chats = [mk_chat(cid, "项目对话", 3 * HOUR), mk_chat(arch, "[长等单归档] 静默", 30 * HOUR)]
        page1 = {"items": [{"number": 7, "title": "长等事项", "status": "waiting", "version": 3, "chat": {"id": cid, "kind": "sub"}}], "nextCursor": "cur-2"}
        page2 = {"items": [{"number": 8, "title": "进行中", "status": "in_progress", "version": 1, "chat": {"id": cid, "kind": "sub"}}]}
        s = self.run_cleanup(chats, item_pages=[page1, page2], live=True)
        self.assertTrue(s["ok"], s["errors"])
        lists = [cmd for cmd, _, _ in self.calls if cmd[1:4] == ["bot", "item", "list"]]
        self.assertEqual(len(lists), 2)
        self.assertIn("--cursor", lists[1])
        self.assertIn("cur-2", lists[1])
        self.assertEqual(find_entry(s["bots"]["测试员"], cid)[0], "protected")
        self.assertFalse(any(cmd[1:4] in (["bot", "item", "reassign"], ["bot", "chats", "close"]) for cmd, _, _ in self.calls))
        self.calls.clear()
        s = self.run_cleanup(chats, item_pages=[page1, (1, "", "page2_boom")], live=True)
        self.assertFalse(s["ok"])
        self.assertTrue(any("page2_boom" in e for e in s["errors"]))
        self.assertFalse(any(cmd[1:4] in (["bot", "item", "reassign"], ["bot", "chats", "close"]) for cmd, _, _ in self.calls))

    def test_relay_migrates_open_items_then_closes_old_and_failure_holds(self):
        old, new = "c-old", "c-new"
        row = {"fh": "orca_session_id:" + old, "th": "orca_session_id:" + new, "tbi": "bot-util", "mid": "m-relay", "subj": "[rollover-relay]", "ct": NOW - 10 * MIN, "seq": 1}
        snap = base_snapshot(globalOpenSessions={old: 1, new: 1}, activeBotIds={"bot-util": "测试员"}, relayMsgs=[row])
        chats = [mk_chat(old, "项目对话", 6 * MIN), mk_chat(new, "新项目对话", 2 * MIN)]
        items = [
            {"number": 11, "title": "待确认", "status": "needs_you", "version": 2, "chat": {"id": old, "kind": "sub"}},
            {"number": 12, "title": "长等计划", "status": "waiting", "version": 5, "chat": {"id": old, "kind": "sub"}},
        ]
        s = self.run_cleanup(chats, items=items, snapshot=snap, live=True, only_phase=None)
        self.assertTrue(s["ok"], s["errors"])
        re_calls = [(cmd, env) for cmd, _, env in self.calls if cmd[1:4] == ["bot", "item", "reassign"]]
        self.assertEqual([cmd[4] for cmd, _ in re_calls], ["11", "12"])
        for cmd, env in re_calls:
            self.assertEqual(cmd[cmd.index("--chat") + 1], new)
            self.assertEqual(cmd[cmd.index("--note") + 1], "relay_auto_close")
            self.assertEqual(env["ORCA_AGENT_SESSION_ID"], new)
        close = [cmd for cmd, _, _ in self.calls if cmd[1:4] == ["bot", "chats", "close"]]
        self.assertEqual(len(close), 1)
        self.assertEqual(close[0][4:close[0].index("--bot")], [old])
        self.assertEqual(s["relayAutoClose"]["evaluated"][0]["status"], "closed")
        self.calls.clear()
        s = self.run_cleanup(chats, items=items, snapshot=snap, live=True, only_phase=None, reassign_fail=(1, "", "relay_conflict"))
        self.assertFalse(s["ok"])
        self.assertTrue(any("relay_item_reassign" in e for e in s["errors"]))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))
        ev = s["relayAutoClose"]["evaluated"][0]
        self.assertEqual((ev["status"], ev["gate_passed"]), ("held", False))
        self.assertIn("relay_item_migration_failed", ev["reason"])
        self.calls.clear()
        old, new, arch = "c-mix-old", "c-mix-new", "c-mix-arch"
        snap = base_snapshot(globalOpenSessions={old: 1, new: 1}, activeBotIds={"bot-util": "测试员"}, relayMsgs=[{"fh": "orca_session_id:" + old, "th": "orca_session_id:" + new, "tbi": "bot-util", "mid": "m-mix", "subj": "[rollover-relay]", "ct": NOW - 10 * MIN, "seq": 1}])
        items = [dict(number=n, title=t, status=st, version=v, chat={"id": c, "kind": "sub"}) for n, t, st, v, c in [(11, "迁入待确认", "needs_you", 2, old), (12, "目标旧等待", "waiting", 5, new), (13, "迁入进行中", "working", 7, old)]]
        s = self.run_cleanup([mk_chat(old, "项目对话", 6 * MIN), mk_chat(new, "目标旧对话", 3 * HOUR), mk_chat(arch, "[长等单归档] 静默", 30 * HOUR)], items=items, snapshot=snap, live=True, only_phase=None)
        self.assertTrue(s["ok"], s["errors"])
        re_calls = [cmd for cmd, _, _ in self.calls if cmd[1:4] == ["bot", "item", "reassign"]]
        self.assertEqual([(cmd[4], cmd[cmd.index("--chat") + 1], cmd[cmd.index("--note") + 1]) for cmd in re_calls], [("11", new, "relay_auto_close"), ("13", new, "relay_auto_close")])
        close = [cmd for cmd, _, _ in self.calls if cmd[1:4] == ["bot", "chats", "close"]]
        self.assertEqual((len(close), close[0][4:close[0].index("--bot")]), (1, [old]))
        bucket, entry = find_entry(s["bots"]["测试员"], new)
        self.assertEqual((bucket, "open_item_direct_chat" in entry["reason"]), ("protected", True))
        self.calls.clear()
        a, b, c = "c-chain-a", "c-chain-b", "c-chain-c"
        snap = base_snapshot(globalOpenSessions={a: 1, b: 1, c: 1}, activeBotIds={"bot-util": "测试员"}, relayMsgs=[{"fh": f"orca_session_id:{o}", "th": f"orca_session_id:{n}", "tbi": "bot-util", "mid": f"m-{o}-{n}", "subj": "[rollover-relay]", "ct": NOW - m * MIN, "seq": q} for o, n, m, q in [(a, b, 20, 1), (b, c, 10, 2)]])
        items = [{"number": 21, "title": "接力单", "status": "needs_you", "version": 4, "chat": {"id": a, "kind": "sub"}}]
        s = self.run_cleanup([mk_chat(a, "A对话", 6 * MIN), mk_chat(b, "B对话", 6 * MIN), mk_chat(c, "C对话", 6 * MIN)], items=items, snapshot=snap, live=True, only_phase=None)
        self.assertTrue(s["ok"], s["errors"])
        re_calls = [cmd for cmd, _, _ in self.calls if cmd[1:4] == ["bot", "item", "reassign"]]
        self.assertEqual([(cmd[4], cmd[cmd.index("--chat") + 1], cmd[cmd.index("--expected-version") + 1]) for cmd in re_calls], [("21", c, "4")])
        close = [cmd for cmd, _, _ in self.calls if cmd[1:4] == ["bot", "chats", "close"]]
        self.assertEqual((len(close), sorted(close[0][4:close[0].index("--bot")])), (1, sorted([a, b])))
        self.assertEqual((find_entry(s["bots"]["测试员"], c)[0], [e["status"] for e in s["relayAutoClose"]["evaluated"]]), ("protected", ["closed", "closed"]))

    def test_reassign_chat_open_items_updates_chat_and_version(self):
        for resp, expected in (({"item": {"version": 9}}, 9), ({"items": []}, 8)):
            it = {"number": 21, "version": 7, "chat": {"id": "c-a", "kind": "sub"}}
            mig = cc._reassign_chat_open_items("orca", "测试员", "c-a", "c-c", [it], "relay_auto_close", dry_run=False, env={}, open_chats={"c-a", "c-c"}, cmd_runner=lambda cmd, timeout=30, env=None, r=resp: ok_payload(r))
            self.assertEqual((mig["ok"], it["chat"]["id"], it["version"]), (True, "c-c", expected))

    def test_unknown_zombie_category_skips_close(self):
        cid = "c-unknown"
        s = self.run_cleanup([mk_chat(cid, "(untitled)", 3 * HOUR)], snapshot="snapshot-unavailable", live=True)
        self.assertTrue(s["ok"], s["errors"])
        self.assertEqual(find_entry(s["bots"]["测试员"], cid)[0], "candidates")
        diag = self.diag_by_id(s)[cid]
        self.assertEqual((diag["category"], diag["action"]), ("unknown", "skip_blocker"))
        self.assertFalse(any(cmd[1:4] == ["bot", "chats", "close"] for cmd, _, _ in self.calls))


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
                "mail_settle_wakes": {"c-out": {"targetChatId": "c-out", "targetBot": "测试员", "targetBotId": "bot-u", "msgIds": ["m"], "status": "sent", "sentAt": 1}},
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
            self.assertIn("c-out", saved["mail_settle_wakes"])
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
