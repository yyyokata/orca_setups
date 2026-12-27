import datetime as dt
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["ORCA_LOCAL_PROFILE"] = "/nonexistent/orca-local-profile.json"
SPEC = importlib.util.spec_from_file_location(
    "collect_daily_facts", Path(__file__).parents[1] / "collect_daily_facts.py"
)
facts = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(facts)


class DailyFactsStep4Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects = self.root / "projects"
        self.project = self.projects / "test-bot"
        self.project.mkdir(parents=True)
        self.bot_dir = self.root / "bot"
        self.bot_dir.mkdir()
        self.bot_dirs = [("utility", self.bot_dir, "test-bot")]
        self.bot_label = "utility"

    def transcript(self, sid, body, title=""):
        rows = [
            {"type": "custom-title", "customTitle": title},
            {"type": "user", "message": {"content": body}},
            {"type": "user", "message": {"content": "Item #999 unrelated later"}},
        ]
        path = self.project / (sid + ".jsonl")
        path.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
        return path

    def test_primary_reference_equivalence_classes(self):
        for value, expected in [
            ("Item #162 and MR !10042", "Item #162"),
            ("item 162", "Item #162"),
            ("#162", "Item #162"),
            ("MR !10042", "MR !10042"),
            ("https://host/project/merge_requests/10042", "MR !10042"),
            ("daily chat", None),
            ("src/item162.py", None),
        ]:
            with self.subTest(value=value):
                self.assertEqual(facts.primary_work_ref(value), expected)

    def test_first_turn_strips_memory_and_uses_subject(self):
        path = self.transcript(
            "first",
            "<system-reminder>MEMORY Item #666</system-reminder>\n"
            "──── From: ORCA ──── Subject: MR !10042 fix\nbody Item 162",
        )
        _, body, _ = facts.first_session_context(path)
        self.assertEqual(facts.primary_work_ref(body), "MR !10042")
        path = self.transcript(
            "worker",
            "You are working inside Orca, a multi-agent IDE.\n"
            "=== TASK ===\nItem 162: do work and compare MR !10042",
        )
        _, body, _ = facts.first_session_context(path)
        self.assertEqual(facts.primary_work_ref(body), "Item #162")
        self.transcript(
            "coordinator",
            "You are working inside Orca, a multi-agent IDE.\n"
            "Your coordinator's Orca session ID is: orca_session_id:chat-owner\n"
            "=== TASK ===\nItem 162",
        )
        other_project = self.projects / "repo-worker"
        other_project.mkdir()
        (self.project / "coordinator.jsonl").rename(other_project / "coordinator.jsonl")
        with patch.object(facts, "CLAUDE_PROJECTS_DIR", self.projects), patch.object(
            facts, "BOT_DIRS", self.bot_dirs
        ):
            contexts = facts.collect_cost_context(
                {"coordinator": {}},
                [{"bot": "utility", "chats": [{"id": "chat-owner", "title": "Home"}]}],
                {"utility": [{"number": 162, "status": "in_progress"}]},
            )
        self.assertEqual(
            (contexts["coordinator"]["bot"], contexts["coordinator"]["status"]),
            ("utility", "Active"),
        )

    def test_attribution_no_double_count_unallocated_reconciles(self):
        self.transcript("a", "MR !10042 other reference", title="Item 162 Step 4")
        self.transcript("b", "MR !10042 and Item #162")
        self.transcript("c", "daily chat")
        self.transcript("d", "no number", title="Single topic")
        self.transcript("e", "no number", title="Home")
        sessions = {sid: {"cost": cost, "calls": 2} for sid, cost in zip("abcde", [2.0, 3.0, 1.0, 4.0, 5.0])}
        items = {
            "utility": [
                {"number": 162, "status": "in_progress", "chat": {"title": "Item 162 Step 4"}},
                {"number": 10, "status": "done", "chat": {"title": "Single topic"}},
                {"number": 20, "status": "done", "chat": {"title": "Home", "kind": "home"}},
            ]
        }
        states = [
            {
                "bot": "utility",
                "chats": [
                    {"id": "chat1", "title": "Item 162 Step 4"},
                    {"id": "chat2", "title": "Single topic"},
                ],
            }
        ]
        with patch.object(facts, "CLAUDE_PROJECTS_DIR", self.projects), patch.object(
            facts, "BOT_DIRS", self.bot_dirs
        ):
            contexts = facts.collect_cost_context(sessions, states, items)
        result = facts.build_item_mr_costs({"sessions": sessions, "total_cost": 15.0}, contexts)
        self.assertEqual((result["allocated"], result["unallocated"], result["total"]), (9.0, 6.0, 15.0))
        self.assertEqual(sum(r["sessions"] for r in result["rows"]), 3)
        self.assertEqual(sum(r["calls"] for r in result["rows"]), 6)
        self.assertEqual(next(r for r in result["rows"] if r["key"] == "Item #162")["status"], "Active")
        self.assertEqual(next(r for r in result["rows"] if r["key"] == "Item #10")["status"], "Done")
        self.assertEqual(contexts["b"]["key"], "MR !10042")
        rendered = "\n".join(facts.render_item_mr_costs(result))
        self.assertIn("### 3.3", rendered)
        self.assertIn("$6.0000", rendered)

    def test_top15_omitted_still_in_total_and_no_session(self):
        sessions = {str(n): {"cost": 1.0, "calls": 1} for n in range(20)}
        sessions["(no-session)"] = {"cost": 0.5, "calls": 1}
        contexts = {str(n): {"key": f"Item #{n}", "bot": "utility"} for n in range(20)}
        result = facts.build_item_mr_costs({"sessions": sessions, "total_cost": 20.5}, contexts)
        lines = facts.render_item_mr_costs(result)
        self.assertEqual(sum(line.startswith("| Item #") for line in lines), 15)
        self.assertEqual((result["allocated"], result["unallocated"]), (20.0, 0.5))
        self.assertIn("additional keys omitted", "\n".join(lines))

    def docs(self, soul, memory):
        (self.bot_dir / "SOUL.md").write_text(soul, encoding="utf-8")
        (self.bot_dir / "MEMORY.md").write_text(memory, encoding="utf-8")

    def test_ssot_clean_and_historical_retired_roster(self):
        pointer = "shared-rules/INDEX.md\n"
        self.docs(
            pointer + "3-Bot team\nMagpie v2.0\n",
            pointer + "2026-12-27 coder retired; now 3-Bot.\n",
        )
        result = facts.scan_ssot_drift(self.bot_dirs)
        self.assertEqual(result["findings"], [])
        self.assertIn("✅ 3-Bot SSOT dumb-pointer zero drift", "\n".join(facts.render_ssot_drift(result)))

    def test_ssot_version_roster_pointer_and_size(self):
        pointer = "shared-rules/INDEX.md\n"
        self.docs(
            pointer + "Review protocol v1.3\nv2.0 SSOT\n4 Bot / coder\n",
            "x" * 8193,
        )
        result = facts.scan_ssot_drift(self.bot_dirs)
        reasons = [f["reason"] for f in result["findings"]]
        self.assertEqual(reasons.count("version"), 2)
        self.assertIn("outdated roster", reasons)
        self.assertIn("missing pointer", reasons)
        self.assertIn("size", reasons)
        version = next(f for f in result["findings"] if f["reason"] == "version")
        self.assertEqual(version["line"], 2)
        self.assertIn("SOUL.md:2", "\n".join(facts.render_ssot_drift(result)))

    def test_ssot_missing_file_and_undated_roster_are_not_clean(self):
        self.docs("shared-rules/INDEX.md\ncoder role\n", "shared-rules/INDEX.md\n")
        result = facts.scan_ssot_drift(self.bot_dirs)
        self.assertEqual([f["reason"] for f in result["findings"]], ["outdated roster"])

    def stage_item(self, uid, number, title="Stage item", status="in_progress", bot=None, links=None):
        return {
            "uid": uid,
            "number": number,
            "title": title,
            "status": status,
            "owner": {"name": bot or self.bot_label},
            "links": links or [],
        }

    def stage_db(self, rows):
        import sqlite3

        path = self.root / "orchestration.db"
        if path.exists():
            path.unlink()
        con = sqlite3.connect(str(path))
        try:
            con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, task_title TEXT, display_name TEXT, spec TEXT)")
            con.execute(
                "CREATE TABLE dispatch_contexts ("
                "id TEXT PRIMARY KEY, status TEXT, dispatched_at TEXT, completed_at TEXT, created_at TEXT, "
                "origin_ref TEXT, follow_up_of_dispatch_id TEXT, retry_of_dispatch_id TEXT, task_id TEXT)"
            )
            for row in rows:
                task_id = "task_" + row["id"]
                title = row.get("title", "")
                display_name = row.get("display_name", title)
                con.execute(
                    "INSERT INTO tasks (id, task_title, display_name, spec) VALUES (?, ?, ?, ?)",
                    (task_id, title, display_name, row.get("spec", "")),
                )
                con.execute(
                    "INSERT INTO dispatch_contexts (id, status, dispatched_at, completed_at, created_at, origin_ref, "
                    "follow_up_of_dispatch_id, retry_of_dispatch_id, task_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row["id"],
                        row.get("status", "completed"),
                        row.get("dispatched_at"),
                        row.get("completed_at"),
                        row.get("created_at"),
                        row.get("origin_ref"),
                        row.get("follow_up_of_dispatch_id"),
                        row.get("retry_of_dispatch_id"),
                        task_id,
                    ),
                )
            con.commit()
        finally:
            con.close()
        return str(path)

    def test_stage_classification_boundaries(self):
        cases = [
            # Explicit action conflicts: structural role/current main action first.
            ("[action:A1] 四组修复独立事实包 A B C 先行", "design"),
            ("[action:A0/A1] 本次仅续 A1", "design", True, "# 原 A1/A5，本次仅续 A1"),
            ("A1 续原事实Worker", "design", True, "# A1 续原事实Worker"),
            ("Stage 1 Processor 重构客观事实包", "design", False, "# Stage 1 只读事实采集"),
            ("只读审计：历史修复的冗余边界补丁与测试膨胀排查 action:A3", "review"),
            ("[action:A2] 实测并盘点现有轻量模型复用", "code"),
            ("[action:A2] MR113 定点清理", "code", False,
             "# [action:A2] MR113 原地 A 层清理"),
            ("[action:A1] 最新独立审查事实包", "design"),
            # Item 166/169/171 and R2 A1 continuation / R2 A4 re-review.
            ("审查原则三分类 A2 编码与原生 CI", "code"),
            ("落地 0-Token 脚本每小时效果命中率审查与稳定毕业观察机制", "code"),
            ("落地 项目与本地 4 层无缝同步架构", "code"),
            ("A2实现：盲抽A组P0/P1修复与脱敏收口", "code"),
            ("R2 原 A4：缓存整改增量与三态复核", "review"),
            ("最终格式增量与SHA收口", "review", True,
             "# 最终格式增量收口\n继续你已完成 R1/R2 与单外部线程的独立 A4 上下文/effort；只核当前最后增量"),
            ("R2 A3 盲审复核", "review", True),
            # Review/other/coding boundaries and follow-up structural signal.
            ("A3 盲审", "review"),
            ("独立盲抽复核", "review"),
            ("A3盲审Find：全3 Subject审查盲抽整改", "review", True,
             "# A3 独立全 3 Subject Find 审查任务书"),
            ("修复审查 P1", "rework"),
            ("[review:L2] R2 修复 A4 终裁 11 项 P1", "rework"),
            ("R2 整改与冲突对齐", "rework"),
            ("R2 修复 A4 确认的 P1", "rework"),
            ("修复 A4 确认的 P1", "rework"),
            ("A4已裁定：改码与本地原序重放", "rework", True),
            ("方案调研与拆 Spec", "design"),
            ("评审方案", "design"),
            ("A1 切片打包", "design"),
            ("A2 实现", "code"),
            ("A2 实现", "rework", True),
            ("R2 A2 实现", "rework"),
            ("编码与单测", "code"),
            ("盲抽 A2 实现", "code"),
            ("L2 已放行提交推送", "other"),
            ("清理基线并巡检", "other"),
            ("发布并推送", "other"),
            ("盲抽 B A4清零：精确 lease 推送与原生 CI", "other"),
            ("[action:A2] 原生CI第二次终态回读", "other", True),
            ("普通杂项", "other"),
            # Spec front-header explicit roles and mixed action tags.
            ("累计A3换新接力与96格收口", "review", False,
             "# 累计A3换新接力（不是重做全量）\n[review:L3][action:A3]"),
            ("R2 A3 换新接力与规格收口", "review", True,
             "# 标题\n[review:L3][action:A3] 只读补尾"),
            ("[action:A3/A4] 规格收口与定稿", "review", False),
            ("[action:A1/A2] 独立审阅", "review", False),
            ("独立审阅任务", "review", False, "# 标题\n[action:A1/A2]"),
            ("MR26 CI单常量窄修A3：不重开发现波", "review", True,
             "同Item176原独立 A3继续，仅核测试常量与直接回归，不改代码"),
            ("合并T4最终两P1与117保全 A4规格收口", "review", True,
             "# 原 A4 合并独立 T4 终裁，交最终 A2 唯一规格"),
            ("A3 只读设计", "review", False, "# 标题\n[review:L2][action:A3]"),
            ("Nodus metrics 崩溃独立只读溯源", "review", False,
             "# Nodus metrics 崩溃独立只读溯源\n独立异构只读诊断，新建隔离工作区；不修改代码"),
            ("A1 MR !24 L2 独立审阅", "review", False,
             "# A1 MR !24 L2 独立审阅\n\n你是独立审阅 Worker，不是实现者"),
            ("A2发现五处方案草图差异 请原地只读裁定", "review", True,
             "A2已在固定工作树核对，等待你基于源码纠正前置Spec；不改仓。"),
            # Action A1 keeps design despite object words, R2 and follow-up.
            ("R2 修复事实包续采", "design", True, "# 标题\n[action:A1]"),
            # Long first paragraphs are not metadata or current role declarations.
            ("原作者最小整改", "rework", True,
             "你是原作者，执行最小整改；" + "上游背景。" * 40 + "独立 A4 已 CONFIRMED [action:A3]，新SHA需独立复核"),
            ("Stage 1 事实包", "design", True,
             "# Stage 1 事实包\n你是独立A1事实Worker，不抵独立审阅席；" + "背景引用。" * 40 + "[action:A3]"),
            ("原作者修复", "rework", True,
             "# 原作者修复\n不计入独立审查席位，三名独立审查者已完成"),
            ("原作者修复", "rework", False,
             "# 原作者修复候选 abc0b923ea4ba4dbec2f50d1cf06dd83a16ebf27\n你是原作者"),
            ("原作者修复", "rework", False, "原独立工作区候选 a5f7e08dd884"),
            ("A4 来源措辞核对", "review", True,
             "# 原独立 A4 来源措辞核对\nA5发现差异，引用作者回复"),
            ("独立 L1 只读审阅 全三 Subject", "review"),
            ("窄核验", "review", True, "新强模型只读审阅席，只读不改码"),
            ("CI失败测试期望修正窄核验", "review", True, "原异构gpt A4，仅核一行测试期望"),
            ("13条意见独立核实", "review"),
            ("GC争议定点反证", "review"),
            ("GPU6 双模式修复版 0.0.46815 对称 ABBA 压测与清场", "other"),
            ("同一事实包D补齐四组索引", "design", True),
            ("只读架构设计：最小修复方案", "design"),
            ("真实A0证据与推送前只读门禁，暂不推送", "design", True,
             "本次仅做 A0 客观补证，发布准备"),
            ("先修复后lease推送", "rework"),
            ("[action:A1/A2] 实现代码", "code"),
            # Current main action: background audit/verify must not hide rework.
            ("MR107 缺失注册表副作用与受管兼容链有界核验修复", "rework", True,
             "继续原编码任务，修复后提交。"),
            ("MR107 三方盲审后有界返工", "rework", True, "续原编码上下文。"),
            ("MR107 二轮三方盲审后有界收口返工", "rework", True),
            # Repair plus push/release stays coding side, not other.
            ("MR2 !13945 原生 CI 失败最小修复并 lease 推送", "rework", True),
            ("先修复后CI终态回读", "rework", False),
            ("R1 终裁 P1 最小整改与 lease 推送", "rework", True),
            ("无 rebase 重放对齐并精确 lease 推送", "rework", True),
            ("!12189 R1裁决整改 续原分支 lease 推送", "rework", True),
            ("审计裁决 A2 干净重打与放行", "rework", False,
             "# [action:A2] 干净重打与不改代码送审"),
            # Pure closeout/CI terminal readback remains other, including A2 follow-up.
            ("CI回读（原工作区迁移接续）", "other", True, "# 标题\n[action:A2]"),
            ("模板修复后CI终态与Ready交付续接", "other", True),
            # Independent rewrite and A5 draft.
            ("非 EP CPU 对齐新主线精简重写（!12189）", "code", False,
             "# Coding Worker Task: 非 EP CPU 对齐新主线精简重写"),
            ("A5 五线程作者回复草稿与已裁决证据映射", "other", True,
             "# A5 整理作者回复草稿（不发布）"),
        ]
        for case in cases:
            title, expected = case[0], case[1]
            is_follow_up = case[2] if len(case) > 2 else False
            spec_head = case[3] if len(case) > 3 else ""
            with self.subTest(title=title, is_follow_up=is_follow_up, spec_head=spec_head):
                self.assertEqual(
                    facts.classify_dispatch_stage(
                        title, is_follow_up=is_follow_up, spec_head=spec_head
                    ),
                    expected,
                )

    def test_stage_collect_multi_round_chain(self):
        rows = [
            {"id": "d1", "title": "方案调研与拆 Spec", "display_name": "",
             "dispatched_at": "2026-12-27 01:00:00", "completed_at": "2026-12-27T01:10:00.000Z",
             "origin_ref": "bot-item:uid-a"},
            {"id": "d2", "title": "A2 实现",
             "dispatched_at": "2026-12-27 01:15:00", "completed_at": "2026-12-27T01:35:00.000Z",
             "origin_ref": "bot-item:uid-a"},
            {"id": "d3", "title": "A3 盲审", "follow_up_of_dispatch_id": "d2",
             "dispatched_at": "2026-12-27 01:40:00", "completed_at": "2026-12-27T01:50:00.000Z",
             "origin_ref": "bot-item:uid-a"},
            {"id": "d4", "title": "R2 修复 A4 确认的 P1", "follow_up_of_dispatch_id": "d2",
             "dispatched_at": "2026-12-27 01:55:00", "completed_at": "2026-12-27T02:15:00.000Z",
             "origin_ref": "bot-item:uid-a"},
            {"id": "d5", "title": "R2 A3 盲审复核", "follow_up_of_dispatch_id": "d4",
             "dispatched_at": "2026-12-27 02:20:00", "completed_at": "2026-12-27T02:30:00.000Z",
             "origin_ref": "bot-item:uid-a"},
            {"id": "d6", "title": "L2 已放行提交推送", "follow_up_of_dispatch_id": "d4",
             "dispatched_at": "2026-12-27 02:35:00", "completed_at": "2026-12-27T02:45:00.000Z",
             "origin_ref": "bot-item:uid-a"},
            {"id": "d7", "title": "A2 实现", "follow_up_of_dispatch_id": "d6",
             "dispatched_at": "2026-12-27 02:50:00", "completed_at": "2026-12-27T03:00:00.000Z"},
        ]
        all_items = {self.bot_label: [self.stage_item("uid-a", 171, title="Stage chain item")]}
        db = self.stage_db(rows)
        data = facts.collect_stage_durations("2026-12-27", all_items, db_path=db)
        self.assertEqual(data["source"], "sqlite")
        self.assertEqual((data["settled_count"], data["running_count"], data["invalid_count"], data["unattributed_count"]), (7, 0, 0, 0))
        stages = data["stages"]
        self.assertEqual([stages[k]["dispatches"] for k in facts.STAGE_ORDER], [1, 1, 2, 2, 1])
        self.assertEqual([stages[k]["total_sec"] for k in facts.STAGE_ORDER], [600.0, 1200.0, 1200.0, 1800.0, 600.0])
        self.assertEqual(data["total_active_sec"], 5400.0)
        self.assertAlmostEqual(data["review_code_ratio"], 1.0)
        self.assertAlmostEqual(data["rework_share_pct"], 1800.0 / 5400.0 * 100.0)
        self.assertAlmostEqual(data["avg_active_ratio_pct"], 75.0)
        row = data["items"][0]
        self.assertEqual((row["number"], row["bot"], row["title"], row["status"]), (171, self.bot_label, "Stage chain item", "in_progress"))
        self.assertEqual(row["stages"]["code"], 1200.0)
        self.assertEqual((row["worker_total_sec"], row["wall_span_sec"], row["active_union_sec"], row["wait_gap_sec"]),
                         (5400.0, 7200.0, 5400.0, 1800.0))
        self.assertEqual(row["dispatch_count"], 7)

    def test_stage_db_loads_spec_front_role_and_ignores_deep_body(self):
        rows = [
            {"id": "f1", "title": "累计A3换新接力与96格收口",
             "spec": "# 累计A3换新接力\n[review:L3][action:A3]",
             "dispatched_at": "2026-12-27 03:10:00",
             "completed_at": "2026-12-27T03:20:00.000Z", "origin_ref": "bot-item:uid-s"},
            {"id": "f2", "title": "Stage 1 事实包",
             "spec": "你是独立A1事实Worker，不抵独立审阅席；" + "背景引用。" * 40 + "[action:A3] 独立A4已完成",
             "dispatched_at": "2026-12-27 03:30:00",
             "completed_at": "2026-12-27T03:40:00.000Z", "origin_ref": "bot-item:uid-s"},
            {"id": "f3", "title": "非 EP CPU 对齐新主线精简重写",
             "spec": "# Coding Worker Task: 非 EP CPU 对齐新主线精简重写",
             "dispatched_at": "2026-12-27 03:50:00",
             "completed_at": "2026-12-27T04:00:00.000Z", "origin_ref": "bot-item:uid-s"},
        ]
        all_items = {self.bot_label: [self.stage_item("uid-s", 178, title="Spec front item")]}
        data = facts.collect_stage_durations("2026-12-27", all_items, db_path=self.stage_db(rows))
        self.assertEqual(data["settled_count"], 3)
        self.assertEqual(data["stages"]["review"]["dispatches"], 1)
        self.assertEqual(data["stages"]["design"]["dispatches"], 1)
        self.assertEqual(data["stages"]["code"]["dispatches"], 1)
        self.assertEqual(data["stages"]["review"]["total_sec"], 600.0)
        self.assertEqual(data["stages"]["design"]["total_sec"], 600.0)
        self.assertEqual(data["stages"]["code"]["total_sec"], 600.0)

    def test_stage_parallel_interval_union_non_negative_gap(self):
        rows = [
            {"id": "p1", "title": "A2 实现", "dispatched_at": "2026-12-27 04:00:00",
             "completed_at": "2026-12-27T04:30:00.000Z", "origin_ref": "bot-item:uid-p"},
            {"id": "p2", "title": "A3 盲审", "dispatched_at": "2026-12-27 04:10:00",
             "completed_at": "2026-12-27T04:40:00.000Z", "origin_ref": "bot-item:uid-p"},
            {"id": "g1", "title": "A2 实现", "dispatched_at": "2026-12-27 05:00:00",
             "completed_at": "2026-12-27T05:10:00.000Z", "origin_ref": "bot-item:uid-g"},
            {"id": "g2", "title": "A2 实现", "dispatched_at": "2026-12-27 05:30:00",
             "completed_at": "2026-12-27T05:40:00.000Z", "origin_ref": "bot-item:uid-g"},
        ]
        all_items = {self.bot_label: [
            self.stage_item("uid-p", 172, title="Parallel item"),
            self.stage_item("uid-g", 173, title="Gap item"),
        ]}
        data = facts.collect_stage_durations("2026-12-27", all_items, db_path=self.stage_db(rows))
        by_uid = {row["uid"]: row for row in data["items"]}
        par, gap = by_uid["uid-p"], by_uid["uid-g"]
        self.assertEqual((par["worker_total_sec"], par["wall_span_sec"], par["active_union_sec"], par["wait_gap_sec"]),
                         (3600.0, 2400.0, 2400.0, 0.0))
        self.assertGreater(par["worker_total_sec"], par["wall_span_sec"])
        self.assertEqual((gap["worker_total_sec"], gap["wall_span_sec"], gap["active_union_sec"], gap["wait_gap_sec"]),
                         (1200.0, 2400.0, 1200.0, 1200.0))
        for row in data["items"]:
            self.assertGreaterEqual(row["wait_gap_sec"], 0.0)
            self.assertLessEqual(row["active_union_sec"], row["wall_span_sec"])
        self.assertAlmostEqual(data["avg_active_ratio_pct"], 75.0)

    def test_stage_cross_day_window_and_running(self):
        rows = [
            {"id": "r1", "title": "A2 实现", "dispatched_at": "2026-12-26 15:40:00",
             "completed_at": "2026-12-26T16:20:00.000Z", "origin_ref": "bot-item:uid-a"},
            {"id": "r2", "title": "A2 实现", "dispatched_at": "2026-12-26 14:00:00",
             "completed_at": "2026-12-26T14:30:00.000Z", "origin_ref": "bot-item:uid-a"},
            {"id": "r3", "title": "A2 实现", "dispatched_at": "2026-12-27 15:50:00",
             "completed_at": "2026-12-27T16:10:00.000Z", "origin_ref": "bot-item:uid-a"},
            {"id": "r4", "title": "A2 实现", "status": "dispatched", "dispatched_at": "2026-12-27 03:00:00",
             "origin_ref": "bot-item:uid-a"},
            {"id": "r5", "title": "A2 实现", "status": "dispatched", "dispatched_at": "2026-12-26 15:00:00",
             "origin_ref": "bot-item:uid-a"},
            {"id": "r6", "title": "方案调研与拆 Spec", "dispatched_at": "2026-12-26 15:30:00",
             "completed_at": "2026-12-26T16:00:00.000Z", "origin_ref": "bot-item:uid-b"},
            # Non-target pending/bad records and target pending must not leak invalid counts.
            {"id": "r7", "title": "A2 实现", "status": "pending", "dispatched_at": "2026-12-26 15:00:00",
             "created_at": "2026-12-26 15:00:00", "origin_ref": "bot-item:uid-a"},
            {"id": "r8", "title": "A2 实现", "dispatched_at": "2026-12-26 15:00:00",
             "completed_at": "2026-12-26T14:30:00.000Z", "origin_ref": "bot-item:uid-a"},
            {"id": "r9", "title": "A2 实现", "status": "completed", "dispatched_at": "2026-12-27 05:00:00",
             "origin_ref": "bot-item:uid-a"},
            {"id": "r10", "title": "A2 实现", "status": "pending", "dispatched_at": "2026-12-27 05:00:00",
             "created_at": "2026-12-27 05:00:00", "origin_ref": "bot-item:uid-a"},
        ]
        all_items = {self.bot_label: [
            self.stage_item("uid-a", 174, title="Cross-day item"),
            self.stage_item("uid-b", 175, title="Boundary item"),
        ]}
        data = facts.collect_stage_durations("2026-12-27", all_items, db_path=self.stage_db(rows))
        self.assertEqual((data["settled_count"], data["running_count"], data["invalid_count"]), (2, 1, 1))
        self.assertEqual(data["total_active_sec"], 4200.0)
        self.assertEqual(data["stages"]["code"]["total_sec"], 2400.0)
        self.assertEqual(data["stages"]["design"]["total_sec"], 1800.0)
        by_uid = {row["uid"]: row for row in data["items"]}
        self.assertEqual(by_uid["uid-a"]["worker_total_sec"], 2400.0)
        self.assertEqual(by_uid["uid-a"]["running_count"], 1)
        self.assertEqual(by_uid["uid-b"]["worker_total_sec"], 1800.0)

    def test_stage_running_not_in_mean_median(self):
        rows = [
            {"id": "s1", "title": "A2 实现", "dispatched_at": "2026-12-27 06:00:00",
             "completed_at": "2026-12-27T06:10:00.000Z", "origin_ref": "bot-item:uid-r"},
            {"id": "s2", "title": "A2 实现", "status": "dispatched", "dispatched_at": "2026-12-27 06:20:00",
             "origin_ref": "bot-item:uid-r"},
        ]
        all_items = {self.bot_label: [self.stage_item("uid-r", 176, title="Running item")]}
        data = facts.collect_stage_durations("2026-12-27", all_items, db_path=self.stage_db(rows))
        self.assertEqual((data["settled_count"], data["running_count"]), (1, 1))
        code = data["stages"]["code"]
        self.assertEqual((code["dispatches"], code["total_sec"], code["median_sec"], code["p90_sec"], code["mean_sec"]),
                         (1, 600.0, 600.0, 600.0, 600.0))
        self.assertEqual(data["items"][0]["worker_total_sec"], 600.0)
        self.assertEqual(data["items"][0]["running_count"], 1)
        rendered = "\n".join(facts.render_stage_durations(data))
        self.assertIn("`running` **1 条**", rendered)

    def test_stage_negative_missing_timestamps_skipped(self):
        rows = [
            {"id": "bad1", "title": "A2 实现", "dispatched_at": "2026-12-27 07:10:00",
             "completed_at": "2026-12-27T07:00:00.000Z", "origin_ref": "bot-item:uid-x"},
            {"id": "bad2", "title": "A2 实现", "status": "completed", "dispatched_at": "2026-12-27 07:00:00",
             "origin_ref": "bot-item:uid-x"},
            {"id": "bad3", "title": "A2 实现", "completed_at": "2026-12-27T07:10:00.000Z",
             "origin_ref": "bot-item:uid-x"},
            {"id": "bad4", "title": "A2 实现", "dispatched_at": "bad-time",
             "completed_at": "2026-12-27T07:10:00.000Z", "origin_ref": "bot-item:uid-x"},
            {"id": "bad5", "title": "A2 实现", "dispatched_at": "2026-12-27 07:00:00",
             "completed_at": "bad-time", "origin_ref": "bot-item:uid-x"},
            {"id": "bad6", "title": "A2 实现", "status": "dispatched", "origin_ref": "bot-item:uid-x"},
            {"id": "bad7", "title": "A2 实现", "status": "completed", "dispatched_at": "bad-time",
             "created_at": "2026-12-27 07:00:00", "origin_ref": "bot-item:uid-x"},
            {"id": "bad8", "title": "A2 实现", "status": "pending", "dispatched_at": "2026-12-20 07:00:00",
             "created_at": "2026-12-20 07:00:00", "origin_ref": "bot-item:uid-x"},
            {"id": "bad9", "title": "A2 实现", "status": "completed", "dispatched_at": "2026-12-20 07:00:00",
             "origin_ref": "bot-item:uid-x"},
            {"id": "bad10", "title": "A2 实现", "status": "failed", "origin_ref": "bot-item:uid-x"},
            {"id": "bad11", "title": "A2 实现", "status": "dispatched", "dispatched_at": "bad-time",
             "created_at": "2026-12-27 07:00:00", "origin_ref": "bot-item:uid-x"},
            {"id": "good", "title": "A2 实现", "dispatched_at": "2026-12-27 07:00:00",
             "completed_at": "2026-12-27T07:10:00.000Z", "origin_ref": "bot-item:uid-x"},
        ]
        all_items = {self.bot_label: [self.stage_item("uid-x", 177, title="Invalid guard item")]}
        data = facts.collect_stage_durations("2026-12-27", all_items, db_path=self.stage_db(rows))
        self.assertEqual((data["settled_count"], data["running_count"], data["invalid_count"]), (1, 0, 7))
        self.assertEqual(data["total_active_sec"], 600.0)
        self.assertEqual(data["stages"]["code"]["mean_sec"], 600.0)


    def test_stage_unattributed_dispatch_counted_in_stage_only(self):
        rows = [
            {"id": "u1", "title": "A2 实现", "dispatched_at": "2026-12-27 07:00:00",
             "completed_at": "2026-12-27T07:10:00.000Z", "origin_ref": "bot-item:uid-missing"},
        ]
        data = facts.collect_stage_durations("2026-12-27", {self.bot_label: []}, db_path=self.stage_db(rows))
        self.assertEqual((data["settled_count"], data["unattributed_count"], data["item_count"]), (1, 1, 0))
        self.assertEqual(data["stages"]["code"]["dispatches"], 1)
        self.assertEqual(data["stages"]["code"]["total_sec"], 600.0)
        self.assertEqual(data["stages"]["code"]["items"], 0)
        self.assertEqual(data["items"], [])
        self.assertIn("未归因调度 **1 条**", "\n".join(facts.render_stage_durations(data)))

    def test_stage_empty_and_missing_db_degradation(self):
        data = facts.collect_stage_durations("2026-12-27", all_items_by_bot={}, db_path=str(self.root / "missing.db"))
        self.assertEqual((data["source"], data["settled_count"], data["running_count"], data["item_count"]), ("none", 0, 0, 0))
        self.assertEqual(data["items"], [])
        self.assertIsNone(data["review_code_ratio"])
        self.assertTrue(all(data["stages"][key]["dispatches"] == 0 for key in facts.STAGE_ORDER))
        self.assertEqual(data["avg_active_ratio_pct"], 0.0)
        rendered = "\n".join(facts.render_stage_durations(data))
        self.assertIn("### 3.4", rendered)
        self.assertIn("当日无有效终态调度记录", rendered)

    def test_stage_item_links_fallback(self):
        start = int(dt.datetime(2026, 12, 27, 8, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
        links = [
            {"kind": "dispatch", "ref": "ctx_root", "latest": "ctx_latest", "title": "A3 盲审",
             "state": "completed", "startedAt": start, "settledAt": start + 600000},
            {"kind": "dispatch", "ref": "ctx_run", "latest": "ctx_run", "title": "A2 实现",
             "state": "dispatched", "startedAt": start + 1200000},
            {"kind": "pr", "ref": "MR !1", "state": "open"},
        ]
        all_items = {self.bot_label: [
            self.stage_item("uid-link", 200, title="Fallback item", links=links),
        ]}
        data = facts.collect_stage_durations("2026-12-27", all_items, db_path=str(self.root / "missing.db"))
        self.assertEqual(data["source"], "item_links")
        self.assertIn("降级", data["source_note"])
        self.assertEqual((data["settled_count"], data["running_count"], data["invalid_count"]), (1, 1, 0))
        self.assertEqual(data["stages"]["review"]["total_sec"], 600.0)
        self.assertEqual(data["total_active_sec"], 600.0)
        self.assertIsNone(data["review_code_ratio"])
        row = data["items"][0]
        self.assertEqual((row["number"], row["bot"], row["title"], row["status"]), (200, self.bot_label, "Fallback item", "in_progress"))
        self.assertEqual(row["stages"]["review"], 600.0)
        self.assertEqual(row["worker_total_sec"], 600.0)
        self.assertEqual(row["running_count"], 1)
        self.assertIn("降级源", "\n".join(facts.render_stage_durations(data)))

    def test_stage_render_top25_and_truncation(self):
        rows, items = [], []
        base = dt.datetime(2026, 12, 27, 8, 0, tzinfo=dt.timezone.utc)
        for i in range(26):
            start = base + dt.timedelta(minutes=i)
            end = start + dt.timedelta(minutes=1)
            rows.append({
                "id": f"ctx_{i}",
                "title": "A2 实现",
                "dispatched_at": start.strftime("%Y-%m-%d %H:%M:%S"),
                "completed_at": end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                "origin_ref": f"bot-item:uid-{i}",
            })
            items.append(self.stage_item(
                f"uid-{i}", i + 1,
                title="Long descriptive task title that should be truncated in the report",
            ))
        data = facts.collect_stage_durations(
            "2026-12-27", {self.bot_label: items}, db_path=self.stage_db(rows)
        )
        lines = facts.render_stage_durations(data)
        self.assertEqual(sum(1 for line in lines if line.startswith("| #")), 25)
        rendered = "\n".join(lines)
        self.assertIn("其余 1 个 Item 已省略", rendered)
        self.assertIn("任务标题（截断）", rendered)
        self.assertIn("…", rendered)
        self.assertIn("汇总：", rendered)


if __name__ == "__main__":
    unittest.main(verbosity=2)
