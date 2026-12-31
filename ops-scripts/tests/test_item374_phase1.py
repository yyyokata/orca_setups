#!/usr/bin/env python3
"""Item 374 Phase 1 compact smoke tests: v3 six gates + morning schedule + guard."""
from __future__ import annotations

import datetime as dt
import fcntl
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CRON = REPO_ROOT / "ops-scripts/cron_daily_stage1.py"
LEDGER = REPO_ROOT / "ops-scripts/improvement_ledger.py"
HOOK = REPO_ROOT / "claude-hooks/pre_bash_guard.py"
PROMPT = REPO_ROOT / "ops-scripts/d9eb68f3_prompt_update_v3.txt"
CST = dt.timezone(dt.timedelta(hours=8))
TODAY = dt.datetime.now(tz=CST)
YESTERDAY = (TODAY - dt.timedelta(days=1)).strftime("%Y-%m-%d")
DAY_BEFORE = (TODAY - dt.timedelta(days=2)).strftime("%Y-%m-%d")
EXPLICIT = (TODAY - dt.timedelta(days=3)).strftime("%Y-%m-%d")


def load_cron_module():
    spec = importlib.util.spec_from_file_location("item374_cron", CRON)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CRON_MOD = load_cron_module()


def new_chat_tail(arch_full):
    return (
        "\n\n---\n"
        f"> 完整证据归档：`{arch_full}`\n"
        "> [系统投递：本场每日复盘主报已由后台独立出稿并过六门禁；接收子对话首轮仅输出 NO_REPLY 静默呈现。Owner 后续追问、讨论或拍板 B 类方案时全工具正常响应。]"
    )

FAKE_ORCA = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
def opt(name):
    vals = []
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            vals.append(args[i + 1])
        elif a.startswith(name + "="):
            vals.append(a.split("=", 1)[1])
    return vals
body = ""
for p in opt("--body-file"):
    try:
        body = open(p, encoding="utf-8").read()
    except Exception:
        pass
rec = {
    "argv": args, "from": opt("--from"), "to": opt("--to"), "type": opt("--type"),
    "subject": opt("--subject"), "chat": opt("--chat"), "body": body,
    "env": {k: os.environ.get(k) for k in (
        "ORCA_AGENT_SESSION_ID", "ORCA_SESSION_ID", "CLAUDE_CODE_X",
        "ORCA_TERMINAL_HANDLE", "CLAUDECODE", "ORCA_BOT_TOOLS_TOKEN",
    )},
}
log = os.environ.get("FAKE_ORCA_LOG", "")
counter = log + ".count"
try:
    count = int(open(counter).read())
except Exception:
    count = 0
open(counter, "w").write(str(count + 1))
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
mode = os.environ.get("FAKE_ORCA_MODE", "ok")
fail_first = int(os.environ.get("FAKE_ORCA_FAIL_FIRST", "0"))
if mode == "fail" or count < fail_first:
    sys.stderr.write("fake orca failure\n")
    sys.exit(1)
if mode == "invalidjson":
    print("not-json")
    sys.exit(0)
if mode == "okfalse":
    print(json.dumps({"ok": False, "error": {"code": "denied", "message": "fake denied"}}))
    sys.exit(0)
if mode == "missingmsg":
    print(json.dumps({"ok": True, "result": {}}))
    sys.exit(0)
