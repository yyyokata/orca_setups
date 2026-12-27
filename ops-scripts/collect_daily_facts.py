#!/usr/bin/env python3
"""Zero-token collector for Daily Token Efficiency & Team Division Review (Stage 1)."""
import argparse
import csv
import datetime as dt
import gzip
import io
import json
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path



def _load_local_profile():
    path = os.environ.get("ORCA_LOCAL_PROFILE") or os.path.expanduser("~/.orca/local-profile.json")
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_PROFILE = _load_local_profile()
_CFG = _PROFILE.get("collect") if isinstance(_PROFILE.get("collect"), dict) else {}
_BOTS_MAP = _PROFILE.get("bots") if isinstance(_PROFILE.get("bots"), dict) else {}
_MODEL_ALIASES = _CFG.get("model_family_aliases") if isinstance(_CFG.get("model_family_aliases"), dict) else {}
MODEL_FAMILY_GEMINI = str(_MODEL_ALIASES.get("gemini") or "gemini")
MODEL_FAMILY_DEEPSEEK = str(_MODEL_ALIASES.get("deepseek") or "deepseek")
HOME = str(_PROFILE.get("home") or os.path.expanduser("~"))
ORCA_ROOT = os.environ.get("ORCA_ROOT") or str(_PROFILE.get("orca_root") or os.path.join(HOME, ".orca"))
MAGPIE = str(_CFG.get("magpie") or os.environ.get("MAGPIE_CLI", "magpie"))
USAGE_PATH = str(_CFG.get("usage_path") or os.environ.get("MAGPIE_USAGE_PATH", "~/.config/magpie/usage.jsonl"))
USAGE_ARCHIVE_DIR = Path(str(_CFG.get("usage_archive_dir") or os.environ.get("MAGPIE_USAGE_ARCHIVE_DIR", os.path.join(os.path.dirname(os.path.expanduser(USAGE_PATH)), "usage-archive"))))
ORCA = os.environ.get("ORCA_CLI_COMMAND", "orca")
STALLED_SCRIPT = str(_CFG.get("stalled_script") or os.environ.get("STALL_DETECTOR_SCRIPT", os.path.join(ORCA_ROOT, "bots", "patrol", "scripts", "detect_stalled_loops.py")))
RELAY_HEALTH_PATH = Path(str(_CFG.get("relay_health_path") or os.environ.get("RELAY_HEALTH_PATH", os.path.expanduser("~/.orca-relay/health.json"))))
ARCHIVE_DIR = Path(str(_CFG.get("archive_dir") or os.environ.get("ORCA_ARCHIVE_DIR", os.path.join(ORCA_ROOT, "bots", "utility", "memory", "archive"))))
ORCHESTRATION_DB = str(_CFG.get("orchestration_db") or os.environ.get("ORCA_ORCHESTRATION_DB", os.path.join(ORCA_ROOT, "orchestration.db")))

SH_TZ = dt.timezone(dt.timedelta(hours=8))

BOTS = [str(x) for x in (_CFG.get("bots") or ["planner", "lead", "utility"])]
if isinstance(_CFG.get("bot_dirs"), list) and _CFG.get("bot_dirs"):
    BOT_DIRS = [
        (str(row[0]), Path(str(row[1])), str(row[2]))
        for row in _CFG["bot_dirs"]
        if isinstance(row, (list, tuple)) and len(row) >= 3
    ]
else:
    BOT_DIRS = [
        (role, Path(os.path.join(ORCA_ROOT, "bots", role)), re.sub(r"[^A-Za-z0-9]", "-", os.path.join(ORCA_ROOT, "bots", role)))
        for role in ("planner", "lead", "utility")
    ]
PROJ_TO_BOT = {proj_dir: label for label, _, proj_dir in BOT_DIRS}
CLAUDE_PROJECTS_DIR = Path(str(_CFG.get("claude_projects_dir") or os.environ.get("CLAUDE_PROJECTS_DIR", os.path.expanduser("~/.claude/projects"))))
DOC_WARN_BYTES = 8192
MEM_MAX_FILES = 10
MEM_MAX_SINGLE_BYTES = 8192
MEM_MAX_TOTAL_BYTES = 51200
ARCHIVE_RETENTION_DAYS = 14
SHARED_RULES_DIR = Path(str(_CFG.get("shared_rules_dir") or os.path.join(ORCA_ROOT, "bots", "shared-rules")))
SESSION_WARN_MB = 3.0
SESSION_REDLINE_MB = 5.0
TIER_272K = 272000
LEDGER_PATH = str(_CFG.get("ledger_path") or os.environ.get("ORCA_LEDGER_PATH", ""))
CANARY_LOG_PATH = str(_CFG.get("canary_log_path") or os.environ.get("CANARY_LOG_PATH", ""))
TEAM_POOL_PROVIDER = str(_CFG.get("team_pool_provider") or "provider-secondary")
PRIMARY_PROVIDER = str(_CFG.get("primary_provider") or "provider-primary")
TEAM_POOL_LABEL = str(_CFG.get("team_pool_label") or f"Team pool share (`{TEAM_POOL_PROVIDER}`)")
ITEM_COST_OMITTED_TEMPLATE = str(_CFG.get("item_cost_omitted_template") or "- {n} additional keys omitted from the table but included in allocated total.")
SSOT_ZERO_DRIFT_LINE = str(_CFG.get("ssot_zero_drift_line") or "- ✅ 3-Bot SSOT dumb-pointer zero drift")
SSOT_STALE_RE = re.compile(str(_CFG.get("ssot_stale_regex") or r"\bcoder\b|(?:4|四)\s*Bot\b|\bfour[\s-]*bots?\b"), re.I)
SSOT_RETIRED_MARKER = str(_CFG.get("ssot_retired_marker") or "retired")
SSOT_NEAR_RE = re.compile(str(_CFG.get("ssot_near_regex") or r"shared-rules|model-tier-table|code-review-protocol|ops-and-ci-gates|handoff-protocol|SSOT|protocol|gate"), re.I)
SSOT_MISSING_SNIPPET = str(_CFG.get("ssot_missing_snippet") or "missing shared-rules/INDEX.md dumb pointer")
ALERT_BOT_NAMES = [str(x) for x in (_CFG.get("alert_bot_names") or ["planner", "lead", "worker", "utility"])]
WORKSPACE_DIR = str(_PROFILE.get("workspace") or os.path.join(HOME, "Workspace"))
WORKSPACE_PROJ_KEY = re.sub(r"[^A-Za-z0-9]", "-", WORKSPACE_DIR)

TAG_RE = re.compile(r"\[tier:[^\]\s\"']+\|bucket:[^\]\s\"']+[^\]\"']*\]")
REWORK_RE = re.compile(r"(返工|重判|重开|\bR[23]\b|NEEDS_FIX|二次整改|回炉|重做)", re.I)
EXT_REJECT_RE = re.compile(
    r"(需修改|Changes\s*Requested|request\s*changes|外部打回|评审打回|被驳回|"
    r"(?:发现|存在|真|新增|遗留|阻断|打回|必改|待修|致命|严重|高危)\s*P0|"
    r"\bP0\s*(?:缺陷|阻断|Bug|漏洞|打回|锁风暴|崩溃|泄漏))",
    re.I,
)
NEGATED_P0_RE = re.compile(
    r"(?:(?:无|零|没有|未发现|未见|已清零|无新增|无遗留|无残余|无待修[^\s，。；,.;]{0,6}|0\s*(?:个|项|条)?)\s*P0|P0\s*(?:为\s*0|清零|归零|[:：=]\s*0|\s*0\s*(?:个|项|条)))",
    re.I,
)
MR_ID_RE = re.compile(r"!\d{2,6}")
OWNER_CORRECTION_RE = re.compile(
    r"(工作失误|失误|搞错|不应该|不该|漏发|死锁|重做|撤回|不对|断了)"
)
SPIKE_COST_USD = 6.0
SPIKE_COMPACT_CNT = 5

STAGE_ORDER = ("design", "code", "review", "rework", "other")
STAGE_LABELS = {"design": "设计", "code": "编码", "review": "审核", "rework": "返工", "other": "其他"}
STAGE_TOP_ITEMS = 25
_STAGE_ACTION_TAG_RE = re.compile(
    r"(?<![A-Za-z0-9])action\s*[:：]\s*(A[0-5](?:\s*[/+]\s*A[0-5])*)(?![A-Za-z0-9]|\s*[/+]\s*A)", re.I
)
_STAGE_FRONT_ROLE_RE = re.compile(
    r"(?P<review>独立\s*(?:L[1-3]\s*)?(?:只读)?(?:审阅|审查|复核|复验|审核|审计)|只读审阅席|"
    r"独立[^\n，。；,;]{0,16}(?:Find|Verify)|(?:独立(?:异构)?|定点)只读(?:诊断|根因核证)|"
    r"(?:新|原)(?:独立|异构)[^\n，。；,;]{0,16}(?<![A-Za-z0-9])A[34](?![A-Za-z0-9]|\s*(?:残余|已|报告|发现))|"
    r"原(?:独立[^\n，。；,;]{0,16})?\s*(?<![A-Za-z0-9])A[34](?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])A[34](?![A-Za-z0-9])\s*(?:[：:]|唯一定点|同席|只读|异构|规格|来源措辞|Find|Verify))"
    r"|(?P<design>^Stage\s*1\b|(?<![A-Za-z0-9])A1(?![A-Za-z0-9])\s*(?:[：:]|续|只补|原文|事实|客观|采集|取证|包装|增补|增量|静态|补齐|Worker)|"
    r"(?:原(?:独立)?|续)\s*(?<![A-Za-z0-9])A1(?![A-Za-z0-9])|(?<![A-Za-z0-9])A0(?![A-Za-z0-9])\s*(?:客观|补证|取证))"
    r"|(?P<coding>Coding\s+Worker(?:\s+Task)?|独立\s*编码|续原编码|继续原编码|"
    r"原\s*(?<![A-Za-z0-9])A2(?![A-Za-z0-9])[^\n，。；,;]{0,20}(?:续接|工作树[^\n，。；,;]{0,12}继续)|"
    r"(?<![A-Za-z0-9])A2(?![A-Za-z0-9])\s*实现)"
    r"|(?P<other>(?<![A-Za-z0-9])A5(?![A-Za-z0-9])[^\n，。；,;]{0,12}(?:作者回复|草稿|回评))", re.I,
)
_STAGE_SUBJECT_STOP_RE = re.compile(
    r"不抵(?:扣)?|不计入|不是|已(?:完成|确认|\s*CONFIRMED|\s*PASS|核实)|发现|来源|引用|报告|背景", re.I
)
_STAGE_REVIEW_ACTION_RE = re.compile(
    r"(?P<strong>对抗审查|精简[^\n，。；,;]{0,6}审查|直审|深度审计|只读裁定|"
    r"定点(?:裁决|终裁|反证)|独立核实|反证|三\s*subject|(?:增量|窄)核验|"
    r"独立[^\n，。；,;]{0,8}(?:审阅|审查|复核|裁决|终裁|终核)|"
    r"只读\s*(?:审查|审计|评审|复核|验证|核验|调查|排查)|安全审查|主审|审阅|复核|盲审(?!之?后)|"
    r"(?:三态|异构)\s*(?:verify|验证|核验|复核|终核|终裁|裁定|裁决|gap)|gap\s*sweep|"
    r"(?<![A-Za-z])find(?![A-Za-z])|(?<![A-Za-z])verify(?![A-Za-z]))"
    r"|(?P<weak>终核|终裁|裁决|裁定)", re.I,
)
_STAGE_CODING_VERB_RE = re.compile(
    r"(?P<impl>实现|编码|开发|编写|落地|重写|续写|implement|rewrite)|"
    r"(?P<rework>返工|整改|返修|修复(?!版)|续修|补修|修补|修正|回炉|重做|重判|二次整改|终局收口|"
    r"冲突对齐|最小(?:修正|整改|必修)|热修|改码|重推|重打|重放|重交付|"
    r"(?<![A-Za-z0-9])rebase(?![A-Za-z0-9])|fix\s*review|NEEDS_FIX|(?<![A-Za-z])amend(?![A-Za-z]))", re.I,
)
_STAGE_CLOSEOUT_RE = re.compile(
    r"(已放行|(?<!不)放行|提交推送|(?<!不)推送(?!前)|(?<!不)发布|清理[^\n，。；,;]{0,24}(?:基线|快照|资源|现场)|清场|巡检|压测|"
    r"(?:CI|Unit|Coverage)\s*(?:恢复)?\s*(?:回读|实读|终态)|终态回读|精确回读|"
    r"ready\s*(?:送审|交付|收尾)|送审)", re.I,
)
_STAGE_DESIGN_RE = re.compile(
    r"(?P<primary>只读\s*(?:架构|方案)?设计|客观(?:事实|证据)(?:包|前序)|事实包|事实采集|事实打包|"
    r"补(?:真实)?\s*(?<![A-Za-z0-9])A0(?![A-Za-z0-9])\s*(?:客观)?证据|独立事实)|"
    r"(?P<fallback>设计|方案|规划|架构|调研|research|spec|plan|收集打包|切片打包|打包|探路|选型|"
    r"客观卡|静态卡|底稿|导航|切片|证据包|溯源|盘点|摸清|事实刷新|草稿)", re.I,
)
_STAGE_LOW_CODING_RE = re.compile(r"迁移|补齐|重构|删除|接续|refactor", re.I)
_STAGE_R2_RE = re.compile(r"(?<![A-Za-z0-9])R[2-9](?![0-9])")
_STAGE_ACTION_CLASSES = {"A0": "design", "A1": "design", "A2": "coding", "A3": "review", "A4": "review", "A5": "other"}

