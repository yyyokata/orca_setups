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
            ("Item #162 and MR !13974", "Item #162"),
            ("item 162", "Item #162"),
            ("#162", "Item #162"),
            ("MR !13974", "MR !13974"),
            ("https://host/project/merge_requests/13974", "MR !13974"),
            ("daily chat", None),
            ("src/item162.py", None),
        ]:
            with self.subTest(value=value):
                self.assertEqual(facts.primary_work_ref(value), expected)

    def test_first_turn_strips_memory_and_uses_subject(self):
        path = self.transcript(
            "first",
            "<system-reminder>MEMORY Item #666</system-reminder>\n"
            "──── From: ORCA ──── Subject: MR !13974 fix\nbody Item 162",
        )
        _, body, _ = facts.first_session_context(path)
        self.assertEqual(facts.primary_work_ref(body), "MR !13974")
        path = self.transcript(
            "worker",
            "You are working inside Orca, a multi-agent IDE.\n"
            "=== TASK ===\nItem 162: do work and compare MR !13974",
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
        self.transcript("a", "MR !13974 other reference", title="Item 162 Step 4")
        self.transcript("b", "MR !13974 and Item #162")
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
        self.assertEqual(contexts["b"]["key"], "MR !13974")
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