print(json.dumps({"ok": True, "result": {"messageId": "msg_fake%04d" % (count + 1)}}))
'''

FAKE_REPORT = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
date = args[args.index("--date") + 1]
out = args[args.index("--out") + 1]
logp = os.environ.get("FAKE_REPORT_LOG", "")
if logp:
    with open(logp, "a", encoding="utf-8") as fh:
        fh.write(date + "\n")
cntp = os.environ.get("FAKE_REPORT_COUNT", "")
try:
    n = int(open(cntp).read())
except Exception:
    n = 0
open(cntp, "w").write(str(n + 1))
mode = os.environ.get("FAKE_REPORT_MODE", "ok")
fail_first = int(os.environ.get("FAKE_REPORT_FAIL_FIRST", "0"))
if mode == "fail" or n < fail_first:
    sys.stderr.write("fake report failure attempt=%d\n" % (n + 1))
    sys.exit(3)
default = {
    "top": {"cost": 12.34, "calls": 100, "cacheHitRate": 0.95, "badCalls": 1, "retry": 2,
            "err": 0, "rejected": 0, "tokens": 123456, "sessions": 5, "mappedRows": 90},
    "buckets": {"automation_ops": {"cost": 1.0, "calls": 10, "sessions": 2}},
    "roles": {"Planner": {"cost": 5.0, "calls": 50, "sessions": 2}},
    "actionAnatomy": [{"role": "Planner", "sessions": 2, "cost": 5.0, "avgUsd": 2.5,
                       "avgApiCalls": 3.2, "repeatReadRate": 0.01, "topOps": ["Read", "Bash"]}],
    "telemetry": {"failures": []}, "effectiveness": {"antiDecay": {}},
    "attribution": {"mappingRate": 0.9, "mapped": 90, "rows": 100}, "dbErrors": [],
    "highCostSessions": [{"id": "s1", "cost": 3.2}], "topItems": [{"item": "#1", "cost": 1.2}],
}
data = json.loads(os.environ.get("FAKE_REPORT_JSON") or json.dumps(default, ensure_ascii=False))
md = os.environ.get("FAKE_REPORT_MD") or ("# RAW-FACT-MD %s\n\n## Raw Table\n\n| col | val |\n|---|---|\n| raw | %s |\n" % (date, date))
with open(out, "w", encoding="utf-8") as fh:
    fh.write(md)
print(json.dumps(data, ensure_ascii=False))
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="item374-test-"))
        self.root = self.tmp / "root"
        self.draft_dir = self.tmp / "drafts"
        self.archive_dir = self.archive = self.tmp / "archive"
        for d in (self.root, self.draft_dir, self.archive_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.fake_orca = self.tmp / "fake_orca.py"
        self.fake_orca.write_text(FAKE_ORCA, encoding="utf-8")
        self.fake_orca.chmod(0o755)
        self.fake_report = self.tmp / "fake_report.py"
        self.fake_report.write_text(FAKE_REPORT, encoding="utf-8")
        self.fake_report.chmod(0o755)
        self.orca_log = self.tmp / "orca.log"
        self.report_log = self.tmp / "report.log"
        self.items_db = self.root / "bot-items.sqlite"
        self.orch_db = self.root / "orchestration.db"
        self._make_dbs()
        self.ledger_path = self.root / "improvement_ledger.json"
        self.profile_path = self.root / "profile.json"
        self.profile_path.write_text(json.dumps({
            "home": str(self.tmp), "orca_root": str(self.root),
            "utility_bot_dir": str(self.root / "utility"),
            "bots": {"planner": "Planner", "lead": "Lead", "utility": "Utility", "worker": "Coder"},
        }, ensure_ascii=False), encoding="utf-8")
        self.write_ledger([])

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_dbs(self):
        con = sqlite3.connect(self.items_db)
        con.execute("CREATE TABLE items(number INTEGER, status TEXT, title TEXT)")
        for n, st in ((1, "in_progress"), (2, "done"), (7, "open"), (100, "canceled")):
            con.execute("INSERT INTO items VALUES (?,?,?)", (n, st, f"item {n}"))
        con.commit(); con.close()
        con = sqlite3.connect(self.orch_db)
        con.execute("CREATE TABLE messages(id TEXT, from_handle TEXT, to_handle TEXT, subject TEXT, body TEXT, type TEXT)")
        con.execute("INSERT INTO messages VALUES (?,?,?,?,?,?)", ("msg_abc123", "bot:x", "bot:y", "s", "b", "handoff"))
        con.commit(); con.close()

    def write_ledger(self, items):
        self.ledger_path.write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return self.ledger_path

    def ledger_item(self, iid, date, stage="verified", title=None, ab=None, **kw):
        if ab is None:
            ab = "A(改前): 漏检 10 → B(改后): $1.20/6轮；漏检 0，超时 0"
        d = {
            "id": iid, "title": (f"动作{iid}" if title is None else title), "stage": stage,
            "updated_at": f"{date}T12:00:00+08:00", "ab_metrics": ab,
            "next_check": "已闭环" if stage in ("verified", "canceled") else "次日验收",
            "reviewed_by": "Planner" if stage == "verified" else "",
        }
        d.update(kw)
        return d

    def env(self, **over):
        env = dict(os.environ)
        env.update({
            "ORCA_ROOT": str(self.root),
            "ORCA_LOCAL_PROFILE": str(self.profile_path),
            "ORCA_ARCHIVE_DIR": str(self.archive_dir),
            "ORCA_DAILY_REVIEW_DRAFT_DIR": str(self.draft_dir),
            "ORCA_STAGE1_LOG": str(self.tmp / "stage1.log"),
            "OPS_TELEMETRY_PATH": str(self.tmp / "telemetry.jsonl"),
            "IMPROVEMENT_LEDGER_JSON": str(self.ledger_path),
            "IMPROVEMENT_LEDGER_PACK": str(self.tmp / "ledger_pack.md"),
            "ORCA_MR_LEDGER_DB": str(self.tmp / "mr_ledger.sqlite"),
            "IMPROVEMENT_LEDGER_SCRIPT": str(LEDGER),
            "ORCA_ITEMS_DB": str(self.items_db),
            "ORCA_ORCHESTRATION_DB": str(self.orch_db),
            "ORCA_CLI_COMMAND": str(self.fake_orca),
            "NODE_BIN": sys.executable,
            "DAILY_TOPDOWN_REPORT_SCRIPT": str(self.fake_report),
            "ORCA_STAGE1_RETRY_DELAYS": "0,0",
            "FAKE_ORCA_LOG": str(self.orca_log),
            "FAKE_REPORT_LOG": str(self.report_log),
            "FAKE_REPORT_COUNT": str(self.tmp / "report.count"),
            "ORCA_TELEMETRY_DISABLE": "1",
            "ORCA_AGENT_SESSION_ID": "sess-should-strip",
            "ORCA_SESSION_ID": "sess-should-strip-2",
            "ORCA_TERMINAL_HANDLE": "term-should-strip",
            "CLAUDE_CODE_TEST": "strip-me",
            "ORCA_BOT_TOOLS_TOKEN": "secret-strip",
            "ORCA_DAILY_REVIEW_SESSION_ID": "reasoning-model-session-123",
            "ORCA_STAGE1_LOCK_FILE": str(self.tmp / "lock"),
        })
        env.update({k: str(v) for k, v in over.items()})
        return env

    def run_cron(self, args, env_over=None):
        env = self.env(**(env_over or {}))
        cmd = [sys.executable, str(CRON), "--lock-file", str(self.tmp / "lock"), "--log-file", str(self.tmp / "stage1.log")] + list(args)
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60)
        return proc

    def fake_sends(self):
        if not self.orca_log.exists():
            return []
        return [json.loads(line) for line in self.orca_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def build_brief(
        self, date=YESTERDAY, *, items=None, closure=None, red_rows=None,
        section5=None, filler="", full_sections=True, todo=False,
        stage1_status="ok", extra_top="", six=True,
    ):
        if items is None:
            items = [self.ledger_item(1, date, "verified")]
        closed = sum(1 for it in items if it.get("stage") in ("verified", "canceled"))
        n = len(items)
        if red_rows is None:
            red_rows = [
                "| 🔴 成本超 $300 红线：Total USD $626.63（超 $326.63） | 协调层独立专项占 46.8% | 收窄专项入口，锁定 B 侧成本降至 $12.00/日 | A类 当场已闭环(已收窄入口) |"
            ]
        sec4 = [f"- 唯一台账：`{self.ledger_path}`；完全停读停写旧手写台账；全量 {n} 条。"]
        if n == 0:
            sec4.append(f"- 昨日（{date}）唯一台账空集：N=0；闭环率：0/0；契约：按 updated_at 日期核对为 0 条，禁止虚构。")
        else:
            closed_claim = closure if closure is not None else f"{closed}/{n}"
            sec4.append(f"- 昨日（{date}）唯一台账提交动作：{n} 项；闭环率：{closed_claim}。")
            sec4.append("")
            sec4.append("| 台账 # | 标题 | 当前状态 | 下一步/验收 |")
            sec4.append("|---|---|---|---|")
            for it in items:
                st = it.get("stage", "")
                label = CRON_MOD.STAGE_LABELS.get(st, "未知")
                detail = it.get("ab_metrics") if st in ("ab", "verified") else it.get("next_check", "-")
                sec4.append(f"| #{it['id']} | {it.get('title', '')} | `{st}`（{label}） | {detail} |")
        if section5 is None:
            section5 = [
                "| 步骤 | 回执 |", "|---|---|",
                "| 扫描 | 扫描唯一台账 23 条与共享规则共 12345B |",
                "| 代码优先过筛 | 过筛 2 项，1 项代码化禁止写入 md |",
                "| 反向减法字节 | 128B（已删冗余条款） |",
                "| 清理动作 | 当场清理 1 项空壳指针 |",
            ]
        if isinstance(section5, str):
            sec5 = [section5]
        else:
            sec5 = list(section5)
        h1 = f"# {date} 每日复盘（精简主报）\n\n> Stage1 上游：`stage1_status={stage1_status}`；报告调用 1 次。\n{extra_top}\n"
        if not six:
            body = h1 + filler + "\n## 一、整体成本\n\n- Total USD `$1.00`。\n"
            return body
        sec6 = ["<!-- GATE:BIND_START -->", "| 触发数据证据（精确数字） | 根因 | 改进方案 & 锁定目标 A/B 指标 | 执行分层与状态 |", "|---|---|---|---|"] + list(red_rows) + ["<!-- GATE:BIND_END -->"]
        sec6_text = "\n".join(sec6)
        if todo:
            sec6_text = sec6_text.replace("A类 当场已闭环(已收窄入口)", "{{TODO:填分层与凭证}}")
        return (
            h1
            + "## 一、整体成本\n\n- Total USD（唯一主轴）`$12.34`；调用 100；缓存命中 95%。\n"
            + filler
            + "\n## 二、逐 Action 指标去黑盒\n\n- 协调层：会话 2；费用 $5.00；均API轮 3.2。\n\n"
            + "## 三、工作质量与效果\n\n- 抽查 2 单：静默假绿 0；归因映射率 90%。\n\n"
            + "## 四、事后回溯与成对 A→B\n\n"
            + "\n".join(sec4) + "\n\n"
            + "## 五、SSOT 4 步回执\n\n" + "\n".join(sec5) + "\n\n"
            + "## 六、今日改进清单（数据驱动）\n\n" + sec6_text + "\n"
        )

    def build_full(self, date=YESTERDAY, extra="", items=None):
        if items is None:
            items = [self.ledger_item(1, date, "verified")]
        rows = "\n".join(f"| {it['id']} | {it.get('stage')} | {it.get('ab_metrics')} |" for it in items)
        return f"# {date} 每日复盘 Full\n\n## 完整静态台账\n\n| id | stage | ab |\n|---|---|---|\n{rows}\n\n{extra}"

    def write_drafts(self, brief, full, date=YESTERDAY, *, explicit=False):
        if explicit:
            bp = self.draft_dir / f"brief-{date}.md"
            fp = self.draft_dir / f"full-{date}.md"
        else:
            bp = self.draft_dir / f"daily-review-brief-draft-{date}.md"
            fp = self.draft_dir / f"daily-review-full-draft-{date}.md"
        bp.write_text(brief, encoding="utf-8")
        fp.write_text(full, encoding="utf-8")
        return bp, fp

    def publish(self, brief, full, date=YESTERDAY, extra_args=None, env_over=None, explicit=False):
        bp, fp = self.write_drafts(brief, full, date, explicit=explicit)
        args = ["--publish"]
        if explicit:
            args += [str(bp), "--date", date]
        else:
            args += ["--date", date]
        args += ["--json"] + list(extra_args or [])
        proc = self.run_cron(args, env_over=env_over)
        return proc, json.loads(proc.stdout) if proc.stdout.strip().startswith("{") else {"raw": proc.stdout, "stderr": proc.stderr}


class TestMorningAndDraft(Base):
    def test_default_date_yesterday_draft_live_dryrun_and_explicit_override(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        # 1) draft default == yesterday
        proc = self.run_cron(["--draft", "--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["date"], YESTERDAY)
        self.assertEqual((self.draft_dir / f"daily-review-brief-draft-{YESTERDAY}.md").exists(), True)
        self.assertEqual(self.report_log.read_text().strip().splitlines()[-1], YESTERDAY)
        # 2) draft explicit override
        self.write_ledger([self.ledger_item(2, EXPLICIT, "verified")])
        proc = self.run_cron(["--draft", "--date", EXPLICIT, "--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["date"], EXPLICIT)
        self.assertEqual(self.report_log.read_text().strip().splitlines()[-1], EXPLICIT)
        # 3) dry-run default == yesterday
        proc = self.run_cron(["--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        dry = json.loads(proc.stdout)
        self.assertEqual(dry["date"], YESTERDAY)
        self.assertTrue(dry["plannedRecipients"])
        self.assertTrue(all(p.get("from") == "orca:background-tasks" for p in dry["plannedRecipients"]))
        # 4) live default == yesterday (fake report + fake orca)
        self.write_ledger([self.ledger_item(3, YESTERDAY, "verified")])
        proc = self.run_cron(["--live", "--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["date"], YESTERDAY)
        self.assertTrue((self.archive_dir / f"daily-facts-{YESTERDAY}.md").exists())
        # 5) publish default paths == yesterday
        brief = self.build_brief(YESTERDAY, items=[self.ledger_item(3, YESTERDAY, "verified")])
        full = self.build_full(YESTERDAY, items=[self.ledger_item(3, YESTERDAY, "verified")])
        self.write_drafts(brief, full, YESTERDAY)
        proc = self.run_cron(["--publish", "--dry-run", "--json"])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["date"], YESTERDAY)
        self.assertEqual(data["status"], "dry_run_pass")
        # 6) Stage1 lock does not block Stage2 publish; busy publish lock is structured retryable failure (no exit0)
        archive_before = sorted(p.name for p in self.archive_dir.iterdir()); sends_before = len(self.fake_sends())
        lf = open(self.tmp / "lock", "a+", encoding="utf-8"); fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            proc = self.run_cron(["--publish", "--dry-run", "--json"])
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "dry_run_pass")
            proc_draft = self.run_cron(["--draft", "--json"])
            self.assertEqual(proc_draft.returncode, 0, proc_draft.stdout + proc_draft.stderr)
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN); lf.close()
        self.write_drafts(brief, full, YESTERDAY)
        pf = open(self.tmp / "lock.publish", "a+", encoding="utf-8"); fcntl.flock(pf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            proc = self.run_cron(["--publish", "--json"])
            self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            blocked = json.loads(proc.stdout)
            self.assertEqual(blocked["status"], "lock_busy")
            self.assertTrue(blocked["retryable"])
            self.assertFalse(blocked["ok"])
            self.assertFalse(blocked["published"])
            self.assertEqual(blocked["gates"], [])
        finally:
            fcntl.flock(pf.fileno(), fcntl.LOCK_UN); pf.close()
        self.assertEqual(sorted(p.name for p in self.archive_dir.iterdir()), archive_before)
        self.assertEqual(len(self.fake_sends()), sends_before)

    def test_draft_dual_outputs_no_llm_no_archive_no_send(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "ab", ab="A(改前): 漏检 10 → B(改后): $1.20/6轮；漏检 0")])
        proc = self.run_cron(["--draft", "--date", YESTERDAY, "--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        brief = self.draft_dir / f"daily-review-brief-draft-{YESTERDAY}.md"
        full = self.draft_dir / f"daily-review-full-draft-{YESTERDAY}.md"
        self.assertTrue(brief.exists() and full.exists())
        bt = brief.read_text(encoding="utf-8")
        ft = full.read_text(encoding="utf-8")
        titles = [t for _, t in CRON_MOD.extract_h2_headings(bt)]
        self.assertEqual(titles, [h[3:] for h in CRON_MOD.BRIEF_SECTIONS])
        self.assertIn("{{TODO:", bt)
        self.assertIn("<!-- GATE:BIND_START -->", bt)
        self.assertIn("<!-- GATE:BIND_END -->", bt)
        self.assertIn("触发数据证据（精确数字）", bt)
        self.assertIn("执行分层与状态", bt)
        self.assertIn("RAW-FACT-MD", ft)
        self.assertIn("漏检 10", ft)
        self.assertIn("$1.20/6轮；漏检 0", ft)
        self.assertIn(f"#{1}", bt)
        self.assertLessEqual(data["briefBytes"], 14000)
        self.assertEqual(list(self.archive_dir.iterdir()), [])
        self.assertEqual(self.fake_sends(), [])
        self.assertNotIn("LLM", json.dumps(data))

    def test_draft_degraded_retries_timeline_and_red_header(self):
        proc = self.run_cron(["--draft", "--date", YESTERDAY, "--json"], env_over={"FAKE_REPORT_MODE": "fail"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["stage1_status"], "degraded")
        self.assertEqual(data["reportCalls"], 3)
        self.assertEqual(len(data["reportTimeline"]), 3)
        for i, rec in enumerate(data["reportTimeline"]):
            self.assertEqual(rec["attempt"], i + 1)
            self.assertTrue(rec["startedAt"])
            self.assertIn("durationMs", rec)
            self.assertFalse(rec["ok"])
        bt = (self.draft_dir / f"daily-review-brief-draft-{YESTERDAY}.md").read_text(encoding="utf-8")
        self.assertIn("stage1_status=degraded", bt)
        self.assertIn("🔴", bt.splitlines()[2] if len(bt.splitlines()) > 2 else bt[:400])
        self.assertEqual(list(self.archive_dir.iterdir()), [])

    def test_live_retry_success_exhaustion_degraded_and_facts_red(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        # transient: first 2 fail, 3rd succeeds
        proc = self.run_cron(["--live", "--date", YESTERDAY, "--json"], env_over={"FAKE_REPORT_FAIL_FIRST": "2"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["reportCalls"], 3)
        self.assertEqual(data["stage1_status"], "ok")
        self.assertEqual([a["ok"] for a in data["reportAttempts"]], [False, False, True])
        self.assertIn("RAW-FACT-MD", (self.archive_dir / f"daily-facts-{YESTERDAY}.md").read_text())
        # exhaustion: degraded, red facts header, still attempts handoffs, exit 1
        self.assertEqual(self.orca_log.read_text().count("\n"), 2)
        proc2 = self.run_cron(["--live", "--date", YESTERDAY, "--json"], env_over={
            "FAKE_REPORT_MODE": "fail", "FAKE_REPORT_COUNT": str(self.tmp / "report2.count"),
        })
        self.assertEqual(proc2.returncode, 1, proc2.stdout + proc2.stderr)
        d2 = json.loads(proc2.stdout)
        self.assertEqual(d2["stage1_status"], "degraded")
        self.assertEqual(d2["reportCalls"], 3)
        self.assertFalse(d2["ok"])
        facts = (self.archive_dir / f"daily-facts-{YESTERDAY}.md").read_text(encoding="utf-8")
        self.assertIn("stage1_status=degraded", facts)
        self.assertIn("🔴", facts.splitlines()[0] + facts[:500])
        sidecar = json.loads((self.archive_dir / f"daily-stage1-status-{YESTERDAY}.json").read_text())
        self.assertEqual(sidecar["stage1_status"], "degraded")
        # handoffs were still attempted with degraded warning (not silent skip)
        sends = self.fake_sends()
        self.assertGreaterEqual(len(sends), 2)


class TestLiveSend(Base):
    def test_legal_from_env_strip_retry_strict_receipt_and_dedup(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        proc = self.run_cron(["--live", "--date", YESTERDAY, "--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        sends = self.fake_sends()
        self.assertEqual(len(sends), 2)  # planner + lead (no utility)
        for s in sends:
            self.assertEqual(s["from"], ["orca:background-tasks"])
            self.assertTrue(s["subject"][0].startswith("[cron-daily-stage1] "), s["subject"])
            self.assertNotIn("orca_session_id", " ".join(s["argv"]))
            self.assertEqual(s["to"][0] in ("bot:planner", "bot:Planner", "bot:lead", "bot:Lead"), True, s["to"])
            for k, v in s["env"].items():
                self.assertIsNone(v, f"{k} should be stripped: {v}")
            self.assertTrue(s["body"])
        self.assertTrue(all(x["ok"] for x in data["sends"]))
        self.assertEqual(data["sendCount"], 2)
        # rerun dedups via status sidecar
        before = len(self.fake_sends())
        proc2 = self.run_cron(["--live", "--date", YESTERDAY, "--json"])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        d2 = json.loads(proc2.stdout)
        self.assertEqual(len(self.fake_sends()), before)
        self.assertTrue(all(x.get("deduped") for x in d2["sends"]))

    def test_strict_send_receipt_failures_never_false_success(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        for mode, needle in (("okfalse", "not ok"), ("missingmsg", "messageId"), ("invalidjson", "invalid JSON")):
            with self.subTest(mode=mode):
                self.orca_log.unlink(missing_ok=True)
                proc = self.run_cron(["--live", "--date", YESTERDAY, "--json"], env_over={"FAKE_ORCA_MODE": mode})
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                data = json.loads(proc.stdout)
                self.assertFalse(data["ok"])
                self.assertTrue(any(needle in (e or "") for e in data["errors"]), data["errors"])
                self.assertFalse(any(x["ok"] and not x.get("deduped") for x in data["sends"]))
                self.assertEqual(len(self.fake_sends()), 6)  # 2 targets x 3 attempts
        # send retry success: first 2 fail then ok
        self.orca_log.unlink(missing_ok=True)
        Path(str(self.orca_log) + ".count").unlink(missing_ok=True)
        proc = self.run_cron(["--live", "--date", DAY_BEFORE, "--json"], env_over={"FAKE_ORCA_FAIL_FIRST": "2"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        d = json.loads(proc.stdout)
        attempts = [len(x["attempts"]) for x in d["sends"]]
        self.assertEqual(attempts, [3, 1])
        self.assertTrue(all(x["ok"] for x in d["sends"]))


class TestPublishGates(Base):
    def test_publish_positive_new_chat_full_brief_tail_and_dedup(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        brief, full = self.build_brief(YESTERDAY), self.build_full(YESTERDAY)
        proc, data = self.publish(brief, full)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(data["status"], "published")
        self.assertTrue(data["published"])
        arch_b = self.archive_dir / f"daily-review-{YESTERDAY}.md"
        arch_f = self.archive_dir / f"daily-review-{YESTERDAY}-full.md"
        self.assertTrue(arch_b.exists() and arch_f.exists())
        self.assertIn("今日改进清单", arch_b.read_text(encoding="utf-8"))
        self.assertIn("完整静态台账", arch_f.read_text(encoding="utf-8"))
        sends = self.fake_sends()
        self.assertEqual(len(sends), 1)
        s = sends[0]
        self.assertEqual(s["to"], ["bot:Utility"])
        self.assertEqual(s["chat"], ["new"])
        self.assertEqual(s["type"], ["handoff"])
        self.assertEqual(s["subject"], [f"[cron-daily-stage1] {YESTERDAY} 每日复盘晨报"])
        self.assertNotIn("374", s["subject"][0])
        expected_body = arch_b.read_text(encoding="utf-8").rstrip() + new_chat_tail(arch_f)
        self.assertEqual(s["body"], expected_body)
        self.assertIn("## 一、整体成本", s["body"])
        self.assertIn("今日改进清单", s["body"])
        for stale in ("reasoning-model-session-123", "reasoning-model:high", "reasoning-model:high", "每日复盘已发布"):
            self.assertNotIn(stale, s["body"])
        self.assertEqual(data["sendCount"], 1)
        home = [x for x in data["sends"] if x["kind"] == "home"][0]
        self.assertFalse(home["deduped"])
        self.assertTrue(home["newChat"])
        self.assertIn("<!-- stage1-delivery home msg_fake", arch_f.read_text(encoding="utf-8"))
        # rerun: no duplicate send/chat, archive refreshed, marker deduped
        proc2, d2 = self.publish(brief, full)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertEqual(len(self.fake_sends()), 1)
        self.assertEqual(d2["sendCount"], 0)
        self.assertTrue(any(x.get("deduped") for x in d2["sends"]))
        self.assertEqual(d2["sends"][0]["newChat"], True)
        self.assertEqual(d2["status"], "published")

    def test_send_handoff_new_chat_flag_assembly_table(self):
        for flag, expect_chat in ((False, []), (True, ["new"])):
            with self.subTest(new_chat=flag):
                self.orca_log.unlink(missing_ok=True)
                Path(str(self.orca_log) + ".count").unlink(missing_ok=True)
                ok, detail = CRON_MOD.send_handoff(
                    str(self.fake_orca), "bot:Target", "参数拼装", "正文",
                    new_chat=flag, env=self.env(), retries=1,
                )
                self.assertTrue(ok, detail)
                sends = self.fake_sends()
                self.assertEqual(len(sends), 1)
                self.assertEqual(sends[0]["to"], ["bot:Target"])
                self.assertEqual(sends[0]["type"], ["handoff"])
                self.assertEqual(sends[0]["from"], ["orca:background-tasks"])
                self.assertEqual(sends[0]["chat"], expect_chat)
                if not flag:
                    self.assertNotIn("--chat", sends[0]["argv"])

    def test_old_home_marker_dedupes_without_new_chat_table(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        brief, full = self.build_brief(YESTERDAY), self.build_full(YESTERDAY)
        legacy_marker = "<!-- stage1-delivery home msg_legacy_home_001 -->"
        for where in ("brief", "full"):
            with self.subTest(marker_in=where):
                adir = self.tmp / f"legacy-{where}"
                adir.mkdir()
                arch_b = adir / f"daily-review-{YESTERDAY}.md"
                arch_f = adir / f"daily-review-{YESTERDAY}-full.md"
                if where == "brief":
                    arch_b.write_text(brief.rstrip() + "\n" + legacy_marker + "\n", encoding="utf-8")
                    arch_f.write_text(full, encoding="utf-8")
                else:
                    arch_f.write_text(full.rstrip() + "\n" + legacy_marker + "\n", encoding="utf-8")
                before = len(self.fake_sends())
                proc, data = self.publish(brief, full, env_over={"ORCA_ARCHIVE_DIR": str(adir)})
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(len(self.fake_sends()), before)
                self.assertEqual(data["sendCount"], 0)
                home = [x for x in data["sends"] if x["kind"] == "home"][0]
                self.assertTrue(home["deduped"])
                self.assertEqual(home["messageId"], "msg_legacy_home_001")
                self.assertEqual(home["newChat"], True)
                self.assertIn(legacy_marker, arch_f.read_text(encoding="utf-8"))

    def test_utility_bot_env_override_targets_override_only(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        proc, data = self.publish(self.build_brief(YESTERDAY), self.build_full(YESTERDAY), env_over={"ORCA_UTILITY_BOT": "测试员"})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        sends = self.fake_sends()
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0]["to"], ["bot:测试员"])
        self.assertEqual(sends[0]["chat"], ["new"])
        self.assertEqual(sends[0]["subject"], [f"[cron-daily-stage1] {YESTERDAY} 每日复盘晨报"])
        self.assertTrue(sends[0]["body"].endswith(new_chat_tail(self.archive_dir / f"daily-review-{YESTERDAY}-full.md")))
        self.assertEqual([x["to"] for x in data["sends"] if x["kind"] == "home"], ["bot:测试员"])
        self.assertEqual(data["sends"][0]["newChat"], True)

    def test_g1_structure_todo_size_utf8_and_exact_14000_boundary(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        # missing sections
        proc, data = self.publish(self.build_brief(YESTERDAY, six=False), self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("G1", data["failedGates"])
        self.assertEqual(list(self.archive_dir.iterdir()), [])
        # TODO residue
        proc, data = self.publish(self.build_brief(YESTERDAY, todo=True), self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("todo_residue" in e for e in data["errors"]))
        # 14000 boundary pass, 14001 fail (UTF-8 bytes, Chinese chars 3 bytes)
        base = self.build_brief(YESTERDAY)
        pad_ok = 14000 - len(base.encode("utf-8"))
        self.assertGreater(pad_ok, 0)
        # fill in section 3 body with ASCII x lines
        filler = "x" * 200
        def padded(target):
            b = self.build_brief(YESTERDAY)
            need = target - len(b.encode("utf-8")) - 1
            extra = "x" * need
            return b.replace("## 三、工作质量与效果\n\n", "## 三、工作质量与效果\n\n" + extra + "\n")
        p_ok, d_ok = self.publish(padded(14000), self.build_full(YESTERDAY))
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
        self.assertEqual(d_ok["gates"][0]["briefBytes"], 14000)
        # reset archive for next failure
        for p in self.archive_dir.glob("*"):
            p.unlink()
        before = len(self.fake_sends())
        p_bad, d_bad = self.publish(padded(14001), self.build_full(YESTERDAY))
        self.assertEqual(p_bad.returncode, 1)
        self.assertTrue(any("brief_too_large" in e for e in d_bad["errors"]))
        self.assertEqual(len(self.fake_sends()), before)
        # invalid utf8 full
        bp = self.draft_dir / f"daily-review-brief-draft-{YESTERDAY}.md"
        fp = self.draft_dir / f"daily-review-full-draft-{YESTERDAY}.md"
        bp.write_text(self.build_brief(YESTERDAY), encoding="utf-8")
        fp.write_bytes(b"\xff\xfe\x00bad")
        proc = self.run_cron(["--publish", "--date", YESTERDAY, "--json"])
        self.assertEqual(proc.returncode, 1)
        d = json.loads(proc.stdout)
        self.assertTrue(any("full_invalid_utf8" in e for e in d["errors"]))
        self.assertEqual(len(self.fake_sends()), before)

    def test_g2_ledger_extraction_closure_fake_green_empty_set_and_fields(self):
        items = [self.ledger_item(1, YESTERDAY, "verified"), self.ledger_item(2, YESTERDAY, "ab")]
        self.write_ledger(items)
        # positive 1/2
        proc, data = self.publish(self.build_brief(YESTERDAY, items=items), self.build_full(YESTERDAY, items=items))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for p in self.archive_dir.glob("*"):
            p.unlink()
        # fake green 2/2
        proc, data = self.publish(self.build_brief(YESTERDAY, items=items, closure="2/2"), self.build_full(YESTERDAY, items=items))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("closure_rate_mismatch" in e for e in data["errors"]), data["errors"])
        # missing item #2
        brief_missing = self.build_brief(YESTERDAY, items=items).replace("| #2 |", "| #99 |")
        proc, data = self.publish(brief_missing, self.build_full(YESTERDAY, items=items))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("missing_ledger_item:#2" in e for e in data["errors"]))
        self.assertTrue(any("unexpected_ledger_item:#99" in e for e in data["errors"]))
        # duplicate row
        row2 = f"| #2 | 动作2 | `ab`（效果实测(A/B)） | {self.ledger_item(2, YESTERDAY, 'ab')['ab_metrics']} |"
        brief_dup = self.build_brief(YESTERDAY, items=items).replace(row2, row2 + "\n" + row2)
        proc, data = self.publish(brief_dup, self.build_full(YESTERDAY, items=items))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("duplicate_ledger_item:#2" in e for e in data["errors"]))
        # wrong status / missing status
        brief_wrong = self.build_brief(YESTERDAY, items=items).replace("`ab`（效果实测(A/B)）", "`verified`（已闭环(A/B达标)）")
        proc, data = self.publish(brief_wrong, self.build_full(YESTERDAY, items=items))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("ledger_status_mismatch:#2" in e for e in data["errors"]))
        # empty set contract
        self.write_ledger([self.ledger_item(5, DAY_BEFORE, "verified")])
        proc, data = self.publish(self.build_brief(YESTERDAY, items=[]), self.build_full(YESTERDAY, items=[]))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for p in self.archive_dir.glob("*"):
            p.unlink()
        # missing field in ledger (title) -> explicit contract fail
        bad_items = [self.ledger_item(1, YESTERDAY, "verified", title=""), self.ledger_item(2, YESTERDAY, "ab")]
        self.write_ledger(bad_items)
        proc, data = self.publish(self.build_brief(YESTERDAY, items=bad_items), self.build_full(YESTERDAY, items=bad_items))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("ledger_item_missing_field:#1:title" in e for e in data["errors"]), data["errors"])

    def test_g3_red_row_evidence_layer_credentials_and_cross_row_binding(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        rows_ok = [
            "| 🔴 成本超 $300 红线：Total USD $626.63 | 协调层独立专项占 46.8% | 收窄入口，锁定 B 侧成本降至 $12.00/日 | A类 Item #1 |",
            "| 🔴 假绿 3 单 / 抽查 5 单 | 静默跳过验证占 60% | 加严抽查与断言，目标 B 侧误放 0 | B类 待Owner确认Spec(架构策略门禁由Owner确认) |",
            "| 🔴 SSOT 越界 12 条 | 旧条款冗余 | 观测是否复发，暂免立项 | 逃生阀 观测免立项(仅观测不改造，连续3天复核) |",
        ]
        proc, data = self.publish(self.build_brief(YESTERDAY, red_rows=rows_ok), self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for p in self.archive_dir.glob("*"):
            p.unlink()
        # msg credential valid
        rows_msg = ["| 🔴 重复消息 2 条 | 无幂等标记 | 加幂等标记，目标 B 侧重复 0 | A类 msg_abc123 |"]
        proc, data = self.publish(self.build_brief(YESTERDAY, red_rows=rows_msg), self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for p in self.archive_dir.glob("*"):
            p.unlink()
        # Python sqlite3 fast path unchanged; normal not-found remains msg_not_found without fallback
        fast_env = {"ORCA_ORCHESTRATION_DB": str(self.orch_db)}
        with mock.patch.object(CRON_MOD, "_check_msg_credential_node", side_effect=AssertionError("node fallback must not run on Python success")):
            self.assertEqual(CRON_MOD.check_msg_credential("msg_abc123", fast_env), (True, "ok"))
            self.assertEqual(CRON_MOD.check_msg_credential("msg_000000000000", fast_env), (False, "msg_not_found:msg_000000000000"))
        # Synthetic DB with 3.38+ JSON -> trigger reproduces malformed schema on Python 3.10 SQLite 3.37; Node fallback must answer truthfully
        arrow_db = self.tmp / "arrow_schema.db"
        node = shutil.which("node") or os.path.expanduser("~/.local/bin/node")
        self.assertTrue(node and os.path.isfile(node), node)
        arrow_js = """const {DatabaseSync}=require("node:sqlite");
const db=new DatabaseSync(process.argv[1]);
db.exec("CREATE TABLE messages(id TEXT, payload TEXT)");
db.prepare("INSERT INTO messages VALUES (?,?)").run("msg_deadbeef","{}");
db.exec("CREATE TRIGGER trg_json_arrow AFTER INSERT ON messages BEGIN SELECT NEW.payload -> '$.ok'; END");
db.close();"""
        mk = subprocess.run([node, "--no-warnings", "-e", arrow_js, str(arrow_db)], capture_output=True, text=True, timeout=20)
        self.assertEqual(mk.returncode, 0, mk.stderr)
        if sqlite3.sqlite_version_info < (3, 38, 0):
            with self.assertRaises(sqlite3.DatabaseError):
                CRON_MOD._sqlite_rows_readonly(str(arrow_db), "SELECT id FROM messages WHERE id=? LIMIT 1", ("msg_deadbeef",))
        arrow_env = {"ORCA_ORCHESTRATION_DB": str(arrow_db)}
        self.assertEqual(CRON_MOD.check_msg_credential("msg_deadbeef", arrow_env), (True, "ok"))
        self.assertEqual(CRON_MOD.check_msg_credential("msg_000000000000", arrow_env), (False, "msg_not_found:msg_000000000000"))
        # Real G3 public publish gate through fallback: minimal positive and negative rows
        rows_arrow_ok = ["| 🔴 重复消息 2 条 | 无幂等标记 | 加幂等标记，目标 B 侧重复 0 | A类 msg_deadbeef |"]
        proc, data = self.publish(self.build_brief(YESTERDAY, red_rows=rows_arrow_ok), self.build_full(YESTERDAY), env_over={"ORCA_ORCHESTRATION_DB": str(arrow_db)})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for p in self.archive_dir.glob("*"):
            p.unlink()
        rows_arrow_bad = ["| 🔴 重复消息 2 条 | 无幂等标记 | 加幂等标记，目标 B 侧重复 0 | A类 msg_000000000000 |"]
        proc, data = self.publish(self.build_brief(YESTERDAY, red_rows=rows_arrow_bad), self.build_full(YESTERDAY), env_over={"ORCA_ORCHESTRATION_DB": str(arrow_db)})
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertTrue(any("invalid_credential:msg_not_found:msg_000000000000" in e for e in data["errors"]), data["errors"])
        # Node failure/missing/timeout stay diagnosable rejects, never valid credentials
        missing_node = str(self.tmp / "missing-node")
        with mock.patch.object(CRON_MOD.shutil, "which", return_value=None), mock.patch.object(CRON_MOD.os.path, "expanduser", return_value=missing_node):
            ok, detail = CRON_MOD.check_msg_credential("msg_deadbeef", arrow_env)
            self.assertFalse(ok); self.assertIn("node_not_found", detail)
        fail_node = self.tmp / "fail-node.sh"
        fail_node.write_text("#!/bin/sh\necho node-boom >&2\nexit 7\n", encoding="utf-8"); fail_node.chmod(0o755)
        with mock.patch.object(CRON_MOD.shutil, "which", return_value=str(fail_node)), mock.patch.object(CRON_MOD.os.path, "expanduser", return_value=str(fail_node)):
            ok, detail = CRON_MOD.check_msg_credential("msg_deadbeef", arrow_env)
            self.assertFalse(ok); self.assertIn("node_rc=7", detail); self.assertIn("node-boom", detail)
        slow_node = self.tmp / "slow-node.sh"
        slow_node.write_text("#!/bin/sh\nsleep 2\n", encoding="utf-8"); slow_node.chmod(0o755)
        old_timeout = CRON_MOD.NODE_MSG_LOOKUP_TIMEOUT_S
        CRON_MOD.NODE_MSG_LOOKUP_TIMEOUT_S = 0.05
        try:
            with mock.patch.object(CRON_MOD.shutil, "which", return_value=str(slow_node)), mock.patch.object(CRON_MOD.os.path, "expanduser", return_value=str(slow_node)):
                ok, detail = CRON_MOD.check_msg_credential("msg_deadbeef", arrow_env)
                self.assertFalse(ok); self.assertIn("node_timeout", detail)
        finally:
            CRON_MOD.NODE_MSG_LOOKUP_TIMEOUT_S = old_timeout
        # Minimal Cron env (PATH without ~/.local/bin) still finds Node via ~/.local/bin fallback
        env_min = {"HOME": os.environ.get("HOME", os.path.expanduser("~")), "PATH": "/usr/bin:/bin", "ORCA_LOCAL_PROFILE": str(self.tmp / "no-profile.json"), "ORCA_ORCHESTRATION_DB": str(arrow_db), "CRON_PATH": str(CRON)}
        code = "import importlib.util, os, shutil; spec=importlib.util.spec_from_file_location('c', os.environ['CRON_PATH']); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); print(shutil.which('node')); print(m._node_bin_path()); print(m.check_msg_credential('msg_deadbeef')); print(m.check_msg_credential('msg_000000000000'))"
        proc = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, env=env_min, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(lines[0], "None", proc.stdout)
        self.assertTrue(os.path.isfile(lines[1]), proc.stdout)
        self.assertEqual(lines[2], "(True, 'ok')", proc.stdout)
        self.assertEqual(lines[3], "(False, 'msg_not_found:msg_000000000000')", proc.stdout)
        # negative cases
        bad_rows = {
            "missing_digit": "| 🔴 成本超红线：Total USD 未知 | 协调层占比高 | 收窄入口，B侧$10.00/日 | A类 当场已闭环(已收紧) |",
            "missing_layer": "| 🔴 成本 $626.63 | 原因 | 目标 $12.00/日 | 当场已闭环(已收紧) |",
            "invalid_item": "| 🔴 成本 $626.63 | 原因 | 目标 $12.00/日 | A类 Item #999 |",
            "canceled_item": "| 🔴 成本 $626.63 | 原因 | 目标 $12.00/日 | A类 Item #100 |",
            "b_with_a_cred": "| 🔴 成本 $626.63 | 原因 | 目标 $12.00/日 | B类 Item #1 |",
            "missing_cell": "| 🔴 成本 $626.63 | 原因 | 目标 $12.00/日 |",
            "empty_cell": "| 🔴 成本 $626.63 |  | 目标 $12.00/日 | A类 当场已闭环(已收紧) |",
            "borrow_credential": "| 🔴 成本 $626.63 | 原因 | 目标 $12.00/日 | A类 无凭据 |",
        }
        for name, row in bad_rows.items():
            with self.subTest(name=name):
                proc, data = self.publish(self.build_brief(YESTERDAY, red_rows=[row]), self.build_full(YESTERDAY))
                self.assertEqual(proc.returncode, 1, name)
                self.assertTrue(any(e.startswith("G3:") for e in data["errors"]), data["errors"])
        # red outside anchor table (legend cannot substitute)
        brief = self.build_brief(YESTERDAY).replace("<!-- GATE:BIND_END -->", "| 🔴 表外图例 99 | 原因 | 目标 $1.00 | A类 当场已闭环(已处理) |\n<!-- GATE:BIND_END -->")
        # note: outside table row still table-like inside anchor -> 5 columns? make explicit red line
        brief = self.build_brief(YESTERDAY).replace("## 五、SSOT", "🔴 图例：漏检 3 条\n\n## 五、SSOT")
        proc, data = self.publish(brief, self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("red_outside_four_col_table" in e for e in data["errors"]))
        # cross-row borrow: row1 valid Item #1, row2 lacks credential
        rows_borrow = [
            "| 🔴 成本 $626.63 | 原因一 | 目标 B侧$12.00/日 | A类 Item #1 |",
            "| 🔴 质量 9 条 | 原因二 | 目标 B侧漏检 0 | A类 无凭据 |",
        ]
        proc, data = self.publish(self.build_brief(YESTERDAY, red_rows=rows_borrow), self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(any("red_missing_valid_credential" in e for e in data["errors"]))

    def test_g4_shared_validator_write_and_publish_sides(self):
        # write-side: real CLI rejects illegal, accepts legal
        led = self.tmp / "write_ledger.json"
        led.write_text(json.dumps({"updated_at": "2026-12-29T00:00:00+08:00", "items": [self.ledger_item(1, YESTERDAY, "plan", ab="")]}))
        def ledger_set(stage, ab, extra=None):
            cmd = [sys.executable, str(LEDGER), "set", "1", "--json", str(led), "--out", str(self.tmp / "pack.md"), "--stage", stage, "--ab-metrics", ab]
            cmd += list(extra or [])
            return subprocess.run(cmd, capture_output=True, text=True)
        for bad in ("B（jq 增 4.1×）", "A(改前): 调用 10 次 → B(改后): 调用 55 次", "A(改前): 10 次 → B(改后): 拦截 3 次", "A(改前): 10 次 → B(改后): 无变更空跑", "A(改前): 10 次 → B(改后): N=0", "A(改前): 10 次 → B(改后): 拦截 55/60 次", "A(改前): 10 次 → B(改后): 沿用A侧耗时 8s", "A(改前): 10 次 → B(改后): 零单", "A(改前): 10 次 → B(改后): 0 单，耗时降 40%"):
            with self.subTest(write_bad=bad):
                r = ledger_set("ab", bad)
                self.assertNotEqual(r.returncode, 0, bad)
                self.assertIn("cannot set stage=ab", r.stderr)
        r = ledger_set("verified", "A(改前): 漏检 10 → B(改后): $1.20/6轮；漏检 0")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("reviewed-by", r.stderr)
        r = ledger_set("verified", "A(改前): 漏检 10 → B(改后): $1.20/6轮；漏检 0", ["--reviewed-by", "Planner"])
        self.assertEqual(r.returncode, 0, r.stderr)
        r = ledger_set("ab", "A(改前): 10次 → B(改后): 耗时 8s")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = ledger_set("ab", "A(改前): 10次 → B(改后): 延迟降 50%")
        self.assertEqual(r.returncode, 0, r.stderr)
        for good in (
            "A(改前): 3单返工/10单 → B(改后): 实测12单返工 0 单，耗时降 40%",
            "A(改前): 耗时20s → B(改后): 耗时8s（较A侧降60%，实测5单）",
            "A(改前): 10轮 → B(改后): 端到端 6轮完成，耗时降 40%",
        ):
            r = ledger_set("ab", good)
            self.assertEqual(r.returncode, 0, r.stderr)
        for bad_round in (
            "A(改前): 调用10轮 → B(改后): 调用6轮",
            "A(改前): 拦截10轮 → B(改后): 拦截6轮",
            "A(改前): 调用10轮 → B(改后): turns=6",
            "A(改前): 调用10轮 → B(改后): 调用6轮完成",
        ):
            r = ledger_set("ab", bad_round)
            self.assertNotEqual(r.returncode, 0, bad_round)
        # publish-side: illegal ledger row fails G4
        self.write_ledger([self.ledger_item(1, YESTERDAY, "ab", ab="A(改前): 10 次 → B(改后): 调用 55 次")])
        proc, data = self.publish(self.build_brief(YESTERDAY), self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("G4", data["failedGates"])
        self.assertTrue(any("b_side_missing_outcome_metric" in e for e in data["errors"]))
        # publish-side scan brief/full pair (ledger valid)
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        brief = self.build_brief(YESTERDAY).replace("## 三、工作质量与效果\n\n", "## 三、工作质量与效果\n\n- 旧实验：A(改前): 10 次 → B(改后): 无变更空跑\n")
        proc, data = self.publish(brief, self.build_full(YESTERDAY, extra="A(改前): 10 次 → B(改后): jq 4.1×"))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("G4", data["failedGates"])
        errs = " ".join(data["errors"])
        self.assertIn("empty_run_zero_sample", errs)
        self.assertIn("b_side_missing_outcome_metric", errs)
        self.assertIn("brief:", errs)
        self.assertIn("full:", errs)
        # boundary: legal apply/canceled rows, section6 future goals and raw historical full evidence are not rejected
        apply_item = self.ledger_item(2, YESTERDAY, "apply", ab="A(改前): 20s → B(改后): 暂无真实流量，待明日实盘", title="合法apply")
        canceled_item = self.ledger_item(3, YESTERDAY, "canceled", ab="A(改前): 调用10轮 → B(改后): 调用6轮", title="历史取消")
        self.write_ledger([apply_item, canceled_item])
        full_boundary = self.build_full(YESTERDAY, items=[apply_item, canceled_item]) + "\n## 原始事实包\n\n### 历史\n\n## 旧实验\n\n历史原始证据：A(改前): 10 次 → B(改后): 无变更空跑\n"
        proc, data = self.publish(self.build_brief(YESTERDAY, items=[apply_item, canceled_item]), full_boundary)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        future_rows = ["| 🔴 成本 9 条 | 根因 | 目标 A(改前): 调用10轮 → B(改后): 调用6轮 | A类 当场已闭环(已收窄入口) |"]
        proc, data = self.publish(self.build_brief(YESTERDAY, red_rows=future_rows), self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_g5_ssot_four_steps_zero_explanation(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        for label in ("扫描", "代码优先过筛", "反向减法字节", "清理动作"):
            with self.subTest(missing=label):
                s5 = [
                    "| 步骤 | 回执 |", "|---|---|",
                    "| 扫描 | 扫描 23 条 |", "| 代码优先过筛 | 过筛 2 项 |",
                    "| 反向减法字节 | 128B 删减 |", "| 清理动作 | 清理 1 项 |",
                ]
                s5 = [line for line in s5 if label not in line or line.startswith("| 步骤") or line.startswith("|---")]
                proc, data = self.publish(self.build_brief(YESTERDAY, section5=s5), self.build_full(YESTERDAY))
                self.assertEqual(proc.returncode, 1, label)
                self.assertTrue(any("ssot_step_missing" in e or "ssot_reverse" in e for e in data["errors"]), data["errors"])
        bad_texts = {
            "empty": "| 扫描 |  |", "todo": "| 扫描 | {{TODO:填}} |",
            "zero_no_reason": "| 反向减法字节 | 0 |",
        }
        base5 = ["| 步骤 | 回执（真实扫描/代码优先/反向减法字节/清理动作） |", "|---|---|", "| 扫描 | 扫描 23 条 |", "| 代码优先过筛 | 过筛 2 项 |", "| 反向减法字节 | 128B 删减 |", "| 清理动作 | 清理 1 项 |"]
        for name, repl in bad_texts.items():
            with self.subTest(name=name):
                if name == "empty":
                    s5 = [l.replace("| 扫描 | 扫描 23 条 |", repl) for l in base5]
                elif name == "todo":
                    s5 = [l.replace("| 扫描 | 扫描 23 条 |", repl) for l in base5]
                else:
                    s5 = [l.replace("| 反向减法字节 | 128B 删减 |", repl) for l in base5]
                proc, data = self.publish(self.build_brief(YESTERDAY, section5=s5), self.build_full(YESTERDAY))
                self.assertEqual(proc.returncode, 1, name)
        # genuine zero with explanation passes (even when table header mentions all four step names)
        s5_zero = [l.replace("| 反向减法字节 | 128B 删减 |", "| 反向减法字节 | 0（本轮无已代码接管条款可删） |") for l in base5]
        proc, data = self.publish(self.build_brief(YESTERDAY, section5=s5_zero), self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class TestPublishG6AtomicSend(Base):
    def test_g6_repeated_red_two_days_and_degraded_first_day_escalation(self):
        # previous-day archive has same red stable id Item #7
        prev = self.archive_dir / f"daily-review-{DAY_BEFORE}.md"
        prev.write_text(
            "# prev\n\n<!-- GATE:BIND_START -->\n"
            "| 触发数据证据（精确数字） | 根因 | 改进方案 & 锁定目标 A/B 指标 | 执行分层与状态 |\n|---|---|---|---|\n"
            "| 🔴 漏洞 9 条 | 同一根因 | 目标 $1.00/日 | A类 Item #7 |\n<!-- GATE:BIND_END -->\n",
            encoding="utf-8",
        )
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        red = ["| 🔴 漏洞 8 条 | 同一根因 | 目标 $1.00/日 | A类 Item #7 |"]
        proc, data = self.publish(self.build_brief(YESTERDAY, red_rows=red), self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(data["escalationRequired"])
        self.assertEqual(data["repeatedRedIds"], ["item:7"])
        ab = (self.archive_dir / f"daily-review-{YESTERDAY}.md").read_text(encoding="utf-8")
        self.assertIn("⚠️ 连续2日未见效", ab)
        # row itself marked
        self.assertTrue(any("⚠️ 连续2日未见效" in ln and "漏洞 8 条" in ln for ln in ab.splitlines()))
        sends = self.fake_sends()
        self.assertEqual([s["to"][0] for s in sends], ["bot:Utility", "bot:Planner"])
        self.assertEqual([s["chat"] for s in sends], [["new"], []])
        self.assertEqual([x["newChat"] for x in data["sends"]], [True, False])
        self.assertEqual(sends[0]["from"], ["orca:background-tasks"])
        self.assertEqual(sends[0]["subject"], [f"[cron-daily-stage1] {YESTERDAY} 每日复盘晨报"])
        self.assertEqual(sends[1]["subject"], [f"[cron-daily-stage1] {YESTERDAY} 每日复盘红灯升级（联合复核根因）"])
        self.assertIn("联合复核根因", sends[1]["body"])
        self.assertIn("⚠️ 连续2日未见效", sends[1]["body"])
        # rerun: no duplicate home nor escalation
        n_before = len(sends)
        proc2, d2 = self.publish(self.build_brief(YESTERDAY, red_rows=red), self.build_full(YESTERDAY))
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertEqual(len(self.fake_sends()), n_before)
        self.assertTrue(all(x.get("deduped") for x in d2["sends"]))
        self.assertEqual([x["newChat"] for x in d2["sends"]], [True, False])
        # B-class and escape-valve rows with Item/msg references in evidence use the same identity as history
        for (tag, row, expect_id) in (
            ("b", "| 🔴 假绿 3 单 Item #7 | 缺少结果断言 | 目标误放0 | B类 待Owner确认Spec(门禁策略) |", "spec:门禁策略"),
            ("e", "| 🔴 假绿 4 单 msg_abc123 | 缺少结果断言 | 目标误放0 | 逃生阀 观测免立项(仅观测不立项) |", "escape:仅观测不立项"),
        ):
            adir = self.tmp / f"archive-{tag}"; adir.mkdir()
            (adir / f"daily-review-{DAY_BEFORE}.md").write_text(
                "# prev\n\n<!-- GATE:BIND_START -->\n"
                "| 触发数据证据（精确数字） | 根因 | 改进方案 & 锁定目标 A/B 指标 | 执行分层与状态 |\n|---|---|---|---|\n"
                + row + "\n<!-- GATE:BIND_END -->\n",
                encoding="utf-8",
            )
            self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
            before = len(self.fake_sends())
            proc, data = self.publish(self.build_brief(YESTERDAY, red_rows=[row]), self.build_full(YESTERDAY), env_over={"ORCA_ARCHIVE_DIR": str(adir)})
            self.assertEqual(proc.returncode, 0, tag + proc.stdout + proc.stderr)
            self.assertTrue(data["escalationRequired"], tag)
            self.assertEqual(data["repeatedRedIds"], [expect_id], tag)
            self.assertIn("⚠️ 连续2日未见效", (adir / f"daily-review-{YESTERDAY}.md").read_text(encoding="utf-8"))
            sends = self.fake_sends()
            self.assertEqual(len(sends), before + 2, tag)
            self.assertEqual([sends[-2]["chat"], sends[-1]["chat"]], [["new"], []], tag)
            self.assertIn(expect_id, sends[-1]["body"])

    def test_g6_first_day_degraded_escalates_and_preserves_red_semantics(self):
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        brief = self.build_brief(YESTERDAY, stage1_status="degraded")
        # add real red banner like draft output
        brief = brief.replace("\n\n## 一、整体成本", "\n\n> 🔴 stage1_status=degraded：Stage1 上游 daily_topdown_report.mjs 经 3 次有界退避重试耗尽（vsock 110）。\n\n## 一、整体成本", 1)
        proc, data = self.publish(brief, self.build_full(YESTERDAY))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(data["degraded"])
        self.assertTrue(data["escalationRequired"])
        ab = (self.archive_dir / f"daily-review-{YESTERDAY}.md").read_text(encoding="utf-8")
        self.assertIn("🔴 stage1_status=degraded", ab)
        self.assertIn("⚠️ 连续2日未见效", ab)
        sends = self.fake_sends()
        self.assertEqual([s["to"][0] for s in sends], ["bot:Utility", "bot:Planner"])
        self.assertEqual([s["chat"] for s in sends], [["new"], []])
        self.assertEqual([x["newChat"] for x in data["sends"]], [True, False])
        self.assertIn("联合复核根因", sends[1]["body"])
        # gate failure + degraded: zero archive write and zero sends
        for p in list(self.archive_dir.glob("*")):
            if p.name != f"daily-review-{YESTERDAY}.md" and p.name != f"daily-review-{YESTERDAY}-full.md":
                p.unlink()
        self.orca_log.unlink(missing_ok=True)
        # fresh archive dir for gate-fail/no-send proof
        self.archive_dir = self.tmp / "archive2"
        self.archive_dir.mkdir()
        bad_brief = self.build_brief(YESTERDAY, stage1_status="degraded", todo=True)
        proc_bad, data_bad = self.publish(bad_brief, self.build_full(YESTERDAY))
        self.assertEqual(proc_bad.returncode, 1)
        self.assertEqual(list(self.archive_dir.iterdir()), [])
        self.assertEqual(self.fake_sends(), [])

    def test_atomic_pair_failure_no_half_product_and_send_failure_honest(self):
        # direct write_pair_atomic rollback
        a = self.tmp / "pairA.txt"
        a.write_text("old-A", encoding="utf-8")
        b_dir = self.tmp / "pairB-is-dir"
        b_dir.mkdir()
        with self.assertRaises(Exception):
            CRON_MOD.write_pair_atomic(str(a), "new-A", str(b_dir), "new-B")
        self.assertEqual(a.read_text(encoding="utf-8"), "old-A")
        # publish archive second-file failure: no half product, no send
        self.write_ledger([self.ledger_item(1, YESTERDAY, "verified")])
        full_target = self.archive_dir / f"daily-review-{YESTERDAY}-full.md"
        full_target.mkdir()
        brief, full = self.build_brief(YESTERDAY), self.build_full(YESTERDAY)
        proc, data = self.publish(brief, full)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual(data["status"], "archive_write_failed")
        self.assertFalse((self.archive_dir / f"daily-review-{YESTERDAY}.md").exists())
        self.assertEqual(self.fake_sends(), [])
        # send failure: archives remain, honest exit2 + diagnosable, no false ok
        full_target.rmdir()
        proc, data = self.publish(brief, full, env_over={"FAKE_ORCA_MODE": "fail"})
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertEqual(data["status"], "send_failed")
        self.assertFalse(data["ok"])
        self.assertTrue(data["published"])
        self.assertTrue(data["errors"])
        self.assertEqual(len(self.fake_sends()), 3)  # 3 send attempts, none success
        self.assertTrue(all(s["chat"] == ["new"] and s["to"] == ["bot:Utility"] for s in self.fake_sends()))
        self.assertEqual(data["sends"][0]["newChat"], True)
        self.assertEqual(len(data["sends"][0]["attempts"]), 3)
        self.assertNotIn("<!-- stage1-delivery home", (self.archive_dir / f"daily-review-{YESTERDAY}-full.md").read_text(encoding="utf-8"))
        # rerun with working orca sends home once as a new chat and writes the marker
        proc2, d2 = self.publish(brief, full)
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        self.assertEqual(d2["status"], "published")
        self.assertEqual(len(self.fake_sends()), 4)
        self.assertEqual(self.fake_sends()[-1]["chat"], ["new"])
        self.assertEqual(d2["sends"][0]["newChat"], True)
        self.assertIn("<!-- stage1-delivery home msg_fake", (self.archive_dir / f"daily-review-{YESTERDAY}-full.md").read_text(encoding="utf-8"))


class TestGuardAndPromptAndRealSamples(Base):
    def run_hook(self, command, env_over=None):
        env = dict(os.environ)
        env["ORCA_TELEMETRY_DISABLE"] = "1"
        env["OPS_TELEMETRY_PATH"] = str(self.tmp / "hook_tel.jsonl")
        env.update(env_over or {})
        payload = {"tool_name": "Bash", "tool_input": {"command": command, "run_in_background": True}, "session_id": "test"}
        proc = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=20)
        out = proc.stdout.strip()
        try:
            data = json.loads(out) if out else {}
        except Exception:
            data = {"raw": out}
        return proc.returncode, data

    def test_guard_blocks_only_daily_review_home_bypass_and_preserves_legal(self):
        orca_bin = str(Path.home() / ".orca/cli/bin/orca")
        blocked_cmds = [
            'orca orchestration send --to bot:Utility --type handoff --subject "2026-12-29 每日复盘" --body "正文" --json',
            'orca orchestration send --to bot:Utility --type message --subject "日报" --body "今日复盘正文：成本 $626" --json',
            f'python3 {orca_bin} orchestration send --to=bot:Utility --subject="x" --body="daily-review body" --json',
        ]
        for cmd in blocked_cmds:
            with self.subTest(cmd=cmd):
                rc, data = self.run_hook(cmd)
                self.assertEqual(rc, 0)
                out = data.get("hookSpecificOutput") or {}
                self.assertEqual(out.get("permissionDecision"), "deny", data)
                self.assertIn("--publish", out.get("permissionDecisionReason", ""))
        # body-file daily review blocked
        bf = self.tmp / "body.md"
        bf.write_text("2026-12-29 每日复盘正文", encoding="utf-8")
        rc, data = self.run_hook(f'orca orchestration send --to bot:Utility --type handoff --subject "hello" --body-file {bf} --json')
        self.assertEqual((data.get("hookSpecificOutput") or {}).get("permissionDecision"), "deny")
        # legal: normal Home message without daily review content
        rc, data = self.run_hook('orca orchestration send --to bot:Utility --type message --subject "Item 375 状态同步" --body "普通同步" --json')
        self.assertNotEqual((data.get("hookSpecificOutput") or {}).get("permissionDecision"), "deny", data)
        # legal Item365/orca:background-tasks Cron notification (even if body mentions daily review header word? subject CI)
        rc, data = self.run_hook('orca orchestration send --from orca:background-tasks --to bot:Utility --type message --subject "[CI终态] cron 通知" --body "每日复盘 CI 状态：green" --json')
        self.assertNotEqual((data.get("hookSpecificOutput") or {}).get("permissionDecision"), "deny", data)
        # legal: explicit --chat / --item route preserved
        rc, data = self.run_hook('orca orchestration send --to bot:Utility --chat new --type message --subject "2026-12-29 每日复盘" --body "正文" --json')
        self.assertNotEqual((data.get("hookSpecificOutput") or {}).get("permissionDecision"), "deny", data)
        rc, data = self.run_hook('orca orchestration send --to bot:Utility --item 375 --type message --subject "每日复盘" --body "正文" --json')
        self.assertNotEqual((data.get("hookSpecificOutput") or {}).get("permissionDecision"), "deny", data)
        # owner override still works
        rc, data = self.run_hook('ORCA_OWNER_OVERRIDE=1 orca orchestration send --to bot:Utility --type handoff --subject "2026-12-29 每日复盘" --body "正文"', {"ORCA_OWNER_OVERRIDE": "1"})
        self.assertNotEqual((data.get("hookSpecificOutput") or {}).get("permissionDecision"), "deny", data)
        # legal: scoped engineering handoff, deployment question and Item365 canary are not report delivery
        for cmd in (
            'orca orchestration send --to bot:Utility --type handoff --subject "[scope:medium] Item 374 每日复盘 Phase1 过审交接部署" --body "请部署" --json',
            'orca orchestration send --to bot:Utility --type question --subject "daily-review 部署问题" --body "请核对" --json',
            'orca orchestration send --to bot:Utility --type message --subject "daily-review 部署问题" --body "请核对" --json',
            'orca orchestration send --from orca:background-tasks --to bot:Utility --type message --subject "canary 状态" --body "每日复盘 canary ok" --json',
        ):
            rc, data = self.run_hook(cmd)
            self.assertNotEqual((data.get("hookSpecificOutput") or {}).get("permissionDecision"), "deny", data)
        # Live independent hook rules remain active alongside the daily-review Home guard:
        # perf poll detection (heredoc and short one-shot probe false positives fixed; long sleep/loop/nested jump detected).
        spec = importlib.util.spec_from_file_location("item374_merged_hook", HOOK)
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        self.assertIsNone(hook._perf_bash_pattern("cat <<'EOF'\nwhile true; do sleep 1; nvidia-smi; done\nEOF"))
        self.assertIsNone(hook._perf_bash_pattern("sleep 1; nvidia-smi"))
        for cmd in (
            "sleep 60; nvidia-smi",
            "while true; do sleep 1; cat poll.out; done",
            'bash -c "sleep 60; nvidia-smi"',
            "while true; do sleep 2; nvidia-smi; done",
        ):
            self.assertEqual(hook._perf_bash_pattern(cmd), "manual_poll", cmd)
        # Live CLI-help cache gate: assignment prefix, multi-pipeline, && shell form, and heredoc exemption.
        cache = self.tmp / "cli_help_cache"
        cache.mkdir()
        (cache / "orca__orchestration_send.txt").write_text("cached help\n", encoding="utf-8")
        (cache / "orca__bot_chats.txt").write_text("cached help\n", encoding="utf-8")
        saved = {k: os.environ.get(k) for k in ("CLI_HELP_CACHE_DIR", "ORCA_TELEMETRY_DISABLE", "OPS_TELEMETRY_PATH")}
        os.environ["CLI_HELP_CACHE_DIR"] = str(cache)
        os.environ["ORCA_TELEMETRY_DISABLE"] = "1"
        os.environ["OPS_TELEMETRY_PATH"] = str(self.tmp / "hook_tel.jsonl")
        try:
            for cmd in (
                "orca orchestration send --help | head -1",
                "FOO=1 orca orchestration send --help | head -1",
                "orca orchestration send --help | head -1; orca bot chats --help | head -1",
                "true && orca orchestration send --help | head -1",
            ):
                reason = hook._cli_help_gate(cmd)
                self.assertTrue(reason and "cli-help-cache" in reason, (cmd, reason))
            self.assertIsNone(hook._cli_help_gate("cat <<'EOF'\norca orchestration send --help | head -1\nEOF"))
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        # Live new entry through the real CLI process emits exactly one telemetry line on deny.
        tel = self.tmp / "live_tel.jsonl"
        rc, data = self.run_hook(
            "FOO=1 orca orchestration send --help | head -1",
            {"CLI_HELP_CACHE_DIR": str(cache), "ORCA_TELEMETRY_DISABLE": "0", "OPS_TELEMETRY_PATH": str(tel)},
        )
        out = data.get("hookSpecificOutput") or {}
        self.assertEqual(out.get("permissionDecision"), "deny", data)
        self.assertIn("cli-help-cache", out.get("permissionDecisionReason", ""))
        tel_rows = [json.loads(line) for line in tel.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(tel_rows), 1, tel_rows)
        self.assertEqual(tel_rows[0].get("rule"), "cli_help_cache_gate")
        self.assertEqual(tel_rows[0].get("decision"), "deny")

    def test_prompt_update_required_terms(self):
        txt = PROMPT.read_text(encoding="utf-8")
        for term in ("09:20", "09:30", "一、整体成本", "二、逐 Action 指标去黑盒", "三、工作质量与效果", "四、事后回溯与成对 A→B", "五、SSOT 4 步回执", "六、今日改进清单（数据驱动）", "触发数据证据（精确数字）", "执行分层与状态", "待Owner确认Spec", "观测免立项", "improvement_ledger.json", "--draft", "--publish", "reasoning-model:high", "一行", "连续2日未见效", "degraded"):
            self.assertIn(term, txt)

    def test_real_ledger_and_historical_archive_read_only_samples(self):
        real_ledger = Path.home() / ".orca/state/improvement_ledger.json"
        real_review = Path.home() / ".orca/bots/bot-4/memory/archive/daily-review-2026-12-29.md"
        if not real_ledger.exists():
            self.skipTest("real ledger not available")
        mod, err = CRON_MOD.load_ledger_module({"IMPROVEMENT_LEDGER_SCRIPT": str(LEDGER)})
        self.assertIsNotNone(mod, err)
        data = json.loads(real_ledger.read_text(encoding="utf-8"))
        items = data.get("items") or []
        scope = [it for it in items if it.get("stage") in ("ab", "verified") and it.get("ab_metrics")]
        self.assertGreaterEqual(len(scope), 1)
        bad = [(it.get("id"), mod.validate_ab_metrics(it.get("ab_metrics"))) for it in scope if mod.validate_ab_metrics(it.get("ab_metrics"))]
        self.assertEqual(bad, [], f"real in-scope ledger must pass without weakening rules: {bad}")
        # real 12-28 and 12-29 handwritten/old-format reports must NOT pass G1 six-section v3 gate
        # 2026-12-28 old handwritten format must NOT pass G1 six-section v3 gate
        # (2026-12-29 was later migrated in place to the six-section v3 format).
        for d in ("2026-12-28",):
            rp = Path.home() / f".orca/bots/bot-4/memory/archive/daily-review-{d}.md"
            if rp.exists():
                g1, brief_text, _ = CRON_MOD.gate_g1(str(rp), str(rp))
                self.assertFalse(g1["ok"], d)
                self.assertGreater(len(g1["errors"]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
