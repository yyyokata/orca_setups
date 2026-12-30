#!/usr/bin/env python3
"""Broadcast v2 regression tests: faithful capture, semantic pack, 5-column ledger, rules delta, prompts."""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import sqlite3
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
BUILD_PATH = ROOT / "stage/bot/skills/hourly-broadcast-gate/build_broadcast_pack.py"
LEDGER_PATH = ROOT / "ops-scripts/mr_ledger.py"
IMPROVE_PATH = ROOT / "ops-scripts/improvement_ledger.py"
DELTA_PATH = ROOT / "ops-scripts/track_rules_delta_item401.json"
TEMPLATE_PATH = ROOT / "ops-scripts/broadcast_automation_prompts.md"

BANNED_BODY_RE = re.compile(r"(?i)\bItem\s*#?\d+\b|见\s*Item|id\s*[:=：]\s*\d|项滞后待刷新|ctx_[A-Za-z0-9]+")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _iso_ms(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, dt.timezone(dt.timedelta(hours=8))).isoformat(timespec="seconds")


class BroadcastV2Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._old_env = {k: os.environ.get(k) for k in ("ORCA_LOCAL_PROFILE", "ORCA_MR_LEDGER_MODULE")}
        cls.tmp = tempfile.TemporaryDirectory(prefix="broadcast_v2_test_")
        cls.tmpdir = Path(cls.tmp.name)
        cls.delta = json.loads(DELTA_PATH.read_text(encoding="utf-8"))
        base_rules = [
            {"id": "erdos-pilot-item", "scope": "item", "track": "erdos-pilot", "keywords": ["Erdos Pilot"]},
            {"id": "team-ops-item-tools", "scope": "item", "track": "team-ops", "keywords": ["定时播报"]},
        ]
        rules = {r["id"]: dict(r, keywords=list(r["keywords"])) for r in base_rules}
        for add in cls.delta.get("track_rules_add") or []:
            target = rules.setdefault(add["id"], {"id": add["id"], "scope": add.get("scope", "item"), "track": add["track"], "keywords": []})
            for kw in add.get("keywords_add") or []:
                if kw not in target["keywords"]:
                    target["keywords"].append(kw)
        profile = {
            "mr_ledger": {
                "repos": [
                    {"repo": "org-a/project-a", "code": "mt"},
                    {"repo": "org-a/shared-skills", "code": "sk"},
                    {"repo": "org-a/torch", "code": "to"},
                    {"repo": "org-a/erdos", "code": "er"},
                ],
                "track_catalog": [
                    {"slug": "project-a", "name": "project-a"},
                    {"slug": "torch", "name": "Torch"},
                    {"slug": "serving", "name": "Serving"},
                    {"slug": "erdos-pilot", "name": "Erdos Pilot 超时丢弃与过载保护"},
                    {"slug": "team-ops", "name": "全队治理、播报与效率基建"},
                ],
                "track_rules": list(rules.values()),
                "workstream_rules": [],
                "url_host_re": r"code\.vendor\.org",
            }
        }
        cls.profile_path = cls.tmpdir / "profile.json"
        cls.profile_path.write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
        os.environ["ORCA_LOCAL_PROFILE"] = str(cls.profile_path)
        os.environ["ORCA_MR_LEDGER_MODULE"] = str(LEDGER_PATH)
        cls.ledger = _load("v2_mr_ledger", LEDGER_PATH)
        cls.improve = _load("v2_improvement_ledger", IMPROVE_PATH)
        cls.build = _load("v2_build_broadcast_pack", BUILD_PATH)

    @classmethod
    def tearDownClass(cls):
        for k, v in cls._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls.tmp.cleanup()

    # ---------- shared fixture helpers ----------
    def _now_ms(self) -> int:
        return int(time.time() * 1000)

    def _item(self, num: int, **kw) -> dict:
        now_ms = self._now_ms()
        base = {
            "num": num,
            "item_id": num,
            "uid": "uid-" + str(num),
            "bot": "Lead",
            "status": "working",
            "since_ms": now_ms - 3600_000,
            "age": "1.0h",
            "title_raw": "示例事项标题",
            "refs": "",
            "wait_note": "",
            "wait_note_raw": "",
            "wait_ts": 0,
            "wait": "",
            "recent_events": [],
            "latest_event_id": 0,
            "latest_event_ts": 0,
            "latest_summary": "",
            "blocker": "",
            "next_step": "",
            "question": "",
            "track": "project-a",
            "track_source": "rule:test",
            "linked_mrs": [],
            "dispatch_refs": [],
            "wait_kind": "",
            "wait_until": "",
            "decided_note": "",
            "wait_shas": "{}",
            "decided_shas": "{}",
            "worker_summary": "",
            "fingerprint": "ifp-" + str(num),
            "state_state": "new",
            "old_fp": "",
            "shown_count": 0,
            "diff": [],
        }
        base.update(kw)
        return base

    def _mr(self, iid: int, **kw) -> dict:
        now_ms = self._now_ms()
        base = {
            "code": "mt",
            "repo": "org-a/project-a",
            "iid": iid,
            "num": iid,
            "author": "alice",
            "title_raw": "示例 MR 标题",
            "title": "示例 MR 标题",
            "draft": False,
            "state": "open",
            "head_sha": "a" * 40,
            "owner_ack_sha": "",
            "acked": False,
            "decided_note": "",
            "workstream": "",
            "merge_status": "mergeable",
            "mergeable": True,
            "conflict": False,
            "approval": "",
            "approved_by": [],
            "reviewers": "",
            "reviewer_list": [],
            "ci_summary": "all_passed",
            "ci_raw": "all_passed",
            "ci_failed": None,
            "ci_running": 0,
            "unresolved_threads": 0,
            "updated_ms": now_ms - 3600_000,
            "source_branch": "feat/test",
            "target_branch": "main",
            "track": "project-a",
            "track_source": "rule:test",
            "linked_item_ids": "[]",
            "ancient": False,
            "err": None,
            "fingerprint": "fp-" + str(iid),
            "state_state": "new",
            "old_fp": "",
            "shown_count": 0,
            "diff": [],
            "defer_res": None,
            "defer_kind": "",
        }
        base.update(kw)
        return base

    def _make_dbs(self, base: Path, items: list[dict], *, open_mrs: list[dict] | None = None,
                  merged_mrs: list[dict] | None = None, old_item_meta: bool = False):
        base.mkdir(parents=True, exist_ok=True)
        now_ms = self._now_ms()
        ledger_db = base / "ledger.sqlite"
        items_db = base / "items.sqlite"
        con = sqlite3.connect(str(ledger_db))
        if old_item_meta:
            con.executescript(
                "CREATE TABLE mrs(repo TEXT NOT NULL,iid INTEGER NOT NULL,head_sha TEXT DEFAULT '',state TEXT DEFAULT 'open',draft INTEGER DEFAULT 0,author TEXT DEFAULT '',title TEXT DEFAULT '',merge_status TEXT DEFAULT '',approval TEXT DEFAULT '',ci_summary TEXT DEFAULT '',unresolved_threads INTEGER DEFAULT 0,updated_at TEXT DEFAULT '',last_synced_at INTEGER DEFAULT 0,workstream TEXT DEFAULT '',owner_ack_sha TEXT DEFAULT '',decided_note TEXT DEFAULT '',track TEXT DEFAULT '',track_source TEXT DEFAULT '',track_override TEXT DEFAULT '',source_branch TEXT DEFAULT '',target_branch TEXT DEFAULT '',reviewers TEXT DEFAULT '',linked_item_ids TEXT DEFAULT '[]',PRIMARY KEY(repo,iid));"
                "CREATE TABLE item_meta(item_id INTEGER PRIMARY KEY,bot TEXT DEFAULT '',status TEXT DEFAULT '',workstream TEXT DEFAULT '',linked_mrs TEXT DEFAULT '[]',updated_at INTEGER DEFAULT 0,decided_note TEXT DEFAULT '',decided_shas TEXT DEFAULT '{}',wait_kind TEXT DEFAULT '',wait_until TEXT DEFAULT '',wait_ts INTEGER DEFAULT 0,wait_shas TEXT DEFAULT '{}',track TEXT DEFAULT '',track_source TEXT DEFAULT '',track_override TEXT DEFAULT '',latest_event_id INTEGER DEFAULT 0,latest_summary TEXT DEFAULT '',blocker TEXT DEFAULT '',next_step TEXT DEFAULT '',title TEXT DEFAULT '',wait_note TEXT DEFAULT '');"
                "CREATE TABLE broadcast_seen(entity_key TEXT PRIMARY KEY,entity_kind TEXT NOT NULL,section TEXT NOT NULL,last_fingerprint TEXT NOT NULL,last_shown_slot TEXT DEFAULT '',last_shown_at INTEGER DEFAULT 0,shown_count INTEGER DEFAULT 1);"
            )
        else:
            con.executescript(self.ledger.SCHEMA)
        for r in (open_mrs or []) + (merged_mrs or []):
            con.execute(
                "INSERT INTO mrs(repo,iid,head_sha,state,draft,author,title,merge_status,approval,ci_summary,"
                "unresolved_threads,updated_at,last_synced_at,workstream,owner_ack_sha,decided_note,track,track_source,"
                "track_override,source_branch,target_branch,reviewers,linked_item_ids) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r.get("repo", "org-a/project-a"), int(r.get("iid", 1)), r.get("head_sha", "a" * 40),
                    r.get("state", "open"), int(bool(r.get("draft", False))), r.get("author", "alice"),
                    r.get("title", "示例 MR"), r.get("merge_status", "mergeable"), r.get("approval", ""),
                    r.get("ci_summary", "all_passed"), int(r.get("unresolved_threads", 0)),
                    _iso_ms(r.get("updated_ms", now_ms - 3600_000)), now_ms // 1000, "", r.get("owner_ack_sha", ""),
                    r.get("decided_note", ""), r.get("track", "project-a"), r.get("track_source", "rule:test"), "",
                    "feat/test", r.get("target_branch", "main"), r.get("reviewers", ""), "[]",
                ),
            )
        con.commit()
        con.close()

        icon = sqlite3.connect(str(items_db))
        icon.executescript(
            "CREATE TABLE items(uid TEXT,number INTEGER,owner_bot_id TEXT,status TEXT,title TEXT,"
            "wait_event INTEGER,question_event INTEGER,last_activity_at INTEGER,updated_at INTEGER,closed_at INTEGER,close_note TEXT);"
            "CREATE TABLE item_events(id INTEGER PRIMARY KEY,item_uid TEXT,kind TEXT,data TEXT,created_at INTEGER);"
            "CREATE TABLE item_links(item_uid TEXT,kind TEXT,ref TEXT);"
        )
        ev_id = 1000
        for it in items:
            uid = it.get("uid", "uid-" + str(it["num"]))
            wait_event = None
            wait_note = it.get("wait_note", "")
            if wait_note:
                ev_id += 1
                wait_event = ev_id
                wait_ts = int(it.get("wait_ts", now_ms - 3600_000))
                icon.execute("INSERT INTO item_events(id,item_uid,kind,data,created_at) VALUES(?,?,?,?,?)",
                             (ev_id, uid, "status", json.dumps({"note": wait_note}, ensure_ascii=False), wait_ts))
            for text, ts in it.get("comments", []):
                ev_id += 1
                icon.execute("INSERT INTO item_events(id,item_uid,kind,data,created_at) VALUES(?,?,?,?,?)",
                             (ev_id, uid, "commented", json.dumps({"text": text}, ensure_ascii=False), int(ts)))
            for kind, ref in it.get("links", []):
                icon.execute("INSERT INTO item_links(item_uid,kind,ref) VALUES(?,?,?)", (uid, kind, ref))
            icon.execute(
                "INSERT INTO items(uid,number,owner_bot_id,status,title,wait_event,question_event,last_activity_at,updated_at,closed_at,close_note) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (uid, int(it["num"]), it.get("owner_bot_id", "bot"), it.get("status", "working"),
                 it.get("title", ""), wait_event, None, int(it.get("updated_at", now_ms - 3600_000)),
                 int(it.get("updated_at", now_ms - 3600_000)), it.get("closed_at"), ""),
            )
        icon.commit()
        icon.close()
        return ledger_db, items_db

    def _run_build(self, base: Path, ledger_db: Path, items_db: Path, *, workers=None, imp_text: str | None = None,
                   max_bytes: int = 44000, slot: str = "2026-12-30 13:02"):
        snap = base / "snap.json"
        snap.write_text(json.dumps({"timestamp": dt.datetime.now(dt.timezone.utc).isoformat(), "actions_taken": []}), encoding="utf-8")
        imp = base / "improvement.md"
        if imp_text is None:
            imp_text = (
                "> 更新: 2026-12-30 12:13 (+08:00)\n"
                "| 改进项 | 当前阶段 | 关键进展 | A/B 实测指标 | 下一步 |\n|---|---|---|---|---|\n"
                "| 示例改进 | 效果实测(A/B) | 已完成关键进展 | A(改前):1 → B(改后):2 | 完成 |\n"
            )
        imp.write_text(imp_text, encoding="utf-8")
        out = base / "pack.md"
        manifest = base / "manifest.json"
        names = {"bot": "Lead", "planner": "Planner", "jiling": "Utility"}
        with mock.patch.object(self.build, "_bot_names", return_value=names), \
             mock.patch.object(self.build, "_fetch_workers", return_value=(list(workers or []), None)), \
             mock.patch.object(self.build, "_fetch_live", side_effect=AssertionError("unexpected live fallback")), \
             mock.patch.object(self.build.subprocess, "run", side_effect=AssertionError("unexpected subprocess")):
            res = self.build.build_pack(
                str(out), items_db=str(items_db), snapshot_path=str(snap), ledger_db=str(ledger_db),
                improvement_ledger_path=str(imp), manifest_path=str(manifest), slot=slot,
                max_bytes=max_bytes, window_ms=2 * 3600 * 1000,
            )
        self.assertEqual(res["source"], "ledger")
        self.assertEqual(res["cli_tool_calls"], 0)
        return res, out.read_text(encoding="utf-8"), json.loads(manifest.read_text(encoding="utf-8"))

    def _assert_clean_body(self, body: str):
        self.assertIsNone(BANNED_BODY_RE.search(body), BANNED_BODY_RE.search(body))

    # ---------- Module 1: faithful capture / rules / labels ----------
    def test_event_meta_faithful_filters_and_no_slicing(self):
        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.executescript("CREATE TABLE item_events(id INTEGER PRIMARY KEY,item_uid TEXT,kind TEXT,data TEXT,created_at INTEGER);")
        ts = self._now_ms()
        long_90 = "第一句说明当前状态已经同步到线上并完成核查。" + "第二句补充等待验收的时间窗口与回滚边界。" + "第三句确认没有遗漏任何依赖项。"
        self.assertGreaterEqual(len(long_90), 50)
        wave = "等待Lead并行交付 Wave 1 裁剪精简 DEV 包（!14030/!14027）与 Wave 2（W2-1/W2-2）DEV 包"
        cli = "定时 cli-help-cache 联动自动升级研发 CLI 与内嵌 Skill）相关链路待 14:35 复核"
        rows = [
            (1, "u1", "commented", json.dumps({"text": "健康度巡检状态跃迁：working → waiting"}, ensure_ascii=False), ts - 1000),
            (2, "u1", "commented", json.dumps({"text": "@/mnt/agent-session-attachments/a.png"}, ensure_ascii=False), ts - 2000),
            (3, "u1", "commented", json.dumps({"text": "状态变更：working -> waiting"}, ensure_ascii=False), ts - 3000),
            (4, "u1", "commented", json.dumps({"text": cli}, ensure_ascii=False), ts - 4000),
            (5, "u1", "commented", json.dumps({"text": wave}, ensure_ascii=False), ts - 5000),
            (6, "u1", "commented", json.dumps({"text": long_90}, ensure_ascii=False), ts - 6000),
            (7, "u1", "commented", json.dumps({"text": "更早的一条有效评论原文"}, ensure_ascii=False), ts - 7000),
        ]
        con.executemany("INSERT INTO item_events(id,item_uid,kind,data,created_at) VALUES(?,?,?,?,?)", rows)
        wait_note = "[wait:ab-retro|auto=x|check=2026-12-31T09:50+08:00] " + long_90
        meta = self.ledger._item_event_meta(con, "u1", "waiting", wait_note)
        self.assertEqual(meta["wait_note_raw"], long_90)
        self.assertNotIn("[wait:", meta["wait_note_raw"])
        self.assertEqual(meta["summary"], long_90)
        self.assertEqual([e["text"] for e in meta["recent_events"]], [cli, wave, long_90])
        self.assertTrue(all(len(e["time"]) == 11 and e["time"][2] == "-" for e in meta["recent_events"]))
        self.assertEqual(meta["latest_event_id"], 7)
        self.assertTrue(all("健康度巡检" not in e["text"] and "agent-session-attachments" not in e["text"] for e in meta["recent_events"]))
        # attachment pointer with substantive text is not discarded
        con.execute("INSERT INTO item_events(id,item_uid,kind,data,created_at) VALUES(?,?,?,?,?)",
                    (8, "u1", "commented", json.dumps({"text": "@/mnt/file 已收到并完成全部核查，等待实盘复核。"}, ensure_ascii=False), ts - 500))
        meta2 = self.ledger._item_event_meta(con, "u1", "waiting", wait_note)
        self.assertIn("已收到并完成全部核查", meta2["recent_events"][0]["text"])
        self.assertLessEqual(len(meta2["recent_events"]), 3)
        # overlong natural close is not a hard mid-character cut
        long_text = "甲" * 490 + "。" + "乙" * 100
        capped = self.ledger._soft_cap_text(long_text, 480, 500)
        self.assertLessEqual(len(capped), 501)
        self.assertTrue(capped.endswith("…"))
        self.assertIn("。", capped)

    def test_sync_items_alter_idempotent_and_fields(self):
        base = self.tmpdir / "sync_items"
        items = [{
            "num": 389, "status": "waiting", "title": "Pilot 双 Draft 零新增配置收口", "owner_bot_id": "bot",
            "wait_note": "[handoff:auto] 等待复核窗口 2026-12-31 09:50",
            "comments": [("健康度巡检状态跃迁", self._now_ms() - 1000), ("已收到并核对全部内容，等待下一步。", self._now_ms() - 2000)],
            "links": [("dispatch", "ctx_4d68d272a487")],
        }]
        ledger_db, items_db = self._make_dbs(base, items, old_item_meta=True)
        res = self.ledger.sync_items_only(str(ledger_db), items_db=str(items_db))
        self.assertTrue(res["ok"])
        res2 = self.ledger.sync_items_only(str(ledger_db), items_db=str(items_db))
        self.assertTrue(res2["ok"])
        con = sqlite3.connect(str(ledger_db))
        con.row_factory = sqlite3.Row
        cols = {r[1] for r in con.execute("PRAGMA table_info(item_meta)")}
        self.assertIn("wait_note_raw", cols)
        self.assertIn("recent_events_json", cols)
        row = dict(con.execute("SELECT * FROM item_meta WHERE item_id=389").fetchone())
        self.assertEqual(row["track"], "erdos-pilot")
        self.assertEqual(row["track_source"], "rule:erdos-pilot-item")
        self.assertEqual(row["wait_note_raw"], "等待复核窗口 2026-12-31 09:50")
        self.assertEqual(row["latest_summary"], "等待复核窗口 2026-12-31 09:50")
        events = json.loads(row["recent_events_json"])
        self.assertEqual(len(events), 1)
        self.assertIn("已收到并核对全部内容", events[0]["text"])
        # direct bot-items reader uses the same event semantics
        anomalies: list[str] = []
        raw_items, _done = self.build._fetch_items(str(items_db), self._now_ms(), {"bot": "Lead"}, anomalies)
        self.assertEqual(anomalies, [])
        self.assertEqual(raw_items[0]["dispatch_refs"], ["ctx_4d68d272a487"])
        self.assertEqual(raw_items[0]["wait_note_raw"], "等待复核窗口 2026-12-31 09:50")
        self.assertEqual([e["text"] for e in raw_items[0]["recent_events"]], ["已收到并核对全部内容，等待下一步。"])

        # stale item_meta must not overwrite newer live events; explicit clear stays empty;
        # only a real live capture failure falls back to item_meta.
        stale_base = self.tmpdir / "sync_items_stale"
        stale_now = self._now_ms()
        stale_items = [
            {"num": 390, "status": "working", "title": "事项三百九十"},
            {"num": 391, "status": "waiting", "title": "事项三百九十一"},
        ]
        stale_mrs = [{"iid": 14030, "title": "陈旧台账示例 MR", "track": "project-a", "updated_ms": stale_now - 1800_000}]
        ldb2, idb2 = self._make_dbs(stale_base, stale_items, open_mrs=stale_mrs)
        con = sqlite3.connect(str(idb2))
        con.execute("INSERT INTO item_events(id,item_uid,kind,data,created_at) VALUES(?,?,?,?,?)",
                    (100, "uid-390", "commented", json.dumps({"text": "旧事件100"}, ensure_ascii=False), stale_now - 7200_000))
        con.execute("INSERT INTO item_events(id,item_uid,kind,data,created_at) VALUES(?,?,?,?,?)",
                    (102, "uid-391", "status", json.dumps({"note": "[wait:external] 旧等待说明"}, ensure_ascii=False), stale_now - 7200_000))
        con.execute("UPDATE items SET wait_event=102 WHERE number=391")
        con.commit(); con.close()
        self.ledger.sync_items_only(str(ldb2), items_db=str(idb2))
        con = sqlite3.connect(str(ldb2))
        con.execute("UPDATE item_meta SET track='project-a', track_source='rule:test'")
        con.execute("UPDATE mrs SET track='project-a', track_source='rule:test'")
        for iid in (390, 391):
            r = con.execute("SELECT status,wait_kind,wait_until,latest_event_id,linked_mrs FROM item_meta WHERE item_id=?", (iid,)).fetchone()
            linked = json.loads(r[4] or "[]")
            old_fp = "|".join([str(r[0] or ""), str(r[1] or ""), str(r[2] or ""), str(int(r[3] or 0)), ",".join(sorted(str(x) for x in linked))])
            con.execute("INSERT OR REPLACE INTO broadcast_seen(entity_key,entity_kind,section,last_fingerprint,last_shown_slot,last_shown_at,shown_count) VALUES(?,?,?,?,?,?,?)",
                        ("item:" + str(iid), "item", "project-a", old_fp, "2026-12-30 12:02", stale_now - 600_000, 1))
        con.commit(); con.close()
        con = sqlite3.connect(str(idb2))
        con.execute("INSERT INTO item_events(id,item_uid,kind,data,created_at) VALUES(?,?,?,?,?)",
                    (101, "uid-390", "commented", json.dumps({"text": "新事件101"}, ensure_ascii=False), stale_now - 60_000))
        con.execute("INSERT INTO item_events(id,item_uid,kind,data,created_at) VALUES(?,?,?,?,?)",
                    (103, "uid-391", "commented", json.dumps({"text": "新事件103"}, ensure_ascii=False), stale_now - 60_000))
        con.execute("UPDATE items SET status='working', wait_event=NULL WHERE number=391")
        con.commit(); con.close()
        con = sqlite3.connect(str(ldb2))
        row390 = con.execute("SELECT latest_event_id, wait_note_raw FROM item_meta WHERE item_id=390").fetchone()
        row391 = con.execute("SELECT latest_event_id, wait_note_raw FROM item_meta WHERE item_id=391").fetchone()
        con.close()
        self.assertEqual(row390[0], 100)
        self.assertEqual(row391[0], 102)
        self.assertIn("旧等待说明", row391[1])
        res_live, body_live, man_live = self._run_build(stale_base, ldb2, idb2)
        self.assertIn("新事件101", body_live)
        self.assertIn("新事件103", body_live)
        self.assertNotIn("旧等待说明", body_live)
        self.assertGreaterEqual(res_live["window_changed"], 2)
        entries_live = {e["entity_key"]: e for e in man_live["entries"]}
        self.assertEqual(entries_live["item:390"]["fingerprint"].split("|")[3], "101")
        self.assertEqual(entries_live["item:391"]["fingerprint"].split("|")[0], "working")
        self.assertEqual(entries_live["item:391"]["fingerprint"].split("|")[3], "103")
        with mock.patch.object(self.build.MR_LEDGER, "_item_event_meta", side_effect=RuntimeError("live read failed")):
            res_fail, body_fail, man_fail = self._run_build(stale_base, ldb2, idb2)
        self.assertIn("旧事件100", body_fail)
        self.assertIn("旧等待说明", body_fail)
        self.assertGreaterEqual(res_fail["anomalies"], 1)
        entries_fail = {e["entity_key"]: e for e in man_fail["entries"]}
        self.assertEqual(entries_fail["item:390"]["fingerprint"].split("|")[3], "100")

    def test_rules_delta_classifies_four_items(self):
        self.assertEqual(self.delta.get("schema"), "orca.mr_ledger.track_rules_delta.v1")
        add = {r["id"]: r for r in self.delta.get("track_rules_add") or []}
        self.assertEqual(add["erdos-pilot-item"]["keywords_add"], ["Pilot", "SCM 测试包", "双 Draft"])
        self.assertEqual(add["team-ops-item-tools"]["keywords_add"], ["cli-help-cache", "研发 CLI", "自动升级", "内嵌 Skill"])
        cases = [
            ("Pilot 1.6 双 GPU SCM 测试包交割", "erdos-pilot", "rule:erdos-pilot-item"),
            ("Pilot 双 Draft 零新增配置收口", "erdos-pilot", "rule:erdos-pilot-item"),
            ("定时 cli-help-cache 联动自动升级本机研发 CLI 与内嵌 Skill", "team-ops", "rule:team-ops-item-tools"),
            ("cli-help-cache 定时链路联动研发 CLI 自动升级与内嵌 Skill 同步", "team-ops", "rule:team-ops-item-tools"),
        ]
        for title, track, source in cases:
            got = self.ledger._classify_item(title, "", "", set())
            self.assertEqual(got, (track, source), title)
        base = self.tmpdir / "rules_four"
        items = [{"num": 389 + i, "status": "waiting", "title": t} for i, (t, _, _) in enumerate(cases)]
        ledger_db, items_db = self._make_dbs(base, items)
        res = self.ledger.sync_items_only(str(ledger_db), items_db=str(items_db))
        self.assertEqual(res["unclassified_items"], 0)
        self.assertEqual(res["unclassified_mrs"], 0)

    def test_resolve_deferred_mr_labels(self):
        now_ms = self._now_ms()
        mr = {"repo": "org-a/project-a", "iid": 10, "num": 10, "head_sha": "a" * 40, "updated_ms": now_ms - 3600_000}
        key = "org-a/project-a#10"
        base = {"status": "waiting", "item_id": 42, "wait_shas": "{}", "wait_ts": now_ms + 3600_000}
        r = self.ledger.resolve_deferred_mr(mr, {key: [dict(base, wait_kind="owner-deferred", wait_until="2027-01-02T09:00:00+08:00")]}, now_ms)
        self.assertEqual(r["kind"], "owner-deferred")
        self.assertEqual(r["label"], "暂缓至01-02 09:00")
        self.assertEqual(r["item_id"], 42)
        self.assertNotIn("#", r["label"])
        r = self.ledger.resolve_deferred_mr(mr, {key: [dict(base, wait_kind="external-approval", wait_until="2027-01-02T09:00:00+08:00")]}, now_ms)
        self.assertEqual(r["label"], "外批至01-02 09:00")
        self.assertEqual(r["item_id"], 42)
        r = self.ledger.resolve_deferred_mr(mr, {key: [dict(base, wait_kind="", decided_note="已决定")]}, now_ms)
        self.assertEqual(r["label"], "已决")
        self.assertEqual(r["item_id"], 42)

    # ---------- Module 2: workers / rendering / sanitizer / budget ----------
    def test_worker_parse_env_strip_fallback_and_dispatch_binding(self):
        now_ms = self._now_ms()
        raw = [{
            "state": "working", "dispatchId": "ctx_4d68d272a487",
            "title": "scope:medium review:none tier:T2|action:A2|m:fast-model-max 千川 BS=18/38/58 L20 纯三版本 110 ms 压测",
            "source": {"title": "scope:medium 千川多 BS 对照"},
            "startedAt": now_ms - 5400_000,
        }, {"state": "done", "dispatchId": "ctx_old", "title": "已完成 Worker"}]
        workers = self.build._parse_worker_items(raw, "Planner", now_ms)
        self.assertEqual(len(workers), 1)
        w = workers[0]
        self.assertEqual(w["dispatch_id"], "ctx_4d68d272a487")
        self.assertIn("千川 BS=18/38/58", w["title"])
        self.assertNotIn("scope:", w["title"])
        self.assertNotIn("action:", w["title"])
        summary = self.build._worker_for_item(362, "千川多 BS 三版本对照实测", workers, ["ctx_4d68d272a487"], now_ms)
        self.assertIn("活跃Worker:", summary)
        self.assertIn("千川 BS=18/38/58", summary)
        self.assertIn("Planner", summary)
        self.assertIn("已跑1.5h", summary)
        self.assertNotIn("ctx_", summary)
        self.assertNotIn("scope:", summary)
        # secondary title compatibility path still works for old tasks
        legacy = self.build._parse_worker_items([{"state": "working", "dispatchId": "ctx_legacy", "title": "Item 12 兼容旧任务", "startedAt": now_ms - 600_000}], "Lead", now_ms)
        self.assertIn("兼容旧任务", self.build._worker_for_item(12, "x", legacy, [], now_ms))

        # _fetch_workers strips session/token env, then falls back to default env without crashing
        calls = []
        seen_env = []
        def fake_sh(cmd, end, cap=15.0, env=None):
            calls.append((list(cmd), env))
            if env is not None:
                seen_env.append(dict(env))
                if cmd[5] == "Lead":
                    return 1, "", "A bot can reach only its own work"
                return 0, json.dumps({"result": {"items": [{"state": "working", "dispatchId": "ctx_" + cmd[5], "title": "scope:small " + cmd[5] + " 主题", "startedAt": now_ms - 3600_000}]}}, ensure_ascii=False), ""
            return 0, json.dumps({"result": {"items": [{"state": "working", "dispatchId": "ctx_fallback", "title": "回退主题", "startedAt": now_ms - 1800_000}]}}, ensure_ascii=False), ""
        with mock.patch.dict(os.environ, {"ORCA_BOT_TOOLS_TOKEN": "secret", "ORCA_AGENT_SESSION_ID": "sid", "ORCA_AGENT_SESSION_SPAWN_TOKEN": "spawn", "PATH": os.environ.get("PATH", "")}), \
             mock.patch.object(self.build, "_sh", side_effect=fake_sh):
            ws, err = self.build._fetch_workers(time.monotonic() + 30, now_ms)
        self.assertIsNone(err)
        self.assertTrue(seen_env)
        for env in seen_env:
            for k in ("ORCA_BOT_TOOLS_TOKEN", "ORCA_AGENT_SESSION_ID", "ORCA_AGENT_SESSION_SPAWN_TOKEN"):
                self.assertNotIn(k, env)
        self.assertGreaterEqual(len(calls), 3)
        self.assertEqual(len(ws), 3)
        self.assertTrue(any(w["title"] == "回退主题" for w in ws))
        # both env attempts fail -> anomaly reported, no crash
        with mock.patch.object(self.build, "_sh", return_value=(1, "", "signed out")):
            ws2, err2 = self.build._fetch_workers(time.monotonic() + 30, now_ms)
        self.assertEqual(ws2, [])
        self.assertIn("workers采集失败", err2 or "")

    def test_full_and_compact_render_readable_no_internal_ids(self):
        now_ms = self._now_ms()
        lim = dict(self.build._limit_levels()[0])
        lim["_now_ms"] = now_ms
        recent = [
            {"time": "12-30 12:31", "text": "本事项 L20 纯三版本 110 ms 压测仍在跑，出数后立刻汇报。"},
            {"time": "12-30 11:32", "text": "顺同步 CLI 自动升级 + cache 刷新，本事项继续专注 L20 纯三版本 110 ms 实测。"},
        ]
        worker = "活跃Worker: 千川 BS=18/38/58 L20 纯三版本 110 ms 压测 (Planner, 已跑1.7h)"
        it = self._item(
            362, status="working", state_state="new", title_raw="[scope:medium] 千川多 BS（18/38/58）三版本对照实测（Item 362）",
            wait_note_raw="等待 L20 纯三版本 110 ms 压测出数；", recent_events=recent,
            worker_summary=worker, latest_summary="等待 L20 纯三版本 110 ms 压测出数；",
            linked_mrs=["org-a/project-a#14030"], diff=["新进展"], next_step="出数后回报",
            blocker="", bot="Planner",
        )
        line = self.build._render_full_item(it, lim)
        self.assertIn("千川多 BS（18/38/58）三版本对照实测", line)
        self.assertIn("进行中", line)
        self.assertIn("Planner", line)
        self.assertIn("活跃Worker: 千川 BS=18/38/58", line)
        self.assertIn("已跑1.7h", line)
        self.assertIn("等待 L20 纯三版本 110 ms 压测出数", line)
        self.assertIn("[12-30 12:31]", line)
        self.assertIn("L20 纯三版本 110 ms 压测仍在跑", line)
        self.assertIn("CLI 自动升级", line)
        self.assertIn("mt!14030", line)
        self._assert_clean_body(line)

        compact_it = self._item(
            317, status="waiting", state_state="same", title_raw="未变化事项完整可读标题（Item 317）",
            wait_note_raw="等待外部评审回复，预计明早复核。", linked_mrs=["org-a/project-a#301"], age="12.0h",
        )
        compact_mr = self._mr(301, state_state="same")
        compact_links = {"owned": {317: [compact_mr]}, "secondary": {317: []}, "unmatched": {317: []}}
        lines = self.build._render_compact_item_lines([compact_it], lim, compact_links, now_ms, set())
        self.assertEqual(len(lines), 1)
        text, ents = lines[0]
        self.assertIn("未变化事项完整可读标题", text)
        self.assertIn("等待中", text)
        self.assertIn("Lead", text)
        self.assertIn("已等待12.0h", text)
        self.assertIn("等待外部评审回复，预计明早复核。", text)
        self.assertIn("mt!301", text)
        self.assertNotIn("(waiting,", text)
        self._assert_clean_body(text)
        self.assertIn("item:317", [e["entity_key"] for e in ents])

        # sanitizer preserves legitimate MR / URL while removing internal ids and dispatch labels
        raw = "见Item 15（Item 16）(Item 17) #99 id:42 dispatch_id=ctx_abc [scope:medium] 修复 repo!123 https://code.vendor.org/org-a/project-a/merge_requests/135 与 mt!135"
        cleaned = self.build._sanitize_human_text(raw)
        self._assert_clean_body(cleaned)
        for keep in ("repo!123", "https://code.vendor.org/org-a/project-a/merge_requests/135", "mt!135", "修复"):
            self.assertIn(keep, cleaned)
        cleaned_imp = self.improve.clean("见Item 15（Item 16） #99 id:42 修复 repo!123 https://code.vendor.org/x/y/merge_requests/9")
        self.assertIsNone(re.search(r"(?i)Item\s*#?\d+|#\s*\d+|id\s*[:=：]\s*\d", cleaned_imp))
        self.assertIn("repo!123", cleaned_imp)
        self.assertIn("https://code.vendor.org/x/y/merge_requests/9", cleaned_imp)
        # external issue chains, backup paths and itemN filenames survive both cleaners;
        # real internal Item/#N/id:N references are still removed.
        ext = ("Issue #28/#29/#30/#31 修复；备份 ~/.orca/backups/item391-20261230/；"
               "日志 ops_telemetry.jsonl.bak.item305.20261229；repo!123 "
               "https://code.vendor.org/x/y/merge_requests/9#note_42 mt!135")
        ext_keep = ("Issue #28/#29/#30/#31", "~/.orca/backups/item391-20261230/",
                    "ops_telemetry.jsonl.bak.item305.20261229", "repo!123",
                    "https://code.vendor.org/x/y/merge_requests/9#note_42", "mt!135")
        mixed = "见Item 15（Item 16）(Item 17) Item 401 #99 id:42 " + ext
        for cleaner in (self.build._sanitize_human_text, self.improve.clean):
            out = cleaner(mixed)
            for keep in ext_keep:
                self.assertIn(keep, out)
            for gone in ("Item 15", "Item 16", "Item 17", "Item 401", "#99", "id:42"):
                self.assertNotIn(gone, out)

    def test_build_pack_end_to_end_budget_manifest_and_clean_body(self):
        base = self.tmpdir / "e2e"
        now_ms = self._now_ms()
        mainline = "本事项 L20 纯三版本 110 ms 压测仍在跑，出数后立刻汇报。"
        cli_side = "顺同步 CLI 自动升级 + cache 刷新，本事项继续专注 L20 纯三版本 110 ms 实测。"
        items = [
            {
                "num": 362, "status": "working", "title": "千川多 BS（18/38/58）三版本对照实测与 perf_platform Perf 筹备",
                "comments": [("健康度巡检状态跃迁", now_ms - 600_000), ("@/mnt/a.png", now_ms - 500_000), (mainline, now_ms - 300_000), (cli_side, now_ms - 200_000)],
                "links": [("dispatch", "ctx_4d68d272a487"), ("pr", "org-a/project-a!14030")],
            },
            {
                "num": 10, "status": "waiting", "title": "未变化等待事项完整可读标题（Item 10）",
                "wait_note": "[wait:external|check=2026-12-31T09:50+08:00] 等待外部评审回复，预计明早复核。",
                "links": [("pr", "org-a/project-a!301")],
            },
            {
                "num": 11, "status": "needs_you", "title": "[scope:small] 待 Owner 确认的完整可读标题（Item 11）",
                "wait_note": "等待 Owner 拍板后继续。",
            },
        ]
        open_mrs = [
            {"iid": 14030, "title": "千川 L20 三版本对照 MR", "track": "project-a", "updated_ms": now_ms - 1800_000, "ci_summary": "all_passed"},
            {"iid": 301, "title": "未变化等待事项关联 MR", "track": "project-a", "updated_ms": now_ms - 3600_000},
        ]
        merged_mrs = [{"iid": 203, "title": "近24h合入示例（Item 203）", "state": "merged", "track": "project-a", "updated_ms": now_ms - 1800_000}]
        ledger_db, items_db = self._make_dbs(base, items, open_mrs=open_mrs, merged_mrs=merged_mrs)
        # add a closed item for 结案事项 sanitization
        con = sqlite3.connect(str(items_db))
        con.execute("INSERT INTO items(uid,number,owner_bot_id,status,title,wait_event,question_event,last_activity_at,updated_at,closed_at,close_note) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    ("uid-99", 99, "bot", "done", "近24h结案事项可读标题（Item 99）", None, None, now_ms - 3600_000, now_ms - 3600_000, now_ms - 3600_000, ""))
        con.commit(); con.close()
        self.ledger.sync_items_only(str(ledger_db), items_db=str(items_db))
        # all fixture items/MRs are already trackable; set deterministic tracks after sync
        con = sqlite3.connect(str(ledger_db))
        con.execute("UPDATE item_meta SET track='project-a', track_source='rule:test' WHERE item_id IN (362,10,11,99)")
        con.execute("UPDATE mrs SET track='project-a', track_source='rule:test'")
        con.commit(); con.close()
        workers = [{"dispatch_id": "ctx_4d68d272a487", "bot": "Planner", "title": "千川 BS=18/38/58 L20 纯三版本 110 ms 压测", "source_title": "", "started_ms": now_ms - 5400_000, "started": now_ms - 5400_000, "age": "1.5h"}]
        res, body, manifest = self._run_build(base, ledger_db, items_db, workers=workers)
        self.assertLessEqual(res["bytes"], 44000)
        self.assertEqual(res["truncated_count"], 0)
        self.assertEqual(res["budget_dropped"], 0)
        self.assertEqual(res["unclassified"], 0)
        self.assertEqual(res["workers"], 1)
        self._assert_clean_body(body)
        for token in ("千川多 BS（18/38/58）三版本对照实测", "活跃Worker: 千川 BS=18/38/58", "已跑1.5h", mainline, cli_side,
                      "未变化等待事项完整可读标题", "等待外部评审回复，预计明早复核。", "mt!301",
                      "待 Owner 确认的完整可读标题", "等待 Owner 拍板后继续。", "近24h合入示例", "结案事项:", "近24h结案事项可读标题"):
            self.assertIn(token, body)
        self.assertNotIn("(Item 10)", body)
        self.assertNotIn("(Item 11)", body)
        self.assertNotIn("(Item 99)", body)
        self.assertNotIn("(Item 203)", body)
        keys = {e["entity_key"] for e in manifest["entries"]}
        for key in ("item:362", "item:10", "item:11", "mr:org-a/project-a!14030", "mr:org-a/project-a!301"):
            self.assertIn(key, keys)
        # seed seen with manifest fingerprints for the unchanged waiting item and its MR; rerun remains readable
        con = sqlite3.connect(str(ledger_db))
        for e in manifest["entries"]:
            if e["entity_key"] in ("item:10", "mr:org-a/project-a!301"):
                con.execute("INSERT OR REPLACE INTO broadcast_seen(entity_key,entity_kind,section,last_fingerprint,last_shown_slot,last_shown_at,shown_count) VALUES(?,?,?,?,?,?,?)",
                            (e["entity_key"], e["entity_kind"], e["section"], e["fingerprint"], "2026-12-30 12:02", now_ms - 3600_000, 1))
        con.commit(); con.close()
        res2, body2, manifest2 = self._run_build(base, ledger_db, items_db, workers=workers)
        self.assertLessEqual(res2["bytes"], 44000)
        self.assertEqual(res2["truncated_count"], 0)
        self._assert_clean_body(body2)
        self.assertIn("未变化等待事项完整可读标题", body2)
        self.assertIn("等待外部评审回复，预计明早复核。", body2)
        self.assertIn("mt!301", body2)
        self.assertIn("item:10", {e["entity_key"] for e in manifest2["entries"]})
        # dense overflow notice / display_by_key are sanitized too; synthetic open MR keeps
        # the ledger path active and the shared _run_build guard forbids live fallback.
        dense = []
        for i in range(30):
            dense.append({"num": 500 + i, "status": "working", "title": "密集活跃事项标题" + str(i) + "（Item " + str(500 + i) + "）" + "详细说明" * 8})
        base_dense = self.tmpdir / "dense"
        ldb, idb = self._make_dbs(base_dense, dense, open_mrs=[{"iid": 9001, "title": "密集预算合成 MR", "track": "project-a", "updated_ms": now_ms - 1800_000}])
        self.ledger.sync_items_only(str(ldb), items_db=str(idb))
        con = sqlite3.connect(str(ldb)); con.execute("UPDATE item_meta SET track='project-a', track_source='rule:test'"); con.commit(); con.close()
        resd, bodyd, _md = self._run_build(base_dense, ldb, idb, max_bytes=3000)
        self.assertEqual(resd["source"], "ledger")
        self.assertEqual(resd["cli_tool_calls"], 0)
        self.assertEqual(resd["open_mrs"], 1)
        self.assertEqual(resd["max_bytes"], 3000)
        self.assertGreater(resd["budget_dropped"], 0)
        self.assertLessEqual(resd["bytes"], 3000)
        self._assert_clean_body(bodyd)

    def test_compact_owned_mr_state_watermark_and_full_overview(self):
        now_ms = self._now_ms()
        lim = dict(self.build._limit_levels()[0])
        lim["_now_ms"] = now_ms
        changed_mr = self._mr(
            301, state_state="changed", diff=["新提交", "CI绿→红", "可合→冲突"],
            conflict=True, mergeable=False, merge_status="conflict",
            ci_summary="some_failed", ci_failed=2, updated_ms=now_ms - 60_000,
        )
        owner = self._item(20, status="waiting", state_state="same", title_raw="紧凑等待事项", age="1.0h",
                           linked_mrs=["org-a/project-a#301"])
        key = "org-a/project-a#301"
        links = {
            "rows_by_key": {key: changed_mr},
            "covered_keys": {key},
            "owned": {20: [changed_mr], 21: []},
            "secondary": {20: [], 21: [(changed_mr, 20)]},
            "unmatched": {20: [], 21: []},
        }
        text, ents = self.build._render_compact_item_lines([owner], lim, links, now_ms, set())[0]
        for token in ("mt!301", "冲突", "CI红(2)", "变:新提交", "CI绿→红", "可合→冲突"):
            self.assertIn(token, text)
        self.assertIn("mr:org-a/project-a!301", [e["entity_key"] for e in ents])
        text_ex, ents_ex = self.build._render_compact_item_lines([owner], lim, links, now_ms, {key})[0]
        self.assertNotIn("mt!301", text_ex)
        self.assertNotIn("mr:org-a/project-a!301", [e["entity_key"] for e in ents_ex])
        ancient = self._mr(999, repo="org-a/torch", ancient=True, state_state="changed", diff=["新提交"])
        links_ancient = self.build._build_mr_links([ancient], [self._item(22, status="waiting", state_state="same", linked_mrs=["org-a/torch#999"])])
        owned_txt, secondary_txt, unmatched_txt, ents_an = self.build._item_mr_parts(
            self._item(22, status="waiting", state_state="same", linked_mrs=["org-a/torch#999"]), links_ancient, now_ms, set()
        )
        self.assertEqual((owned_txt, secondary_txt, unmatched_txt), ("", "", ""))
        self.assertEqual([e["entity_key"] for e in ents_an], ["item:22"])

        base = self.tmpdir / "compact_mr"
        old_ts = now_ms - 3 * 3600_000
        items = [
            {"num": 20, "status": "waiting", "title": "等待中事项二十", "wait_note": "[wait:external] 等待外部评审回复",
             "wait_ts": old_ts, "links": [("pr", "org-a/project-a!301")]},
            {"num": 21, "status": "waiting", "title": "等待中事项二十一", "wait_note": "[wait:external] 同样等待外部回复",
             "wait_ts": old_ts, "links": [("pr", "org-a/project-a!301")]},
        ]
        open_mrs = [{"iid": 301, "title": "关联 MR 标题", "track": "project-a", "head_sha": "a" * 40,
                     "ci_summary": "all_passed", "merge_status": "mergeable", "updated_ms": old_ts}]
        ldb, idb = self._make_dbs(base, items, open_mrs=open_mrs)
        self.ledger.sync_items_only(str(ldb), items_db=str(idb))
        con = sqlite3.connect(str(ldb))
        con.execute("UPDATE item_meta SET track='project-a', track_source='rule:test'")
        con.execute("UPDATE mrs SET track='project-a', track_source='rule:test'")
        con.commit(); con.close()
        res0, body0, man0 = self._run_build(base, ldb, idb)
        self.assertTrue(res0["full_overview"])
        self.assertNotIn("等待说明:", body0)
        for token in ("mt!301", "CI绿", "关联MR:"):
            self.assertIn(token, body0)
        mr0 = [e for e in man0["entries"] if e["entity_key"] == "mr:org-a/project-a!301"]
        self.assertEqual(len(mr0), 1)
        m0 = self.ledger.mark_broadcast(str(ldb), manifest_path=str(base / "manifest.json"), slot="2026-12-30 13:02")
        self.assertTrue(m0["ok"])
        con = sqlite3.connect(str(ldb))
        con.execute("UPDATE mrs SET head_sha=?, ci_summary=?, merge_status=?, updated_at=?, last_synced_at=? WHERE repo=? AND iid=301",
                    ("b" * 40, "some_failed(2)", "conflict", _iso_ms(now_ms), now_ms // 1000, "org-a/project-a"))
        con.commit(); con.close()
        res1, body1, man1 = self._run_build(base, ldb, idb)
        self.assertFalse(res1["full_overview"])
        self.assertNotIn("等待说明:", body1)
        for token in ("mt!301", "冲突", "CI红(2)", "新提交", "CI绿→红", "可合→冲突", "另关联:", "见本表该MR"):
            self.assertIn(token, body1)
        self.assertEqual(body1.count("mt!301("), 1)
        mr1 = [e for e in man1["entries"] if e["entity_key"] == "mr:org-a/project-a!301"]
        self.assertEqual(len(mr1), 1)
        self.assertNotEqual(mr1[0]["fingerprint"], mr0[0]["fingerprint"])
        m1 = self.ledger.mark_broadcast(str(ldb), manifest_path=str(base / "manifest.json"), slot="2026-12-30 14:02")
        self.assertTrue(m1["ok"])
        res2, body2, man2 = self._run_build(base, ldb, idb)
        for token in ("mt!301", "冲突", "CI红(2)"):
            self.assertIn(token, body2)
        self.assertNotIn("变:", body2)
        mr2 = [e for e in man2["entries"] if e["entity_key"] == "mr:org-a/project-a!301"]
        self.assertEqual(mr2[0]["fingerprint"], mr1[0]["fingerprint"])

    # ---------- Module 3: improvement ledger ----------
    def test_improvement_render_five_columns_independent_complete_and_no_warning(self):
        self.assertEqual(self.improve.DEFAULT_MAX_BYTES, 12000)
        self.assertEqual(self.improve.WIDTHS[0], (None, None, None, None))
        self.assertGreaterEqual(self.improve.WIDTHS[-1][0], 60)
        self.assertGreaterEqual(self.improve.WIDTHS[-1][1], 120)
        self.assertGreaterEqual(self.improve.WIDTHS[-1][2], 120)
        self.assertGreaterEqual(self.improve.WIDTHS[-1][3], 56)
        long_progress = "关键进展" * 80
        long_ab = "A(改前): 1 → B(改后): 2 " + "实测指标" * 60
        data = {"items": [
            {"id": 1, "title": "规划项（Item 1）", "stage": "plan", "plan_note": long_progress, "ab_metrics": "", "next_check": "12-31 09:30验收", "updated_at": "2026-12-30T12:00:00+08:00"},
            {"id": 2, "title": "实测项", "stage": "ab", "apply_note": "已上线", "ab_metrics": long_ab, "next_check": "12-30 14:00验收", "updated_at": "2026-12-30T12:01:00+08:00"},
            {"id": 3, "title": "闭环项", "stage": "verified", "apply_note": "已闭环", "ab_metrics": "", "next_check": "已闭环", "updated_at": "2026-12-30T12:02:00+08:00"},
        ]}
        out = self.tmpdir / "improve_long.md"
        res = self.improve.render(data, str(out), max_bytes=12000, stale_ids=[1, 2])
        text = out.read_text(encoding="utf-8")
        self.assertLessEqual(res["bytes"], 12000)
        self.assertIn("| 改进项 | 当前阶段 | 关键进展 | A/B 实测指标 | 下一步 |", text)
        self.assertNotIn("项滞后待刷新", text)
        self.assertIn("规划项", text)
        self.assertIn("待实测", text)
        self.assertIn(long_progress, text)  # first tier lossless
        self.assertIn(long_ab, text)
        self.assertIn("已闭环(A/B达标)", text)
        # independent columns: plan fallback uses code_note when plan_note missing; verified empty A/B is '-'
        data2 = {"items": [
            {"id": 4, "title": "回退项", "stage": "plan", "code_note": "编码进展", "ab_metrics": "", "next_check": "", "updated_at": "2026-12-30T12:00:00+08:00"},
            {"id": 5, "title": "无AB项", "stage": "verified", "apply_note": "已闭环", "ab_metrics": "", "next_check": "已闭环", "updated_at": "2026-12-30T12:00:00+08:00"},
        ]}
        out2 = self.tmpdir / "improve_short.md"
        self.improve.render(data2, str(out2), max_bytes=12000)
        rows = [ln for ln in out2.read_text(encoding="utf-8").splitlines() if ln.startswith("| 回退项") or ln.startswith("| 无AB项")]
        self.assertEqual(len(rows), 2)
        cells = [[c.strip() for c in ln.strip("|").split("|")] for ln in rows]
        self.assertEqual(cells[0][2], "编码进展")
        self.assertEqual(cells[0][3], "待实测")
        self.assertEqual(cells[0][4], "-")
        self.assertEqual(cells[1][3], "-")
        self.assertEqual(cells[1][2], "已闭环")
        # tightest tier remains readable (no 22-byte floor)
        out3 = self.tmpdir / "improve_dense.md"
        dense = {"items": [
            {"id": 10 + i, "title": "改进项标题" * 8, "stage": "ab", "apply_note": "进展" * 120, "ab_metrics": "A(改前): 1 → B(改后): 2 " + "指标" * 100, "next_check": "12-31 09:30验收", "updated_at": "2026-12-30T12:00:00+08:00"}
            for i in range(15)
        ]}
        self.improve.render(dense, str(out3), max_bytes=12000)
        t3 = out3.read_text(encoding="utf-8")
        self.assertLessEqual(len(t3.encode("utf-8")), 12000)
        self.assertIn("| 改进项 | 当前阶段 | 关键进展 | A/B 实测指标 | 下一步 |", t3)

    def _improve_sync_fixture(self, name: str, ledger_items: list[dict], db_items: list[dict]):
        base = self.tmpdir / name
        base.mkdir(parents=True, exist_ok=True)
        json_path = base / "improvement_ledger.json"
        out_path = base / "improvement_pack.md"
        json_path.write_text(json.dumps({"updated_at": "2026-12-30T12:00:00+08:00", "items": ledger_items}, ensure_ascii=False), encoding="utf-8")
        items_db = base / "items.sqlite"
        con = sqlite3.connect(str(items_db))
        con.executescript(
            "CREATE TABLE items(number INTEGER PRIMARY KEY,status TEXT,updated_at INTEGER,closed_at INTEGER,close_note TEXT,wait_event INTEGER);"
            "CREATE TABLE item_events(id INTEGER PRIMARY KEY,data TEXT,created_at INTEGER);"
        )
        ev = 1
        for it in db_items:
            wait_event = None
            if it.get("wait_note"):
                con.execute("INSERT INTO item_events(id,data,created_at) VALUES(?,?,?)",
                            (ev, json.dumps({"note": it["wait_note"]}, ensure_ascii=False), int(it.get("wait_ts", it.get("updated_at", 0)))))
                wait_event = ev; ev += 1
            con.execute("INSERT INTO items(number,status,updated_at,closed_at,close_note,wait_event) VALUES(?,?,?,?,?,?)",
                        (int(it["number"]), it["status"], int(it["updated_at"]), it.get("closed_at"), it.get("close_note", ""), wait_event))
        con.commit(); con.close()
        args = types.SimpleNamespace(json=str(json_path), out=str(out_path), max_bytes=12000, items_db=str(items_db), ledger_db=str(base / "ledger.sqlite"))
        return args, json_path, out_path

    def test_improvement_sync_standalone_orphan_and_item_newer(self):
        now_ms = self._now_ms()
        old_iso = "2026-12-30T11:04:07+08:00"
        newer_ms = now_ms
        ledger_items = [
            {"id": 8, "title": "standalone 文档项", "item_id": "", "standalone": True, "stage": "ab", "apply_note": "文档已更新", "ab_metrics": "A(改前):1 → B(改后):2", "next_check": "12-31 09:30验收", "updated_at": "2026-12-30T10:56:42+08:00"},
            {"id": 9, "title": "doc_only 周期项", "item_id": "999", "tracking": "doc_only", "stage": "plan", "plan_note": "周期巡检", "next_check": "12-31 09:30验收", "updated_at": "2026-12-30T10:56:42+08:00"},
            {"id": 10, "title": "真实悬空项", "item_id": "", "stage": "plan", "plan_note": "待补", "next_check": "12-31 09:30验收", "updated_at": old_iso},
            {"id": 16, "title": "每日复盘独立对话", "item_id": "381", "stage": "ab", "apply_note": "已Apply", "ab_metrics": "A(改前):1 → B(改后):2", "next_check": "12-31 09:50验收", "updated_at": old_iso},
            {"id": 17, "title": "每日复盘细粒度采集", "item_id": "381", "stage": "ab", "apply_note": "已Apply", "ab_metrics": "A(改前):1 → B(改后):2", "next_check": "12-31 09:50验收", "updated_at": old_iso},
            {"id": 20, "title": "状态漂移项", "item_id": "400", "stage": "plan", "plan_note": "规划", "next_check": "12-31 09:30验收", "updated_at": old_iso},
        ]
        db_items = [
            {"number": 381, "status": "waiting", "updated_at": newer_ms, "wait_note": "[wait:ab-retro|check=2026-12-31T09:50+08:00] 等待 12-31 09:50 验收", "wait_ts": newer_ms - 60_000},
            {"number": 400, "status": "done", "updated_at": newer_ms, "closed_at": newer_ms},
        ]
        args, json_path, _ = self._improve_sync_fixture("imp_sync", ledger_items, db_items)
        res = self.improve.cmd_sync(args)
        stale_ids = {s["id"] for s in res["stale"]}
        reasons = {s["id"]: s["reason"] for s in res["stale"]}
        self.assertNotIn(8, stale_ids)
        self.assertNotIn(9, stale_ids)
        self.assertIn(10, stale_ids)
        self.assertEqual(reasons[10], "orphaned_active_without_item")
        self.assertNotIn(16, stale_ids)
        self.assertNotIn(17, stale_ids)
        self.assertIn(20, stale_ids)
        self.assertEqual(reasons[20], "item_closed_mismatch")
        self.assertIn("| 改进项 | 当前阶段 | 关键进展 | A/B 实测指标 | 下一步 |", (args.out and Path(args.out).read_text(encoding="utf-8")))
        self.assertNotIn("项滞后待刷新", Path(args.out).read_text(encoding="utf-8"))
        # substantive_newer: ordinary comment same window/status is not stale; drift or stage/status mismatch is
        entry = self.improve.parse_ts(old_iso)
        upd = self.improve.ms_ts(newer_ms)
        it16 = ledger_items[3]
        row381 = {"status": "waiting", "updated_at": newer_ms, "wait_note": "[wait:ab-retro|check=2026-12-31T09:50+08:00] 等待验收", "wait_until": ""}
        self.assertFalse(self.improve._substantive_newer(it16, row381, entry, upd))
        row_drift = {"status": "waiting", "updated_at": newer_ms, "wait_note": "等待 2026-12-31 10:30 验收", "wait_until": ""}
        self.assertTrue(self.improve._substantive_newer(it16, row_drift, entry, upd))
        it_code = {"id": 30, "stage": "code", "next_check": "12-31 09:50验收"}
        self.assertTrue(self.improve._substantive_newer(it_code, {"status": "planned", "updated_at": newer_ms}, entry, upd))
        # drift is auto-synced when waiting window differs and DB is newer
        drift_ledger = [{"id": 31, "title": "窗口漂移自动同步", "item_id": "401", "stage": "ab", "apply_note": "已Apply", "ab_metrics": "A(改前):1 → B(改后):2", "next_check": "12-30 03:00验收", "updated_at": old_iso}]
        drift_db = [{"number": 401, "status": "waiting", "updated_at": newer_ms, "wait_note": "等待 2026-12-31 09:50 验收", "wait_ts": newer_ms - 60_000}]
        args2, jp2, _ = self._improve_sync_fixture("imp_drift", drift_ledger, drift_db)
        res2 = self.improve.cmd_sync(args2)
        self.assertTrue(res2["changed"])
        self.assertIn(31, res2["synced_active"])
        saved = json.loads(jp2.read_text(encoding="utf-8"))
        self.assertEqual(saved["items"][0]["next_check"], "12-31 09:50验收")
        self.assertEqual(res2["stale"], [])

    # ---------- Module 5: prompt doc ----------
    def test_prompt_doc_complete_deployable_and_diff(self):
        text = TEMPLATE_PATH.read_text(encoding="utf-8")
        for token in (
            "5de10395", "557bc92f", "NO_REPLY", "fast-model:max",
            "| 改进项 | 当前阶段 | 关键进展 | A/B 实测指标 | 下一步 |",
            "A→B", "待实测", "见本表该MR", "见本表该MR",
            "[project-a!135](https://code.vendor.org/org-a/project-a/merge_requests/135)",
            "千川", "110 ms", "Worker", "语义筛选", "旧→新差异摘要",
            "1. 运行 1 次预采脚本", "3. 运行 1 次投递脚本",
        ):
            self.assertIn(token, text)
        self.assertEqual(text.count("1. 运行 1 次预采脚本"), 2)
        self.assertEqual(text.count("3. 运行 1 次投递脚本"), 2)
        self.assertNotIn("/home/", text)
        self.assertIsNone(re.search(r"见\s*Item\s*#?\d+|Item\s*#?\d+|#\s*\d+|id\s*[:=：]\s*\d", text))


if __name__ == "__main__":
    unittest.main()