def sh_day_bounds(date_str):
    """Return (start_sec, end_sec, utc_start_iso, utc_end_iso) for Asia/Shanghai calendar date."""
    d = dt.datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=SH_TZ)
    start_s = d.timestamp()
    end_s = start_s + 86400.0
    utc_start = dt.datetime.fromtimestamp(start_s, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    utc_end = dt.datetime.fromtimestamp(end_s, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return start_s, end_s, utc_start, utc_end


def _parse_iso_epoch(ts_str):
    """Parse ISO-8601 timestamp (including Z or >6 fractional digits) to UTC epoch seconds."""
    if not ts_str:
        return 0.0
    s = str(ts_str).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    try:
        return dt.datetime.fromisoformat(s).timestamp()
    except Exception:
        try:
            return dt.datetime.fromisoformat(s[:19]).replace(tzinfo=SH_TZ).timestamp()
        except Exception:
            return 0.0


def _ts_in_sh_date(ts_str, date_str, day_start_s, day_end_s):
    """Fast-path check whether an ISO timestamp falls in target Asia/Shanghai date."""
    if not ts_str:
        return False
    if ts_str.startswith(date_str) and ("+08:00" in ts_str or "+0800" in ts_str):
        return True
    ep = _parse_iso_epoch(ts_str)
    return day_start_s <= ep < day_end_s


def _fmt_sh_time(ts_str):
    """Format ISO timestamp to Asia/Shanghai 'HH:MM:SS'."""
    ep = _parse_iso_epoch(ts_str)
    if ep <= 0:
        return (ts_str or "")[:19]
    return dt.datetime.fromtimestamp(ep, tz=SH_TZ).strftime("%H:%M:%S")


def _fmt_tok(n):
    n = float(n or 0)
    if abs(n) >= 1e9:
        return f"{n/1e9:.2f}B"
    if abs(n) >= 1e6:
        return f"{n/1e6:.2f}M"
    if abs(n) >= 1e3:
        return f"{n/1e3:.1f}K"
    return f"{int(n)}"


def _model_family(served):
    s = (served or "").lower()
    if "deepseek" in s or MODEL_FAMILY_DEEPSEEK.lower() in s:
        return MODEL_FAMILY_DEEPSEEK
    if "gemini" in s or MODEL_FAMILY_GEMINI.lower() in s:
        return MODEL_FAMILY_GEMINI
    if "gpt" in s:
        return "gpt"
    if "claude" in s:
        return "claude"
    return s or "other"


def iter_usage_lines(max_archive_days=14):
    """Yield lines from rotated usage-archive/*.jsonl.gz plus live usage.jsonl."""
    cutoff = time.time() - max_archive_days * 86400
    if USAGE_ARCHIVE_DIR.exists():
        for gz in sorted(USAGE_ARCHIVE_DIR.glob("usage-*.jsonl.gz")):
            try:
                if gz.stat().st_mtime < cutoff:
                    continue
                with gzip.open(gz, "rt", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        yield line
            except Exception:
                continue
    if os.path.exists(USAGE_PATH):
        with open(USAGE_PATH, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                yield line


def run_cmd(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except Exception as e:
        return -1, "", str(e)


def _extract_owner_text(raw_text):
    """Strip Orca-injected wrapper blocks and return clean Owner text, or '' if non-Owner."""
    if not raw_text:
        return ""
    s = raw_text.strip()
    # Early reject whole-turn non-Owner prompts
    if "[Orca sent this automation run." in s or "You are working inside Orca, a multi-agent IDE." in s:
        return ""
    if s.startswith(("Base directory for this skill:", "This session is being continued", "<command-", "<local-command")):
        return ""

    # Remove <system-reminder>...</system-reminder>
    s = re.sub(r"<system-reminder>.*?</system-reminder>", "", s, flags=re.S).strip()

    # Iteratively strip leading Orca-injected context blocks
    for _ in range(16):
        prev = s
        # 1) Bracket header + optional Added:/Removed:/Changed: + <<< ... >>> blocks
        m = re.match(
            r"^\[[^\n\]]+\]\s*\n(?:(?:Added|Removed|Changed):\s*\n)?<<<\n.*?\n>>>\s*",
            s,
            flags=re.S,
        )
        if m:
            s = s[m.end():].strip()
            continue
        # 1b) Chained Added:/Removed:/Changed: <<< ... >>> left after MEMORY.md / memory/ header
        m = re.match(r"^(?:Added|Removed|Changed):\s*\n<<<\n.*?\n>>>\s*", s, flags=re.S)
        if m:
            s = s[m.end():].strip()
            continue
        # 1c) Topic-file change lines left after `[Your memory/ topic files changed ...]`
        m = re.match(r"^(?:New|Changed|Removed|Deleted):\s*memory/[^\n]+\s*", s)
        if m:
            s = s[m.end():].strip()
            continue
        # 2) SOUL.md full replacement block: strip header + SOUL body (ends at next Orca block / mail / after ## Never list)
        if s.startswith("[Your SOUL.md was updated"):
            # First jump to next Orca bracketed block or agent-mail boundary if present
            m_next = re.search(
                r"\n\n(?=\[(?:Orca|Your |The skills|Since your last)|──── From:)",
                s,
            )
            if m_next:
                s = s[m_next.end():].strip()
                continue
            # Otherwise SOUL.md ends after `## Never` bullet list
            m_never = re.search(r"\n## Never\s*\n+(?:- [^\n]+\n?)+", s)
            if m_never:
                s = s[m_never.end():].strip()
                continue
            # Fallback: pure SOUL.md update with no trailing owner text
            return ""
        # 3) Linked skills update block
        m = re.match(
            r"^\[The skills from your linked projects[^\]]*\]\s*(?:\n+## Skills from linked projects)?\s*\n+Skills from [^\n]+(?:\n(?:- [^\n]+|\s*))*\n*",
            s,
            flags=re.S,
        )
        if m:
            s = s[m.end():].strip()
            continue
        # 4) Single bracketed Orca notices ([Since your last message: ...], [Orca: ...], [Your ...])
        m = re.match(
            r"^\[(?:Since your last message:|Orca:|Your (?:MEMORY\.md|memory/))[^\]]*\]\s*",
            s,
            flags=re.S,
        )
        if m:
            s = s[m.end():].strip()
            continue
        if s == prev:
            break

    if not s:
        return ""

    # Reject non-Owner system/agent/worker/automation/skill/compact turns
    reject_prefixes = (
        "──── From:",
        "[Orca sent this automation run.",
        "You are working inside Orca, a multi-agent IDE.",
        "Base directory for this skill:",
        "This session is being continued",
        "<command-",
        "<local-command",
        "[Orca:",
        "[Orca rules update]",
    )
    if s.startswith(reject_prefixes):
        return ""
    if "[Agent mail." in s or "──── From: ORCA" in s:
        return ""
    return s


def load_magpie_csv(date_str):
    """Fetch `magpie usage --csv` once and aggregate strictly over target Asia/Shanghai date."""
    today_str = dt.datetime.now(SH_TZ).strftime("%Y-%m-%d")
    day_start_s, day_end_s, _, _ = sh_day_bounds(date_str)
    if date_str == today_str:
        cmd = [MAGPIE, "usage", "--csv", "today"]
    else:
        try:
            delta = (dt.date.fromisoformat(today_str) - dt.date.fromisoformat(date_str)).days
        except Exception:
            delta = 1
        if delta <= 6:
            cmd = [MAGPIE, "usage", "--csv", "7d"]
        elif delta <= 29:
            cmd = [MAGPIE, "usage", "--csv", "30d"]
        else:
            cmd = [MAGPIE, "usage", "--csv", "all"]

    rc, out, err = run_cmd(cmd, timeout=45)
    empty_res = {
        "ok": False,
        "cmd": " ".join(cmd),
        "err": err,
        "calls": 0,
        "total_cost": 0.0,
        "team_pool_cost": 0.0,
        "personal_pool_cost": 0.0,
        "in": 0,
        "out": 0,
        "cr": 0,
        "cw": 0,
        "reas": 0,
        "ttft": [],
        "by_agent": defaultdict(lambda: {"calls": 0, "tok": 0, "cost": 0.0}),
        "by_model": defaultdict(lambda: {"calls": 0, "tok": 0, "cost": 0.0, "ttft": []}),
        "by_account": defaultdict(lambda: {"calls": 0, "tok": 0, "cost": 0.0}),
        "by_served_effort": defaultdict(lambda: {"calls": 0, "cost": 0.0}),
        "by_served": defaultdict(lambda: {"calls": 0, "cost": 0.0}),
        "sessions": defaultdict(lambda: {"calls": 0, "cost": 0.0, "models": Counter(), "agent": ""}),
    }
    if rc != 0 or not out:
        return empty_res

    res = empty_res
    res["ok"] = True
    reader = csv.DictReader(io.StringIO(out))
    for row in reader:
        t_val = (row.get("time") or "").strip()
        if not _ts_in_sh_date(t_val, date_str, day_start_s, day_end_s):
            continue
        try:
            cost = float(row.get("cost_usd") or 0.0)
        except ValueError:
            cost = 0.0
        v_in = int(float(row.get("input_tokens") or 0))
        v_out = int(float(row.get("output_tokens") or 0))
        v_cw = int(float(row.get("cache_write_tokens") or 0))
        v_cr = int(float(row.get("cache_read_tokens") or 0))
        v_reas = int(float(row.get("reasoning_tokens") or 0))
        io_tok = v_in + v_out
        try:
            ttft_ms = float(row.get("ttft_ms") or 0)
        except ValueError:
            ttft_ms = 0.0

        prov = (row.get("provider") or "").strip()
        mod = (row.get("model") or row.get("served_model") or "unknown").strip()
        served = (row.get("served_model") or row.get("model") or "unknown").strip()
        eff = (row.get("effort") or "").strip() or "none"
        agent = (row.get("agent") or "other").strip()
        acct = (row.get("provider_account") or row.get("provider_key_name") or prov or "unknown").strip()
        sid = (row.get("session") or "").strip() or "(no-session)"

        m_key = f"{prov}/{mod}" if prov else mod
        acct_key = f"{prov} / {acct}" if prov else acct

        res["calls"] += 1
        res["total_cost"] += cost
        if prov == TEAM_POOL_PROVIDER:
            res["team_pool_cost"] += cost
        elif prov == PRIMARY_PROVIDER:
            res["personal_pool_cost"] += cost
        res["in"] += v_in
        res["out"] += v_out
        res["cr"] += v_cr
        res["cw"] += v_cw
        res["reas"] += v_reas
        if ttft_ms > 0:
            res["ttft"].append(ttft_ms)

        ag = res["by_agent"][agent]
        ag["calls"] += 1
        ag["tok"] += io_tok
        ag["cost"] += cost

        md = res["by_model"][m_key]
        md["calls"] += 1
        md["tok"] += io_tok
        md["cost"] += cost
        if ttft_ms > 0:
            md["ttft"].append(ttft_ms)

        ac = res["by_account"][acct_key]
        ac["calls"] += 1
        ac["tok"] += io_tok
        ac["cost"] += cost

        se = res["by_served_effort"][(served, eff)]
        se["calls"] += 1
        se["cost"] += cost
        sv = res["by_served"][served]
        sv["calls"] += 1
        sv["cost"] += cost

        s = res["sessions"][sid]
        s["calls"] += 1
        s["cost"] += cost
        s["models"][m_key] += cost if cost > 0 else 1e-9
        if not s["agent"]:
            s["agent"] = agent

    return res


def format_csv_day_summary(date_str, csv_data):
    """Render a Magpie-style natural-day summary from `magpie usage --csv` rows."""
    if not csv_data.get("ok") or csv_data["calls"] == 0:
        return f"(no rows in magpie usage --csv for {date_str}; err={csv_data.get('err') or 'none'})"
    tot_io = csv_data["in"] + csv_data["out"]
    tot_in_all = csv_data["in"] + csv_data["cw"] + csv_data["cr"]
    hit_pct = (csv_data["cr"] * 100.0 / tot_in_all) if tot_in_all > 0 else 0.0
    avg_ttft = (sum(csv_data["ttft"]) / len(csv_data["ttft"]) / 1000.0) if csv_data["ttft"] else 0.0

    out_lines = [
        f"{_fmt_tok(tot_io)} tokens on {date_str} (Asia/Shanghai 00:00-24:00) · {csv_data['calls']} calls · ≈${csv_data['total_cost']:.2f}",
        (
            f"  in {_fmt_tok(csv_data['in'])}  out {_fmt_tok(csv_data['out'])}  "
            f"cache read {_fmt_tok(csv_data['cr'])}  cache write {_fmt_tok(csv_data['cw'])}  "
            f"reasoning {_fmt_tok(csv_data['reas'])}  cache hit {hit_pct:.2f}%  avg ttft {avg_ttft:.1f}s"
        ),
        "",
        "  agents",
    ]
    for ag, st in sorted(csv_data["by_agent"].items(), key=lambda kv: -kv[1]["cost"]):
        pct = (st["tok"] * 100.0 / tot_io) if tot_io else 0.0
        out_lines.append(f"  {ag:<20} {pct:4.0f}% {_fmt_tok(st['tok']):>7}  {st['calls']:>6} calls  ≈${st['cost']:.2f}")

    out_lines.extend(["", "  models"])
    for m, st in sorted(csv_data["by_model"].items(), key=lambda kv: -kv[1]["cost"]):
        pct = (st["tok"] * 100.0 / tot_io) if tot_io else 0.0
        mt = (sum(st["ttft"]) / len(st["ttft"]) / 1000.0) if st["ttft"] else 0.0
        out_lines.append(f"  {m:<36} {pct:4.0f}% {_fmt_tok(st['tok']):>7}  {st['calls']:>6} calls  ≈${st['cost']:.2f}  ttft {mt:.1f}s")

    out_lines.extend(["", "  accounts"])
    tot_c = csv_data["total_cost"] or 1e-9
    for ac, st in sorted(csv_data["by_account"].items(), key=lambda kv: -kv[1]["cost"]):
        pct = (st["tok"] * 100.0 / tot_io) if tot_io else 0.0
        usd_pct = st["cost"] * 100.0 / tot_c
        out_lines.append(
            f"  {ac:<36} {pct:4.0f}% {_fmt_tok(st['tok']):>7}  {st['calls']:>6} calls  ≈${st['cost']:.2f} ({usd_pct:.1f}% USD)"
        )
    return "\n".join(out_lines)


def build_cost_top10(csv_data, sid_role_map):
    total_cost = csv_data.get("total_cost", 0.0)
    sessions = csv_data.get("sessions") or {}
    ranked = sorted(sessions.items(), key=lambda kv: (-kv[1]["cost"], -kv[1]["calls"]))
    top10 = []
    for sid, info in ranked[:10]:
        role = sid_role_map.get(sid)
        if not role:
            role = f"{info['agent'] or 'other'}/ephemeral" if sid != "(no-session)" else "(no-session)"
        primary_model = info["models"].most_common(1)[0][0] if info["models"] else "unknown"
        share = (info["cost"] * 100.0 / total_cost) if total_cost > 0 else 0.0
        top10.append({
            "sid": sid[:12] if sid != "(no-session)" else sid,
            "role": role,
            "model": primary_model,
            "calls": info["calls"],
            "cost": info["cost"],
            "share": share,
        })
    return total_cost, top10


# Primary attribution only: Subject/title > first task body > unique non-Home Item chat.
WORK_REF_RE = re.compile(r"\bItem(?:\s*#\s*|\s+)(\d+)\b|(?<![\w/])#(\d+)\b|\bMR\s*!(\d+)\b|(?<!\w)!(\d+)\b|merge_requests/(\d+)\b", re.I)


def primary_work_ref(value):
    match = WORK_REF_RE.search(value or "")
    if not match:
        return None
    groups = match.groups()
    return f"Item #{groups[0] or groups[1]}" if groups[0] or groups[1] else f"MR !{groups[2] or groups[3] or groups[4]}"


def first_session_context(path):
    """Only metadata and the first substantive user turn, not recalled docs/tools."""
    title = body = coordinator = ""
    with path.open(encoding="utf-8", errors="replace") as stream:
        consumed = 0
        for line in stream:
            consumed += len(line)
            if consumed > 2 * 1024 * 1024:
                break
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") == "custom-title" and not title:
                title = row.get("customTitle") or ""
            if row.get("type") != "user" or row.get("isMeta") or row.get("isCompactSummary"):
                continue
            content = (row.get("message") or {}).get("content")
            if isinstance(content, list):
                content = "\n".join(b.get("text", "") for b in content
                                    if isinstance(b, dict) and b.get("type") == "text")
            if not isinstance(content, str):
                continue
            clean = re.sub(r"<system-reminder>.*?</system-reminder>", "", content, flags=re.S).strip()
            owner = re.search(r"coordinator.*?Orca session ID is:\s*(?:orca_session_id:)?([\w-]+)", clean)
            if owner:
                coordinator = owner.group(1)
            subject = re.search(r"Subject:\s*([^\n]+)", clean)
            if subject:
                body = subject.group(1)
            elif "=== TASK ===" in clean:
                body = clean.split("=== TASK ===", 1)[1].strip()
            else:
                body = _extract_owner_text(clean)
            if body:
                break
    return title, body, coordinator


def collect_cost_context(sessions, bot_states, all_items_by_bot, *, bot_dirs=None, claude_projects_dir=None):
    active_bot_dirs = BOT_DIRS if bot_dirs is None else bot_dirs
    projects_dir = CLAUDE_PROJECTS_DIR if claude_projects_dir is None else Path(claude_projects_dir)
    contexts = {}
    chats_by_title = {}
    chats_by_id = {}
    for state in bot_states:
        for chat in state.get("chats", []):
            title = chat.get("subject") or chat.get("title") or ""
            chats_by_title[(state["bot"], title)] = chat
            chats_by_id[chat.get("id")] = (state["bot"], title)
    item_chats = defaultdict(set)
    statuses = {}
    for bot, items in all_items_by_bot.items():
        for item in items:
            key = f"Item #{item.get('number')}"
            raw_status = (item.get("status") or "").lower()
            status = "Done" if raw_status == "done" else "Active" if raw_status in (
                "in_progress", "waiting", "planned", "needs_you", "active") else "Unknown"
            statuses[(bot, key)] = statuses[key] = status
            chat = item.get("chat") or {}
            title = chat.get("title") or ""
            if title and title.lower() != "home" and chat.get("kind") != "home":
                item_chats[(bot, title)].add(key)
            for link in item.get("links") or []:
                ref = primary_work_ref(link.get("ref") or "")
                if ref and ref.startswith("MR"):
                    state = (link.get("state") or "").lower()
                    statuses[(bot, ref)] = "Done" if state == "merged" else "Active" if state in ("open", "opened") else "Unknown"
    if projects_dir.exists():
        for path in projects_dir.rglob("*.jsonl"):
            if path.stem not in sessions or path.stem in contexts:
                continue
            bot = next((label for label, _, project in active_bot_dirs if project in path.parts), "Unknown")
            try:
                title, body, coordinator = first_session_context(path)
            except OSError:
                continue
            if bot == "Unknown" and coordinator in chats_by_id:
                bot = chats_by_id[coordinator][0]
            chat = chats_by_title.get((bot, title), {})
            key = primary_work_ref(title) or primary_work_ref(body)
            linked = item_chats.get((bot, title), set())
            if not key and len(linked) == 1:
                key = next(iter(linked))
            contexts[path.stem] = {"key": key, "bot": bot,
                                   "status": statuses.get((bot, key), statuses.get(key, "Unknown")),
                                   "chat_id": chat.get("id")}
    for sid in sessions.keys() - contexts.keys():
        if sid in chats_by_id:
            bot, title = chats_by_id[sid]
            key = primary_work_ref(title)
            linked = item_chats.get((bot, title), set())
            if not key and len(linked) == 1:
                key = next(iter(linked))
            contexts[sid] = {"key": key, "bot": bot, "status": statuses.get((bot, key), statuses.get(key, "Unknown"))}
    return contexts


def build_item_mr_costs(csv_data, contexts):
    grouped = {}
    for sid, session in (csv_data.get("sessions") or {}).items():
        ctx = contexts.get(sid, {})
        key = ctx.get("key")
        if not key:
            continue
        row = grouped.setdefault(key, {"key": key, "bots": set(), "sessions": 0,
                                       "calls": 0, "cost": 0.0, "statuses": set()})
        row["bots"].add(ctx.get("bot") or "Unknown")
        row["statuses"].add(ctx.get("status") or "Unknown")
        row["sessions"] += 1
        row["calls"] += session["calls"]
        row["cost"] += session["cost"]
    rows = sorted(grouped.values(), key=lambda r: (-r["cost"], r["key"]))
    for row in rows:
        row["bot"] = "/".join(sorted(row.pop("bots")))
        statuses = row.pop("statuses")
        row["status"] = next(iter(statuses)) if len(statuses) == 1 else "Unknown"
    allocated = sum(r["cost"] for r in rows)
    total = csv_data.get("total_cost", 0.0)
    return {"rows": rows, "allocated": allocated, "unallocated": total - allocated, "total": total}


def render_item_mr_costs(data):
    lines = ["", "### 3.3 当日 Item / MR 单位成本归因（按 Item # / MR ! 归口）",
             "- 主归口不均分：首轮 Subject/标题优先，正文取首个编号；否则仅复用唯一非 Home Item 会话关联。每会话只计一次；状态据本地 Orca，未查远端 MR。",
             "| Item / MR | 所属 Bot | 关联会话数 | Calls | 当日总成本 $ | 当前状态 |",
             "|---|---|---:|---:|---:|---|"]
    for row in data["rows"][:15]:
        lines.append(f"| {row['key']} | {row['bot']} | {row['sessions']} | {row['calls']} | ${row['cost']:.4f} | {row['status']} |")
    if not data["rows"]:
        lines.append("| (无编号归口) | - | 0 | 0 | $0.0000 | Unknown |")
    if len(data["rows"]) > 15:
        lines.append(ITEM_COST_OMITTED_TEMPLATE.format(n=len(data["rows"]) - 15))
    allocated = round(data["allocated"], 4)
    total = round(data["total"], 4)
    lines.extend([f"- 已归口合计：`${allocated:.4f}`",
                  f"- 未归口（日常问答/无编号会话）：`${total - allocated:.4f}`",
                  f"- 当日总计：`${total:.4f}`（与 Magpie CSV 同一日总成本口径；汇总四位小数尾差归未归口）"])
    return lines


def _parse_orca_utc_epoch(ts):
    """Parse Orca DB UTC timestamps (naive UTC strings or ISO Z) to epoch seconds; None if invalid."""
    if ts is None:
        return None
    s = str(ts).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    try:
        d = dt.datetime.fromisoformat(s)
    except Exception:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


def _ms_epoch_to_sec(value):
    if value is None:
        return None
    try:
        return float(value) / 1000.0
    except (TypeError, ValueError):
        return None


def _open_orca_sqlite_ro(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    try:
        # Older sqlite3 clients cannot parse newer schema triggers; allow read-only introspection.
        con.execute("PRAGMA writable_schema=ON")
        con.execute("PRAGMA query_only=ON")
    except sqlite3.Error:
        pass
    return con


def _interval_union_sec(intervals):
    """Return merged length of [start, end] intervals (seconds)."""
    if not intervals:
        return 0.0
    cur_s = cur_e = None
    total = 0.0
    for s, e in sorted(intervals):
        if s > e:
            continue
        if cur_s is None:
            cur_s, cur_e = s, e
        elif s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            total += cur_e - cur_s
            cur_s, cur_e = s, e
    if cur_s is not None:
        total += cur_e - cur_s
    return max(0.0, total)


def _p90_seconds(values):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]


def _stage_spec_front(spec_head):
    """Read the first heading and adjacent short metadata, never body paragraphs."""
    lines = str(spec_head or "")[:2048].strip().splitlines()
    front, subject = [], ""
    for i, line in enumerate(lines):
        line = line.strip()
        if not line:
            continue
        if len(line) <= 160 and ((i == 0 and line.startswith("#")) or
                                re.match(r"^(?:\[(?:action|review|subject|stage|item|tier|m)\s*[:：]|action\s*[:：])", line, re.I)):
            front.append(line)
        else:
            subject = re.split(r"[，,。；;]", line, maxsplit=1)[0]
            break
    return "\n".join(front), subject


def _stage_action_classes(text):
    return {
        _STAGE_ACTION_CLASSES[tag.upper()]
        for match in _STAGE_ACTION_TAG_RE.finditer(text or "")
        for tag in re.findall(r"A[0-5]", match.group(1), re.I)
    }


def _stage_front_roles(text):
    roles = set()
    for line in (text or "").splitlines():
        clause = re.split(r"[，,。；;]", line.lstrip("# *"), maxsplit=1)[0]
        if re.match(r"继续你[^\n]{0,64}的独立\s*(?<![A-Za-z0-9])A[34](?![A-Za-z0-9])\s*上下文", clause):
            roles.add("review")
            continue
        stop = _STAGE_SUBJECT_STOP_RE.search(clause)
        if len(clause) > 160 or (stop and re.match(r"不|已|报告|引用", stop.group())):
            continue
        clause = clause[:stop.start()] if stop else clause
        matches = {m.lastgroup for m in _STAGE_FRONT_ROLE_RE.finditer(clause)}
        # A1 can be a batch number in a current independent review heading.
        roles.update({"review"} if "review" in matches else matches)
    return roles


def _stage_coding_flags(title):
    # A completed repair preceding CI/Ready is background, not a new repair.
    current = re.sub(r"(?<!先)修复后(?=[ \t]*(?:CI|原生[ \t]*CI|Ready))", "", title or "", flags=re.I)
    groups = {m.lastgroup for m in _STAGE_CODING_VERB_RE.finditer(current)}
    return "impl" in groups, "rework" in groups


def _classify_coding_stage(title, is_follow_up):
    if is_follow_up or _STAGE_R2_RE.search(title or ""):
        return "rework"
    impl, rework = _stage_coding_flags(title)
    return "rework" if rework and not impl else "code"


def _stage_resolve_role(role, title, is_follow_up):
    if role != "coding":
        return role
    impl, rework = _stage_coding_flags(title)
    if _STAGE_CLOSEOUT_RE.search(title or "") and not (impl or rework):
        return "other"
    return _classify_coding_stage(title, is_follow_up)


def classify_dispatch_stage(title, is_follow_up=False, spec_head=""):
    """Classify by trusted current role, current title action, then low fallback.

    Complete header action lists: A0/A1 design, A3/A4 review, A5 other;
    A2 coding except pure closeout. Cross-stage lists do not select a role.
    Current heading/subject identity excludes references and denied seats;
    no bare stage token or body paragraph assigns a role. Without a role,
    explicit read-only design, review, coding/repair and pure closeout precede
    low migration/completion/refactor fallbacks. Follow-up/R2+ only splits
    code/rework after coding work is established. This is a bounded heuristic.
    """
    t = (title or "").strip()
    if not t:
        return "other"
    front, subject = _stage_spec_front(spec_head)
    head = t + "\n" + front
    actions = _stage_action_classes(head)
    if len(actions) == 1:
        return _stage_resolve_role(next(iter(actions)), head, is_follow_up)
    if (re.match(r"^\s*(?:你是|本次仅|仍仅|原|续|继续|同|新|独立|本席)", subject) or
            re.search(r"(?:独立(?:异构)?|定点)只读(?:诊断|根因核证)", subject)):
        head += "\n" + subject
    roles = _stage_front_roles(head)
    if len(roles) == 1:
        return _stage_resolve_role(next(iter(roles)), t + "\n" + front, is_follow_up)
    design = {m.lastgroup for m in _STAGE_DESIGN_RE.finditer(t)}
    review = {m.lastgroup for m in _STAGE_REVIEW_ACTION_RE.finditer(t)}
    impl, rework = _stage_coding_flags(t)
    if "primary" in design and not impl:
        return "design"
    if "strong" in review and not impl:
        return "review"
    if impl or rework:
        return _classify_coding_stage(t, is_follow_up)
    if _STAGE_CLOSEOUT_RE.search(t):
        return "other"
    if "weak" in review:
        return "review"
    if design:
        return "design"
    if _STAGE_LOW_CODING_RE.search(t):
        return _classify_coding_stage(t, is_follow_up)
    return "other"

def _build_item_index(all_items_by_bot):
    items_by_uid = {}
    ctx_to_uid = {}
    for bot, items in (all_items_by_bot or {}).items():
        for it in items or []:
            if not isinstance(it, dict):
                continue
            uid = it.get("uid")
            if not uid:
                continue
            owner = it.get("owner") if isinstance(it.get("owner"), dict) else {}
            items_by_uid[uid] = {
                "uid": uid,
                "number": it.get("number"),
                "title": (it.get("title") or "").strip(),
                "status": it.get("status") or "Unknown",
                "bot": bot or owner.get("name") or "Unknown",
            }
            for link in it.get("links") or []:
                if not isinstance(link, dict):
                    continue
                for key in ("ref", "latest"):
                    cid = link.get(key)
                    if cid:
                        ctx_to_uid.setdefault(str(cid), uid)
    return items_by_uid, ctx_to_uid


def _origin_item_uid(origin_ref):
    ref = (origin_ref or "").strip()
    if ref.startswith("bot-item:"):
        return ref[len("bot-item:"):].strip() or None
    return None


def _resolve_dispatch_uid(row, row_by_id, ctx_to_uid):
    uid = _origin_item_uid(row.get("origin_ref"))
    if uid:
        return uid
    did = row.get("id")
    if did in ctx_to_uid:
        return ctx_to_uid[did]
    cur = row
    seen = set()
    for _ in range(32):
        parent_id = cur.get("follow_up_of_dispatch_id") or cur.get("retry_of_dispatch_id")
        if not parent_id or parent_id in seen:
            break
        seen.add(parent_id)
        parent = row_by_id.get(parent_id)
        if not parent:
            break
        uid = _origin_item_uid(parent.get("origin_ref"))
        if uid:
            return uid
        if parent_id in ctx_to_uid:
            return ctx_to_uid[parent_id]
        cur = parent
    return None


def _load_stage_records_from_db(db_path, items_by_uid, ctx_to_uid):
    con = _open_orca_sqlite_ro(db_path)
    try:
        cur = con.execute(
            "SELECT d.id, d.status, d.dispatched_at, d.completed_at, d.created_at, d.origin_ref, "
            "d.follow_up_of_dispatch_id, d.retry_of_dispatch_id, "
            "COALESCE(NULLIF(t.display_name, ''), NULLIF(t.task_title, ''), ''), "
            "substr(COALESCE(t.spec, ''), 1, 2048) "
            "FROM dispatch_contexts d LEFT JOIN tasks t ON t.id = d.task_id"
        )
        fetched = cur.fetchall()
    finally:
        con.close()
    rows = []
    for did, status, started_raw, completed_raw, created_raw, origin_ref, follow_id, retry_id, title, spec_head in fetched:
        rows.append({
            "id": did,
            "status": status or "",
            "started_raw": started_raw,
            "settled_raw": completed_raw,
            "created_raw": created_raw,
            "origin_ref": origin_ref,
            "follow_up_of_dispatch_id": follow_id,
            "retry_of_dispatch_id": retry_id,
            "title": (title or "").strip(),
            "spec_head": spec_head or "",
        })
    row_by_id = {r["id"]: r for r in rows if r.get("id")}
    records = []
    for row in rows:
        records.append({
            "id": row["id"],
            "status": row["status"],
            "started_present": bool(row["started_raw"]),
            "settled_present": bool(row["settled_raw"]),
            "started_sec": _parse_orca_utc_epoch(row["started_raw"]),
            "settled_sec": _parse_orca_utc_epoch(row["settled_raw"]),
            "created_sec": _parse_orca_utc_epoch(row["created_raw"]),
            "is_follow_up": bool(row["follow_up_of_dispatch_id"] or row["retry_of_dispatch_id"]),
            "title": row["title"],
            "spec_head": row["spec_head"],
            "uid": _resolve_dispatch_uid(row, row_by_id, ctx_to_uid),
        })
    return records


def _load_stage_records_from_item_links(all_items_by_bot, items_by_uid):
    records = []
    seen_dids = set()
    for bot, items in (all_items_by_bot or {}).items():
        for it in items or []:
            if not isinstance(it, dict):
                continue
            uid = it.get("uid")
            if not uid:
                continue
            item_title = (it.get("title") or "").strip()
            for idx, link in enumerate(it.get("links") or []):
                if not isinstance(link, dict):
                    continue
                kind = (link.get("kind") or "").strip().lower()
                if kind and kind != "dispatch":
                    continue
                started_raw = link.get("startedAt")
                settled_raw = link.get("settledAt")
                if started_raw is None and settled_raw is None:
                    continue
                did = str(link.get("latest") or link.get("ref") or f"{uid}:{idx}")
                if did in seen_dids:
                    continue
                seen_dids.add(did)
                records.append({
                    "id": did,
                    "status": link.get("state") or "",
                    "started_present": started_raw is not None,
                    "settled_present": settled_raw is not None,
                    "started_sec": _ms_epoch_to_sec(started_raw),
                    "settled_sec": _ms_epoch_to_sec(settled_raw),
                    "title": (link.get("title") or item_title or "").strip(),
                    "spec_head": "",
                    "uid": uid,
                })
    return records


def collect_stage_durations(date_str, all_items_by_bot=None, db_path=None):
    """Collect per-stage dispatch durations and per-item activity efficiency for one Asia/Shanghai date."""
    day_start_s, day_end_s, _, _ = sh_day_bounds(date_str)
    if all_items_by_bot is None:
        all_items_by_bot = {}
    items_by_uid, ctx_to_uid = _build_item_index(all_items_by_bot)
    resolved_db = db_path if db_path is not None else ORCHESTRATION_DB
    source_note = ""
    records = []
    source = "none"
    if resolved_db and os.path.exists(resolved_db):
        try:
            records = _load_stage_records_from_db(resolved_db, items_by_uid, ctx_to_uid)
            source = "sqlite"
        except Exception as exc:
            source_note = f"orchestration.db 读取失败（{type(exc).__name__}），已降级为 item links（仅最新一轮，未展开 follow-up 链）"
    else:
        source_note = "orchestration.db 不存在，已降级为 item links（仅最新一轮，未展开 follow-up 链）"
    if source != "sqlite":
        records = _load_stage_records_from_item_links(all_items_by_bot, items_by_uid)
        source = "item_links" if all_items_by_bot else "none"

    invalid_count = 0
    running_count = 0
    running_by_uid = Counter()
    terminal_records = []
    for rec in records:
        status = (rec.get("status") or "").strip().lower()
        if status == "pending":
            continue
        started_sec = rec.get("started_sec")
        settled_sec = rec.get("settled_sec")
        created_sec = rec.get("created_sec")
        # Unify date attribution before counting: valid settled -> valid started -> valid created.
        date_sec = (
            settled_sec if settled_sec is not None
            else started_sec if started_sec is not None
            else created_sec
        )
        if date_sec is None or not (day_start_s <= date_sec < day_end_s):
            continue
        if rec.get("settled_present"):
            if started_sec is None or settled_sec is None or settled_sec < started_sec:
                invalid_count += 1
                continue
            rec = dict(rec)
            rec["duration_sec"] = settled_sec - started_sec
            rec["stage"] = classify_dispatch_stage(
                rec.get("title"), bool(rec.get("is_follow_up")), rec.get("spec_head") or ""
            )
            terminal_records.append(rec)
        elif status in ("dispatched", "running", "in_progress", "working", "active"):
            if started_sec is None:
                invalid_count += 1
                continue
            running_count += 1
            if rec.get("uid"):
                running_by_uid[rec["uid"]] += 1
        else:
            invalid_count += 1

    stage_secs = defaultdict(list)
    stage_items = defaultdict(set)
    item_agg = {}
    total_active_sec = 0.0
    unattributed_count = 0
    for rec in terminal_records:
        dur = rec["duration_sec"]
        stage = rec["stage"]
        total_active_sec += dur
        stage_secs[stage].append(dur)
        uid = rec.get("uid")
        if not uid or uid not in items_by_uid:
            unattributed_count += 1
            continue
        stage_items[stage].add(uid)
        row = item_agg.get(uid)
        if row is None:
            meta = items_by_uid[uid]
            row = {
                "uid": uid,
                "number": meta.get("number"),
                "bot": meta.get("bot") or "Unknown",
                "title": meta.get("title") or "",
                "status": meta.get("status") or "Unknown",
                "stages": {key: 0.0 for key in STAGE_ORDER},
                "worker_total_sec": 0.0,
                "intervals": [],
                "dispatch_count": 0,
                "running_count": running_by_uid.get(uid, 0),
            }
            item_agg[uid] = row
        row["stages"][stage] += dur
        row["worker_total_sec"] += dur
        row["intervals"].append((rec["started_sec"], rec["settled_sec"]))
        row["dispatch_count"] += 1
        if not row["title"]:
            row["title"] = rec.get("title") or ""

    item_rows = []
    for row in item_agg.values():
        intervals = sorted(row.pop("intervals"))
        wall_span = (max(e for _, e in intervals) - min(s for s, _ in intervals)) if intervals else 0.0
        active_union = _interval_union_sec(intervals)
        row["active_union_sec"] = active_union
        row["wall_span_sec"] = wall_span
        row["wait_gap_sec"] = max(0.0, wall_span - active_union)
        item_rows.append(row)
    item_rows.sort(key=lambda r: (-r["worker_total_sec"], str(r["number"]), r["uid"]))

    stages = {}
    for key in STAGE_ORDER:
        vals = stage_secs.get(key, [])
        total_s = sum(vals)
        stages[key] = {
            "dispatches": len(vals),
            "items": len(stage_items.get(key, set())),
            "total_sec": total_s,
            "pct": (total_s * 100.0 / total_active_sec) if total_active_sec > 0 else 0.0,
            "median_sec": statistics.median(vals) if vals else 0.0,
            "p90_sec": _p90_seconds(vals),
            "mean_sec": (total_s / len(vals)) if vals else 0.0,
        }
    code_total = stages["code"]["total_sec"]
    ratios = [
        min(1.0, row["active_union_sec"] / row["wall_span_sec"])
        for row in item_rows if row["wall_span_sec"] > 0
    ]
    return {
        "date": date_str,
        "source": source,
        "source_note": source_note,
        "settled_count": len(terminal_records),
        "running_count": running_count,
        "invalid_count": invalid_count,
        "unattributed_count": unattributed_count,
        "item_count": len(item_rows),
        "total_active_sec": total_active_sec,
        "stages": stages,
        "review_code_ratio": (stages["review"]["total_sec"] / code_total) if code_total > 0 else None,
        "rework_share_pct": stages["rework"]["pct"],
        "avg_active_ratio_pct": ((sum(ratios) * 100.0 / len(ratios)) if ratios else 0.0),
        "items": item_rows,
    }


def _fmt_stage_min(sec):
    return f"{(sec or 0.0) / 60.0:.1f}"


def render_stage_durations(data):
    lines = ["", "### 3.4 任务分阶段执行耗时与效率（设计 / 编码 / 审核 / 返工）"]
    source = data.get("source") or "none"
    if source == "sqlite":
        source_desc = "orchestration.db 只读 `dispatch_contexts` JOIN `tasks`"
    elif source == "item_links":
        source_desc = "Orca Item `links` 降级源（未展开多轮 follow-up，仅链接最新一轮）"
    else:
        source_desc = "无可用调度数据"
    if data.get("source_note"):
        source_desc += f"；{data['source_note']}"
    lines.append(
        "- 口径：日期窗口按 `--date` 的 Asia/Shanghai 本地自然日 `[00:00, 24:00)`；日期归属统一取可解析的 `settledAt` → "
        "`startedAt` → `createdAt`（坏的 `startedAt` 不阻止回退），先排除非目标日与 `pending`；有效终态按归属日计入"
        "（跨日任务全程计入结算日，不重复计入前日）；有效运行中仅计入 `running_count`，不参与均值/中位；"
        "仅目标日内终态缺/负时长、运行中缺 started 等真正异常计入跳过数。"
    )
    lines.append(
        f"- 数据源：{source_desc}；有效终态调度 **{data.get('settled_count', 0)} 条** / Item **{data.get('item_count', 0)} 个**；"
        f"`running` **{data.get('running_count', 0)} 条**；非法/缺时间戳跳过 **{data.get('invalid_count', 0)} 条**；"
        f"未归因调度 **{data.get('unattributed_count', 0)} 条**（仅计入阶段汇总）。"
    )
    if not data.get("settled_count"):
        lines.append("- 当日无有效终态调度记录（已安全降级，不生成阶段表）。")
        return lines
    lines.extend([
        "",
        "| 阶段 | 调度数 | 任务数 | 活跃总时长(分) | 活跃占比 | 中位(分) | P90(分) | 均值(分) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    stages = data.get("stages") or {}
    for key in STAGE_ORDER:
        st = stages.get(key) or {}
        lines.append(
            f"| {STAGE_LABELS[key]} | {st.get('dispatches', 0)} | {st.get('items', 0)} | "
            f"{_fmt_stage_min(st.get('total_sec'))} | {st.get('pct', 0.0):.1f}% | "
            f"{_fmt_stage_min(st.get('median_sec'))} | {_fmt_stage_min(st.get('p90_sec'))} | "
            f"{_fmt_stage_min(st.get('mean_sec'))} |"
        )
    ratio = data.get("review_code_ratio")
    ratio_txt = f"{ratio:.2f}" if isinstance(ratio, (int, float)) else "N/A（编码时长为 0）"
    review_min = _fmt_stage_min((stages.get("review") or {}).get("total_sec"))
    code_min = _fmt_stage_min((stages.get("code") or {}).get("total_sec"))
    lines.append(
        f"- 效率派生：**审核/编码耗时比** = {ratio_txt}（审核 {review_min} 分 / 编码 {code_min} 分） · "
        f"**返工耗时占比** = {data.get('rework_share_pct', 0.0):.1f}% · "
        f"**平均活跃占比** = {data.get('avg_active_ratio_pct', 0.0):.1f}%（各 Item 并集活跃时长 / 端到端墙钟跨度的均值）"
    )
    lines.append(
        "- 阶段分类优先级（单一入口）：可信当前角色 → 当前标题主动作 → 少量低优兜底。action 仅看标题及首标题/"
        "紧邻短元信息头，完整 A0/A1 → 设计、A3/A4 → 审核、A5 → 其他、A2 → 编码侧（纯收尾 → 其他）；"
        "跨阶段组合不硬取首项。当前身份仅取首标题及紧邻主体起始子句，不扫正文引用/已完成背景/否定席位，裸阶段号不抢角色。"
        "无单一角色时明确只读采集/事实包/设计先行，当前实现或整改不被审查对象词或混合推送吞掉；明确审阅/核实/反证 → 审核；"
        "无当前编码整改的 CI/发布/推送/清理/巡检/压测 → 其他（修复版是对象，推送前是准备）；迁移/补齐/重构/删除/接续仅低优兜底。"
        "仅编码侧按 follow-up/retry、R2+ 与当前纠正动作区分返工/编码，其余归其他。"
        "`[review:Lx]` 标签不单独作为审核依据。"
    )
    rows = data.get("items") or []
    top = rows[:STAGE_TOP_ITEMS]
    lines.extend([
        "",
        f"#### 3.4.1 Item 分阶段耗时明细（按 Worker 累计活跃时长 Top {STAGE_TOP_ITEMS}；时长单位：分钟）",
        "| Item | Bot | 任务标题（截断） | 状态 | 设计 | 编码 | 审核 | 返工 | 其他 | Worker累计活跃 | 端到端墙钟 | 间隙/等待 |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for row in top:
        num = row.get("number")
        item_lbl = f"#{num}" if num is not None else f"`{str(row.get('uid') or '-')[:8]}`"
        title = (row.get("title") or "").replace("\n", " ").replace("|", "\\|")
        if len(title) > 36:
            title = title[:36] + "…"
        st = row.get("stages") or {}
        lines.append(
            f"| {item_lbl} | {row.get('bot', 'Unknown')} | {title or '-'} | `{row.get('status', 'Unknown')}` | "
            f"{_fmt_stage_min(st.get('design'))} | {_fmt_stage_min(st.get('code'))} | {_fmt_stage_min(st.get('review'))} | "
            f"{_fmt_stage_min(st.get('rework'))} | {_fmt_stage_min(st.get('other'))} | {_fmt_stage_min(row.get('worker_total_sec'))} | "
            f"{_fmt_stage_min(row.get('wall_span_sec'))} | {_fmt_stage_min(row.get('wait_gap_sec'))} |"
        )
    if len(rows) > len(top):
        omitted = rows[len(top):]
        omitted_sec = sum(r.get("worker_total_sec", 0.0) for r in omitted)
        lines.append(f"- 其余 {len(omitted)} 个 Item 已省略（Worker 累计活跃合计 {_fmt_stage_min(omitted_sec)} 分）。")
    top_sec = sum(r.get("worker_total_sec", 0.0) for r in top)
    lines.append(
        f"- 汇总：有效终态调度 {data.get('settled_count', 0)} 条、Worker 累计活跃合计 {_fmt_stage_min(data.get('total_active_sec'))} 分；"
        f"Top {len(top)} Item 合计活跃 {_fmt_stage_min(top_sec)} 分；"
        f"`running` {data.get('running_count', 0)} 条、未归因 {data.get('unattributed_count', 0)} 条。"
    )
    return lines


VERSION_RE = re.compile(r"\bv\d+\.\d+\b", re.I)


def scan_ssot_drift(bot_dirs=None, warn_bytes=DOC_WARN_BYTES):
    rows, findings = [], []
    for bot, directory, _ in (BOT_DIRS if bot_dirs is None else bot_dirs):
        directory = Path(directory)
        for name in ("SOUL.md", "MEMORY.md"):
            path = directory / name
            content = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
            pointer = "shared-rules/INDEX.md" in content
            versions = outdated = 0
            if not pointer:
                findings.append({"file": str(path), "line": 1, "reason": "missing pointer", "snippet": SSOT_MISSING_SNIPPET})
            for number, line in enumerate(content.splitlines(), 1):
                drift = any(abs(v.start() - s.start()) <= 80 for v in VERSION_RE.finditer(line) for s in SSOT_NEAR_RE.finditer(line))
                if drift:
                    versions += 1
                    findings.append({"file": str(path), "line": number, "reason": "version", "snippet": line.strip()[:180]})
                clauses = re.split(r"[；;。]", line)
                stale = any(SSOT_STALE_RE.search(clause) and
                            not (re.search(r"\d{4}-\d{2}-\d{2}", line) and SSOT_RETIRED_MARKER in clause and
                                 not re.search(r"(?:4|四)\s*Bot\b", clause, re.I)) for clause in clauses)
                if stale:
                    outdated += 1
                    findings.append({"file": str(path), "line": number, "reason": "outdated roster", "snippet": line.strip()[:180]})
            size = path.stat().st_size if path.is_file() else 0
            if size > warn_bytes:
                findings.append({"file": str(path), "line": 1, "reason": "size", "snippet": f"{size} B > 8KB 红线"})
            rows.append({"bot": bot, "file": name, "pointer": pointer, "versions": versions, "outdated": outdated, "bytes": size})
    return {"rows": rows, "findings": findings}


def render_ssot_drift(data):
    lines = ["", "#### SSOT 哑指针 / 版本号 / 编制静态巡检",
             "| Bot / 文件 | INDEX 哑指针 | 版本漂移行 | 过时编制行 | 字节（≤8KB） |",
             "|---|---|---:|---:|---:|"]
    for row in data["rows"]:
        lines.append(f"| {row['bot']} / {row['file']} | {'有' if row['pointer'] else '缺'} | {row['versions']} | {row['outdated']} | {row['bytes']} |")
    if not data["findings"]:
        lines.append(SSOT_ZERO_DRIFT_LINE)
    else:
        for finding in data["findings"]:
            snippet = finding["snippet"].replace("|", "\\|")
            lines.append(f"- `{finding['file']}:{finding['line']}` [{finding['reason']}] {snippet}")
    return lines


def parse_usage(date_str, compact_ts_map=None):
    compact_ts_map = compact_ts_map or {}
    day_start_s, day_end_s, _, _ = sh_day_bounds(date_str)
    by_me = defaultdict(lambda: {
        "calls": 0, "err": 0, "in": 0, "cw": 0, "cr": 0,
        "out": 0, "reas": 0, "ttft": [], "ms": [], "sessions": set(),
    })
    by_hour = defaultdict(lambda: {"calls": 0, "in": 0, "cw": 0, "cr": 0, "out": 0})
    total = {"calls": 0, "err": 0, "in": 0, "cw": 0, "cr": 0, "out": 0, "reas": 0, "sessions": set()}
    sess_events = defaultdict(list)
    sess_models = defaultdict(lambda: defaultdict(lambda: [0, ""]))

    for line in iter_usage_lines(max_archive_days=14):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        ts = d.get("t") or ""
        if not _ts_in_sh_date(ts, date_str, day_start_s, day_end_s):
            continue
        hh = ts[11:13] if len(ts) >= 13 else "??"
        served = d.get("served") or d.get("model") or "unknown"
        eff = (d.get("effort") or d.get("asked_effort") or "none").strip() or "none"
        st = by_me[(served, eff)]
        h = by_hour[hh]
        is_err = bool(d.get("status") and int(d.get("status")) >= 400)
        v_in = int(d.get("in") or 0)
        v_cw = int(d.get("cache_write") or 0)
        v_cr = int(d.get("cache_read") or 0)
        v_out = int(d.get("out") or 0)
        # Guard against boolean reasoning_hidden=true being cast to int(1)
        raw_reas = d.get("reasoning")
        if raw_reas is None or isinstance(raw_reas, bool):
            rh = d.get("reasoning_hidden")
            raw_reas = rh if (isinstance(rh, int) and not isinstance(rh, bool)) else 0
        v_reas = int(raw_reas or 0)
        sid = d.get("session") or d.get("native_session") or "none"

        sess_events[sid].append((ts, v_cw, v_cr, v_in, served))
        if sid != "none":
            fam = _model_family(served)
            sm = sess_models[sid][fam]
            sm[0] += 1
            if ts > sm[1]:
                sm[1] = ts

        for target in (st, total):
            target["calls"] += 1
            if is_err:
                target["err"] += 1
            target["in"] += v_in
            target["cw"] += v_cw
            target["cr"] += v_cr
            target["out"] += v_out
            target["reas"] += v_reas
            if sid != "none":
                target["sessions"].add(sid)

        ttft = d.get("ttft_ms")
        if ttft and float(ttft) > 0:
            st["ttft"].append(float(ttft))
        ms = d.get("ms")
        if ms and float(ms) > 0:
            st["ms"].append(float(ms))

        h["calls"] += 1
        h["in"] += v_in
        h["cw"] += v_cw
        h["cr"] += v_cr
        h["out"] += v_out

    # Three-way explicit cache_write decomposition (primarily gpt/claude)
    cw_split = {
        "turn1": 0, "append": 0, "rebuild": 0,
        "rebuild_cnt": 0, "rebuild_cr_drop": 0, "rebuild_huge_new": 0,
        "rebuild_by_model": Counter(), "max_rebuild": (0, "", 0),
        "drop_causes": Counter(),
        "drop_cause_tokens": Counter(),
        "drop_cause_models": Counter(),
        "drop_cause_model_tokens": Counter(),
    }

    # Family-level cache rebuild / cr_drop decomposition (covers gpt via cache_write AND other families via uncached in)
    def _new_fam_bucket():
        return {
            "turn1": 0, "append": 0, "rebuild": 0,
            "rebuild_cnt": 0, "rebuild_cr_drop": 0, "rebuild_huge_new": 0,
            "max_rebuild": (0, "", 0),
            "drop_causes": Counter(),
            "drop_cause_tokens": Counter(),
        }

    fam_split = {
        "gpt": _new_fam_bucket(),
        MODEL_FAMILY_GEMINI: _new_fam_bucket(),
        MODEL_FAMILY_DEEPSEEK: _new_fam_bucket(),
    }

    for sid, evs in sess_events.items():
        evs.sort(key=lambda x: x[0])
        c_epochs = compact_ts_map.get(sid) or []
        # Also track per-family sequence within the session so cross-model hops don't pollute prev_cr
        prev_by_fam = {}
        for i, (ts, cw, cr, vin, mod) in enumerate(evs):
            fam = _model_family(mod)
            curr_ep = _parse_iso_epoch(ts)

            # 1) Legacy explicit cache_write split (100% comparable with prior daily-facts)
            if i == 0:
                cw_split["turn1"] += cw
            elif cw >= 15000:
                cw_split["rebuild"] += cw
                cw_split["rebuild_cnt"] += 1
                cw_split["rebuild_by_model"][mod] += cw
                p_ts, _, p_cr, _, _ = evs[i - 1]
                prev_ep = _parse_iso_epoch(p_ts)
                gap_s = max(0, int(curr_ep - prev_ep))
                if cr == 0 or (p_cr > 0 and cr < p_cr * 0.8):
                    cw_split["rebuild_cr_drop"] += 1
                    compact_hit = any((prev_ep - 30.0) <= ct <= (curr_ep + 120.0) for ct in c_epochs)
                    if compact_hit:
                        cause = "COMPACT_REBUILD"
                    elif gap_s > 300:
                        cause = "TTL_EXPIRED"
                    else:
                        cause = "PREFIX_MUTATED"
                    cw_split["drop_causes"][cause] += 1
                    cw_split["drop_cause_tokens"][cause] += cw
                    cw_split["drop_cause_models"][(cause, mod)] += 1
                    cw_split["drop_cause_model_tokens"][(cause, mod)] += cw
                else:
                    cw_split["rebuild_huge_new"] += 1
                if cw > cw_split["max_rebuild"][0]:
                    cw_split["max_rebuild"] = (cw, mod, gap_s)
            else:
                cw_split["append"] += cw

            # 2) Unified per-family uncached prompt split:
            #    gpt/claude bill cache creation in `cache_write`; other families bill uncached prompt in `in`.
            if fam in fam_split:
                fb = fam_split[fam]
                uncached = cw if cw > 0 else vin
                prev_info = prev_by_fam.get(fam)
                if prev_info is None:
                    fb["turn1"] += uncached
                elif uncached >= 15000:
                    p_ep, p_cr = prev_info
                    gap_s = max(0, int(curr_ep - p_ep))
                    fb["rebuild"] += uncached
                    fb["rebuild_cnt"] += 1
                    if cr == 0 or (p_cr > 0 and cr < p_cr * 0.8):
                        fb["rebuild_cr_drop"] += 1
                        compact_hit = any((p_ep - 30.0) <= ct <= (curr_ep + 120.0) for ct in c_epochs)
                        if compact_hit:
                            cause = "COMPACT_REBUILD"
                        elif gap_s > 300:
                            cause = "TTL_EXPIRED"
                        else:
                            cause = "PREFIX_MUTATED"
                        fb["drop_causes"][cause] += 1
                        fb["drop_cause_tokens"][cause] += uncached
                    else:
                        fb["rebuild_huge_new"] += 1
                    if uncached > fb["max_rebuild"][0]:
                        fb["max_rebuild"] = (uncached, mod, gap_s)
                else:
                    fb["append"] += uncached
                prev_by_fam[fam] = (curr_ep, cr)

    cw_split["fam_split"] = fam_split

    # Cross-model mixed-session / slot-leak telemetry
    mixed_sessions = []
    leaked_gpt_calls = 0
    latest_leak_ts = ""
    for sid, fams in sess_models.items():
        if len(fams) > 1:
            ranked = sorted(fams.items(), key=lambda kv: -kv[1][0])
            primary_fam = ranked[0][0]
            non_primary = sum(v[0] for k, v in ranked[1:])
            if primary_fam != "gpt" and "gpt" in fams:
                leaked_gpt_calls += fams["gpt"][0]
                if fams["gpt"][1] > latest_leak_ts:
                    latest_leak_ts = fams["gpt"][1]
            mixed_sessions.append((sid[:8], primary_fam, non_primary, {k: v[0] for k, v in ranked}))
    mixed_sessions.sort(key=lambda x: -x[2])
    cw_split["mixed_sessions"] = mixed_sessions
    cw_split["leaked_gpt_calls"] = leaked_gpt_calls
    cw_split["latest_leak_ts"] = latest_leak_ts[:19] if latest_leak_ts else ""

    return total, by_me, by_hour, cw_split


def fmt_hit(st):
    tot = st["in"] + st["cw"] + st["cr"]
    return f"{(st['cr'] / tot * 100):.2f}%" if tot else "N/A"


def collect_north_star(date_str, total_cost_usd):
    """Collect 4-Bot item counts (created/Done/canceled/active) and rework/reopen candidates."""
    day_start_s, day_end_s, _, _ = sh_day_bounds(date_str)
    ds_ms = int(day_start_s * 1000)
    de_ms = int(day_end_s * 1000)

    def _in_day_ms(val):
        return isinstance(val, (int, float)) and ds_ms <= val < de_ms

    per_bot = {}
    all_items_by_bot = {}
    touched = []

    for b in BOTS:
        items = []
        seen_uids = set()
        cursor = None
        for _ in range(6):
            cmd = [ORCA, "bot", "item", "list", "--bot", b, "--all", "--json"]
            if cursor:
                cmd.extend(["--cursor", cursor])
            rc, txt, _ = run_cmd(cmd, timeout=25)
            if rc != 0 or not txt:
                break
            try:
                res = (json.loads(txt) or {}).get("result") or {}
            except Exception:
                break
            batch = res.get("items") or []
            for it in batch:
                uid = it.get("uid") or f"{b}:{it.get('number')}"
                if uid not in seen_uids:
                    seen_uids.add(uid)
                    items.append(it)
            cursor = res.get("nextCursor")
            if not cursor or not batch:
                break

        all_items_by_bot[b] = items
        created_cnt = 0
        done_cnt = 0
        canceled_cnt = 0
        active_cnt = 0
        for it in items:
            st = (it.get("status") or "").lower()
            if _in_day_ms(it.get("createdAt")):
                created_cnt += 1
            closed_at = it.get("closedAt") or it.get("updatedAt") or 0
            if st == "done" and _in_day_ms(closed_at):
                done_cnt += 1
            elif st in ("canceled", "cancelled") and _in_day_ms(closed_at):
                canceled_cnt += 1
            if st in ("in_progress", "waiting", "needs_you", "planned"):
                active_cnt += 1
            if any(_in_day_ms(it.get(k)) for k in ("createdAt", "updatedAt", "closedAt", "lastActivityAt")):
                touched.append((b, it))

        per_bot[b] = {
            "created": created_cnt,
            "done": done_cnt,
            "canceled": canceled_cnt,
            "active": active_cnt,
            "rework_candidates": [],
            "canceled_items": [],
            "reopened_items": [],
            "external_rejects": [],
        }

    # Record canceled items today
    canceled_items = []
    for b, items in all_items_by_bot.items():
        for it in items:
            st = (it.get("status") or "").lower()
            closed_at = it.get("closedAt") or it.get("updatedAt") or 0
            if st in ("canceled", "cancelled") and _in_day_ms(closed_at):
                rec = {
                    "bot": b,
                    "number": it.get("number"),
                    "title": (it.get("title") or "").strip()[:80],
                    "closeNote": (it.get("closeNote") or "").strip().replace("\n", " ")[:80],
                }
                canceled_items.append(rec)
                per_bot[b]["canceled_items"].append(rec)

    # Fetch comments/events for touched items in parallel to scan rework/reopen/external-reject signals
    def _fetch_events(pair):
        b, it = pair
        uid = it.get("uid")
        if not uid:
            return b, it, []
        rc, txt, _ = run_cmd([ORCA, "bot", "item", "show", uid, "--json"], timeout=15)
        if rc != 0 or not txt:
            return b, it, []
        try:
            evs = ((json.loads(txt) or {}).get("result") or {}).get("events") or []
        except Exception:
            evs = []
        return b, it, evs

    def _find_ext_rejects(text):
        if not text:
            return []
        scrubbed = NEGATED_P0_RE.sub(" ", text)
        return EXT_REJECT_RE.findall(scrubbed)

    candidates = []
    reopened_items = []
    external_rejects = []
    rework_mr_map = defaultdict(list)  # mr_id -> list of (bot, num, title)
    rework_title_map = defaultdict(list)  # norm_title -> list of (bot, num, title)
    multi_event_rework = []

    if touched:
        with ThreadPoolExecutor(max_workers=6) as ex:
            fetched = list(ex.map(_fetch_events, touched))
    else:
        fetched = []

    for b, it, evs in fetched:
        num = it.get("number")
        title = (it.get("title") or "").strip()
        status = it.get("status") or ""
        close_note = (it.get("closeNote") or "").strip()
        hits = set()
        sources = set()
        snippet = ""
        rework_event_hits = 0
        done_reopened = False
        reopen_detail = ""
        ext_hits = set()
        ext_sources = set()
        ext_snippet = ""

        # Check title
        m_t = REWORK_RE.findall(title)
        if m_t:
            hits.update(k.upper() if k.lower() in ("r2", "r3", "needs_fix") else k for k in m_t)
            sources.add("标题")
            snippet = title[:90]

        # Check closeNote (if closed today)
        closed_at = it.get("closedAt") or it.get("updatedAt") or 0
        if close_note and _in_day_ms(closed_at):
            m_c = REWORK_RE.findall(close_note)
            if m_c:
                hits.update(k.upper() if k.lower() in ("r2", "r3", "needs_fix") else k for k in m_c)
                sources.add("结项说明")
                if not snippet:
                    snippet = close_note.replace("\n", " ")[:90]
            em_c = _find_ext_rejects(close_note)
            if em_c:
                ext_hits.update(k.strip() for k in em_c)
                ext_sources.add("结项说明")
                if not ext_snippet:
                    ext_snippet = close_note.replace("\n", " ")[:90]

        # Check events occurring on date_str
        for ev in evs:
            ev_at = ev.get("at")
            if ev_at is not None and not _in_day_ms(ev_at):
                continue
            kind = ev.get("kind") or ""
            data = ev.get("data") or {}
            if kind == "status":
                fr = (data.get("from") or "").lower()
                to = (data.get("to") or "").lower()
                if fr in ("done", "canceled", "cancelled") and to in ("in_progress", "waiting", "planned", "needs_you"):
                    hits.add("状态重开")
                    sources.add("状态流转")
                    rework_event_hits += 1
                    if fr == "done":
                        done_reopened = True
                        reopen_detail = f"{fr}->{to}"
                    if not snippet:
                        snippet = f"{fr}->{to}"
                note = (data.get("note") or "").strip()
                if note:
                    m_n = REWORK_RE.findall(note)
                    if m_n:
                        hits.update(k.upper() if k.lower() in ("r2", "r3", "needs_fix") else k for k in m_n)
                        sources.add("状态备注")
                        rework_event_hits += 1
                        if not snippet:
                            snippet = note.replace("\n", " ")[:90]
                    em_n = _find_ext_rejects(note)
                    if em_n:
                        ext_hits.update(k.strip() for k in em_n)
                        ext_sources.add("状态备注")
                        if not ext_snippet:
                            ext_snippet = note.replace("\n", " ")[:90]
            elif kind == "commented":
                ctext = (data.get("text") or "").strip()
                if ctext:
                    m_cm = REWORK_RE.findall(ctext)
                    if m_cm:
                        hits.update(k.upper() if k.lower() in ("r2", "r3", "needs_fix") else k for k in m_cm)
                        sources.add("评论")
                        rework_event_hits += 1
                        if not snippet:
                            snippet = ctext.replace("\n", " ")[:90]
                    em_cm = _find_ext_rejects(ctext)
                    if em_cm:
                        ext_hits.update(k.strip() for k in em_cm)
                        ext_sources.add("评论")
                        if not ext_snippet:
                            ext_snippet = ctext.replace("\n", " ")[:90]

        if done_reopened:
            rrec = {"bot": b, "number": num, "title": title[:80], "transition": reopen_detail}
            reopened_items.append(rrec)
            per_bot[b]["reopened_items"].append(rrec)

        if ext_hits:
            erec = {
                "bot": b,
                "number": num,
                "status": status,
                "title": title[:80],
                "keywords": sorted(ext_hits),
                "sources": sorted(ext_sources),
                "snippet": ext_snippet,
            }
            external_rejects.append(erec)
            per_bot[b]["external_rejects"].append(erec)

        if hits:
            rec = {
                "bot": b,
                "number": num,
                "status": status,
                "title": title[:80],
                "keywords": sorted(hits),
                "sources": sorted(sources),
                "snippet": snippet,
                "event_hits": rework_event_hits,
            }
            candidates.append(rec)
            per_bot[b]["rework_candidates"].append(rec)
            if rework_event_hits >= 2:
                multi_event_rework.append(rec)
            for mr in set(MR_ID_RE.findall(title)):
                rework_mr_map[mr].append((b, num, title[:60]))
            norm_t = re.sub(r"\[[^\]]*\]", "", title).strip()[:24]
            if len(norm_t) >= 8:
                rework_title_map[norm_t].append((b, num, title[:60]))

    multi_rework_mrs = {k: v for k, v in rework_mr_map.items() if len(v) >= 2}
    multi_rework_titles = {k: v for k, v in rework_title_map.items() if len(v) >= 2}

    tot_created = sum(v["created"] for v in per_bot.values())
    tot_done = sum(v["done"] for v in per_bot.values())
    tot_canceled = sum(v["canceled"] for v in per_bot.values())
    tot_active = sum(v["active"] for v in per_bot.values())
    usd_per_done = (total_cost_usd / tot_done) if tot_done > 0 else None

    return {
        "per_bot": per_bot,
        "all_items_by_bot": all_items_by_bot,
        "tot_created": tot_created,
        "tot_done": tot_done,
        "tot_canceled": tot_canceled,
        "tot_active": tot_active,
        "usd_per_done": usd_per_done,
        "candidates": candidates,
        "canceled_items": canceled_items,
        "reopened_items": reopened_items,
        "multi_event_rework": multi_event_rework,
        "multi_rework_mrs": multi_rework_mrs,
        "multi_rework_titles": multi_rework_titles,
        "external_rejects": external_rejects,
    }


def collect_orca_state(all_items_by_bot=None):
    out = []
    tags_found = defaultdict(int)
    for b in BOTS:
        chats = []
        _, chats_txt, _ = run_cmd([ORCA, "bot", "chats", "--bot", b, "--all", "--json"])
        open_chats = 0
        recent_titles = []
        try:
            chats = json.loads(chats_txt)
            if isinstance(chats, dict):
                if isinstance(chats.get("result"), dict):
                    chats = chats["result"].get("chats") or []
                else:
                    chats = chats.get("chats") or chats.get("items") or []
            for c in chats:
                if not c.get("closed"):
                    open_chats += 1
                title = c.get("subject") or c.get("title") or ""
                for m in TAG_RE.findall(title):
                    tags_found[m] += 1
                if len(recent_titles) < 6 and title:
                    recent_titles.append(title[:80])
        except Exception:
            pass

        item_lines = []
        if all_items_by_bot and b in all_items_by_bot:
            active_items = [
                it for it in all_items_by_bot[b]
                if (it.get("status") or "").lower() not in ("done", "canceled", "cancelled")
            ]
            for it in active_items:
                title = it.get("title") or ""
                for m in TAG_RE.findall(title):
                    tags_found[m] += 1
                item_lines.append(f"#{it.get('number')} [{it.get('status')}] {title[:90]}")
        else:
            _, items_txt, _ = run_cmd([ORCA, "bot", "item", "list", "--bot", b])
            for m in TAG_RE.findall(items_txt):
                tags_found[m] += 1
            item_lines = [ln for ln in items_txt.splitlines() if ln.strip()]

        out.append({
            "bot": b,
            "open_chats": open_chats,
            "recent_titles": recent_titles,
            "items_preview": item_lines[:10],
            "chats": chats,
        })
    if os.path.exists(CANARY_LOG_PATH):
        with open(CANARY_LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                for m in TAG_RE.findall(line):
                    tags_found[f"patrol:{m}"] += 1
    _, wt_txt, _ = run_cmd([ORCA, "worktree", "ps", "--since", "24h"])
    _, work_txt, _ = run_cmd([ORCA, "bot", "work", "list"])
    return out, wt_txt, work_txt, dict(tags_found)


def collect_process_anomalies(date_str, out_path=""):
    """Collect read-only stalled-loop scan, relay 3-hop health, and today's review/retro docs."""
    # 1) Live detect_stalled_loops.py scan
    stalled_live = {"ok": False, "error": "script not found", "scannedWaitingItems": 0, "findingCount": 0, "findings": []}
    if os.path.exists(STALLED_SCRIPT):
        rc, stdout, stderr = run_cmd(["python3", STALLED_SCRIPT], timeout=25)
        if rc == 0 and stdout:
            try:
                stalled_live = json.loads(stdout)
            except Exception as e:
                stalled_live = {"ok": False, "error": f"json parse error: {e}", "findingCount": 0, "findings": []}
        else:
            stalled_live = {"ok": False, "error": stderr or f"exit {rc}", "findingCount": 0, "findings": []}

    # 2) ~/.orca-relay/health.json 3-hop status
    relay = {"exists": False}
    if RELAY_HEALTH_PATH.exists():
        try:
            data = json.loads(RELAY_HEALTH_PATH.read_text(encoding="utf-8", errors="replace"))
            upd_ts = float(data.get("updated_at_ts") or _parse_iso_epoch(data.get("updated_at")))
            age_s = max(0, int(time.time() - upd_ts)) if upd_ts > 0 else -1
            relay = {"exists": True, "data": data, "age_s": age_s}
        except Exception as e:
            relay = {"exists": True, "error": str(e)}

    # 3) Today's new/updated review / retrospective docs (full paths, never truncated)
    day_start_s, day_end_s, _, _ = sh_day_bounds(date_str)
    compact_date = date_str.replace("-", "")
    out_resolved = str(Path(out_path).resolve()) if out_path else ""
    review_docs = []
    seen_paths = set()
    doc_kw_re = re.compile(r"(review|retro|复盘|postmortem|incident|misses|audit|ledger)", re.I)

    for label, bdir, _ in BOT_DIRS:
        for sub in ("memory/archive", "memory"):
            dpath = bdir / sub
            if not dpath.exists():
                continue
            for fp in sorted(dpath.glob("*.md")):
                if fp.is_symlink() or not fp.is_file():
                    continue
                rpath = str(fp.resolve())
                if rpath in seen_paths or rpath == out_resolved:
                    continue
                name = fp.name
                # Skip raw daily-facts snapshots themselves in the review-doc list
                if name.startswith("daily-facts-"):
                    continue
                try:
                    st = fp.stat()
                except Exception:
                    continue
                is_archive_review = (sub == "memory/archive" and ("review" in name.lower() or "复盘" in name))
                mtime_in_day = day_start_s <= st.st_mtime < day_end_s
                date_in_name = (date_str in name or compact_date in name)
                if (mtime_in_day or date_in_name) and (is_archive_review or doc_kw_re.search(name)):
                    seen_paths.add(rpath)
                    try:
                        line_cnt = len(fp.read_text(encoding="utf-8", errors="ignore").splitlines())
                    except Exception:
                        line_cnt = 0
                    review_docs.append({
                        "bot": label,
                        "path": rpath,
                        "size_b": st.st_size,
                        "lines": line_cnt,
                        "mtime": dt.datetime.fromtimestamp(st.st_mtime, tz=SH_TZ).strftime("%Y-%m-%d %H:%M"),
                    })

    review_docs.sort(key=lambda x: (x["bot"], x["path"]))

    # 4) Orca automations run history on date_str (failed / timeout / errored)
    ds_ms = int(day_start_s * 1000)
    de_ms = int(day_end_s * 1000)
    auto_runs_tot = 0
    auto_skipped_precheck = 0
    auto_failures = []
    cursor = None
    for _ in range(5):
        cmd = [ORCA, "automations", "runs", "--limit", "100", "--json"]
        if cursor:
            cmd.extend(["--cursor", cursor])
        rc, txt, _ = run_cmd(cmd, timeout=25)
        if rc != 0 or not txt:
            break
        try:
            res = (json.loads(txt) or {}).get("result") or {}
        except Exception:
            break
        runs = res.get("runs") or []
        if not runs:
            break
        oldest_ts = None
        for r in runs:
            ts_ms = r.get("startedAt") or r.get("scheduledFor") or r.get("createdAt") or 0
            if ts_ms and (oldest_ts is None or ts_ms < oldest_ts):
                oldest_ts = ts_ms
            if not (ds_ms <= ts_ms < de_ms):
                continue
            auto_runs_tot += 1
            st_val = (r.get("status") or "").lower()
            if st_val == "skipped_precheck":
                auto_skipped_precheck += 1
                continue
            err_val = (r.get("error") or "").strip() if isinstance(r.get("error"), str) else (json.dumps(r.get("error"), ensure_ascii=False) if r.get("error") else "")
            is_coalesced_note = (st_val == "completed" and "answered together with another message" in err_val)
            if st_val in ("failed", "timeout", "timed_out", "error", "errored", "canceled", "cancelled") or (err_val and not is_coalesced_note):
                sh_t = dt.datetime.fromtimestamp(ts_ms / 1000.0, tz=SH_TZ).strftime("%H:%M:%S")
                auto_failures.append({
                    "time": sh_t,
                    "auto_id": (r.get("automationId") or "")[:8],
                    "bot": r.get("workspaceDisplayName") or "?",
                    "title": (r.get("title") or "")[:70],
                    "status": st_val or "error",
                    "error": err_val[:120],
                })
        cursor = res.get("nextCursor")
        if not cursor or (oldest_ts is not None and oldest_ts < ds_ms):
            break

    auto_failures.sort(key=lambda x: x["time"])
    return {
        "stalled_live": stalled_live,
        "relay": relay,
        "review_docs": review_docs,
        "auto_runs_tot": auto_runs_tot,
        "auto_skipped_precheck": auto_skipped_precheck,
        "auto_failures": auto_failures,
    }


def _scan_loaded_skills():
    """Return {skill_name: desc_utf8_bytes} for custom skills loaded into Orca bots."""
    home = Path(HOME)
    roots = [home / ".claude/skills"]
    linked_parent = home / ".orca/bot-linked-skills"
    if linked_parent.exists():
        for d in sorted(linked_parent.iterdir()):
            if d.is_dir():
                roots.append(d)
                break
    skills = {}
    for root in roots:
        if not root.exists():
            continue
        for dirpath, _, filenames in os.walk(root, followlinks=True):
            if "SKILL.md" not in filenames:
                continue
            f = Path(dirpath) / "SKILL.md"
            try:
                txt = f.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue
            m = re.match(r"^---\s*\n(.*?)\n---", txt, re.S)
            desc = ""
            name = Path(dirpath).name
            if m:
                fm = m.group(1)
                dm = re.search(r"^description:\s*(.+?)(?=\n[a-zA-Z_-]+:|\Z)", fm, re.M | re.S)
                if dm:
                    desc = re.sub(r"\s+", " ", dm.group(1).strip())
                nm = re.search(r"^name:\s*(.+)$", fm, re.M)
                if nm:
                    name = nm.group(1).strip()
            skills[name] = len(desc.encode("utf-8"))
    return skills


def collect_context_noise(date_str):
    """Audit static context bloat, session noise, stalled-loop alerts, and Owner corrections."""
    # 1) 3 Bot SOUL.md / MEMORY.md + memory/ Anti-Slop audit
    doc_rows = []
    proj_label_map = {}
    total_doc_lines = 0
    for label, bdir, proj_dir in BOT_DIRS:
        proj_label_map[proj_dir] = f"Bot:{label}"
        soul_p = bdir / "SOUL.md"
        mem_p = bdir / "MEMORY.md"
        soul_b = soul_p.stat().st_size if soul_p.exists() else 0
        mem_b = mem_p.stat().st_size if mem_p.exists() else 0
        if soul_p.exists():
            total_doc_lines += len(soul_p.read_text(encoding="utf-8", errors="ignore").splitlines())
        if mem_p.exists():
            total_doc_lines += len(mem_p.read_text(encoding="utf-8", errors="ignore").splitlines())

        mdir = bdir / "memory"
        topic_cnt = 0
        topic_tot_b = 0
        topic_max_b = 0
        topic_max_name = ""
        if mdir.exists():
            for mf in mdir.rglob("*.md"):
                rel = mf.relative_to(mdir).as_posix()
                if rel.startswith("archive/") or rel.startswith("journal/"):
                    continue
                if mf.is_symlink():
                    continue
                fb = mf.stat().st_size
                topic_cnt += 1
                topic_tot_b += fb
                total_doc_lines += len(mf.read_text(encoding="utf-8", errors="ignore").splitlines())
                if fb > topic_max_b:
                    topic_max_b = fb
                    topic_max_name = rel

        flags = []
        if soul_b > DOC_WARN_BYTES:
            flags.append("SOUL>8KB")
        if mem_b > DOC_WARN_BYTES:
            flags.append("MEM>8KB")
        if topic_cnt > MEM_MAX_FILES:
            flags.append(f"专题数>{MEM_MAX_FILES}")
        if topic_max_b > MEM_MAX_SINGLE_BYTES:
            flags.append(f"单专题>8KB({topic_max_name})")
        if topic_tot_b > MEM_MAX_TOTAL_BYTES:
            flags.append("memory总计>50KB")
        doc_rows.append({
            "bot": label,
            "soul_b": soul_b,
            "mem_b": mem_b,
            "est_tok": int((soul_b + mem_b) / 3.2),
            "topic_cnt": topic_cnt,
            "topic_max_b": topic_max_b,
            "topic_tot_b": topic_tot_b,
            "flag": " / ".join(flags) if flags else "OK",
        })
    proj_label_map[WORKSPACE_PROJ_KEY] = "Workspace"
    shared_cnt, shared_b = 0, 0
    if SHARED_RULES_DIR.exists():
        for sf in SHARED_RULES_DIR.glob("*.md"):
            shared_cnt += 1
            shared_b += sf.stat().st_size
            total_doc_lines += len(sf.read_text(encoding="utf-8", errors="ignore").splitlines())

    # 2) Loaded custom skills vs 7d actual invocations + target-day session & noise telemetry
    loaded_skills = _scan_loaded_skills()
    skill_calls_7d = Counter()
    mcp_calls_7d = Counter()
    cutoff_7d = time.time() - 7 * 86400
    day_start, day_end, utc_start, utc_end = sh_day_bounds(date_str)

    def _row_in_day(ts_val):
        if not ts_val or len(ts_val) < 19:
            return False
        s = ts_val[:19]
        return utc_start <= s < utc_end

    first_turn_by_proj = defaultdict(list)
    large_sessions = []
    redline_sessions_by_bot = defaultdict(list)
    compacted_sessions = []
    over_272k_sessions = []
    other_chats_bytes = []
    sid_role_map = {}
    compact_ts_map = defaultdict(list)
    compact_cnt_by_sid = {}

    # Stalled-loop alerts & Owner correction signals (3 Bots only, non-subagent)
    stalled_alerts = []  # {"bot_receiver", "sid", "time", "subject", "implicated_bots"}
    seen_alert_keys = set()
    owner_corrections = []  # {"bot", "sid", "time", "text"}
    seen_owner_keys = set()

    # Deduplicated dynamic noise telemetry (target date, row-level filtered)
    huge_read_cnt = 0
    huge_read_unsliced = 0
    huge_read_bytes = 0
    huge_read_top = Counter()
    dup_read_reasons = Counter()
    serial_bash_streaks = 0
    serial_bash_heads = Counter()

    def _coarse_proj_label(pk):
        if pk in proj_label_map:
            return proj_label_map[pk]
        if "Workspace" in pk:
            return "Workspace-wt"
        if pk.startswith("-tmp-"):
            return "Tmp-wt"
        if "chat-scratch" in pk:
            return "Chat-scratch"
        return pk[:24]

    def _fine_proj_label(pk):
        if pk in proj_label_map:
            return proj_label_map[pk]
        if pk.startswith(WORKSPACE_PROJ_KEY + "-"):
            sub = pk[len(WORKSPACE_PROJ_KEY + "-"):]
            return f"Workspace/{sub[:28]}"
        return _coarse_proj_label(pk)

    if CLAUDE_PROJECTS_DIR.exists():
        for jf in CLAUDE_PROJECTS_DIR.rglob("*.jsonl"):
            try:
                st = jf.stat()
            except Exception:
                continue
            proj_key = jf.parent.name
            is_subagent = (proj_key == "subagents")
            bot_name = None if is_subagent else PROJ_TO_BOT.get(proj_key)
            if is_subagent:
                base_pk = jf.parent.parent.parent.name if jf.parent.parent.parent else "subagents"
                proj_label = "subagents"
                fine_label = f"{_fine_proj_label(base_pk)}/subagent"
            else:
                proj_label = _coarse_proj_label(proj_key)
                fine_label = _fine_proj_label(proj_key)
            sid_role_map[jf.stem] = fine_label

            if st.st_mtime < min(cutoff_7d, day_start):
                continue
            # A file modified on or after day_start may contain rows from date_str
            # (fixes cross-midnight sessions updated after 00:00 next day!)
            may_have_day_rows = st.st_mtime >= day_start
            sz_mb = st.st_size / (1024 * 1024)

            has_day_row = False
            got_first = False
            max_in_sess = 0
            compact_cnt = 0
            seen_tids = set()
            seen_reads = {}  # (path, off, lim) -> [cnt, edited_since, compacted_since]
            id_map = {}      # tool_use_id -> (name, path, is_unsliced)
            bash_streak = 0
            bash_streak_heads = []
            try:
                with jf.open("r", encoding="utf-8", errors="ignore") as fp:
                    for line in fp:
                        if '"subtype":"compact_boundary"' in line or '"subtype": "compact_boundary"' in line:
                            try:
                                cobj = json.loads(line)
                                cts_raw = cobj.get("timestamp")
                                cep = _parse_iso_epoch(cts_raw)
                                if cep > 0:
                                    compact_ts_map[jf.stem].append(cep)
                                row_ok = may_have_day_rows and _row_in_day(cts_raw)
                            except Exception:
                                row_ok = False
                            if row_ok:
                                compact_cnt += 1
                                has_day_row = True
                            for k in seen_reads:
                                seen_reads[k][2] = True
                            continue
                        if may_have_day_rows and "your other chats active in the last 48 h" in line:
                            try:
                                oobj = json.loads(line)
                                if _row_in_day(oobj.get("timestamp")):
                                    has_day_row = True
                                    m = re.search(r"\[Orca: your other chats active in the last 48 h.*?>>>", line)
                                    if m:
                                        other_chats_bytes.append(len(m.group(0).encode("utf-8")))
                            except Exception:
                                pass
                        need_parse = (
                            '"name":"Skill"' in line
                            or '"name": "Skill"' in line
                            or '"mcp__' in line
                            or (
                                may_have_day_rows
                                and (
                                    '"assistant"' in line
                                    or '"tool_result"' in line
                                    or (bot_name is not None and ('"type":"user"' in line or '"type": "user"' in line))
                                )
                            )
                        )
                        if not need_parse:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        ts_raw = obj.get("timestamp")
                        row_today = may_have_day_rows and _row_in_day(ts_raw)
                        if row_today:
                            has_day_row = True

                        # 4-Bot user turn inspection: stalled-loop alert handoffs + real Owner corrections
                        if row_today and bot_name is not None and obj.get("type") == "user":
                            if not obj.get("isMeta") and not obj.get("isCompactSummary"):
                                umsg = obj.get("message") or {}
                                ucontent = umsg.get("content")
                                is_tr_only = False
                                raw_u = ""
                                if isinstance(ucontent, str):
                                    raw_u = ucontent.strip()
                                elif isinstance(ucontent, list):
                                    if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in ucontent):
                                        is_tr_only = True
                                    else:
                                        raw_u = "\n".join(
                                            b.get("text") or ""
                                            for b in ucontent
                                            if isinstance(b, dict) and b.get("type") == "text"
                                        ).strip()
                                if raw_u and not is_tr_only:
                                    # (a) Stalled-loop alert handoff detection
                                    if "──── From:" in raw_u and "空转死锁告警" in raw_u and "Subject:" in raw_u:
                                        sm = re.search(r"Subject:\s*([^\n]+)", raw_u)
                                        subj = sm.group(1).strip() if sm else ""
                                        if "空转死锁告警" in subj and not re.match(r"^(Re:|回复[:：])", subj, re.I):
                                            sh_t = _fmt_sh_time(ts_raw)
                                            akey = (bot_name, jf.stem[:8], sh_t[:5], subj[:40])
                                            if akey not in seen_alert_keys:
                                                seen_alert_keys.add(akey)
                                                imp = sorted(set(re.findall(r"(?:-|\*)\s*bot[：:]\s*(" + "|".join(re.escape(x) for x in ALERT_BOT_NAMES) + r")", raw_u)))
                                                stalled_alerts.append({
                                                    "bot_receiver": bot_name,
                                                    "sid": jf.stem[:8],
                                                    "time": sh_t,
                                                    "subject": subj[:80],
                                                    "implicated_bots": imp,
                                                })
                                    # (b) Real Owner correction / accountability signal
                                    owner_txt = _extract_owner_text(raw_u)
                                    if owner_txt and OWNER_CORRECTION_RE.search(owner_txt):
                                        clean_one = re.sub(r"\s+", " ", owner_txt).strip()
                                        sh_t = _fmt_sh_time(ts_raw)
                                        okey = (bot_name, jf.stem[:8], sh_t, clean_one[:80])
                                        if okey not in seen_owner_keys:
                                            seen_owner_keys.add(okey)
                                            owner_corrections.append({
                                                "bot": bot_name,
                                                "sid": jf.stem[:8],
                                                "time": sh_t,
                                                "text": clean_one[:80],
                                            })

                        msg = obj.get("message")
                        if not isinstance(msg, dict):
                            continue
                        role = msg.get("role")
                        content = msg.get("content")
                        if may_have_day_rows and role == "assistant":
                            usage = msg.get("usage")
                            if isinstance(usage, dict):
                                tot = (
                                    (usage.get("input_tokens") or 0)
                                    + (usage.get("cache_creation_input_tokens") or 0)
                                    + (usage.get("cache_read_input_tokens") or 0)
                                )
                                if tot > 1000:
                                    if not got_first:
                                        if row_today:
                                            first_turn_by_proj[proj_label].append(tot)
                                        got_first = True
                                    if row_today and tot > max_in_sess:
                                        max_in_sess = tot
                        if isinstance(content, list):
                            new_tuses = []
                            for blk in content:
                                if not isinstance(blk, dict):
                                    continue
                                btype = blk.get("type")
                                if btype == "tool_use":
                                    tid = blk.get("id") or ""
                                    if tid and tid in seen_tids:
                                        continue
                                    if tid:
                                        seen_tids.add(tid)
                                    new_tuses.append(blk)
                                    tn = blk.get("name") or ""
                                    inp = blk.get("input") or {}
                                    if st.st_mtime >= cutoff_7d:
                                        if tn == "Skill":
                                            sk = inp.get("skill", "")
                                            if sk:
                                                skill_calls_7d[sk] += 1
                                        elif tn.startswith("mcp__"):
                                            mcp_calls_7d[tn] += 1
                                    if may_have_day_rows:
                                        if tn in ("Edit", "Write") and inp.get("file_path"):
                                            ep = inp["file_path"]
                                            for k in seen_reads:
                                                if k[0] == ep:
                                                    seen_reads[k][1] = True
                                        elif tn == "Read" and inp.get("file_path"):
                                            fp_str = str(inp["file_path"])
                                            off, lim = inp.get("offset"), inp.get("limit")
                                            id_map[tid] = ("Read", fp_str, off is None and lim is None)
                                            k = (fp_str, off, lim)
                                            if k in seen_reads:
                                                seen_reads[k][0] += 1
                                                if seen_reads[k][2]:
                                                    if row_today:
                                                        dup_read_reasons["压缩后重读"] += 1
                                                    seen_reads[k][2] = False
                                                elif seen_reads[k][1]:
                                                    if row_today:
                                                        dup_read_reasons["Edit/Write后回读"] += 1
                                                    seen_reads[k][1] = False
                                                else:
                                                    if row_today:
                                                        dup_read_reasons["未改未压纯重读"] += 1
                                            else:
                                                seen_reads[k] = [1, False, False]
                                elif row_today and btype == "tool_result":
                                    tid = blk.get("tool_use_id") or ""
                                    meta = id_map.get(tid)
                                    if meta and meta[0] == "Read":
                                        rc = blk.get("content", "")
                                        s = rc if isinstance(rc, str) else json.dumps(rc, ensure_ascii=False)
                                        sz = len(s.encode("utf-8"))
                                        if sz >= 30000:
                                            huge_read_cnt += 1
                                            huge_read_bytes += sz
                                            if meta[2]:
                                                huge_read_unsliced += 1
                                            huge_read_top[Path(meta[1]).name] += 1
                            if row_today and role == "assistant" and new_tuses:
                                if len(new_tuses) == 1 and new_tuses[0].get("name") == "Bash":
                                    cmd = str((new_tuses[0].get("input") or {}).get("command") or "").strip()
                                    first_line = cmd.splitlines()[0] if cmd else ""
                                    head = first_line.split()[0] if first_line.split() else "?"
                                    if "ORCA_CLI_COMMAND" in head:
                                        head = "orca"
                                    bash_streak += 1
                                    bash_streak_heads.append(head)
                                    if bash_streak == 4:
                                        serial_bash_streaks += 1
                                        for h in bash_streak_heads:
                                            serial_bash_heads[h] += 1
                                    elif bash_streak > 4:
                                        serial_bash_heads[head] += 1
                                else:
                                    bash_streak = 0
                                    bash_streak_heads = []
                            elif not row_today:
                                bash_streak = 0
                                bash_streak_heads = []
            except Exception:
                pass

            if has_day_row and sz_mb >= SESSION_WARN_MB:
                large_sessions.append((proj_label, jf.stem[:10], sz_mb))
            if has_day_row and bot_name is not None and sz_mb >= SESSION_REDLINE_MB:
                redline_sessions_by_bot[bot_name].append((jf.stem[:10], sz_mb, compact_cnt))
            if has_day_row and compact_cnt > 0:
                compacted_sessions.append((proj_label, jf.stem[:10], compact_cnt, sz_mb))
                compact_cnt_by_sid[jf.stem] = compact_cnt
            if has_day_row and max_in_sess >= TIER_272K:
                over_272k_sessions.append((proj_label, jf.stem[:10], max_in_sess))

    used_skills = [(k, skill_calls_7d[k]) for k in loaded_skills if skill_calls_7d[k] > 0]
    unused_skills = [k for k in loaded_skills if skill_calls_7d[k] == 0]
    total_sk_b = sum(loaded_skills.values())
    unused_sk_b = sum(loaded_skills[k] for k in unused_skills)

    stalled_alerts.sort(key=lambda x: (x["time"], x["bot_receiver"]))
    owner_corrections.sort(key=lambda x: (x["bot"], x["time"]))
    for b in redline_sessions_by_bot:
        redline_sessions_by_bot[b].sort(key=lambda x: -x[1])

    return {
        "doc_rows": doc_rows,
        "shared_cnt": shared_cnt,
        "shared_b": shared_b,
        "total_doc_lines": total_doc_lines,
        "first_turn_by_proj": dict(first_turn_by_proj),
        "loaded_skill_count": len(loaded_skills),
        "total_sk_b": total_sk_b,
        "used_skills": sorted(used_skills, key=lambda x: -x[1]),
        "unused_skills": sorted(unused_skills),
        "unused_sk_b": unused_sk_b,
        "mcp_calls_7d": dict(mcp_calls_7d),
        "large_sessions": sorted(large_sessions, key=lambda x: -x[2]),
        "redline_sessions_by_bot": dict(redline_sessions_by_bot),
        "compacted_sessions": sorted(compacted_sessions, key=lambda x: -x[2]),
        "over_272k_sessions": sorted(over_272k_sessions, key=lambda x: -x[2]),
        "other_chats_bytes": other_chats_bytes,
        "huge_read_cnt": huge_read_cnt,
        "huge_read_unsliced": huge_read_unsliced,
        "huge_read_bytes": huge_read_bytes,
        "huge_read_top": huge_read_top.most_common(5),
        "dup_read_reasons": dict(dup_read_reasons),
        "serial_bash_streaks": serial_bash_streaks,
        "serial_bash_heads": serial_bash_heads.most_common(6),
        "sid_role_map": sid_role_map,
        "compact_ts_map": dict(compact_ts_map),
        "compact_cnt_by_sid": compact_cnt_by_sid,
        "stalled_alerts": stalled_alerts,
        "owner_corrections": owner_corrections,
    }


def load_prev_day_kpis(date_str, out_path=""):
    """Parse key KPIs from previous day's daily-facts-YYYY-MM-DD.md if available."""
    try:
        prev_date = (dt.date.fromisoformat(date_str) - dt.timedelta(days=1)).isoformat()
    except Exception:
        return None, None

    candidates = []
    if out_path:
        candidates.append(Path(out_path).parent / f"daily-facts-{prev_date}.md")
    candidates.append(ARCHIVE_DIR / f"daily-facts-{prev_date}.md")
    candidates.append(ARCHIVE_DIR / f"daily-facts-{prev_date}-full24h.md")

    prev_path = None
    for p in candidates:
        if p.exists() and p.is_file():
            prev_path = p
            break
    if not prev_path:
        return prev_date, None

    txt = prev_path.read_text(encoding="utf-8", errors="replace")
    kpi = {"path": str(prev_path)}

    # Total USD
    m = re.search(r"总计\s*≈\s*`?\$([0-9,]+(?:\.[0-9]+)?)`?", txt)
    if not m:
        m = re.search(r"当日估算总费[：:]\s*\*\*?\$([0-9,]+(?:\.[0-9]+)?)\*\*?", txt)
    if not m:
        m = re.search(r"tokens (?:today|on \d{4}-\d{2}-\d{2}).*?≈\$([0-9,]+(?:\.[0-9]+)?)", txt)
    if m:
        kpi["total_usd"] = float(m.group(1).replace(",", ""))

    # Team pool USD / pct
    m_tp_pct = re.search(r"团队池占比\s*([0-9.]+)%", txt)
    if m_tp_pct:
        kpi["team_pool_pct"] = float(m_tp_pct.group(1))
    else:
        m_tp = re.search(re.escape(TEAM_POOL_PROVIDER) + r"\s+/\s+[^\n]*?≈\$([0-9,]+(?:\.[0-9]+)?)", txt)
        if m_tp and kpi.get("total_usd", 0) > 0:
            kpi["team_pool_pct"] = float(m_tp.group(1).replace(",", "")) * 100.0 / kpi["total_usd"]

    # Overall cache hit rate
    m = re.search(r"整体缓存命中率=([0-9.]+)%", txt)
    if m:
        kpi["hit_pct"] = float(m.group(1))

    # cache_write mid-session rebuild (M tok and count)
    m_rb = re.search(r"中途重建\s*`([0-9.]+)M`", txt)
    if m_rb:
        kpi["cw_rebuild_m"] = float(m_rb.group(1))
    m_rb_cnt = re.search(r"中途重建（单次 `≥15k`）：共\s*\*\*([0-9,]+)\s*次\*\*", txt)
    if m_rb_cnt:
        kpi["cw_rebuild_cnt"] = int(m_rb_cnt.group(1).replace(",", ""))

    # Huge Read & Duplicate Read
    m_hr = re.search(r"巨型 `Read ≥30KB`：\*\*([0-9,]+)\s*次\*\*", txt)
    if m_hr:
        kpi["huge_read_cnt"] = int(m_hr.group(1).replace(",", ""))
    m_dr = re.search(r"同会话重复 `Read`：\*\*([0-9,]+)\s*次\*\*", txt)
    if m_dr:
        kpi["dup_read_cnt"] = int(m_dr.group(1).replace(",", ""))

    # Done Items
    m_dn = re.search(r"全队当日闭环 Done：\*\*([0-9,]+)\s*项\*\*", txt)
    if m_dn:
        kpi["done_cnt"] = int(m_dn.group(1).replace(",", ""))

    return prev_date, kpi


def _fmt_delta(curr, prev, fmt_val, unit="", pp=False):
    if prev is None or curr is None:
        return "-", "-"
    diff = curr - prev
    sign = "+" if diff > 0 else ""
    if pp:
        return fmt_val(prev), f"{sign}{diff:.2f}pp"
    if prev != 0:
        pct = diff * 100.0 / prev
        return fmt_val(prev), f"{sign}{fmt_val(diff)}{unit} ({sign}{pct:.1f}%)"
    return fmt_val(prev), f"{sign}{fmt_val(diff)}{unit}"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=dt.datetime.now(SH_TZ).strftime("%Y-%m-%d"))
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    today_str = dt.datetime.now(SH_TZ).strftime("%Y-%m-%d")
    is_today_date = (args.date == today_str)

    # Collect core data sources
    noise = collect_context_noise(args.date)
    total, by_me, by_hour, cw_split = parse_usage(args.date, compact_ts_map=noise["compact_ts_map"])
    csv_data = load_magpie_csv(args.date)
    cost_total_usd, cost_top10 = build_cost_top10(csv_data, noise["sid_role_map"])
    team_pool_pct = (csv_data["team_pool_cost"] * 100.0 / cost_total_usd) if cost_total_usd > 0 else 0.0

    if is_today_date:
        _, magpie_sec1, _ = run_cmd([MAGPIE, "usage", "today"], timeout=25)
        sec1_title = "## 1. Magpie `usage today` 官方汇总"
    else:
        magpie_sec1 = format_csv_day_summary(args.date, csv_data)
        sec1_title = f"## 1. Magpie `usage --csv` 目标自然日汇总（{args.date} 00:00–24:00 Asia/Shanghai）"

    _, magpie_quotas, _ = run_cmd([MAGPIE, "quota"], timeout=25)
    north_star = collect_north_star(args.date, cost_total_usd)
    bot_states, wt_txt, work_txt, tags_found = collect_orca_state(all_items_by_bot=north_star["all_items_by_bot"])
    anomalies = collect_process_anomalies(args.date, out_path=args.out)
    prev_date, prev_kpi = load_prev_day_kpis(args.date, out_path=args.out)

    hit_pct_val = (total["cr"] * 100.0 / (total["in"] + total["cw"] + total["cr"])) if (total["in"] + total["cw"] + total["cr"]) else 0.0
    usd_per_done_str = f"${north_star['usd_per_done']:.2f}/Item" if north_star["usd_per_done"] is not None else "N/A (0 Done)"

    lines = [
        f"# 每日复盘 Stage 1 原始事实包（{args.date}）",
        f"- 采集时间：{dt.datetime.now(SH_TZ).strftime('%Y-%m-%d %H:%M:%S')} (Asia/Shanghai)",
        (
            f"- `usage.jsonl` 命中行数：{total['calls']} calls · {len(total['sessions'])} sessions · "
            f"errors={total['err']} · 整体缓存命中率={fmt_hit(total)} · "
            f"当日估算总费：**${cost_total_usd:.2f}**（团队池占比 {team_pool_pct:.1f}%）"
        ),
        "",
        sec1_title,
        "```text",
        magpie_sec1 or "(empty)",
        "```",
        "",
        "## 2. Magpie `quotas` 额度状态",
        "```text",
        magpie_quotas or "(empty)",
        "```",
        "",
        "## 2.5 北极星指标基线（单位交付成本 & R1 返工/重开候选）",
        (
            f"- 全队当日新建：**{north_star['tot_created']} 项** · 全队当日闭环 Done：**{north_star['tot_done']} 项** · "
            f"当日取消：{north_star['tot_canceled']} 项 · 当前在途：{north_star['tot_active']} 项"
        ),
        f"- 单位有效交付成本（`$/Done Item`）：**{usd_per_done_str}**（总费 `${cost_total_usd:.2f}` ÷ `{north_star['tot_done']}` Done）",
        f"- 返工/重开/重判候选 Item：**{len(north_star['candidates'])} 项**（供 Stage 2 逐项核实并计算 R1 一次通过率）",
        "",
        "| Bot | 当日新建 | 当日 Done | 当日取消 | 当前在途 | 返工/重开候选 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for b in BOTS:
        pb = north_star["per_bot"][b]
        lines.append(
            f"| {b} | {pb['created']} | {pb['done']} | {pb['canceled']} | {pb['active']} | {len(pb['rework_candidates'])} |"
        )
    if north_star["candidates"]:
        lines.extend([
            "",
            "### 2.5.1 当日返工/重开/重判候选列表（关键词：`返工`/`重判`/`重开`/`R2`/`NEEDS_FIX` 及状态重开）",
            "| Bot | Item | 状态 | 命中关键词 | 来源 | 标题 / 摘要 |",
            "|---|---:|---|---|---|---|",
        ])
        for c in north_star["candidates"][:30]:
            kws = ", ".join(f"`{k}`" for k in c["keywords"])
            srcs = "/".join(c["sources"])
            desc = c["title"].replace("|", "\\|")
            lines.append(f"| {c['bot']} | #{c['number']} | `{c['status']}` | {kws} | {srcs} | {desc} |")
        if len(north_star["candidates"]) > 30:
            lines.append(f"- （其余 {len(north_star['candidates']) - 30} 项已省略，全量共 {len(north_star['candidates'])} 项）")

    cost_context = collect_cost_context(csv_data.get("sessions") or {}, bot_states, north_star["all_items_by_bot"])
    item_mr_costs = build_item_mr_costs(csv_data, cost_context)
    stage_durations = collect_stage_durations(args.date, all_items_by_bot=north_star["all_items_by_bot"])

    # Section 3: Output / Reasoning & Model Effort Breakdown
    lines.extend([
        "",
        "## 3. 按 `(served, effort)` 细粒度拆解（Output / Reasoning 与模型强度）",
        "| 模型 (served) | effort | calls | err | sessions | 命中率 | inM | crM | cwM | outM | out/call | reas% | TTFT P50 | TTFT P90 | 估算 USD |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])

    csv_se = csv_data.get("by_served_effort") or {}
    csv_sv = csv_data.get("by_served") or {}
    effort_summary_rows = []
    omitted_calls = 0
    omitted_usd = 0.0

    for (m, e), st in sorted(by_me.items(), key=lambda kv: -kv[1]["calls"]):
        usd_entry = csv_se.get((m, e))
        if usd_entry and usd_entry["calls"] > 0:
            est_usd = usd_entry["cost"]
        elif m in csv_sv and csv_sv[m]["calls"] > 0:
            # Proportional fallback when CSV effort label differs (e.g. asked_effort vs effort)
            est_usd = csv_sv[m]["cost"] * (st["calls"] / csv_sv[m]["calls"])
        else:
            est_usd = 0.0

        if st["calls"] < 5 and est_usd < 0.5:
            omitted_calls += st["calls"]
            omitted_usd += est_usd
            continue

        p50 = f"{statistics.median(st['ttft'])/1000:.1f}s" if st["ttft"] else "-"
        p90 = f"{sorted(st['ttft'])[min(len(st['ttft'])-1, int(len(st['ttft'])*0.9))]/1000:.1f}s" if st["ttft"] else "-"
        reas_pct = f"{(st['reas']/st['out']*100):.1f}%" if st["out"] else "0.0%"
        out_c = f"{st['out']/st['calls']:.0f}"
        in_m = f"{st['in']/1e6:.2f}"
        cr_m = f"{st['cr']/1e6:.2f}"
        cw_m = f"{st['cw']/1e6:.2f}"
        out_m = f"{st['out']/1e6:.2f}"
        lines.append(
            f"| `{m}` | `{e}` | {st['calls']} | {st['err']} | {len(st['sessions'])} | {fmt_hit(st)} | "
            f"{in_m} | {cr_m} | {cw_m} | {out_m} | {out_c} | {reas_pct} | {p50} | {p90} | ${est_usd:.2f} |"
        )
        if st["out"] > 0 or est_usd > 0:
            effort_summary_rows.append((_model_family(m), m, e, st["calls"], out_c, reas_pct, p50, est_usd))

    if omitted_calls > 0:
        lines.append(f"- 其余零星调用（`<5 calls` 且 `<$0.50`）：{omitted_calls} calls，估算 `${omitted_usd:.2f}`")

    # Compact effort comparison callout for gpt / configured model family aliases
    comp_parts = []
    for fam_tag in ("gpt", MODEL_FAMILY_GEMINI, MODEL_FAMILY_DEEPSEEK):
        f_rows = [r for r in effort_summary_rows if r[0] == fam_tag]
        if f_rows:
            segs = [
                f"`{fam_tag}:{e}`({calls}c, out/c={out_c}, reas={reas_p}, P50={p50}, ${usd:.2f}/${usd/calls:.4f}/c)"
                for _, _, e, calls, out_c, reas_p, p50, usd in sorted(f_rows, key=lambda x: -x[3])
            ]
            comp_parts.append(f"  - **{fam_tag}**：" + " vs ".join(segs))
    if comp_parts:
        lines.append("- 模型强度对照速览：")
        lines.extend(comp_parts)

    lines.extend([
        "",
        f"### 3.2 当日成本 Top 10 归因榜（按 Session × 角色/目录，总计 ≈ `${cost_total_usd:.2f}`）",
        "| # | Session | 角色 / 目录 | 主模型 | calls | 估算 USD | 占比 |",
        "|---:|---|---|---|---:|---:|---:|",
    ])
    if cost_top10:
        for idx, row in enumerate(cost_top10, 1):
            lines.append(
                f"| {idx} | `{row['sid']}` | {row['role']} | `{row['model']}` | {row['calls']} | ${row['cost']:.2f} | {row['share']:.1f}% |"
            )
    else:
        lines.append("| - | (无记录) | - | - | 0 | $0.00 | 0.0% |")

    lines.extend(render_item_mr_costs(item_mr_costs))
    lines.extend(render_stage_durations(stage_durations))
    lines.extend(["", "## 4. 全队 3 Bot 活跃状态与灰度标签统计"])
    if tags_found:
        lines.append("- 已识别灰度标签：")
        for k, v in sorted(tags_found.items(), key=lambda kv: -kv[1]):
            lines.append(f"  - `{k}` × {v}")
    else:
        lines.append("- 暂未在开放子对话/Item 标题中检索到 `[tier:...|bucket:...]` 标签（请核查各 Bot 近期评论或 Worker Spec）。")

    for bs in bot_states:
        lines.append(f"\n### Bot: {bs['bot']}（未关闭对话：{bs['open_chats']}）")
        if bs["recent_titles"]:
            lines.append("- 近期对话：" + "；".join(bs["recent_titles"]))
        if bs["items_preview"]:
            lines.append("```text\n" + "\n".join(bs["items_preview"]) + "\n```")

    lines.extend([
        "",
        "## 5. 近 24h Worktree / Worker 状态",
        "```text",
        (wt_txt[:2500] if wt_txt else "(none)"),
        "```",
        "```text",
        (work_txt[:2000] if work_txt else "(none)"),
        "```",
    ])

    # Section 6: Conversation Noise & Static Context Bloat Audit
    lines.extend([
        "",
        "## 6. 对话噪音、静态底噪与文档防膨胀审计",
        "### 6.1 3 Bot 文档健康度（红线：`SOUL`/`MEMORY ≤8KB`；`memory/` 专题 `≤10个`、单文件 `≤8KB`、总计 `≤50KB`）",
        f"- 共享 SSOT（`~/.orca/bots/shared-rules/`）：**{noise['shared_cnt']} 个文件**（{noise['shared_b']:,} B）· 全队规则/记忆总行数：**{noise['total_doc_lines']:,} 行**",
        "| Bot | `SOUL.md` | `MEMORY.md` | 常驻估算 | `memory/` 专题数 | 单专题最大 | `memory/` 总计 | 状态 |",
        "|---|---:|---:|---:|---:|---:|---:|---|",
    ])
    for r in noise["doc_rows"]:
        lines.append(
            f"| {r['bot']} | {r['soul_b']:,} B | {r['mem_b']:,} B | ~{r['est_tok']:,} tok | {r['topic_cnt']} | {r['topic_max_b']:,} B | {r['topic_tot_b']/1024:.1f} KB | {r['flag']} |"
        )

    lines.extend(render_ssot_drift(scan_ssot_drift()))
    lines.extend([
        "",
        "### 6.2 当日首轮冷启动输入底噪（`in + cache_write + cache_read`）",
        "| 角色 / 目录 | 当日会话数 | 首轮 P50 Token | 首轮 Max Token |",
        "|---|---:|---:|---:|",
    ])
    for proj_lbl, vals in sorted(noise["first_turn_by_proj"].items(), key=lambda kv: -len(kv[1])):
        sv = sorted(vals)
        lines.append(f"| {proj_lbl} | {len(sv)} | {sv[len(sv)//2]:,} | {sv[-1]:,} |")
    if not noise["first_turn_by_proj"]:
        lines.append("| (当日暂无记录) | 0 | - | - |")

    tot_sk_b = noise["total_sk_b"] or 1
    unused_pct = noise["unused_sk_b"] * 100.0 / tot_sk_b
    used_str = ", ".join(f"`{k}`×{v}" for k, v in noise["used_skills"][:10]) or "(none)"
    lines.extend([
        "",
        "### 6.3 闲置 Skill / MCP 审计（近 7 天调用窗口）",
        f"- 当前 Bot 加载自定义 Skill：**{noise['loaded_skill_count']} 个**（描述共 {noise['total_sk_b']:,} B，~{int(noise['total_sk_b']/3.2):,} tok）",
        f"- 近 7 天实际调用：**{len(noise['used_skills'])} 个**（{used_str}）",
        f"- 近 7 天零调用闲置：**{len(noise['unused_skills'])} 个**（占描述体积 **{unused_pct:.1f}%**，~{int(noise['unused_sk_b']/3.2):,} tok）",
        f"- 近 7 天 MCP 工具调用：**{sum(noise['mcp_calls_7d'].values())} 次**（{len(noise['mcp_calls_7d'])} 个工具）",
        "",
        "### 6.4 长会话换新与 272k 阶梯线风险（当日）",
    ])
    if noise["large_sessions"]:
        ls_str = "；".join(
            f"{p}/{sid} **{mb:.2f}MB**{'(超5MB红线)' if mb >= SESSION_REDLINE_MB else ''}"
            for p, sid, mb in noise["large_sessions"][:8]
        )
        lines.append(f"- 体积 ≥ {SESSION_WARN_MB:.0f} MB 会话：{ls_str}")
    else:
        lines.append(f"- 体积 ≥ {SESSION_WARN_MB:.0f} MB 会话：0 个")
    if noise["compacted_sessions"]:
        cs_str = "；".join(
            f"{p}/{sid}（压缩 {cnt} 次，{mb:.2f}MB）" for p, sid, cnt, mb in noise["compacted_sessions"][:8]
        )
        lines.append(f"- 触发上下文自动压缩会话：{cs_str}")
    else:
        lines.append("- 触发上下文自动压缩会话：0 个")
    if noise["over_272k_sessions"]:
        o_str = "；".join(f"{p}/{sid}（峰值 {t:,} tok）" for p, sid, t in noise["over_272k_sessions"][:8])
        lines.append(f"- 踩中 `272k` 阶梯线会话：{o_str}")
    else:
        lines.append("- 踩中 `272k` 阶梯线会话：0 个")
    if noise["other_chats_bytes"]:
        oc = sorted(noise["other_chats_bytes"])
        lines.append(
            f"- Orca `other chats (48h)` 动态块当日注入 {len(oc)} 次（单次 P50={oc[len(oc)//2]:,} B / ~{int(oc[len(oc)//2]/3.2):,} tok）"
        )

    # 6.5 Three-way cache_write + unified gpt & configured family mid-session rebuild / drop decomposition
    cw_tot = (cw_split.get("turn1", 0) + cw_split.get("append", 0) + cw_split.get("rebuild", 0)) if cw_split else 0
    lines.extend(["", f"### 6.5 当日缓存重建与骤降拆解（`gpt` `cache_write` + `{MODEL_FAMILY_GEMINI}` 未命中 `in` 同步统计）"])
    if cw_tot > 0:
        t1, ap, rb = cw_split["turn1"], cw_split["append"], cw_split["rebuild"]
        top_rb_mod = ", ".join(
            f"`{m}` {v/1e6:.2f}M" for m, v in cw_split["rebuild_by_model"].most_common(3)
        ) or "(none)"
        mx_cw, mx_mod, mx_gap = cw_split["max_rebuild"]
        drop_tot = cw_split["rebuild_cr_drop"]
        dc = cw_split["drop_causes"]
        dct = cw_split["drop_cause_tokens"]
        dcm = cw_split["drop_cause_models"]
        dcmt = cw_split["drop_cause_model_tokens"]
        lines.extend([
            f"- 总 `cache_write`：**{cw_tot/1e6:.2f}M tok**（Turn-1 冷启 `{t1/1e6:.2f}M` / {t1*100/cw_tot:.1f}% · 正常增量 `{ap/1e6:.2f}M` / {ap*100/cw_tot:.1f}% · **中途重建 `{rb/1e6:.2f}M` / {rb*100/cw_tot:.1f}%**）",
            f"- 中途重建（单次 `≥15k`）：共 **{cw_split['rebuild_cnt']} 次**（缓存骤降 `{drop_tot}` 次 · 单轮巨型新增 `{cw_split['rebuild_huge_new']}` 次）；模型分布：{top_rb_mod}",
            f"- 单次最大重建：**{mx_cw:,} tok**（`{mx_mod}`，距上轮间隔 `{mx_gap}s`）" if mx_cw else "- 单次最大重建：0",
        ])
        if drop_tot > 0:
            lines.append("- `cache_write` `rebuild_cr_drop` 三类根因拆解：")
            for cause, desc in (
                ("TTL_EXPIRED", "相邻轮次间隔 >300s"),
                ("COMPACT_REBUILD", "命中同会话 .jsonl compact_boundary"),
                ("PREFIX_MUTATED", "间隔 ≤300s 且非压缩"),
            ):
                cnt = dc.get(cause, 0)
                tok = dct.get(cause, 0)
                pct = cnt * 100.0 / drop_tot
                mod_parts = [
                    f"`{m}`×{c}({dcmt[(k, m)]/1e3:.0f}k)"
                    for (k, m), c in dcm.most_common()
                    if k == cause
                ][:3]
                mod_str = "，".join(mod_parts) if mod_parts else "无"
                lines.append(f"  - `{cause}`（{desc}）：**{cnt} 次**（{pct:.1f}%），重写 `{tok/1e6:.2f}M tok`；模型：{mod_str}")
    else:
        lines.append("- 当日无显式 `cache_write` 记录")

    # Unified gpt vs configured family aliases mid-session rebuild / cr_drop table
    fam_split = cw_split.get("fam_split") or {}
    lines.extend([
        "",
        f"- **`gpt` vs `{MODEL_FAMILY_GEMINI}`（及 `{MODEL_FAMILY_DEEPSEEK}`）中途缓存重建/骤降对照**（`gpt` 计 `cache_write`，`{MODEL_FAMILY_GEMINI}`/`{MODEL_FAMILY_DEEPSEEK}` 因 `cache_write=0` 计未命中 `in ≥15k`）：",
        "| 模型族 | 计费口径 | Turn-1 冷启 | 中途重建 `≥15k` | 缓存骤降 `cr_drop` | `TTL_EXPIRED` | `COMPACT_REBUILD` | `PREFIX_MUTATED` | 单轮巨型新增 | 单次最大重建 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for fam_key, metric_lbl in (("gpt", "`cache_write`"), (MODEL_FAMILY_GEMINI, "uncached `in`"), (MODEL_FAMILY_DEEPSEEK, "uncached `in`")):
        fb = fam_split.get(fam_key)
        if not fb:
            continue
        if fam_key == MODEL_FAMILY_DEEPSEEK and fb["rebuild_cnt"] == 0 and fb["turn1"] == 0:
            continue
        f_dc = fb["drop_causes"]
        f_mx = f"{fb['max_rebuild'][0]:,} ({fb['max_rebuild'][2]}s)" if fb["max_rebuild"][0] else "0"
        lines.append(
            f"| `{fam_key}` | {metric_lbl} | {fb['turn1']/1e6:.2f}M | {fb['rebuild_cnt']}次 / {fb['rebuild']/1e6:.2f}M | "
            f"**{fb['rebuild_cr_drop']}次** | {f_dc.get('TTL_EXPIRED', 0)} | {f_dc.get('COMPACT_REBUILD', 0)} | "
            f"{f_dc.get('PREFIX_MUTATED', 0)} | {fb['rebuild_huge_new']} | {f_mx} |"
        )

    # 6.6 Dynamic tool & context noise telemetry (deduplicated by tool_use_id)
    dup_tot = sum(noise["dup_read_reasons"].values())
    dup_detail = " / ".join(f"{k}:{v}" for k, v in sorted(noise["dup_read_reasons"].items(), key=lambda x: -x[1])) or "无"
    top_huge = ", ".join(f"`{fn}`×{c}" for fn, c in noise["huge_read_top"]) or "(none)"
    top_bash = ", ".join(f"`{h}`×{c}" for h, c in noise["serial_bash_heads"]) or "(none)"
    lines.extend([
        "",
        "### 6.6 动态上下文与工具噪音打点（按 `tool_use_id` 去重，当日行级过滤）",
        f"- 巨型 `Read ≥30KB`：**{noise['huge_read_cnt']} 次**（合计 **{noise['huge_read_bytes']/1024/1024:.2f} MB**，其中无 `offset/limit` 整读 `{noise['huge_read_unsliced']}` 次）；Top 5：{top_huge}",
        f"- 同会话重复 `Read`：**{dup_tot} 次**（{dup_detail}）",
        f"- 碎步串行单发 `Bash`（连续 `≥4` 轮）：**{noise['serial_bash_streaks']} 组**；高频命令头：{top_bash}",
    ])

    # 6.7 Cross-model mixed-session / slot-leak telemetry
    mixed = cw_split.get("mixed_sessions", []) if cw_split else []
    leaked_gpt = cw_split.get("leaked_gpt_calls", 0) if cw_split else 0
    latest_leak = cw_split.get("latest_leak_ts", "") if cw_split else ""
    top_mixed = "；".join(
        f"`{sid}`({','.join(f'{k}:{v}' for k, v in fams.items())})"
        for sid, _, _, fams in mixed[:6]
    ) or "无"
    lines.extend([
        "",
        "### 6.7 跨模型混跑 / 槽位偷跑监测（当日）",
        f"- 同 Session 多模型混跑：**{len(mixed)} 个会话** · 非 GPT 主会话偷跑 GPT：**{leaked_gpt} calls**（末次偷跑：`{latest_leak or '无'}`）",
        f"- Top 混跑会话：{top_mixed}",
    ])

    # 6.8 Day-over-day KPI comparison vs previous day's daily-facts-YYYY-MM-DD.md
    lines.extend(["", f"### 6.8 关键 KPI 环比对比（vs 前一日 `{prev_date or 'N/A'}`）"])
    if prev_kpi:
        rb_m_curr = cw_split["rebuild"] / 1e6
        rows_mom = [
            ("总费用 (USD)", cost_total_usd, prev_kpi.get("total_usd"), lambda v: f"${v:.2f}", "", False),
            (TEAM_POOL_LABEL, team_pool_pct, prev_kpi.get("team_pool_pct"), lambda v: f"{v:.1f}%", "", True),
            ("整体缓存命中率", hit_pct_val, prev_kpi.get("hit_pct"), lambda v: f"{v:.2f}%", "", True),
            ("`cache_write` 中途重建 (M tok)", rb_m_curr, prev_kpi.get("cw_rebuild_m"), lambda v: f"{v:.2f}M", "", False),
            ("`cache_write` 重建次数", cw_split["rebuild_cnt"], prev_kpi.get("cw_rebuild_cnt"), lambda v: f"{int(v)}", "次", False),
            ("巨型 `Read ≥30KB`", noise["huge_read_cnt"], prev_kpi.get("huge_read_cnt"), lambda v: f"{int(v)}", "次", False),
            ("同会话重复 `Read`", dup_tot, prev_kpi.get("dup_read_cnt"), lambda v: f"{int(v)}", "次", False),
        ]
        if prev_kpi.get("done_cnt") is not None:
            rows_mom.append(("全队当日 Done Item", north_star["tot_done"], prev_kpi.get("done_cnt"), lambda v: f"{int(v)}", "项", False))
        lines.extend([
            f"- 参照基线：`{prev_kpi['path']}`",
            f"| KPI 指标 | 前一日 ({prev_date}) | 当日 ({args.date}) | 环比变化 |",
            "|---|---:|---:|---:|",
        ])
        for lbl, curr_v, prev_v, fval, unit, is_pp in rows_mom:
            p_str, d_str = _fmt_delta(curr_v, prev_v, fval, unit=unit, pp=is_pp)
            lines.append(f"| {lbl} | {p_str} | {fval(curr_v)}{unit if unit and not fval(curr_v).endswith(unit) else ''} | {d_str} |")
    else:
        lines.append(f"- 未找到前一日 `daily-facts-{prev_date}.md`，跳过环比对比。")

    # Section 7: Process Failures, Anomalies & Owner Correction Signals
    lines.extend(["", "## 7. 流程故障、异常与 Owner 纠偏信号自动采集"])

    # 7.1 Stalled loops live check + today's trajectory alerts
    sl = anomalies["stalled_live"]
    lines.append("### 7.1 空转死锁实时巡检与当日告警触发统计")
    if sl.get("ok"):
        lines.append(
            f"- 实时只读扫描（`detect_stalled_loops.py`）：`scannedWaitingItems={sl.get('scannedWaitingItems', 0)}` · "
            f"**`findingCount={sl.get('findingCount', 0)}`** · errors={len(sl.get('errors') or [])}"
        )
        for fd in (sl.get("findings") or [])[:10]:
            lines.append(
                f"  - 实时命中：`{fd.get('bot')}` Item #{fd.get('itemNumber') or fd.get('item')} "
                f"[{fd.get('reason') or fd.get('kind')}] {str(fd.get('title') or '')[:70]}"
            )
    else:
        lines.append(f"- 实时只读扫描失败：{sl.get('error', 'unknown')}")

    alerts = noise["stalled_alerts"]
    lines.append(f"- 当日 3 Bot 轨迹中「空转死锁告警」触发：**{len(alerts)} 次**")
    for al in alerts:
        imp_str = "、".join(al["implicated_bots"]) if al["implicated_bots"] else "未注明涉事Bot"
        lines.append(
            f"  - `{al['time']}` 接收方 `{al['bot_receiver']}`（会话 `{al['sid']}`）· 涉事 Bot：`{imp_str}` · 主题：{al['subject']}"
        )

    # 7.2 Relay 3-hop health
    lines.append("")
    lines.append("### 7.2 三跳中继链路健康快照（`~/.orca-relay/health.json`）")
    rl = anomalies["relay"]
    if not rl.get("exists"):
        lines.append("- 未检测到 `~/.orca-relay/health.json`")
    elif rl.get("error"):
        lines.append(f"- 读取失败：{rl['error']}")
    else:
        rd = rl["data"]
        age_s = rl.get("age_s", -1)
        stale_flag = " ⚠️(心跳陈旧>300s)" if age_s > 300 else " (健康)"
        tun = rd.get("tunnel") or {}
        br = rd.get("bridge") or {}
        lines.append(
            f"- 快照更新：`{rd.get('updated_at', '?')}`（距今 `{age_s}s`{stale_flag}）· peer=`{rd.get('peer', '?')}` · hub=`{rd.get('hub_url', '?')}`"
        )
        lines.append(
            f"- Hop 1 Tunnel：state=`{tun.get('state', '?')}`, alive=`{tun.get('alive')}`, port=`{tun.get('local_port')}`, pid=`{tun.get('pid')}`"
        )
        lines.append(
            f"- Hop 2 Bridge：phase=`{br.get('phase', '?')}`, pid=`{br.get('pid')}`, heartbeat=`{br.get('heartbeat_at', '?')}`"
        )
        for ch_name, ch in (rd.get("channels") or {}).items():
            l2h = ch.get("local_to_hub") or {}
            h2p = ch.get("hub_to_peer") or {}
            ls = ch.get("local_session") or {}
            lines.append(
                f"- Hop 3 Channel `{ch_name}`：local→hub=`{l2h.get('status', '?')}`(reachable={l2h.get('hub_reachable')}, "
                f"outbox={l2h.get('pending_outbox_count', 0)}, fail={l2h.get('consecutive_failures', 0)}, err={l2h.get('last_error')}) · "
                f"hub→peer `{h2p.get('peer_name', '?')}`=`{h2p.get('status', '?')}`(cursor={h2p.get('peer_reported_cursor')}, "
                f"unacked={h2p.get('unacked_count', 0)}) · local_seq={ls.get('last_applied_seq')}"
            )

    # 7.3 Today's review / retrospective docs (full path, no truncation)
    lines.append("")
    lines.append("### 7.3 当日新增/更新复盘与 Review 文档清单（供 Stage 2 全文通读，禁止截断）")
    if anomalies["review_docs"]:
        for rd in anomalies["review_docs"]:
            lines.append(
                f"- [{rd['bot']}] `{rd['path']}`（{rd['size_b']:,} B / {rd['lines']} 行，更新于 `{rd['mtime']}`）"
            )
    else:
        lines.append("- 当日未检出新增/更新的 `memory/archive/*review*` 或复盘文档。")

    # 7.4 Owner correction / accountability signals
    lines.append("")
    lines.append("### 7.4 当日 Owner 纠偏/追责信号扫描（3 Bot 真实 Owner 发言，非 agent-mail / 非 tool_result）")
    oc_list = noise["owner_corrections"]
    if oc_list:
        lines.append(f"- 共命中 **{len(oc_list)} 条**（格式：`[Bot | 会话前8位 | 时间 | 原话前80字]`）：")
        for oc in oc_list:
            lines.append(f"  - [{oc['bot']} | `{oc['sid']}` | {oc['time']} | {oc['text']}]")
    else:
        lines.append("- 当日 3 Bot 对话中未命中 Owner 纠偏/追责关键词。")

    # 7.5 Silent fault signals (detectable without Owner intervention)
    # Build abnormal spike sessions: cost > $6 or compacts >= 5
    csv_sessions = csv_data.get("sessions") or {}
    compact_by_sid = noise.get("compact_cnt_by_sid") or {}
    all_sids = set(csv_sessions.keys()) | set(compact_by_sid.keys())
    spike_sessions = []
    spike_by_bot = defaultdict(list)
    for sid in all_sids:
        if sid == "(no-session)":
            continue
        scost = csv_sessions.get(sid, {}).get("cost", 0.0)
        scomp = compact_by_sid.get(sid, 0)
        if scost > SPIKE_COST_USD or scomp >= SPIKE_COMPACT_CNT:
            role = noise["sid_role_map"].get(sid) or f"{csv_sessions.get(sid, {}).get('agent') or 'other'}/ephemeral"
            rec = {"role": role, "sid": sid[:8], "cost": scost, "compacts": scomp}
            spike_sessions.append(rec)
            if role.startswith("Bot:"):
                b_lbl = role.split(":", 1)[1].split("/", 1)[0]
                if b_lbl in BOTS:
                    spike_by_bot[b_lbl].append(rec)
    spike_sessions.sort(key=lambda x: (-x["cost"], -x["compacts"]))

    lines.extend([
        "",
        "### 7.5 Owner 未发现的「静默故障信号」（无需 Owner 介入即可客观暴露）",
        "#### 7.5.1 结果侧静默异常（当日 `cancel` / Done 重开 / 多次返工）",
    ])
    if north_star["canceled_items"]:
        lines.append(f"- 当日被 `cancel`（疑似派错撤回/作废）：**{len(north_star['canceled_items'])} 项**")
        for ci in north_star["canceled_items"][:10]:
            cn = f"（说明：{ci['closeNote']}）" if ci["closeNote"] else ""
            lines.append(f"  - `{ci['bot']}` #{ci['number']}：{ci['title']}{cn}")
    else:
        lines.append("- 当日被 `cancel`：0 项")

    if north_star["reopened_items"]:
        lines.append(f"- 当日从 Done 重开：**{len(north_star['reopened_items'])} 项**")
        for ri in north_star["reopened_items"][:10]:
            lines.append(f"  - `{ri['bot']}` #{ri['number']}（`{ri['transition']}`）：{ri['title']}")
    else:
        lines.append("- 当日从 Done 重开：0 项")

    multi_ev = north_star["multi_event_rework"]
    multi_mr = north_star["multi_rework_mrs"]
    multi_ti = north_star["multi_rework_titles"]
    if multi_ev or multi_mr or multi_ti:
        lines.append(
            f"- 多次返工 / `NEEDS_FIX` 聚集：单 Item ≥2 次返工事件 **{len(multi_ev)} 项** · "
            f"同 MR ≥2 个返工 Item **{len(multi_mr)} 个** · 同标题前缀 ≥2 个返工 Item **{len(multi_ti)} 组**"
        )
        for rec in multi_ev[:8]:
            lines.append(
                f"  - 多次事件：`{rec['bot']}` #{rec['number']}（{rec['event_hits']}次命中：{'/'.join(rec['keywords'])}）{rec['title']}"
            )
        for mr, lst in sorted(multi_mr.items())[:8]:
            refs = "、".join(f"{b}#{n}" for b, n, _ in lst)
            lines.append(f"  - 同 MR `{mr}` 多次返工：{refs}")
        for tp, lst in list(multi_ti.items())[:6]:
            refs = "、".join(f"{b}#{n}" for b, n, _ in lst)
            lines.append(f"  - 同标题多次返工（`{tp}…`）：{refs}")
    else:
        lines.append("- 多次返工 / `NEEDS_FIX` 聚集：0 项")

    lines.append("")
    lines.append("#### 7.5.2 运行侧静默异常（Automation 失败/超时 & 单会话尖峰 `>$6` 或压缩 `≥5次`）")
    afails = anomalies["auto_failures"]
    lines.append(
        f"- `orca automations` 当日运行总计：{anomalies['auto_runs_tot']} 次（`skipped_precheck` 拦截跳过 {anomalies['auto_skipped_precheck']} 次）· **`failed`/`timeout`/`error`：{len(afails)} 次**"
    )
    for af in afails[:12]:
        err_s = f" · err={af['error']}" if af["error"] else ""
        lines.append(f"  - `{af['time']}` [{af['bot']} | `{af['auto_id']}` | `{af['status']}`] {af['title']}{err_s}")

    if spike_sessions:
        lines.append(
            f"- 异常尖峰会话（单会话 `>${SPIKE_COST_USD:.0f}` 或自动压缩 `≥{SPIKE_COMPACT_CNT}` 次）：**{len(spike_sessions)} 个**（格式：`[Bot/Dir | 会话前8位 | USD | 压缩次数]`）"
        )
        for sp in spike_sessions[:15]:
            lines.append(f"  - [{sp['role']} | `{sp['sid']}` | ${sp['cost']:.2f} | 压缩 {sp['compacts']} 次]")
    else:
        lines.append(f"- 异常尖峰会话（`>${SPIKE_COST_USD:.0f}` 或压缩 `≥{SPIKE_COMPACT_CNT}` 次）：0 个")

    lines.append("")
    lines.append("#### 7.5.3 外部客观打回信号（当日 Item 评论/状态备注/结项说明含 `需修改`/`P0`/`Changes Requested`）")
    ext_rej = north_star["external_rejects"]
    if ext_rej:
        lines.append(f"- 共命中 **{len(ext_rej)} 项**（已剔除「无P0/0 P0」等否定表述）：")
        for er in ext_rej[:15]:
            kws = "/".join(er["keywords"])
            srcs = "/".join(er["sources"])
            lines.append(f"  - `{er['bot']}` #{er['number']} [`{kws}` · {srcs}] {er['title']}")
    else:
        lines.append("- 当日未检出外部评审打回信号。")

    # Section 8: Yesterday's ledger
    if os.path.exists(LEDGER_PATH):
        with open(LEDGER_PATH, "r", encoding="utf-8", errors="replace") as f:
            ledger = f.read().strip()
        lines.extend(["", "## 8. 昨日改进台账 (`memory/daily-review-ledger.md`)", ledger])

    # Section 9: Per-Bot Objective Anomaly Roll-Call Cards (at the very end for Stage 1 direct paste)
    lines.extend([
        "",
        "## 9. 按 Bot 客观异常点名卡（供 Stage 1 征集直接贴卡点名追问）",
        "- 说明：以下卡片完全由机器客观抓取，禁止 0 查询复读或报喜不报忧；Stage 1 征集各 Bot 自省时请直接贴入对应卡片逐项追问。",
    ])
    for b in BOTS:
        pb = north_star["per_bot"][b]
        rw_items = pb["rework_candidates"]
        if rw_items:
            rw_str = "；".join(
                f"#{c['number']}({'/'.join(c['keywords'])})" for c in rw_items[:10]
            )
            if len(rw_items) > 10:
                rw_str += f" 等共{len(rw_items)}项"
        else:
            rw_str = "0（无命中）"

        imp_alerts = [a for a in alerts if b in a["implicated_bots"]]
        recv_alerts = [a for a in alerts if a["bot_receiver"] == b]
        if imp_alerts or recv_alerts:
            al_parts = []
            if imp_alerts:
                al_parts.append(f"作为涉事Bot被触发 **{len(imp_alerts)} 次**（" + "、".join(a["time"] for a in imp_alerts) + "）")
            if recv_alerts:
                al_parts.append(f"作为接收方处理 **{len(recv_alerts)} 次**（" + "、".join(a["time"] for a in recv_alerts) + "）")
            al_str = "；".join(al_parts)
        else:
            al_str = "0 次"

        b_oc = [oc for oc in oc_list if oc["bot"] == b]
        if b_oc:
            oc_str = f"**{len(b_oc)} 条**：" + "；".join(
                f"[`{oc['sid']}` | {oc['time']} | {oc['text']}]" for oc in b_oc[:6]
            )
        else:
            oc_str = "0 条"

        b_red = noise["redline_sessions_by_bot"].get(b) or []
        if b_red:
            red_str = f"**{len(b_red)} 个**：" + "；".join(
                f"`{sid}`({mb:.2f}MB, 压缩{cc}次)" for sid, mb, cc in b_red[:6]
            )
        else:
            red_str = "0 个"

        # Silent fault digest per bot
        sf_parts = []
        if pb["canceled_items"]:
            sf_parts.append("取消:" + ",".join(f"#{x['number']}" for x in pb["canceled_items"][:5]))
        if pb["reopened_items"]:
            sf_parts.append("Done重开:" + ",".join(f"#{x['number']}" for x in pb["reopened_items"][:5]))
        if pb["external_rejects"]:
            sf_parts.append("外部打回:" + ",".join(f"#{x['number']}" for x in pb["external_rejects"][:5]))
        b_sp = spike_by_bot.get(b) or []
        if b_sp:
            sf_parts.append(
                "尖峰会话:" + ",".join(f"`{s['sid']}`(${s['cost']:.2f}/压{s['compacts']}次)" for s in b_sp[:4])
            )
        b_af = [af for af in afails if af["bot"] == b]
        if b_af:
            sf_parts.append(f"Automation失败:{len(b_af)}次")
        sf_str = "；".join(sf_parts) if sf_parts else "0（无异常）"

        lines.extend([
            "",
            f"### 点名卡：{b}（{args.date}）",
            f"- 当日 Done 数：**{pb['done']} 项**（当日新建 {pb['created']} 项 · 当日取消 {pb['canceled']} 项 · 当前在途 {pb['active']} 项）",
            f"- 返工/重开 Item 编号：{rw_str}",
            f"- 触发空转告警次数：{al_str}",
            f"- 命中 Owner 纠偏记录：{oc_str}",
            f"- 超 5MB 会话：{red_str}",
            f"- 静默故障信号：{sf_str}",
        ])

    report = "\n".join(lines) + "\n"
    if args.out:
        out_dir = os.path.dirname(args.out)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(report)
        # Auto-prune archived daily-facts-*.md older than ARCHIVE_RETENTION_DAYS
        if os.path.basename(out_dir) == "archive":
            cutoff_arch = time.time() - ARCHIVE_RETENTION_DAYS * 86400
            for old_f in Path(out_dir).glob("daily-facts-*.md"):
                try:
                    if old_f.stat().st_mtime < cutoff_arch:
                        old_f.unlink()
                except Exception:
                    pass
        print(f"WROTE {args.out} ({len(report)} chars, {total['calls']} calls)")
    else:
        sys.stdout.write(report)


if __name__ == "__main__":
    main()
