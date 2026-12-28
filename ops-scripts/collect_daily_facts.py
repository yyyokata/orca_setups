#!/usr/bin/env python3
"""Zero-token collector for Daily Token Efficiency & Team Division Review (Stage 1)."""
import argparse
import csv
import datetime as dt
import gzip
import io
import json
import math
import os
import re
import shlex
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
USAGE_PATH = os.path.expanduser(str(_CFG.get("usage_path") or os.environ.get("MAGPIE_USAGE_PATH", "~/.config/magpie/usage.jsonl")))
USAGE_ARCHIVE_DIR = Path(str(_CFG.get("usage_archive_dir") or os.environ.get("MAGPIE_USAGE_ARCHIVE_DIR", os.path.join(os.path.dirname(os.path.expanduser(USAGE_PATH)), "usage-archive"))))
ORCA = os.environ.get("ORCA_CLI_COMMAND", "orca")
STALLED_SCRIPT = str(_CFG.get("stalled_script") or os.environ.get("STALL_DETECTOR_SCRIPT", os.path.join(ORCA_ROOT, "bots", "patrol", "scripts", "detect_stalled_loops.py")))
RELAY_HEALTH_PATH = Path(str(_CFG.get("relay_health_path") or os.environ.get("RELAY_HEALTH_PATH", os.path.expanduser("~/.orca-relay/health.json"))))
ARCHIVE_DIR = Path(str(_CFG.get("archive_dir") or os.environ.get("ORCA_ARCHIVE_DIR", os.path.join(ORCA_ROOT, "bots", "utility", "memory", "archive"))))
ORCHESTRATION_DB = str(_CFG.get("orchestration_db") or os.environ.get("ORCA_ORCHESTRATION_DB", os.path.join(ORCA_ROOT, "orchestration.db")))
AGENT_SESSION_DB = str(_CFG.get("agent_session_db") or os.environ.get("ORCA_AGENT_SESSION_DB", os.path.join(ORCA_ROOT, "agent-session-domain.db")))
BOT_ITEMS_DB = str(
    _CFG.get("bot_items_db")
    or os.environ.get(
        "ORCA_BOT_ITEMS_DB", os.path.join(ORCA_ROOT, "bot-items.sqlite")
    )
)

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

STAGE_ORDER = ("design", "code", "review", "rework", "closeout", "other")
STAGE_LABELS = {
    "design": "设计", "code": "编码", "review": "审核", "rework": "返工",
    "closeout": "交付/收尾", "other": "压测/运维/其他",
}
STAGE_TOP_ITEMS = 25
STAGE_LONG_FAILED_NO_EXEC_SEC = 3600.0
MAGPIE_CSV_TIMEOUT_SEC = 90
MAGPIE_CSV_MAX_ATTEMPTS = 2
# Per-million-token USD rates (input, output, cache_read, cache_write).
# Optional exact ("provider", "model") overrides can be supplied via local-profile
# collect.magpie_fallback_rates (mapping "provider/model" -> [in, out, cr, cw]).
MAGPIE_FALLBACK_RATES = {
    tuple(k.split("/", 1)): tuple(float(x) for x in v)
    for k, v in (_CFG.get("magpie_fallback_rates") or {}).items()
    if isinstance(k, str) and "/" in k and isinstance(v, (list, tuple)) and len(v) == 4
}
MAGPIE_FALLBACK_MODEL_RATES = (
    ("deepseek", (0.15, 0.60, 0.003, 0.0)),
    ("gemini", (3.0, 15.0, 0.15, 0.0)),
    ("gpt-6.1-sol", (2.0, 10.0, 0.1, 2.5)),
    ("gpt-6-1-sol", (2.0, 10.0, 0.1, 2.5)),
)
SSOT_CO_READ_TOP_N = 10
SSOT_ERROR_TOP_N = 10
SSOT_MIN_SESSIONS = 2
CLEANUP_STATE_PATH = Path(str(_CFG.get("cleanup_state_path") or os.path.join(ORCA_ROOT, "state", "cron-cleanup-state.json")))
_SSOT_READ_EXTS = {
    ".py", ".sh", ".bash", ".md", ".txt", ".json", ".jsonl", ".yaml", ".yml",
    ".toml", ".ini", ".cfg", ".conf", ".cpp", ".cc", ".cxx", ".h", ".hpp",
    ".cu", ".cuh", ".c", ".go", ".rs", ".java", ".ts", ".tsx", ".js", ".jsx",
    ".sql", ".proto", ".cmake", ".xml", ".html", ".css", ".rst", ".csv", ".tsv",
    ".lock", ".patch", ".diff",
}
_SSOT_READ_BASENAMES = {
    "AGENTS.md", "Makefile", "Dockerfile", "CMakeLists.txt", ".gitignore",
    "SOUL.md", "MEMORY.md", "SKILL.md", "INDEX.md", "README.md",
}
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
    r"(?:原(?:独立)?|续)\s*(?<![A-Za-z0-9])A1(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])A0(?![A-Za-z0-9])\s*(?:客观|补证|取证|证据|事实|刷新|分级|采集|包装|前序|底稿|成本归因|prep_review_pack)|"
    r"(?<![A-Za-z0-9])A0\s*/\s*A1(?![A-Za-z0-9]))"
    r"|(?P<coding>(?:独立\s*)?Coding\s+Worker(?:\s+Task)?|独立\s*(?:A2\s*)?编码|续原编码|继续原编码|"
    r"(?:独立|隔离)\s*(?<![A-Za-z0-9])A2(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])A2(?![A-Za-z0-9])\s*(?:编码|实现|写席|Worker)|"
    r"原[^\n，。；,;]{0,8}(?<![A-Za-z0-9])A2(?![A-Za-z0-9])[^\n，。；,;]{0,20}(?:续接|续修|工作树[^\n，。；,;]{0,12}继续))"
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
    r"(?P<rework>返工|整改|返修|修复(?!版)|续修|补修|修补|修正|回炉|重做|重判|二次整改|"
    r"终局收口|精准收口|治本收口|仅修|冲突对齐|最小(?:修正|整改|必修)|热修|改码|重推|重打|重放|重交付|"
    r"(?<![A-Za-z0-9])rebase(?![A-Za-z0-9])|fix\s*review|NEEDS_FIX|(?<![A-Za-z])amend(?![A-Za-z]))", re.I,
)
_STAGE_CLOSEOUT_RE = re.compile(
    r"(已放行|(?<!不)放行|提交推送|(?<!不)推送(?!前)|(?<!不)发布|部署|"
    r"串栈核验|"
    r"(?:CI|Unit|Coverage)\s*(?:恢复)?\s*(?:回读|实读|终态)|终态回读|精确回读|"
    r"ready\s*(?:送审|交付|收尾)|送审)", re.I,
)
_STAGE_DESIGN_RE = re.compile(
    r"(?P<primary>只读\s*(?:架构|方案)?设计|客观(?:事实|证据)(?:包|前序)|事实包|事实采集|事实打包|"
    r"补(?:真实)?\s*(?<![A-Za-z0-9])A0(?![A-Za-z0-9])\s*(?:客观)?证据|独立事实)|"
    r"(?P<fallback>设计|方案|规划|架构|调研|research|spec|plan|收集打包|切片打包|打包|探路|选型|"
    r"客观卡|静态卡|底稿|导航|切片|证据包|溯源|盘点|摸清|事实刷新|证据刷新|草稿)", re.I,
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


def iter_usage_lines(max_archive_days=14, errors=None):
    """Yield lines from rotated usage-archive/*.jsonl.gz plus live usage.jsonl."""
    cutoff = time.time() - max_archive_days * 86400
    readable_sources = 0
    if USAGE_ARCHIVE_DIR.exists():
        for gz in sorted(USAGE_ARCHIVE_DIR.glob("usage-*.jsonl.gz")):
            try:
                if gz.stat().st_mtime < cutoff:
                    continue
                readable_sources += 1
                with gzip.open(gz, "rt", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        yield line
            except Exception as exc:
                if errors is not None:
                    errors.append(f"{gz.name}: {exc}")
                continue
    if os.path.exists(USAGE_PATH):
        try:
            readable_sources += 1
            with open(USAGE_PATH, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    yield line
        except Exception as exc:
            if errors is not None:
                errors.append(f"{USAGE_PATH}: {exc}")
    if errors is not None and readable_sources == 0:
        errors.append(f"no readable usage source (archive_dir={USAGE_ARCHIVE_DIR}, usage_path={USAGE_PATH})")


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
            r"^(?:\[[^\]]+\]\s*\n)?(?:(?:Added|Removed|Changed):\s*\n)?<<<\n.*?\n>>>\s*",
            s,
            flags=re.S,
        )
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
            r"^(?:\[Since your last message:.*?\]\s*(?=\n\n|$)|\[(?:Orca:|Your (?:MEMORY\.md|memory/))[^\]]*\]\s*)",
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
        "[Request interrupted by user",
    )
    if s.startswith(reject_prefixes):
        return ""
    if "[Agent mail." in s or "──── From: ORCA" in s:
        return ""
    return s


def _new_magpie_result(cmd=""):
    return {
        "ok": False,
        "source": "unavailable",
        "cmd": cmd,
        "err": "",
        "csv_ok": False,
        "fallback_used": False,
        "fallback_ok": False,
        "cost_estimated": False,
        "cost_unavailable": False,
        "attempts": 0,
        "zero_cost_with_tokens": False,
        "usage_read_errors": [],
        "unpriced_calls": 0,
        "unpriced_tokens": 0,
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


def _magpie_fallback_rate(provider, model, served):
    prov = (provider or "").strip()
    mod = (model or "").strip()
    rate = MAGPIE_FALLBACK_RATES.get((prov, mod))
    if rate is not None:
        return rate
    hay = f"{mod} {served or ''}".lower()
    for token, candidate in MAGPIE_FALLBACK_MODEL_RATES:
        if token in hay:
            return candidate
    return None


def _accumulate_magpie_usage(
    res, *, prov, mod, served, eff, agent, acct, sid,
    cost, v_in, v_out, v_cr, v_cw, v_reas, ttft_ms,
):
    io_tok = v_in + v_out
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


def _parse_magpie_csv_output(date_str, out):
    day_start_s, day_end_s, _, _ = sh_day_bounds(date_str)
    res = _new_magpie_result()
    res["ok"] = True
    res["csv_ok"] = True
    res["source"] = "magpie_csv"
    reader = csv.DictReader(io.StringIO(out))
    if not reader.fieldnames or "time" not in reader.fieldnames or "cost_usd" not in reader.fieldnames:
        raise ValueError("CSV missing required header time/cost_usd")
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
        _accumulate_magpie_usage(
            res, prov=prov, mod=mod, served=served, eff=eff, agent=agent,
            acct=acct, sid=sid, cost=cost, v_in=v_in, v_out=v_out,
            v_cr=v_cr, v_cw=v_cw, v_reas=v_reas, ttft_ms=ttft_ms,
        )
    if res["calls"] and res["total_cost"] <= 0 and (res["in"] + res["out"] + res["cr"] + res["cw"]) > 0:
        res["zero_cost_with_tokens"] = True
    return res


def _load_usage_fallback(date_str):
    day_start_s, day_end_s, _, _ = sh_day_bounds(date_str)
    res = _new_magpie_result()
    res["fallback_used"] = True
    res["source"] = "usage_fallback"
    res["cost_estimated"] = True
    read_errors = []
    parsed_lines = 0
    date_lines = 0
    for line in iter_usage_lines(max_archive_days=30, errors=read_errors):
        line = line.strip()
        if not line:
            continue
        parsed_lines += 1
        try:
            d = json.loads(line)
        except Exception:
            continue
        ts = d.get("t") or ""
        if not _ts_in_sh_date(ts, date_str, day_start_s, day_end_s):
            continue
        date_lines += 1
        prov = (d.get("provider") or "").strip()
        mod = (d.get("model") or d.get("served") or "unknown").strip()
        served = (d.get("served") or d.get("model") or "unknown").strip()
        eff = (d.get("effort") or d.get("asked_effort") or "none").strip() or "none"
        agent = (d.get("agent") or "other").strip()
        acct = (d.get("providerAccount") or d.get("provider_account") or prov or "unknown").strip()
        sid = (d.get("session") or d.get("native_session") or "").strip() or "(no-session)"
        v_in = int(d.get("in") or 0)
        v_out = int(d.get("out") or 0)
        v_cw = int(d.get("cache_write") or 0)
        v_cr = int(d.get("cache_read") or 0)
        raw_reas = d.get("reasoning")
        if raw_reas is None or isinstance(raw_reas, bool):
            rh = d.get("reasoning_hidden")
            raw_reas = rh if (isinstance(rh, int) and not isinstance(rh, bool)) else 0
        v_reas = int(raw_reas or 0)
        try:
            ttft_ms = float(d.get("ttft_ms") or 0)
        except (TypeError, ValueError):
            ttft_ms = 0.0
        rate = _magpie_fallback_rate(prov, mod, served)
        if rate is not None:
            cost = (v_in * rate[0] + v_out * rate[1] + v_cr * rate[2] + v_cw * rate[3]) / 1e6
        else:
            cost = 0.0
            tok_total = v_in + v_out + v_cr + v_cw
            if tok_total > 0:
                res["unpriced_calls"] += 1
                res["unpriced_tokens"] += tok_total

        _accumulate_magpie_usage(
            res, prov=prov, mod=mod, served=served, eff=eff, agent=agent,
            acct=acct, sid=sid, cost=cost, v_in=v_in, v_out=v_out,
            v_cr=v_cr, v_cw=v_cw, v_reas=v_reas, ttft_ms=ttft_ms,
        )

    res["usage_read_errors"] = read_errors
    res["fallback_ok"] = date_lines > 0
    res["ok"] = date_lines > 0
    if not read_errors and date_lines == 0:
        res["usage_read_errors"] = [f"usage sources readable ({parsed_lines} lines) but 0 rows for {date_str}"]
    if date_lines > 0 and res["unpriced_tokens"] > 0 and res["total_cost"] <= 0:
        res["cost_unavailable"] = True
    return res


def load_magpie_csv(date_str):
    """Fetch `magpie usage --csv` with 90s timeout + one retry, then local usage fallback."""
    today_str = dt.datetime.now(SH_TZ).strftime("%Y-%m-%d")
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

    cmd_str = " ".join(cmd)
    failures = []
    for attempt in range(1, MAGPIE_CSV_MAX_ATTEMPTS + 1):
        rc, out, err = run_cmd(cmd, timeout=MAGPIE_CSV_TIMEOUT_SEC)
        if rc != 0 or not out:
            failures.append(
                f"attempt {attempt}/{MAGPIE_CSV_MAX_ATTEMPTS}: rc={rc} err={(err or 'empty output')[:240]}"
            )
            continue
        try:
            res = _parse_magpie_csv_output(date_str, out)
        except Exception as exc:
            failures.append(
                f"attempt {attempt}/{MAGPIE_CSV_MAX_ATTEMPTS}: parse error {type(exc).__name__}: {exc}"
            )
            continue
        if res["calls"] == 0:
            failures.append(f"attempt {attempt}/{MAGPIE_CSV_MAX_ATTEMPTS}: 0 rows for {date_str}")
            continue
        res["attempts"] = attempt
        res["cmd"] = cmd_str
        res["err"] = ""
        return res

    csv_error = "; ".join(failures) if failures else "unknown CSV failure"
    fb = _load_usage_fallback(date_str)
    fb["attempts"] = MAGPIE_CSV_MAX_ATTEMPTS
    fb["cmd"] = cmd_str
    fb["csv_ok"] = False
    fb["csv_error"] = csv_error
    fb["err"] = csv_error
    if fb["ok"] and not fb.get("cost_unavailable"):
        fb["fallback_used"] = True
        fb["source"] = "usage_fallback"
        return fb
    fb["ok"] = False
    fb["fallback_used"] = True
    fb["source"] = "unavailable"
    fb["cost_unavailable"] = True
    fb["total_cost"] = 0.0
    fb["fallback_error"] = "; ".join(fb.get("usage_read_errors") or []) or (
        f"unpriced tokens={fb.get('unpriced_tokens', 0)}" if fb.get("unpriced_tokens") else "no target-date usage rows"
    )
    return fb


def format_cost_warning(csv_data):
    """Return prominent top-of-report warning lines when CSV failed or cost is unavailable."""
    src = csv_data.get("source") or "unavailable"
    if src == "magpie_csv":
        if csv_data.get("zero_cost_with_tokens"):
            return [
                "> **🔴 警告（成本疑似异常）：Magpie CSV 成功返回但总成本为 0 且存在 token 用量，请人工核查。**"
            ]
        return []
    if src == "usage_fallback":
        lines = [
            f"> **🔴 警告（成本采集降级）：Magpie CSV 采集失败（共尝试 {csv_data.get('attempts', MAGPIE_CSV_MAX_ATTEMPTS)} 次，单次超时 {MAGPIE_CSV_TIMEOUT_SEC}s，含重试）— {csv_data.get('csv_error') or 'unknown'}**",
            "> **已启用本地 `usage.jsonl` + `usage-archive/*.jsonl.gz` 降级估算：按请求 `provider`/`model` 的 input/output/cache_read/cache_write token 单价逐行估算，非 Magpie 官方 CSV 账单。**",
        ]
        if csv_data.get("unpriced_calls"):
            lines.append(
                f"> **注意：另有 {csv_data['unpriced_calls']} 次调用（{csv_data['unpriced_tokens']:,} tok）未匹配单价，未计入估算。**"
            )
        return lines
    return [
        f"> **🔴 警告（成本采集失败/不可用）：Magpie CSV 采集失败（共尝试 {csv_data.get('attempts', MAGPIE_CSV_MAX_ATTEMPTS)} 次，单次超时 {MAGPIE_CSV_TIMEOUT_SEC}s，含重试）— {csv_data.get('csv_error') or 'unknown'}**",
        f"> **本地 `usage.jsonl` / `usage-archive` 也不可用 — {csv_data.get('fallback_error') or 'no readable usage rows'}；成本标记为 N/A，不显示为零成本，费用 Top/环比/尖峰指标不可用。**",
    ]


def format_csv_day_summary(date_str, csv_data):
    """Render a Magpie-style natural-day summary from `magpie usage --csv` or local fallback."""
    if not csv_data.get("ok") or csv_data["calls"] == 0:
        return (
            f"成本采集失败/不可用：Magpie CSV 失败（{csv_data.get('csv_error') or csv_data.get('err') or 'none'}）；"
            f"本地 usage.jsonl/usage-archive 不可用（{csv_data.get('fallback_error') or 'none'}）。"
            "成本数值标记为 N/A，不显示零成本。"
        )
    tot_io = csv_data["in"] + csv_data["out"]
    tot_in_all = csv_data["in"] + csv_data["cw"] + csv_data["cr"]
    hit_pct = (csv_data["cr"] * 100.0 / tot_in_all) if tot_in_all > 0 else 0.0
    avg_ttft = (sum(csv_data["ttft"]) / len(csv_data["ttft"]) / 1000.0) if csv_data["ttft"] else 0.0
    src = csv_data.get("source") or "magpie_csv"
    if src == "usage_fallback":
        out_lines = [
            f"[降级估算·非 Magpie CSV] {_fmt_tok(tot_io)} tokens on {date_str} (Asia/Shanghai 00:00-24:00) · "
            f"{csv_data['calls']} calls · ≈${csv_data['total_cost']:.2f}",
            f"  CSV 失败原因：{csv_data.get('csv_error') or 'unknown'}",
        ]
    else:
        out_lines = [
            f"{_fmt_tok(tot_io)} tokens on {date_str} (Asia/Shanghai 00:00-24:00) · {csv_data['calls']} calls · ≈${csv_data['total_cost']:.2f}",
        ]
    out_lines.extend([
        (
            f"  in {_fmt_tok(csv_data['in'])}  out {_fmt_tok(csv_data['out'])}  "
            f"cache read {_fmt_tok(csv_data['cr'])}  cache write {_fmt_tok(csv_data['cw'])}  "
            f"reasoning {_fmt_tok(csv_data['reas'])}  cache hit {hit_pct:.2f}%  avg ttft {avg_ttft:.1f}s"
        ),
        "",
        "  agents",
    ])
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
    if "available" in csv_data:
        available = bool(csv_data.get("available"))
    elif "ok" in csv_data or "source" in csv_data:
        available = (
            bool(csv_data.get("ok"))
            and csv_data.get("source") != "unavailable"
            and not csv_data.get("cost_unavailable")
        )
    else:
        available = True
    return {
        "rows": rows, "allocated": allocated, "unallocated": total - allocated,
        "total": total, "available": available,
        "source": csv_data.get("source") or "unavailable",
    }


def render_item_mr_costs(data):
    lines = ["", "### 3.3 当日 Item / MR 单位成本归因（按 Item # / MR ! 归口）",
             "- 主归口不均分：首轮 Subject/标题优先，正文取首个编号；否则仅复用唯一非 Home Item 会话关联。每会话只计一次；状态据本地 Orca，未查远端 MR。"]
    if not data.get("available", True):
        lines.extend([
            "- **成本采集失败/不可用，无法按 Item/MR 归口金额（不显示零成本）；见顶部警告。**",
            "| Item / MR | 所属 Bot | 关联会话数 | Calls | 当日总成本 $ | 当前状态 |",
            "|---|---|---:|---:|---:|---|",
            "| (成本不可用) | - | 0 | 0 | N/A | Unknown |",
        ])
        return lines
    lines.extend([
        "| Item / MR | 所属 Bot | 关联会话数 | Calls | 当日总成本 $ | 当前状态 |",
        "|---|---|---:|---:|---:|---|",
    ])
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


def _merge_intervals(intervals, clamp_start=None, clamp_end=None):
    vals = []
    out = []
    for s, e in intervals or []:
        s = (
            max(float(s), float(clamp_start))
            if clamp_start is not None
            else float(s)
        )
        e = (
            min(float(e), float(clamp_end))
            if clamp_end is not None
            else float(e)
        )
        if e > s and math.isfinite(s) and math.isfinite(e):
            vals.append((s, e))
    for s, e in sorted(vals):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def _subtract_intervals(base, cut):
    cut = _merge_intervals(cut)
    out = []
    for s, e in _merge_intervals(base):
        cur = s
        for cs, ce in cut:
            if ce <= cur:
                continue
            if cs >= e:
                break
            if cs > cur:
                out.append((cur, min(cs, e)))
            cur = max(cur, ce)
        if cur < e:
            out.append((cur, e))
    return out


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


def _weighted_labeled_union(labeled, clamp_start=None, clamp_end=None):
    ivs = []
    for s, e, label in labeled or []:
        s = (
            max(float(s), float(clamp_start))
            if clamp_start is not None
            else float(s)
        )
        e = (
            min(float(e), float(clamp_end))
            if clamp_end is not None
            else float(e)
        )
        if e > s and math.isfinite(s) and math.isfinite(e):
            ivs.append((s, e, label))
    points = sorted({t for s, e, _ in ivs for t in (s, e)})
    out = defaultdict(float)
    for a, b in zip(points, points[1:]):
        hits = [label for s, e, label in ivs if s <= (a + b) / 2.0 < e]
        if hits:
            share = (b - a) / len(hits)
            for label, v in Counter(hits).items():
                out[label] += share * v
    return dict(out)


def _pct_safe(part, total):
    try:
        p, t = float(part), float(total)
    except (TypeError, ValueError):
        return 0.0
    if math.isfinite(p) and math.isfinite(t) and t > 0 and p > 0:
        return round(min(100.0, 100.0 * p / t), 1)
    return 0.0


def _conserved_pcts(parts, total):
    keys = list(parts)
    if not keys:
        return {}
    try:
        tot = float(total)
    except (TypeError, ValueError):
        tot = 0.0
    if not math.isfinite(tot) or tot <= 0:
        return {k: 0.0 for k in keys}
    out = {k: _pct_safe(parts.get(k, 0.0), tot) for k in keys[:-1]}
    out[keys[-1]] = round(
        max(0.0, min(100.0, 100.0 - sum(out.values()))), 1
    )
    return out


def _p90_seconds(values):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * 0.9))]


def _stage_spec_front(spec_head):
    """Read the first heading and adjacent short metadata, never body paragraphs."""
    lines = str(spec_head or "")[:4096].strip().splitlines()
    front, subject = [], ""
    meta_re = re.compile(
        r"^(?:\[(?:action|review|subject|stage|item|tier|m)\s*[:：]|action\s*[:：]|"
        r"(?:\*\*)?(?:任务)?标签(?:\*\*)?\s*[:：])", re.I
    )
    for line in lines:
        line = line.strip()
        if not line:
            continue
        is_heading = line.startswith("#") and len(line) <= 400
        is_meta = bool(meta_re.match(line)) and len(line) <= 400
        if is_heading or is_meta:
            front.append(line)
            continue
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
        if len(clause) > 400 or (stop and re.match(r"不|已|报告|引用", stop.group())):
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
        return "closeout"
    return _classify_coding_stage(title, is_follow_up)


def _is_trusted_stage_subject(subject):
    return bool(
        subject and (
            re.match(r"^\s*(?:你是|本次仅|仍仅|原|续|继续|同|新|独立|本席)", subject)
            or re.search(r"(?:独立(?:异构)?|定点)只读(?:诊断|根因核证)", subject)
        )
    )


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
    if _is_trusted_stage_subject(subject):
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
        return "closeout"
    if "weak" in review:
        return "review"
    if design:
        return "design"
    if _STAGE_LOW_CODING_RE.search(t):
        return _classify_coding_stage(t, is_follow_up)
    return "other"


def _stage_review_level(title, spec_head):
    front, subject = _stage_spec_front(spec_head)
    text = (title or "") + "\n" + front
    if _is_trusted_stage_subject(subject):
        text += "\n" + subject
    levels = {
        f"L{m}" for m in re.findall(
            r"(?:review\s*[:：]\s*|(?<![A-Za-z0-9])L)([1-3])(?![0-9])", text, re.I
        )
    }
    return next(iter(levels)) if len(levels) == 1 else "unlabeled"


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


def _table_columns(con, table):
    try:
        return {str(row[1]) for row in con.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _is_orca_system_wake_shell(row):
    title = (row.get("title") or "").strip()
    spec = (row.get("spec_head") or "").strip()
    return title.lower() == "new messages" or spec.startswith("You have new orchestration messages")


def _has_valid_execution_evidence(row):
    if (row.get("progress_note") or "").strip() or (row.get("progress_updated_at") or "").strip():
        return True
    if (row.get("result") or "").strip():
        return True
    if (row.get("brief_fetched_at") or "").strip():
        return True
    last_failure = (row.get("last_failure") or "").strip()
    if last_failure:
        try:
            parsed = json.loads(last_failure)
            if isinstance(parsed, dict) and (
                parsed.get("provenance") or parsed.get("outcome") or parsed.get("result")
            ):
                return True
        except Exception:
            pass
    return False


def _is_long_failed_no_execution(row, duration_sec):
    status = (row.get("status") or "").strip().lower()
    return (
        status == "failed"
        and duration_sec is not None
        and duration_sec >= STAGE_LONG_FAILED_NO_EXEC_SEC
        and not _has_valid_execution_evidence(row)
    )


def _load_stage_records_from_db(db_path, items_by_uid, ctx_to_uid):
    con = _open_orca_sqlite_ro(db_path)
    try:
        dcols = _table_columns(con, "dispatch_contexts")
        tcols = _table_columns(con, "tasks")
        optional_d = (
            "last_failure",
            "progress_note",
            "progress_updated_at",
            "brief_fetched_at",
            "creator_orca_session_id",
        )
        optional_t = ("result",)
        select_parts = [
            "d.id", "d.status", "d.dispatched_at", "d.completed_at", "d.created_at", "d.origin_ref",
            "d.follow_up_of_dispatch_id", "d.retry_of_dispatch_id",
            "COALESCE(NULLIF(t.display_name, ''), NULLIF(t.task_title, ''), '')",
            "substr(COALESCE(t.spec, ''), 1, 2048)",
        ]
        select_parts.extend(
            f"d.{col}" if col in dcols else "NULL" for col in optional_d
        )
        select_parts.extend(
            f"t.{col}" if col in tcols else "NULL" for col in optional_t
        )
        cur = con.execute(
            "SELECT " + ", ".join(select_parts) +
            " FROM dispatch_contexts d LEFT JOIN tasks t ON t.id = d.task_id"
        )
        fetched = cur.fetchall()
    finally:
        con.close()
    rows = []
    for row_vals in fetched:
        (
            did, status, started_raw, completed_raw, created_raw, origin_ref,
            follow_id, retry_id, title, spec_head, last_failure, progress_note,
            progress_updated_at, brief_fetched_at, creator_orca_session_id,
            result,
        ) = row_vals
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
            "last_failure": last_failure or "",
            "progress_note": progress_note or "",
            "progress_updated_at": progress_updated_at or "",
            "brief_fetched_at": brief_fetched_at or "",
            "result": result or "",
            "creator_orca_session_id": creator_orca_session_id or "",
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
            "last_failure": row.get("last_failure") or "",
            "progress_note": row.get("progress_note") or "",
            "progress_updated_at": row.get("progress_updated_at") or "",
            "brief_fetched_at": row.get("brief_fetched_at") or "",
            "result": row.get("result") or "",
            "creator_orca_session_id": row.get("creator_orca_session_id") or "",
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


def _dispatch_ctx_map(bot_items_db=None, links=None):
    out = {}
    pairs = [
        (uid, lk)
        for uid, lks in (links or {}).items()
        for lk in (lks or [])
        if isinstance(lk, dict)
    ]
    db = BOT_ITEMS_DB if bot_items_db is None else bot_items_db
    if db and os.path.exists(db):
        try:
            con = _open_orca_sqlite_ro(db)
            try:
                if {"item_uid", "kind", "ref"} <= _table_columns(con, "item_links"):
                    for item_uid, kind, ref in con.execute(
                        "SELECT item_uid, kind, ref FROM item_links"
                    ):
                        pairs.append(
                            (
                                str(item_uid) if item_uid else "",
                                {"kind": kind, "ref": ref},
                            )
                        )
            finally:
                con.close()
        except Exception:
            pass
    for uid, lk in pairs:
        if (
            uid
            and lk.get("ref")
            and (lk.get("kind") or "").strip().lower() in ("", "dispatch")
        ):
            out.setdefault(str(lk["ref"]), str(uid))
    return out


def _load_dispatch_records(
    db_path,
    items_by_uid,
    ctx_to_uid,
    bot_items_db=None,
    links=None,
):
    merged = {
        **(ctx_to_uid or {}),
        **_dispatch_ctx_map(bot_items_db=bot_items_db, links=links),
    }
    return _load_stage_records_from_db(db_path, items_by_uid, merged)


def collect_stage_durations(date_str, all_items_by_bot=None, db_path=None, bot_items_db=None):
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
            records = _load_dispatch_records(
                resolved_db,
                items_by_uid,
                ctx_to_uid,
                bot_items_db=bot_items_db,
            )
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
    filtered_system_wake = []
    filtered_failed_no_exec = []
    day_records = []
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
        day_records.append(rec)
    filtered = _filter_valid_dispatches(day_records, float(time.time()))
    invalid_count = filtered["invalid"]
    running_count = len(filtered["running"])
    terminal_records = filtered["terminal"]
    filtered_system_wake = filtered["system_wake"]
    filtered_failed_no_exec = filtered["failed_no_exec"]
    running_by_uid = Counter(
        r.get("uid") for r in filtered["running"] if r.get("uid")
    )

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
    review_levels = {lv: {"dispatches": 0, "items": set()} for lv in ("L1", "L2", "L3", "unlabeled")}
    review_items = set()
    for rec in terminal_records:
        if rec.get("stage") != "review":
            continue
        lv = _stage_review_level(rec.get("title"), rec.get("spec_head") or "")
        review_levels[lv]["dispatches"] += 1
        uid = rec.get("uid")
        if uid and uid in items_by_uid:
            review_levels[lv]["items"].add(uid)
            review_items.add(uid)
    review_levels_out = {
        lv: {"dispatches": val["dispatches"], "items": len(val["items"])}
        for lv, val in review_levels.items()
    }
    filtered_system_wake.sort(key=lambda r: -(r.get("duration_sec") or 0.0))
    filtered_failed_no_exec.sort(key=lambda r: -(r.get("duration_sec") or 0.0))
    filtered_system_wake_sec = sum(r.get("duration_sec") or 0.0 for r in filtered_system_wake)
    filtered_failed_no_exec_sec = sum(r.get("duration_sec") or 0.0 for r in filtered_failed_no_exec)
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
        "review_levels": review_levels_out,
        "review_dispatches": sum(1 for rec in terminal_records if rec.get("stage") == "review"),
        "review_items": len(review_items),
        "review_coverage_pct": (len(review_items) * 100.0 / len(item_rows)) if item_rows else 0.0,
        "filtered_count": len(filtered_system_wake) + len(filtered_failed_no_exec),
        "filtered_system_wake_count": len(filtered_system_wake),
        "filtered_system_wake_sec": filtered_system_wake_sec,
        "filtered_system_wake": filtered_system_wake,
        "filtered_failed_no_exec_count": len(filtered_failed_no_exec),
        "filtered_failed_no_exec_sec": filtered_failed_no_exec_sec,
        "filtered_failed_no_exec": filtered_failed_no_exec,
        "review_code_ratio": (stages["review"]["total_sec"] / code_total) if code_total > 0 else None,
        "rework_share_pct": stages["rework"]["pct"],
        "avg_active_ratio_pct": ((sum(ratios) * 100.0 / len(ratios)) if ratios else 0.0),
        "items": item_rows,
    }


def _fmt_stage_min(sec):
    return f"{(sec or 0.0) / 60.0:.1f}"


def render_stage_durations(data):
    lines = ["", "### 3.4 任务分阶段执行耗时与效率（设计 / 编码 / 审核 / 返工 / 交付收尾 / 其他）"]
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
    fw = data.get("filtered_system_wake") or []
    ff = data.get("filtered_failed_no_exec") or []
    if data.get("filtered_count"):
        lines.append(
            f"- 已剔除假账/无有效执行调度 **{data.get('filtered_count', 0)} 条**："
            f"系统唤醒壳（`title == \"New messages\"`）**{data.get('filtered_system_wake_count', 0)} 条**"
            f"（{_fmt_stage_min(data.get('filtered_system_wake_sec', 0.0))} 分）；"
            f"长挂 `failed` 且无有效执行（`≥{STAGE_LONG_FAILED_NO_EXEC_SEC/60:.0f}` 分）"
            f"**{data.get('filtered_failed_no_exec_count', 0)} 条**"
            f"（{_fmt_stage_min(data.get('filtered_failed_no_exec_sec', 0.0))} 分）；不计入阶段统计。"
        )
        detail_parts = []
        for row in fw[:5]:
            dur = _fmt_stage_min(row.get("duration_sec")) if row.get("duration_sec") is not None else "N/A"
            detail_parts.append(f"`{row.get('id')}` 系统唤醒壳 {dur}分（{row.get('title') or '-'}）")
        for row in ff[:5]:
            detail_parts.append(
                f"`{row.get('id')}` 长挂failed无执行 {_fmt_stage_min(row.get('duration_sec'))}分（{row.get('title') or '-'}）"
            )
        if detail_parts:
            lines.append("- 剔除明细：" + "；".join(detail_parts))
    else:
        lines.append("- 已剔除假账/无有效执行调度 **0 条**（无系统唤醒壳或长挂 failed 无执行上下文）。")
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
        "紧邻短元信息头（含 `标签：` / `**任务标签**：` 前缀行，不扫正文），完整 A0/A1 → 设计、A3/A4 → 审核、"
        "A5 → 压测/运维/其他、A2 → 编码侧（纯收尾 → 交付/收尾）；跨阶段组合不硬取首项。当前身份仅取首标题及紧邻主体起始子句，"
        "不扫正文引用/已完成背景/否定席位，裸阶段号不抢角色。无单一角色时明确只读采集/事实包/设计先行，"
        "当前实现或整改不被审查对象词或混合推送吞掉；明确审阅/核实/反证 → 审核；无当前编码整改的 "
        "CI/发布/推送/部署 → 交付/收尾；清理/巡检/压测等运维杂项 → 压测/运维/其他；迁移/补齐/重构/删除/接续仅低优兜底。"
        "仅编码侧按 follow-up/retry、R2+ 与当前纠正动作区分返工/编码，其余归交付/收尾或压测/运维/其他。"
        "`[review:Lx]` 标签不单独作为审核依据。"
    )
    rows = data.get("items") or []
    top = rows[:STAGE_TOP_ITEMS]
    lines.extend([
        "",
        f"#### 3.4.1 Item 分阶段耗时明细（按 Worker 累计活跃时长 Top {STAGE_TOP_ITEMS}；时长单位：分钟）",
        "| Item | Bot | 任务标题（截断） | 状态 | 设计 | 编码 | 审核 | 返工 | 交付/收尾 | 压测/运维/其他 | Worker累计活跃 | 端到端墙钟 | 间隙/等待 |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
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
            f"{_fmt_stage_min(st.get('rework'))} | {_fmt_stage_min(st.get('closeout'))} | {_fmt_stage_min(st.get('other'))} | "
            f"{_fmt_stage_min(row.get('worker_total_sec'))} | "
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


# Item 216: top-down E2E conservation decomposition (interaction / help probes / task)
_DEFAULT_BASH_TOOL_CATEGORIES = [("orca", ("orca",))]
_HELP_SKIP = frozenset("echo printf grep rg awk sed cat".split())
_SHELL_PREFIX_KEYWORDS = frozenset(
    "if then elif else do while until ! time command exec builtin {".split()
)
_SHELL_SKIP_KEYWORDS = frozenset(
    (
        "for in case esac fi done function select return exit break continue "
        "local declare typeset set unset shopt trap source . : true false [ [[ test"
    ).split()
)
_HELP_H_EXCLUDE = frozenset(
    (
        "ls du df grep rg head tail sort chmod cp mv rm ssh scp tar zip unzip "
        "mkdir ln wc cut tr sed awk cat find xargs free curl git"
    ).split()
)
_WRAP_ARG_OPTS = frozenset(
    ("-u", "-C", "-S", "-k", "-s", "--signal", "--kill-after", "-n", "-g", "-p")
)
_CLI_TOKEN_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+-]*$")
_ASSIGN_TOKEN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC_RE = re.compile(
    r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1[^\n]*\n.*?^\s*\2\s*$", re.S | re.M
)
_SHELL_SPLIT_RE = re.compile(
    r"""('(?:[^']*)'|"(?:\\.|[^"\\])*"|\\.|&&|\|\||[;|\n])""", re.S
)
_WAIT_OWNER_RE = re.compile(r"(?<![a-z])owner(?![a-z])|拍板|待确认|工作日")
_WAIT_CI_PATTERN = r"(?<![a-z])ci(?![a-z])|pipeline|coverage|pre_commit|编译|构建|跑测"
_WAIT_CI_RE = re.compile(_WAIT_CI_PATTERN)
_WAIT_APPROVAL_RE = re.compile(r"(?<![a-z])(?:review|merge|ready)|审批|评审|合入")
_SIGNAL_CLI_NOISE = frozenset(
    (
        "echo cd head tail sed cat wc grep rg sort tr cut awk xargs printf true "
        "false test [ ls mkdir rm cp mv sleep export set pwd which tee uniq "
        "dirname basename date env bash sh python python3"
    ).split()
)
_PY_C_RE = re.compile(
    r"(?<![A-Za-z0-9_])python3?(?:\s+-[A-Za-z]+)*\s+-[A-Za-z]*c\b"
)


def _get_wait_ci_re():
    extra = _CFG.get("wait_ci_extra_regex")
    if isinstance(extra, str) and extra.strip():
        try:
            return re.compile(
                _WAIT_CI_PATTERN + "|(?:" + extra.strip() + ")", re.I
            )
        except re.error:
            return _WAIT_CI_RE
    return _WAIT_CI_RE


def _split_shell_segments(cmd):
    s, out, buf = str(cmd or ""), [], []
    while True:
        nxt = _HEREDOC_RE.sub("\n", s)
        if nxt == s:
            break
        s = nxt
    for part in _SHELL_SPLIT_RE.split(s):
        if part in ("&&", "||", ";", "|", "\n"):
            out.append("".join(buf))
            buf = []
        elif part:
            buf.append(part)
    return [x for x in out + ["".join(buf)] if x.strip()]


def _tokenize_shell_segment(seg):
    s = str(seg or "").strip()
    if not s:
        return []
    try:
        return shlex.split(s, posix=True)
    except Exception:
        return [
            tok.strip("\"'")
            for tok in re.findall(r"\"[^\"]*\"|'[^']*'|\S+", s)
        ]


def _strip_command_wrappers(tokens):
    toks = list(tokens or [])
    while toks:
        t = toks[0]
        if t.startswith(("#", "$(", "`")) or "$(" in t or "`" in t:
            return []
        if t.startswith("("):
            toks[0] = t.lstrip("(")
            if not toks[0]:
                toks.pop(0)
        elif t in _SHELL_PREFIX_KEYWORDS:
            toks.pop(0)
        elif t in _SHELL_SKIP_KEYWORDS or t == "export":
            return []
        elif _ASSIGN_TOKEN_RE.match(t):
            toks.pop(0)
        elif t in ("env", "timeout", "nice", "nohup", "sudo"):
            toks.pop(0)
            while toks and (
                toks[0].startswith("-") or _ASSIGN_TOKEN_RE.match(toks[0])
            ):
                if toks[0] in _WRAP_ARG_OPTS and len(toks) > 1:
                    toks = toks[2:]
                else:
                    toks = toks[1:]
            if (
                t == "timeout"
                and toks
                and re.match(r"^\d+(?:\.\d+)?[smhd]?$", toks[0])
            ):
                toks.pop(0)
        else:
            break
    return toks


def _normalize_cli_token(tok):
    t = str(tok or "").strip().strip("'\"")
    if not t:
        return ""
    if "ORCA_CLI_COMMAND" in t or t in (
        "$ORCA",
        "${ORCA}",
        "$ORCA_CLI_COMMAND",
    ):
        return "orca"
    if "/" in t or t.lower().endswith((".com", ".exe")):
        base = os.path.basename(t)
        if base.lower().endswith((".com", ".exe")):
            base = base.rsplit(".", 1)[0]
        t = "orca" if base == "orca" else base
    return t if _CLI_TOKEN_RE.match(t) else ""


def _extract_help_probes_from_segments(segments):
    out = []
    for seg in segments or []:
        toks = _strip_command_wrappers(_tokenize_shell_segment(seg))
        if not toks:
            continue
        base = os.path.basename(toks[0].strip("'\"")).lower()
        if base in _HELP_SKIP:
            continue
        if base in ("python", "python3") and any(
            t == "-c"
            or (t.startswith("-c") and len(t) > 2 and not t.startswith("--"))
            for t in toks[1:]
        ):
            continue
        cli = _normalize_cli_token(toks[0])
        if not cli:
            continue
        rest = [t.rstrip(")}") for t in toks[1:]]
        if any(t == "--help" or t.startswith("--help=") for t in rest):
            flag = "--help"
        elif cli.lower() not in _HELP_H_EXCLUDE and "-h" in rest:
            flag = "-h"
        else:
            continue
        t2 = toks[1].strip("'\"") if len(toks) > 1 else ""
        if (
            t2
            and not t2.startswith("-")
            and t2 not in ("|", "&&", "||", ";", ">", ">>")
            and not re.match(r"^\d*[<>]", t2)
        ):
            sub_arg = os.path.basename(t2)[:32] if "/" in t2 else t2[:32]
            sub = f"{cli} {sub_arg}"
        else:
            sub = cli
        out.append({"cli": cli, "subcmd": sub, "flag": flag})
    return out


def _extract_help_probes_from_command(cmd):
    if not cmd:
        return []
    return _extract_help_probes_from_segments(_split_shell_segments(cmd))


def _get_bash_tool_categories(explicit=None):
    raw = explicit if explicit is not None else _CFG.get("bash_tool_categories")
    out = []
    for row in raw if isinstance(raw, (list, tuple)) else []:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        label = str(row[0]).strip()
        if isinstance(row[1], (list, tuple)):
            raw_tokens = row[1]
        elif row[1]:
            raw_tokens = [row[1]]
        else:
            raw_tokens = []
        tokens = tuple(
            str(t).strip().lower()
            for t in raw_tokens
            if str(t).strip()
        )
        out.append((label, tokens))
    return [
        (label, norm) for label, norm in out if label and norm
    ] or list(_DEFAULT_BASH_TOOL_CATEGORIES)


def _command_clis(cmd):
    out = []
    for seg in _split_shell_segments(cmd):
        toks = _strip_command_wrappers(_tokenize_shell_segment(seg))
        if toks:
            out.append(_normalize_cli_token(toks[0]).lower())
    return [c for c in out if c]


def _classify_tool_category(tool_name, tool_input, categories):
    name = str(tool_name or "")
    if name != "Bash":
        if name in ("Read", "Grep", "Glob"):
            return "Read/Grep"
        return "其他 Bash/Edit/Write"
    cmd = tool_input.get("command") if isinstance(tool_input, dict) else ""
    cmd = cmd if isinstance(cmd, str) else ""
    if _extract_help_probes_from_command(cmd):
        return "--help 盲探"
    for cli in _command_clis(cmd):
        for label, tokens in categories:
            if cli in tokens:
                return label
    return "其他 Bash/Edit/Write"


def _iter_top_level_jsonl_files(claude_projects_dir, bot_dirs, min_mtime=None):
    root = (
        Path(claude_projects_dir)
        if claude_projects_dir is not None
        else CLAUDE_PROJECTS_DIR
    )
    out = []
    for row in bot_dirs or []:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        proj_dir = root / str(row[2])
        if not proj_dir.exists():
            continue
        for jf in sorted(proj_dir.glob("*.jsonl")):
            try:
                st = jf.stat()
            except OSError:
                continue
            if min_mtime is None or st.st_mtime >= min_mtime:
                out.append((str(row[0]), str(row[2]), jf, st))
    return out


def _finalize_interaction_stats(rec):
    e2e = rec["e2e"]
    pcts = _conserved_pcts(
        {"llm": rec["llm"], "tool": rec["tool"], "unattributed": rec["unattr"]},
        rec["total"],
    )
    return {
        "turns": len(e2e),
        "p50_sec": float(statistics.median(e2e)) if e2e else 0.0,
        "p90_sec": float(_p90_seconds(e2e)) if e2e else 0.0,
        "max_sec": float(max(e2e)) if e2e else 0.0,
        "total_e2e_sec": float(rec["total"]),
        "llm_sec": float(rec["llm"]),
        "tool_sec": float(rec["tool"]),
        "unattributed_sec": float(rec["unattr"]),
        "llm_pct": pcts.get("llm", 0.0),
        "tool_pct": pcts.get("tool", 0.0),
        "unattributed_pct": pcts.get("unattributed", 0.0),
        "tool_calls": int(rec["calls"]),
        "tool_by_cat_sec": {k: float(v) for k, v in rec["cat_sec"].items()},
        "tool_by_cat_calls": {k: int(v) for k, v in rec["cat_calls"].items()},
    }


def _help_probe_status(tid, results, is_compound):
    if tid not in results or results[tid] is None:
        return "missing", None
    if is_compound:
        return "unverified_compound", results[tid]
    return ("zero_exit" if not results[tid] else "nonzero"), results[tid]


def _script_signal(turn):
    py_n = 0
    py_ivs = []
    help_n = 0
    cli = Counter()
    for tid, _cat, ts, cmd in turn["tool_uses"]:
        if _PY_C_RE.search(cmd):
            py_n += 1
            end = turn["tool_results"].get(tid)
            if end is not None and end > ts:
                py_ivs.append((ts, end))
        help_n += len(_extract_help_probes_from_command(cmd))
        cli.update(
            c for c in _command_clis(cmd) if c not in _SIGNAL_CLI_NOISE
        )
    py_sec = _interval_union_sec(
        _merge_intervals(py_ivs, turn["start"], turn["end"])
    )
    parts = []
    if py_n:
        parts.append(f"py-c×{py_n}({py_sec:.0f}s)")
    parts.extend(
        f"{k}×{v}" for k, v in cli.most_common(2) if v >= 5
    )
    if help_n:
        parts.append(f"--help×{help_n}")
    return ", ".join(parts) or "—"


def _scan_bot_jsonl(
    date_str,
    claude_projects_dir=None,
    bot_dirs=None,
    bash_tool_categories=None,
    native_map=None,
    task_min_scan=None,
    want_interaction=True,
    want_help=True,
):
    day_start, day_end, _, _ = sh_day_bounds(date_str)
    dirs = BOT_DIRS if bot_dirs is None else bot_dirs
    labels = list(
        dict.fromkeys(
            str(r[0])
            for r in dirs or []
            if isinstance(r, (list, tuple)) and r
        )
    )
    ordered = (
        [b for b in BOTS if b in labels]
        + [b for b in labels if b not in BOTS]
        or list(BOTS)
    )
    categories = _get_bash_tool_categories(bash_tool_categories)

    def newagg():
        return {
            "e2e": [],
            "total": 0.0,
            "llm": 0.0,
            "tool": 0.0,
            "unattr": 0.0,
            "calls": 0,
            "cat_sec": defaultdict(float),
            "cat_calls": Counter(),
        }

    agg = {b: newagg() for b in ordered} if want_interaction else {}
    auto_rec = newagg()
    incomplete = {b: 0 for b in ordered} if want_interaction else {}
    slowest, probe_uses, results = [], [], {}
    chat_turns = defaultdict(list) if task_min_scan is not None else {}
    native_map = native_map or {}
    min_scan = (
        day_start if task_min_scan is None else min(day_start, task_min_scan)
    )
    files = _iter_top_level_jsonl_files(
        claude_projects_dir, dirs, min_mtime=min_scan
    )
    day_files_scanned = sum(
        1 for _l, _p, _j, st in files if st.st_mtime >= day_start
    )
    keep = (
        '"type":"user"',
        '"type": "user"',
        '"type":"assistant"',
        '"type": "assistant"',
        '"compact_boundary"',
        '"type":"api-request"',
        '"type": "api-request"',
    )

    def flush_task_turn(turn, chat_id):
        if (
            turn is not None
            and turn["last"] is not None
            and turn["last"] >= turn["start"]
            and turn["last"] > 0
        ):
            chat_turns[chat_id].append(
                (turn["start"], turn["last"], "\n".join(turn["texts"])[:20000])
            )

    def finish_turn(turn, jf):
        if turn is None:
            return
        label, t_start, t_end = turn["label"], turn["start"], turn["end"]
        if t_end is None:
            if turn.get("source", "Owner直聊") == "Owner直聊":
                incomplete[label] = incomplete.get(label, 0) + 1
            return
        if t_end < t_start:
            return
        cat_calls = Counter(cat for _tid, cat, _ts, _cmd in turn["tool_uses"])
        labeled = [
            (ts, turn["tool_results"][tid], cat)
            for tid, cat, ts, _cmd in turn["tool_uses"]
            if turn["tool_results"].get(tid) is not None
            and ts > 0
            and turn["tool_results"][tid] > ts
        ]
        tool_raw = [(s, e) for s, e, _c in labeled]
        tool_sec = _interval_union_sec(
            _merge_intervals(tool_raw, t_start, t_end)
        )
        cat_sec = _weighted_labeled_union(labeled, t_start, t_end)
        trigger, pending, prev_kind, prev_ts = t_start, None, "user", None
        llm_raw = []
        for kind, ts in turn["events"]:
            if not (ts > 0 and t_start <= ts <= t_end):
                continue
            if kind == "api":
                if (
                    ts > trigger
                    and prev_kind != "assistant"
                    and (pending is None or ts < pending)
                ):
                    pending = ts
            elif kind == "compact":
                trigger, pending, prev_kind = ts, None, "system"
            elif kind == "tool_result":
                trigger = max(trigger, ts)
                pending, prev_kind = None, "tool_result"
            elif kind == "assistant":
                if pending is not None and trigger <= pending <= ts:
                    start = pending
                else:
                    start = trigger
                if prev_kind == "assistant" and prev_ts is not None:
                    llm_raw.append((prev_ts, ts))
                else:
                    llm_raw.append((start, ts))
                prev_ts, prev_kind = ts, "assistant"
        llm_sec = _interval_union_sec(
            _subtract_intervals(
                _merge_intervals(llm_raw, t_start, t_end), tool_raw
            )
        )
        e2e = max(0.0, t_end - t_start)
        unattr = max(0.0, e2e - tool_sec - llm_sec)
        if cat_sec:
            top = max(
                cat_sec,
                key=lambda c: (
                    float(cat_sec.get(c, 0.0)),
                    int(cat_calls.get(c, 0)),
                    c,
                ),
            )
        elif cat_calls:
            top = max(
                cat_calls,
                key=lambda c: (int(cat_calls.get(c, 0)), c),
            )
        else:
            top = ""
        if turn.get("source", "Owner直聊") == "Owner直聊":
            target = agg.setdefault(label, newagg())
        else:
            target = auto_rec
        target["e2e"].append(e2e)
        for key, val in (
            ("total", e2e),
            ("llm", llm_sec),
            ("tool", tool_sec),
            ("unattr", unattr),
            ("calls", len(turn["tool_uses"])),
        ):
            target[key] += val
        for k, v in cat_sec.items():
            target["cat_sec"][k] += v
        for k, v in cat_calls.items():
            target["cat_calls"][k] += v
        preview = re.sub(r"\s+", " ", str(turn["owner_text"] or "")).strip()
        preview = preview[:47] + "…" if len(preview) > 48 else preview
        slowest.append(
            {
                "bot": label,
                "session_short": jf.stem[:8],
                "start_sh": dt.datetime.fromtimestamp(
                    t_start, tz=SH_TZ
                ).strftime("%H:%M:%S"),
                "start_epoch": t_start,
                "e2e_sec": e2e,
                "llm_sec": llm_sec,
                "tool_sec": tool_sec,
                "unattributed_sec": unattr,
                "tool_calls": len(turn["tool_uses"]),
                "top_tool_cat": top,
                "prompt_preview": preview,
                "source": turn.get("source", "Owner直聊"),
                "script_signal": _script_signal(turn),
            }
        )

    for label, _proj, jf, _st in files:
        chat_id = native_map.get(jf.stem) or jf.stem
        inter_turn = None
        task_turn = None
        seen_boundary = False
        is_worker_session = False
        try:
            with jf.open("r", encoding="utf-8", errors="ignore") as fp:
                for line in fp:
                    if not line.strip() or not any(tok in line for tok in keep):
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict) or obj.get("isSidechain"):
                        continue
                    typ = obj.get("type")
                    ts = _parse_iso_epoch(obj.get("timestamp"))
                    msg = obj.get("message")
                    content = msg.get("content") if isinstance(msg, dict) else None
                    if isinstance(content, list):
                        text = "\n".join(
                            b["text"]
                            for b in content
                            if isinstance(b, dict)
                            and b.get("type") == "text"
                            and isinstance(b.get("text"), str)
                        )
                        has_tr = any(
                            isinstance(b, dict)
                            and b.get("type") == "tool_result"
                            for b in content
                        )
                    else:
                        text = content if isinstance(content, str) else ""
                        has_tr = False
                    if typ == "user":
                        boundary = not (
                            obj.get("isMeta")
                            or obj.get("isCompactSummary")
                            or has_tr
                        )
                        if boundary:
                            cleaned = re.sub(
                                r"<system-reminder>.*?</system-reminder>",
                                "",
                                str(text),
                                flags=re.S,
                            ).lstrip()
                            if not seen_boundary:
                                if cleaned.startswith(
                                    "You are working inside Orca, a multi-agent IDE."
                                ):
                                    is_worker_session = True
                                seen_boundary = True
                        if task_min_scan is not None and boundary:
                            flush_task_turn(task_turn, chat_id)
                            if ts > 0:
                                task_turn = {
                                    "start": ts,
                                    "last": None,
                                    "texts": [str(text)[:4000]],
                                }
                            else:
                                task_turn = None
                        if want_interaction and boundary:
                            finish_turn(inter_turn, jf)
                            inter_turn = None
                            if not is_worker_session:
                                sdk = (
                                    obj.get("promptSource") in (None, "sdk")
                                    and obj.get("turnOrigin") in (None, "sdk")
                                )
                                owner_text = (
                                    _extract_owner_text(text) if sdk else ""
                                )
                                auto = (
                                    sdk
                                    and not owner_text
                                    and any(
                                        k in str(text)
                                        for k in (
                                            "[Orca sent this automation run.",
                                            "──── From:",
                                            "[Agent mail.",
                                        )
                                    )
                                    and not cleaned.startswith(
                                        "You are working inside Orca, a multi-agent IDE."
                                    )
                                    and not cleaned.startswith(
                                        "This session is being continued"
                                    )
                                )
                                if (
                                    (owner_text or auto)
                                    and ts > 0
                                    and day_start <= ts < day_end
                                ):
                                    if owner_text:
                                        preview = owner_text
                                    else:
                                        preview = re.sub(
                                            r"^(?:──── From:[^\n]*\n?|\[Orca sent this automation run\.[^\n]*\n?)",
                                            "",
                                            str(text),
                                        ).strip()
                                    source = (
                                        "Owner直聊" if owner_text else "自动化·交办"
                                    )
                                    inter_turn = {
                                        "label": label,
                                        "owner_text": preview,
                                        "start": ts,
                                        "end": None,
                                        "tool_uses": [],
                                        "seen_tools": set(),
                                        "tool_results": {},
                                        "events": [],
                                        "source": source,
                                    }
                        if isinstance(content, list):
                            for block in content:
                                if (
                                    not isinstance(block, dict)
                                    or block.get("type") != "tool_result"
                                ):
                                    continue
                                tid = block.get("tool_use_id") or ""
                                if tid and want_help and not is_worker_session:
                                    results[tid] = (
                                        block.get("is_error")
                                        if "is_error" in block
                                        else None
                                    )
                                if (
                                    tid
                                    and want_interaction
                                    and inter_turn is not None
                                    and ts > 0
                                ):
                                    inter_turn["tool_results"].setdefault(tid, ts)
                        if (
                            want_interaction
                            and inter_turn is not None
                            and has_tr
                        ):
                            inter_turn["events"].append(("tool_result", ts))
                    elif typ == "assistant":
                        if (
                            task_min_scan is not None
                            and task_turn is not None
                            and ts > 0
                        ):
                            task_turn["last"] = ts
                            if isinstance(content, str):
                                if content.strip():
                                    task_turn["texts"].append(content[:2000])
                            else:
                                blocks = (
                                    content if isinstance(content, list) else []
                                )
                                for b in blocks:
                                    if (
                                        isinstance(b, dict)
                                        and b.get("type") == "text"
                                        and isinstance(b.get("text"), str)
                                        and b.get("text").strip()
                                    ):
                                        task_turn["texts"].append(
                                            b["text"][:2000]
                                        )
                                    elif (
                                        isinstance(b, dict)
                                        and b.get("type") == "tool_use"
                                        and isinstance(b.get("input"), dict)
                                    ):
                                        task_turn["texts"].extend(
                                            v[:1000]
                                            for v in b["input"].values()
                                            if isinstance(v, str) and v
                                        )
                        if (
                            want_interaction
                            and inter_turn is not None
                            and text.strip()
                            and ts > 0
                        ):
                            inter_turn["end"] = ts
                        if isinstance(content, list):
                            for block in content:
                                if (
                                    not isinstance(block, dict)
                                    or block.get("type") != "tool_use"
                                ):
                                    continue
                                name = block.get("name") or ""
                                inp = block.get("input") or {}
                                if name == "Bash" and isinstance(inp, dict):
                                    cmd = inp.get("command")
                                else:
                                    cmd = ""
                                cmd = cmd if isinstance(cmd, str) else ""
                                if (
                                    want_help
                                    and not is_worker_session
                                    and cmd
                                    and ts > 0
                                    and day_start <= ts < day_end
                                ):
                                    probes = _extract_help_probes_from_command(
                                        cmd
                                    )
                                    if probes:
                                        probe_uses.append(
                                            (
                                                label,
                                                block.get("id") or "",
                                                probes,
                                                len(_split_shell_segments(cmd))
                                                > 1,
                                            )
                                        )
                                if want_interaction and inter_turn is not None:
                                    tid = block.get("id") or ""
                                    if tid and tid in inter_turn["seen_tools"]:
                                        continue
                                    if tid:
                                        inter_turn["seen_tools"].add(tid)
                                    cat = _classify_tool_category(
                                        name, inp, categories
                                    )
                                    inter_turn["tool_uses"].append(
                                        (tid, cat, ts, cmd)
                                    )
                        if want_interaction and inter_turn is not None:
                            inter_turn["events"].append(("assistant", ts))
                    elif (
                        typ == "api-request"
                        and want_interaction
                        and inter_turn is not None
                    ):
                        inter_turn["events"].append(("api", ts))
                    elif (
                        typ == "system"
                        and obj.get("subtype") == "compact_boundary"
                        and want_interaction
                        and inter_turn is not None
                    ):
                        inter_turn["events"].append(("compact", ts))
            flush_task_turn(task_turn, chat_id)
            finish_turn(inter_turn, jf)
        except Exception:
            continue
    interaction = None
    if want_interaction:
        per_bot = {}
        team_rec = newagg()
        for b in ordered:
            rec = agg.get(b) or newagg()
            st = _finalize_interaction_stats(rec)
            st["incomplete_turns"] = int(incomplete.get(b, 0))
            per_bot[b] = st
            team_rec["e2e"].extend(rec["e2e"])
            for key in ("total", "llm", "tool", "unattr", "calls"):
                team_rec[key] += rec[key]
            for k, v in rec["cat_sec"].items():
                team_rec["cat_sec"][k] += v
            for k, v in rec["cat_calls"].items():
                team_rec["cat_calls"][k] += v
        team = _finalize_interaction_stats(team_rec)
        slowest.sort(
            key=lambda r: (
                -r["e2e_sec"],
                r["bot"],
                r["session_short"],
                r["start_epoch"],
            )
        )
        interaction = {
            "date": date_str,
            "per_bot": per_bot,
            "team": team,
            "auto_mail_team": _finalize_interaction_stats(auto_rec),
            "slowest": slowest[:10],
            "incomplete_turns": sum(incomplete.values()),
            "sessions_scanned": day_files_scanned,
        }
    help_probes = None
    if want_help:
        stat_keys = (
            "zero_exit",
            "nonzero",
            "unverified_compound",
            "missing",
            "total",
        )
        by_bot = {b: dict.fromkeys(stat_keys, 0) for b in ordered}
        cli_agg = {}
        sub_agg = defaultdict(Counter)
        c_zero = 0
        c_nonzero = 0
        for label, tid, probes, is_compound in probe_uses:
            status, val = _help_probe_status(tid, results, is_compound)
            if status == "unverified_compound":
                if val:
                    c_nonzero += len(probes)
                else:
                    c_zero += len(probes)
            bstat = by_bot.setdefault(label, dict.fromkeys(stat_keys, 0))
            for p in probes:
                rec = cli_agg.setdefault(
                    p["cli"],
                    dict(cli=p["cli"], **dict.fromkeys(stat_keys, 0)),
                )
                for target in (rec, bstat):
                    target[status] += 1
                    target["total"] += 1
                sub_agg[p["cli"]][p["subcmd"]] += 1
        by_cli = [
            dict(
                rec,
                subcmds=[
                    {"subcmd": s, "count": c}
                    for s, c in sub_agg[cli].most_common()
                ],
            )
            for cli, rec in cli_agg.items()
        ]
        by_cli.sort(key=lambda r: (-r["zero_exit"], -r["total"], r["cli"]))
        totals = {k: sum(r[k] for r in by_cli) for k in stat_keys[:4]}
        help_probes = {
            "date": date_str,
            "total_probes": sum(totals.values()),
            "zero_exit_count": totals["zero_exit"],
            "nonzero_exit_count": totals["nonzero"],
            "unverified_compound_count": totals["unverified_compound"],
            "unverified_compound_overall_zero_count": c_zero,
            "unverified_compound_overall_nonzero_count": c_nonzero,
            "missing_result_count": totals["missing"],
            "by_cli": by_cli,
            "by_bot": by_bot,
            "sessions_scanned": day_files_scanned,
        }
    return {
        "interaction": interaction,
        "help_probes": help_probes,
        "chat_turns": chat_turns,
        "sessions_scanned": len(files),
        "day_files_scanned": day_files_scanned,
    }


def collect_interaction_e2e(
    date_str,
    claude_projects_dir=None,
    bot_dirs=None,
    bash_tool_categories=None,
):
    return _scan_bot_jsonl(
        date_str,
        claude_projects_dir=claude_projects_dir,
        bot_dirs=bot_dirs,
        bash_tool_categories=bash_tool_categories,
        want_interaction=True,
        want_help=False,
    )["interaction"]


def collect_help_probes(date_str, claude_projects_dir=None, bot_dirs=None):
    return _scan_bot_jsonl(
        date_str,
        claude_projects_dir=claude_projects_dir,
        bot_dirs=bot_dirs,
        want_interaction=False,
        want_help=True,
    )["help_probes"]


def _load_task_items(db_path):
    out = {
        "items": [],
        "events": defaultdict(list),
        "links": defaultdict(list),
        "ok": False,
        "err": "",
    }
    if not db_path or not os.path.exists(db_path):
        return dict(out, err="missing bot-items db")
    try:
        con = _open_orca_sqlite_ro(db_path)
        con.row_factory = sqlite3.Row
        try:
            if _table_columns(con, "items"):
                for row in con.execute("SELECT * FROM items"):
                    d = dict(row)
                    if not d.get("uid"):
                        continue
                    d.update(
                        uid=str(d["uid"]),
                        chat_id=str(d["chat_id"]) if d.get("chat_id") else None,
                        title=d.get("title") or "",
                        status=(d.get("status") or "").strip(),
                        created_sec=_ms_epoch_to_sec(d.get("created_at")),
                        closed_sec=_ms_epoch_to_sec(d.get("closed_at")),
                    )
                    out["items"].append(d)
            if _table_columns(con, "item_events"):
                for row in con.execute("SELECT * FROM item_events"):
                    d = dict(row)
                    if d.get("item_uid"):
                        d.update(
                            uid=str(d["item_uid"]),
                            created_sec=_ms_epoch_to_sec(d.get("created_at")),
                        )
                        out["events"][d["uid"]].append(d)
                for evs in out["events"].values():
                    evs.sort(
                        key=lambda e: (
                            e.get("created_sec") or 0.0,
                            e.get("id") or 0,
                        )
                    )
            if _table_columns(con, "item_links"):
                for row in con.execute("SELECT * FROM item_links"):
                    d = dict(row)
                    if d.get("item_uid"):
                        out["links"][str(d["item_uid"])].append(d)
            out["ok"] = True
        finally:
            con.close()
    except Exception as exc:
        out["err"] = f"bot-items read failed ({type(exc).__name__})"
    return out


def _classify_wait_kind(state, note):
    if str(state or "").strip().lower() == "needs_you":
        return "owner"
    note_s = str(note or "")
    match = re.search(r"\[wait:([A-Za-z0-9_-]+)", note_s)
    if match:
        tag = match.group(1).lower()
        if tag.startswith("owner"):
            return "owner"
        if tag.startswith("ci"):
            return "ci"
        if tag.startswith(("external-approval", "external-alignment")):
            return "approval"
        return "other"
    for kind, rx in (
        ("owner", _WAIT_OWNER_RE),
        ("ci", _get_wait_ci_re()),
        ("approval", _WAIT_APPROVAL_RE),
    ):
        if rx.search(note_s.lower()):
            return kind
    return "other"


def _build_wait_intervals(item, events, now_epoch):
    created = item.get("created_sec")
    if created is None:
        return []
    end_default = (
        item.get("closed_sec")
        if item.get("closed_sec") is not None
        else now_epoch
    )
    evs = []
    for ev in events or []:
        if (
            (ev.get("kind") or "").strip().lower() != "status"
            or ev.get("created_sec") is None
        ):
            continue
        try:
            d = (
                ev["data"]
                if isinstance(ev.get("data"), dict)
                else json.loads(ev.get("data") or "{}")
            )
        except Exception:
            d = {}
        d = d if isinstance(d, dict) else {}
        evs.append(
            (
                ev["created_sec"],
                ev.get("id") or 0,
                str(d.get("from") or "").lower(),
                str(d.get("to") or "").lower(),
                str(d.get("note") or ""),
            )
        )
    evs.sort(key=lambda x: (x[0], x[1]))
    if not evs:
        status = str(item.get("status") or "").strip().lower()
        if status in ("waiting", "needs_you") and end_default > created:
            return [(created, end_default, _classify_wait_kind(status, ""))]
        return []
    out = []
    state = evs[0][2] or "planned"
    note = ""
    start = created
    for t, _eid, _frm, to, nt in evs:
        t = max(t, start)
        if state in ("waiting", "needs_you") and t > start:
            out.append((start, t, _classify_wait_kind(state, note)))
        if to:
            state = to
        note = nt if state in ("waiting", "needs_you") else ""
        start = t
    if state in ("waiting", "needs_you") and end_default > start:
        out.append((start, end_default, _classify_wait_kind(state, note)))
    return out


def _summarize_task_rows(rows):
    sum_keys = (
        "e2e_sec",
        "worker_wall_sec",
        "worker_person_sec",
        "bot_coord_sec",
        "wait_ci_sec",
        "wait_approval_sec",
        "wait_owner_sec",
        "wait_other_sec",
    )
    t = {k: sum(r.get(k, 0.0) for r in rows) for k in sum_keys}
    e2e = t["e2e_sec"]
    worker_wall = t["worker_wall_sec"]
    worker_person = t["worker_person_sec"]
    bot = t["bot_coord_sec"]
    ext_wait = (
        t["wait_ci_sec"]
        + t["wait_approval_sec"]
        + t["wait_owner_sec"]
        + t["wait_other_sec"]
    )
    unattr = max(0.0, e2e - worker_wall - bot - ext_wait)
    pcts = _conserved_pcts(
        {
            "worker": worker_wall,
            "bot": bot,
            "wait": ext_wait,
            "unattributed": unattr,
        },
        e2e,
    )
    stage_secs = {
        k: sum(r.get("stage_secs", {}).get(k, 0.0) for r in rows)
        for k in STAGE_ORDER
    }
    conservation_error = abs((worker_wall + bot + ext_wait + unattr) - e2e)
    return {
        "items": len(rows),
        "e2e_sec": e2e,
        "worker_wall_sec": worker_wall,
        "worker_person_sec": worker_person,
        "concurrency": (worker_person / worker_wall) if worker_wall > 0 else 0.0,
        "bot_coord_sec": bot,
        "ext_wait_sec": ext_wait,
        "wait_ci_sec": t["wait_ci_sec"],
        "wait_approval_sec": t["wait_approval_sec"],
        "wait_owner_sec": t["wait_owner_sec"],
        "wait_other_sec": t["wait_other_sec"],
        "unattributed_sec": unattr,
        "worker_pct": pcts.get("worker", 0.0),
        "bot_pct": pcts.get("bot", 0.0),
        "wait_pct": pcts.get("wait", 0.0),
        "unattributed_pct": pcts.get("unattributed", 0.0),
        "stage_secs": stage_secs,
        "worker_dispatch_count": sum(
            r.get("worker_dispatch_count", 0) for r in rows
        ),
        "bot_turns": sum(r.get("bot_turns", 0) for r in rows),
        "conservation_error_sec": conservation_error,
    }


def _filter_valid_dispatches(records, now_ep, fallback_created=False):
    out = {
        "terminal": [],
        "running": [],
        "system_wake": [],
        "failed_no_exec": [],
        "invalid": 0,
    }
    for rec in records or []:
        status = (rec.get("status") or "").strip().lower()
        if status == "pending":
            continue
        started = rec.get("started_sec")
        if fallback_created and started is None:
            started = rec.get("created_sec")
        settled = rec.get("settled_sec")
        if _is_orca_system_wake_shell(rec):
            if (
                settled is not None
                and started is not None
                and settled >= started
            ):
                dur = settled - started
            else:
                dur = None
            out["system_wake"].append(
                {
                    "id": rec.get("id"),
                    "title": rec.get("title") or "",
                    "status": status,
                    "duration_sec": dur,
                }
            )
            continue
        if rec.get("settled_present"):
            if started is None or settled is None or settled < started:
                out["invalid"] += 1
                continue
            r2 = dict(rec)
            dur = settled - started
            r2.update(started_sec=started, duration_sec=dur, end_sec=settled)
            if _is_long_failed_no_execution(r2, dur):
                out["failed_no_exec"].append(
                    {
                        "id": rec.get("id"),
                        "title": rec.get("title") or "",
                        "status": status,
                        "duration_sec": dur,
                    }
                )
            else:
                r2["stage"] = classify_dispatch_stage(
                    rec.get("title"),
                    bool(rec.get("is_follow_up")),
                    rec.get("spec_head") or "",
                )
                out["terminal"].append(r2)
        elif status in (
            "dispatched",
            "running",
            "in_progress",
            "working",
            "active",
        ):
            if started is None:
                out["invalid"] += 1
                continue
            r2 = {
                **rec,
                "started_sec": started,
                "end_sec": max(started, now_ep),
                "duration_sec": max(0.0, now_ep - started),
            }
            r2["stage"] = classify_dispatch_stage(
                rec.get("title"),
                bool(rec.get("is_follow_up")),
                rec.get("spec_head") or "",
            )
            out["running"].append(r2)
        else:
            out["invalid"] += 1
    return out


def _compute_task_e2e(
    date_str,
    *,
    items_data=None,
    bot_items_db=None,
    orchestration_db=None,
    agent_session_db=None,
    claude_projects_dir=None,
    bot_dirs=None,
    now_epoch=None,
    native_chat_map=None,
    chat_turns=None,
    sessions_scanned=None,
):
    day_start, day_end, _, _ = sh_day_bounds(date_str)
    now_ep = float(time.time()) if now_epoch is None else float(now_epoch)
    eff_end = min(now_ep, day_end)
    dirs = BOT_DIRS if bot_dirs is None else bot_dirs
    items_db = BOT_ITEMS_DB if bot_items_db is None else bot_items_db
    orch_db = ORCHESTRATION_DB if orchestration_db is None else orchestration_db
    agent_db = (
        AGENT_SESSION_DB if agent_session_db is None else agent_session_db
    )
    data = items_data if items_data is not None else _load_task_items(items_db)
    notes = (
        []
        if data.get("ok")
        else ["bot-items 数据不可用：" + (data.get("err") or "missing")]
    )
    items = data.get("items") or []
    events = data.get("events") or {}
    links = data.get("links") or {}
    if not items:
        empty = {"items": [], "summary": _summarize_task_rows([])}
        return {
            "date": date_str,
            "notes": notes,
            "sessions_scanned": sessions_scanned or 0,
            "lifecycle": dict(empty),
            "day_window": dict(empty),
        }
    records = []
    if orch_db and os.path.exists(orch_db):
        try:
            records = _load_dispatch_records(
                orch_db,
                {},
                {},
                bot_items_db=items_db,
                links=links,
            )
        except Exception as exc:
            notes.append(
                "orchestration 数据降级："
                + f"orchestration read failed ({type(exc).__name__})"
            )
    else:
        notes.append("orchestration 数据降级：missing orchestration db")
    filtered = _filter_valid_dispatches(
        records, now_ep, fallback_created=True
    )
    dispatch_rows = [
        {
            "id": r.get("id"),
            "uid": r.get("uid"),
            "start_sec": r["started_sec"],
            "end_sec": r["end_sec"],
            "creator_orca_session_id": r.get("creator_orca_session_id"),
            "stage": r.get("stage") or "other",
        }
        for r in filtered["terminal"] + filtered["running"]
    ]
    dispatches_by_uid = defaultdict(list)
    ctx_ids_by_uid = defaultdict(set)
    for uid, lks in links.items():
        for lk in lks or []:
            if (
                (lk.get("kind") or "").strip().lower() in ("", "dispatch")
                and lk.get("ref")
            ):
                ctx_ids_by_uid[uid].add(str(lk["ref"]))
    for dr in dispatch_rows:
        if dr.get("uid"):
            dispatches_by_uid[dr["uid"]].append(dr)
            if dr.get("id"):
                ctx_ids_by_uid[dr["uid"]].add(str(dr["id"]))
    bot_name_map = {}
    for label, bdir, *_rest in dirs or []:
        try:
            bd = json.loads(
                (Path(bdir) / "bot.json").read_text(encoding="utf-8")
            )
            if isinstance(bd, dict) and bd.get("id"):
                bot_name_map[str(bd["id"])] = str(label)
        except Exception:
            pass
    done_items = [
        it
        for it in items
        if (it.get("status") or "").strip().lower() == "done"
        and it.get("created_sec") is not None
        and it.get("closed_sec") is not None
        and it["closed_sec"] >= it["created_sec"]
        and day_start <= it["closed_sec"] < day_end
    ]
    chat_to_items = defaultdict(set)
    for it in items:
        if it.get("chat_id"):
            chat_to_items[str(it["chat_id"])].add(it["uid"])
    for dr in dispatch_rows:
        if dr.get("creator_orca_session_id") and dr.get("uid"):
            chat_to_items[str(dr["creator_orca_session_id"])].add(dr["uid"])
    if chat_turns is None:
        min_scan = min([day_start] + [it["created_sec"] for it in done_items])
        if native_chat_map is None:
            if agent_db and os.path.exists(agent_db):
                native_map = _load_native_chat_map(agent_db)
            else:
                native_map = {}
        else:
            native_map = native_chat_map
        scan = _scan_bot_jsonl(
            date_str,
            claude_projects_dir=claude_projects_dir,
            bot_dirs=dirs,
            native_map=native_map,
            task_min_scan=min_scan,
            want_interaction=False,
            want_help=False,
        )
        chat_turns = scan["chat_turns"]
        if sessions_scanned is None:
            sessions_scanned = scan["sessions_scanned"]
    if sessions_scanned is None:
        sessions_scanned = 0
    turn_cache = {}

    def item_turns(it):
        uid = it["uid"]
        if uid in turn_cache:
            return turn_cache[uid]
        session_ids = []
        if it.get("chat_id"):
            session_ids.append(str(it["chat_id"]))
        for dr in dispatches_by_uid.get(uid, []):
            if dr.get("creator_orca_session_id"):
                session_ids.append(str(dr["creator_orca_session_id"]))
        sessions = list(dict.fromkeys(session_ids))
        ev_times = [
            ev["created_sec"]
            for ev in events.get(uid, [])
            if ev.get("created_sec") is not None
        ]
        ctx_ids = ctx_ids_by_uid.get(uid) or set()
        number_re = None
        if it.get("number") is not None:
            try:
                number_re = re.compile(
                    r"(?i)(?<![A-Za-z0-9])item[\s:#_-]*"
                    + re.escape(str(int(it["number"])))
                    + r"(?!\d)"
                )
            except Exception:
                number_re = None
        selected = []
        for session_id in sessions:
            turns = chat_turns.get(session_id) or []
            if len(chat_to_items.get(session_id, set())) < 2:
                selected.extend((s, e) for s, e, _b in turns)
            else:
                for s, e, blob in turns:
                    if any(s <= t <= e for t in ev_times):
                        selected.append((s, e))
                    elif (
                        number_re is not None
                        and blob
                        and number_re.search(blob)
                    ):
                        selected.append((s, e))
                    elif blob and any(c and c in blob for c in ctx_ids):
                        selected.append((s, e))
        turn_cache[uid] = selected
        return selected

    def metrics(it, w_start, w_end):
        if w_end <= w_start:
            return None
        e2e = w_end - w_start
        stage_secs = {k: 0.0 for k in STAGE_ORDER}
        person = 0.0
        raw = []
        count = 0
        for dr in dispatches_by_uid.get(it["uid"], []):
            s = max(dr["start_sec"], w_start)
            e = min(dr["end_sec"], w_end)
            if e <= s:
                continue
            dur = e - s
            stage = dr.get("stage") or "other"
            person += dur
            count += 1
            stage_secs[stage] = stage_secs.get(stage, 0.0) + dur
            raw.append((s, e))
        i_worker = _merge_intervals(raw, w_start, w_end)
        worker_wall = _interval_union_sec(i_worker)
        bot_raw = item_turns(it)
        i_bot = _subtract_intervals(
            _merge_intervals(bot_raw, w_start, w_end), i_worker
        )
        bot_sec = _interval_union_sec(i_bot)
        i_exec = _merge_intervals(list(i_worker) + list(i_bot))
        wait_parts = defaultdict(list)
        for s, e, kind in _build_wait_intervals(
            it, events.get(it["uid"], []), now_ep
        ):
            s2 = max(s, w_start)
            e2 = min(e, w_end)
            if e2 > s2:
                bucket = (
                    kind if kind in ("ci", "approval", "owner") else "other"
                )
                wait_parts[bucket].extend(
                    _subtract_intervals([(s2, e2)], i_exec)
                )
        wait_secs = {
            k: _interval_union_sec(
                _merge_intervals(wait_parts[k], w_start, w_end)
            )
            for k in ("ci", "approval", "owner", "other")
        }
        ext_wait = sum(wait_secs.values())
        unattr = max(0.0, e2e - worker_wall - bot_sec - ext_wait)
        pcts = _conserved_pcts(
            {
                "worker": worker_wall,
                "bot": bot_sec,
                "wait": ext_wait,
                "unattributed": unattr,
            },
            e2e,
        )
        owner_id = str(it.get("owner_bot_id") or "")
        bot_name = bot_name_map.get(owner_id) or (
            owner_id[:8] if owner_id else "Unknown"
        )
        bot_turns = sum(
            1 for s, e in bot_raw if e > w_start and s < w_end
        )
        stage_out = {k: stage_secs.get(k, 0.0) for k in STAGE_ORDER}
        return {
            "uid": it["uid"],
            "number": it.get("number"),
            "bot": bot_name,
            "title": it.get("title") or "",
            "status": it.get("status") or "",
            "created_sec": it.get("created_sec"),
            "closed_sec": it.get("closed_sec"),
            "window_start": w_start,
            "window_end": w_end,
            "e2e_sec": e2e,
            "worker_wall_sec": worker_wall,
            "worker_person_sec": person,
            "concurrency": (person / worker_wall) if worker_wall > 0 else 0.0,
            "worker_dispatch_count": count,
            "stage_secs": stage_out,
            "bot_coord_sec": bot_sec,
            "bot_turns": bot_turns,
            "ext_wait_sec": ext_wait,
            "wait_ci_sec": wait_secs["ci"],
            "wait_approval_sec": wait_secs["approval"],
            "wait_owner_sec": wait_secs["owner"],
            "wait_other_sec": wait_secs["other"],
            "unattributed_sec": unattr,
            "worker_pct": pcts.get("worker", 0.0),
            "bot_pct": pcts.get("bot", 0.0),
            "wait_pct": pcts.get("wait", 0.0),
            "unattributed_pct": pcts.get("unattributed", 0.0),
        }

    lifecycle_rows = []
    day_rows = []
    for it in done_items:
        row = metrics(it, it["created_sec"], it["closed_sec"])
        if row:
            lifecycle_rows.append(row)
        row = metrics(
            it,
            max(it["created_sec"], day_start),
            min(it["closed_sec"], eff_end),
        )
        if row:
            day_rows.append(row)
    lifecycle_rows.sort(
        key=lambda r: (-r["e2e_sec"], str(r.get("number")), r["uid"])
    )
    if eff_end > day_start:
        done_uids = {it["uid"] for it in done_items}
        for it in items:
            if it.get("uid") in done_uids or it.get("created_sec") is None:
                continue
            w_start = max(it["created_sec"], day_start)
            closed_sec = it.get("closed_sec")
            w_end = min(
                closed_sec if closed_sec is not None else eff_end,
                eff_end,
            )
            if w_end <= w_start:
                continue
            active = day_start <= it["created_sec"] < eff_end
            if not active:
                for ev in events.get(it["uid"], []):
                    if (
                        (ev.get("kind") or "").strip().lower() == "status"
                        and ev.get("created_sec") is not None
                        and day_start <= ev["created_sec"] < eff_end
                    ):
                        active = True
                        break
            if not active:
                for dr in dispatches_by_uid.get(it["uid"], []):
                    if (
                        dr["end_sec"] > day_start
                        and dr["start_sec"] < eff_end
                    ):
                        active = True
                        break
            if not active:
                for s, e in item_turns(it):
                    if e > day_start and s < eff_end:
                        active = True
                        break
            if active:
                row = metrics(it, w_start, w_end)
                if row:
                    day_rows.append(row)
    day_rows.sort(
        key=lambda r: (-r["e2e_sec"], str(r.get("number")), r["uid"])
    )
    return {
        "date": date_str,
        "notes": notes,
        "sessions_scanned": sessions_scanned,
        "lifecycle": {
            "items": lifecycle_rows,
            "summary": _summarize_task_rows(lifecycle_rows),
        },
        "day_window": {
            "items": day_rows,
            "summary": _summarize_task_rows(day_rows),
        },
    }


def collect_task_e2e(
    date_str,
    bot_items_db=None,
    orchestration_db=None,
    agent_session_db=None,
    claude_projects_dir=None,
    bot_dirs=None,
    now_epoch=None,
    native_chat_map=None,
):
    return _compute_task_e2e(
        date_str,
        bot_items_db=bot_items_db,
        orchestration_db=orchestration_db,
        agent_session_db=agent_session_db,
        claude_projects_dir=claude_projects_dir,
        bot_dirs=bot_dirs,
        now_epoch=now_epoch,
        native_chat_map=native_chat_map,
    )


def collect_e2e_bundle(
    date_str,
    *,
    bot_items_db=None,
    orchestration_db=None,
    agent_session_db=None,
    claude_projects_dir=None,
    bot_dirs=None,
    now_epoch=None,
    native_chat_map=None,
    bash_tool_categories=None,
):
    items_db = BOT_ITEMS_DB if bot_items_db is None else bot_items_db
    orch_db = ORCHESTRATION_DB if orchestration_db is None else orchestration_db
    agent_db = (
        AGENT_SESSION_DB if agent_session_db is None else agent_session_db
    )
    dirs = BOT_DIRS if bot_dirs is None else bot_dirs
    data = _load_task_items(items_db)
    day_start, day_end, _, _ = sh_day_bounds(date_str)
    done_items = [
        it
        for it in data.get("items") or []
        if data.get("ok")
        and (it.get("status") or "").strip().lower() == "done"
        and it.get("created_sec") is not None
        and it.get("closed_sec") is not None
        and it["closed_sec"] >= it["created_sec"]
        and day_start <= it["closed_sec"] < day_end
    ]
    task_min_scan = min(
        [day_start] + [it["created_sec"] for it in done_items]
    )
    if native_chat_map is None:
        if agent_db and os.path.exists(agent_db):
            native_chat_map = _load_native_chat_map(agent_db)
        else:
            native_chat_map = {}
    scan = _scan_bot_jsonl(
        date_str,
        claude_projects_dir=claude_projects_dir,
        bot_dirs=dirs,
        bash_tool_categories=bash_tool_categories,
        native_map=native_chat_map,
        task_min_scan=task_min_scan,
        want_interaction=True,
        want_help=True,
    )
    task = _compute_task_e2e(
        date_str,
        items_data=data,
        bot_items_db=items_db,
        orchestration_db=orch_db,
        agent_session_db=agent_db,
        claude_projects_dir=claude_projects_dir,
        bot_dirs=dirs,
        now_epoch=now_epoch,
        native_chat_map=native_chat_map,
        chat_turns=scan["chat_turns"],
        sessions_scanned=scan["sessions_scanned"],
    )
    return scan["interaction"], scan["help_probes"], task


def _md_row(*cells):
    return "| " + " | ".join(str(c) for c in cells) + " |"


def _render_overview_e2e_lines(interaction_e2e, task_e2e, help_probes):
    lines = []
    if interaction_e2e is not None:
        data = interaction_e2e or {}
        t = data.get("team") or {}
        slow = (data.get("slowest") or [])[:1]
        stxt = ""
        if slow:
            s0 = slow[0]
            stxt = (
                f"；全含最慢单轮：{s0.get('bot', '-')}/"
                f"`{s0.get('session_short', '-')}` "
                f"{s0.get('start_sh', '-')} "
                f"**{s0.get('e2e_sec', 0.0):.1f}s**"
                f"（{s0.get('tool_calls', 0)} tools，"
                f"主类 {s0.get('top_tool_cat') or '-'}，"
                f"{s0.get('source') or 'Owner直聊'}）"
            )
        lines.append(
            f"- 交互级 E2E（Owner→回复，已闭环轮次）："
            f"**{t.get('turns', 0)} 轮**（未闭环 {data.get('incomplete_turns', 0)}） · "
            f"P50 **{t.get('p50_sec', 0.0):.1f}s** / "
            f"P90 **{t.get('p90_sec', 0.0):.1f}s** / "
            f"Max **{t.get('max_sec', 0.0):.1f}s** · "
            f"累计 E2E **{_fmt_stage_min(t.get('total_e2e_sec', 0.0))} 分**；"
            f"守恒拆解：LLM思考 **{t.get('llm_pct', 0.0):.1f}%** + "
            f"工具执行 **{t.get('tool_pct', 0.0):.1f}%** + "
            f"未归因间隙 **{t.get('unattributed_pct', 0.0):.1f}%** = 100%"
            f"{stxt}"
        )
    if task_e2e is not None:
        for label, key in (
            ("① 当日 Done 全生命周期墙钟", "lifecycle"),
            ("② 当日窗口墙钟（当日 Done + 高耗时活跃）", "day_window"),
        ):
            s = ((task_e2e or {}).get(key) or {}).get("summary") or {}
            lines.append(
                f"- 任务级 E2E（{label}）：**{s.get('items', 0)} 个 Item** · "
                f"墙钟累计 **{_fmt_stage_min(s.get('e2e_sec', 0.0))} 分**；"
                f"守恒拆解：Worker去重执行 **{s.get('worker_pct', 0.0):.1f}%** + "
                f"Bot协调 **{s.get('bot_pct', 0.0):.1f}%** + "
                f"外部等待 **{s.get('wait_pct', 0.0):.1f}%**"
                f"（CI {_fmt_stage_min(s.get('wait_ci_sec', 0.0))} / "
                f"审批 {_fmt_stage_min(s.get('wait_approval_sec', 0.0))} / "
                f"Owner {_fmt_stage_min(s.get('wait_owner_sec', 0.0))} / "
                f"其他 {_fmt_stage_min(s.get('wait_other_sec', 0.0))} 分） + "
                f"未归因空窗 **{s.get('unattributed_pct', 0.0):.1f}%** = 100%；"
                f"Worker 人时并发 **{s.get('concurrency', 0.0):.2f}×**"
            )
    if help_probes is not None:
        hp = help_probes or {}
        top = " / ".join(
            f"`{r.get('cli')}` {r.get('zero_exit', 0)}"
            for r in (hp.get("by_cli") or [])[:5]
        ) or "无"
        lines.append(
            f"- 0-Exit `--help` 盲探：**{hp.get('zero_exit_count', 0)} 次**"
            f"（非零退出 {hp.get('nonzero_exit_count', 0)} / "
            f"复合未验证 {hp.get('unverified_compound_count', 0)}"
            f"（整体 Bash 回执 is_error=false "
            f"{hp.get('unverified_compound_overall_zero_count', 0)} / true "
            f"{hp.get('unverified_compound_overall_nonzero_count', 0)}） / "
            f"无回执 {hp.get('missing_result_count', 0)}；"
            f"探测段合计 {hp.get('total_probes', 0)}）· Top CLI：{top}"
        )
    return lines


def render_interaction_e2e(interaction_e2e, help_probes=None):
    data = interaction_e2e or {}
    team = data.get("team") or {}
    per_bot = data.get("per_bot") or {}
    lines = [
        "",
        "### 3.5 交互级端到端（E2E）响应守恒拆解与 0-Exit --help 盲探",
        "- 口径：仅统计 3 Bot 顶层会话 JSONL 中真实 Owner 发起且落在目标 "
        "Asia/Shanghai 自然日的轮次；轮次终点取最后一条含非空 text 的 "
        "assistant 行，无回复计入未闭环；"
        "`E2E = LLM思考 + 工具执行 + 未归因间隙`，并行工具按扫描线 1/k 均摊。",
    ]
    if team.get("turns"):
        lines.append(
            f"- 全队合计：已闭环 **{team.get('turns', 0)} 轮**"
            f"（未闭环 {data.get('incomplete_turns', 0)}） · "
            f"P50 **{team.get('p50_sec', 0.0):.1f}s** / "
            f"P90 **{team.get('p90_sec', 0.0):.1f}s** / "
            f"Max **{team.get('max_sec', 0.0):.1f}s** · "
            f"累计 E2E **{_fmt_stage_min(team.get('total_e2e_sec', 0.0))} 分**；"
            f"LLM思考 **{team.get('llm_pct', 0.0):.1f}%** + "
            f"工具执行 **{team.get('tool_pct', 0.0):.1f}%** + "
            f"未归因间隙 **{team.get('unattributed_pct', 0.0):.1f}%** = 100%"
        )
    else:
        lines.append("- 当日无已闭环 Owner 交互轮次（安全降级，不生成明细表）。")
    lines.extend(
        [
            "",
            "| Bot | 已闭环轮次 | 未闭环 | P50(s) | P90(s) | Max(s) | "
            "累计E2E(分) | LLM思考(分/%) | 工具执行(分/%) | 未归因(分/%) | 工具调用 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )

    def row(name, st, n_inc):
        return _md_row(
            name,
            st.get("turns", 0),
            n_inc,
            f"{st.get('p50_sec', 0.0):.1f}",
            f"{st.get('p90_sec', 0.0):.1f}",
            f"{st.get('max_sec', 0.0):.1f}",
            _fmt_stage_min(st.get("total_e2e_sec", 0.0)),
            f"{_fmt_stage_min(st.get('llm_sec', 0.0))}/"
            f"{st.get('llm_pct', 0.0):.1f}%",
            f"{_fmt_stage_min(st.get('tool_sec', 0.0))}/"
            f"{st.get('tool_pct', 0.0):.1f}%",
            f"{_fmt_stage_min(st.get('unattributed_sec', 0.0))}/"
            f"{st.get('unattributed_pct', 0.0):.1f}%",
            st.get("tool_calls", 0),
        )

    for bot, st in per_bot.items():
        lines.append(row(bot, st, st.get("incomplete_turns", 0)))
    if team:
        lines.append(row("**全队**", team, data.get("incomplete_turns", 0)))
    am = data.get("auto_mail_team") or {}
    if am.get("turns"):
        lines.extend(
            [
                "",
                "#### 3.5.0 自动化·交办轮次汇总（独立口径，不计入 Owner直聊主表）",
                "| 来源 | 已闭环轮次 | P50(s) | P90(s) | Max(s) | 累计E2E(分) | "
                "LLM思考% | 工具执行% | 未归因% | 工具调用 |",
                "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
                _md_row(
                    "自动化·交办",
                    am.get("turns", 0),
                    f"{am.get('p50_sec', 0.0):.1f}",
                    f"{am.get('p90_sec', 0.0):.1f}",
                    f"{am.get('max_sec', 0.0):.1f}",
                    _fmt_stage_min(am.get("total_e2e_sec", 0.0)),
                    f"{am.get('llm_pct', 0.0):.1f}%",
                    f"{am.get('tool_pct', 0.0):.1f}%",
                    f"{am.get('unattributed_pct', 0.0):.1f}%",
                    am.get("tool_calls", 0),
                ),
            ]
        )
    hp = help_probes or {}
    lines.extend(
        [
            "",
            "#### 3.5.1 0-Exit `--help` / `-h` 盲探统计",
            f"- 主口径 0-Exit（独立命令且 `is_error=false` 且有 `tool_result`）："
            f"**{hp.get('zero_exit_count', 0)} 次**；"
            f"非零退出对照 **{hp.get('nonzero_exit_count', 0)} 次**；"
            f"复合未验证（含 `&&` / `||` / 分号 / 管道等复合链，"
            f"整体 Bash 回执 `is_error=false` "
            f"{hp.get('unverified_compound_overall_zero_count', 0)} / `true` "
            f"{hp.get('unverified_compound_overall_nonzero_count', 0)}，"
            f"不伪造 0-Exit）**{hp.get('unverified_compound_count', 0)} 次**；"
            f"无回执 **{hp.get('missing_result_count', 0)} 次**；"
            f"探测段合计 **{hp.get('total_probes', 0)} 段**"
            f"（复合命令拆段计，`--help` 与 `-h` 均计；"
            f"排除 `echo`/`printf`/`grep` 等误报与非帮助 `-h`）。",
        ]
    )
    if hp.get("by_cli"):
        lines.extend(
            [
                "",
                "| CLI 首词 | 0-Exit | 非零退出 | 复合未验证 | 无回执 | 合计 | "
                "典型子命令(Top 3) |",
                "|---|---:|---:|---:|---:|---:|---|",
            ]
        )
        for rec in (hp.get("by_cli") or [])[:20]:
            sub = " / ".join(
                f"`{s.get('subcmd')}`({s.get('count')})"
                for s in (rec.get("subcmds") or [])[:3]
            ) or "-"
            lines.append(
                _md_row(
                    f"`{rec.get('cli')}`",
                    rec.get("zero_exit", 0),
                    rec.get("nonzero", 0),
                    rec.get("unverified_compound", 0),
                    rec.get("missing", 0),
                    rec.get("total", 0),
                    sub,
                )
            )
    else:
        lines.append("- 当日无 `--help` / `-h` 盲探探测段。")
    by_bot = hp.get("by_bot") or {}
    if by_bot:
        lines.extend(
            [
                "",
                "| Bot | 0-Exit | 非零退出 | 复合未验证 | 无回执 | 合计 |",
                "|---|---:|---:|---:|---:|---:|",
            ]
        )
        for bot, st in by_bot.items():
            lines.append(
                _md_row(
                    bot,
                    st.get("zero_exit", 0),
                    st.get("nonzero", 0),
                    st.get("unverified_compound", 0),
                    st.get("missing", 0),
                    st.get("total", 0),
                )
            )
    cat_sec = team.get("tool_by_cat_sec") or {}
    cat_calls = team.get("tool_by_cat_calls") or {}
    tool_total = team.get("tool_sec", 0.0)
    lines.extend(["", "#### 3.5.2 工具执行分类明细（全队）"])
    if cat_sec or cat_calls:
        lines.extend(
            [
                "| 工具分类 | 调用数 | 墙钟分摊(分) | 占工具执行% |",
                "|---|---:|---:|---:|",
            ]
        )
        for c in sorted(
            set(cat_sec) | set(cat_calls),
            key=lambda c: (
                -float(cat_sec.get(c, 0.0)),
                -int(cat_calls.get(c, 0)),
                c,
            ),
        ):
            sec = float(cat_sec.get(c, 0.0))
            lines.append(
                _md_row(
                    c,
                    int(cat_calls.get(c, 0)),
                    _fmt_stage_min(sec),
                    f"{_pct_safe(sec, tool_total):.1f}%",
                )
            )
    else:
        lines.append("- 当日无已闭环轮次工具调用记录。")
    slow = data.get("slowest") or []
    lines.extend(
        ["", "#### 3.5.3 单轮最慢 Top 10（按 E2E 墙钟，含 Owner直聊 + 自动化·交办）"]
    )
    if slow:
        lines.extend(
            [
                "| # | Bot | Session | 起始(SH) | 来源 | E2E(s) | LLM(s) | "
                "工具(s) | 未归因(s) | tools | 工具主类 | 脚本化信号 | 消息摘要 |",
                "|---:|---|---|---|---|---:|---:|---:|---:|---:|---|---|---|",
            ]
        )
        for idx, r in enumerate(slow[:10], 1):
            pv = str(r.get("prompt_preview") or "").replace("|", "\\|") or "-"
            signal = str(r.get("script_signal") or "—").replace("|", "\\|")
            lines.append(
                _md_row(
                    idx,
                    r.get("bot", "-"),
                    f"`{r.get('session_short', '-')}`",
                    r.get("start_sh", "-"),
                    r.get("source") or "Owner直聊",
                    f"{r.get('e2e_sec', 0.0):.1f}",
                    f"{r.get('llm_sec', 0.0):.1f}",
                    f"{r.get('tool_sec', 0.0):.1f}",
                    f"{r.get('unattributed_sec', 0.0):.1f}",
                    r.get("tool_calls", 0),
                    r.get("top_tool_cat") or "-",
                    signal,
                    pv,
                )
            )
    else:
        lines.append("- 无已闭环慢轮次记录。")
    return lines


def render_task_e2e(task_e2e):
    data = task_e2e or {}
    lc = data.get("lifecycle") or {
        "items": [],
        "summary": _summarize_task_rows([]),
    }
    dw = data.get("day_window") or {
        "items": [],
        "summary": _summarize_task_rows([]),
    }
    ls = lc.get("summary") or {}
    ds = dw.get("summary") or {}
    lines = [
        "",
        "### 3.6 任务级端到端（E2E）交付守恒拆解（全生命周期 & 当日窗口）",
        "- 口径：① **当日 Done 全生命周期墙钟** = 状态 `done` 且 `closed_at` "
        "落在目标 Asia/Shanghai 自然日、窗口 `[created_at, closed_at]`；"
        "② **当日窗口墙钟** = 当日 Done + 非 Done 但在当日窗口内有有效 Worker "
        "调度或状态/Bot 活跃的 Item（含次日 Done / 当日 Canceled），窗口 "
        "`[max(created_at, day_start), min(closed_at or effective_day_end, "
        "effective_day_end)]`，`effective_day_end = min(now_epoch, day_end)`"
        "（避免把未来时刻计入未归因空窗）。",
        "- 4 块严格互斥守恒：`E2E = Worker去重执行 + Bot协调 + 外部等待 + 未归因空窗`；"
        "Worker 区间取有效 `dispatch_contexts` 并集（复用 §3.4 的 "
        "`sys_wake`/`long_failed_no_exec` 过滤），Bot 协调为 Bot 会话活跃轮次"
        "扣除与 Worker 重叠部分，外部等待由 `item_events` 状态机重建并扣除与执行"
        "重叠部分；共享会话（Home 等）仅纳入命中本 Item 事件时间或文本/命令显式"
        "提及 Item 编号/关联 dispatch ID 的轮次。",
    ]
    if data.get("notes"):
        lines.append(
            "- 数据降级提示：" + "；".join(str(x) for x in data.get("notes") or [])
        )
    lines.extend(
        [
            "",
            "| 口径 | Item数 | 墙钟E2E(分) | Worker去重执行(分/%) | "
            "Worker人时(分) | 并发倍数 | Bot协调(分/%) | 外部等待(分/%) | "
            "未归因空窗(分/%) | 守恒误差(s) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    scopes = (("当日 Done 全生命周期", ls), ("当日窗口", ds))
    for label, s in scopes:
        worker_wall = _fmt_stage_min(s.get("worker_wall_sec", 0.0))
        worker_pct = s.get("worker_pct", 0.0)
        bot_coord = _fmt_stage_min(s.get("bot_coord_sec", 0.0))
        bot_pct = s.get("bot_pct", 0.0)
        ext_wait = _fmt_stage_min(s.get("ext_wait_sec", 0.0))
        wait_pct = s.get("wait_pct", 0.0)
        unattr = _fmt_stage_min(s.get("unattributed_sec", 0.0))
        unattr_pct = s.get("unattributed_pct", 0.0)
        lines.append(
            _md_row(
                label,
                s.get("items", 0),
                _fmt_stage_min(s.get("e2e_sec", 0.0)),
                f"{worker_wall}/{worker_pct:.1f}%",
                _fmt_stage_min(s.get("worker_person_sec", 0.0)),
                f"{s.get('concurrency', 0.0):.2f}×",
                f"{bot_coord}/{bot_pct:.1f}%",
                f"{ext_wait}/{wait_pct:.1f}%",
                f"{unattr}/{unattr_pct:.1f}%",
                f"{s.get('conservation_error_sec', 0.0):.4f}",
            )
        )
    lines.extend(
        [
            "",
            "#### 3.6.1 外部等待子分类（CI / 审批 / Owner / 其他）",
            "| 口径 | CI | 审批 | Owner | 其他 | 外部等待合计 |",
            "|---|---|---|---|---|---:|",
        ]
    )
    for label, s in scopes:
        e2e = s.get("e2e_sec", 0.0)
        cells = [
            f"{_fmt_stage_min(s.get(k, 0.0))}分("
            f"{_pct_safe(s.get(k, 0.0), e2e):.1f}%)"
            for k in (
                "wait_ci_sec",
                "wait_approval_sec",
                "wait_owner_sec",
                "wait_other_sec",
            )
        ]
        lines.append(
            _md_row(
                label,
                *cells,
                f"{_fmt_stage_min(s.get('ext_wait_sec', 0.0))}分",
            )
        )
    lines.append(
        "- 6 阶段 Worker 人时展开（按本口径窗口裁剪，与 §3.4 互为口径展开）："
    )
    for label, s in scopes:
        stg = s.get("stage_secs") or {}
        person = s.get("worker_person_sec", 0.0)
        stage_parts = [
            f"{STAGE_LABELS[k]} {_fmt_stage_min(stg.get(k, 0.0))}分("
            f"{_pct_safe(stg.get(k, 0.0), person):.1f}%)"
            for k in STAGE_ORDER
        ]
        lines.append(f"  - {label}：" + " / ".join(stage_parts))
    warn = [
        f"{label} {s.get('unattributed_pct', 0.0):.1f}%"
        for label, s in scopes
        if s.get("e2e_sec", 0.0) > 0
        and s.get("unattributed_pct", 0.0) > 40.0
    ]
    if warn:
        lines.append(
            f"- ⚠️ 未归因空窗占比告警（阈值 >40%）：{'；'.join(warn)}"
        )
    else:
        lines.append("- 未归因空窗占比告警阈值 >40%：未触发")

    def table(rows, heading):
        lines.extend(["", heading])
        if not rows:
            lines.append("- 无符合口径的 Item（安全降级）。")
            return
        lines.extend(
            [
                "| Item | Bot | 任务标题 | 状态 | 墙钟(分) | Worker去重(分) | "
                "Worker人时(分) | 并发 | Bot协调(分) | 外部等待(分) | "
                "等待分类(CI/审批/Owner/其他) | 未归因(分) | 占比(W/B/Wait/U) |",
                "|---|---|---|---|---:|---:|---:|---:|---:|---:|---|---:|---|",
            ]
        )
        for r in rows[:20]:
            num = r.get("number")
            if num is not None:
                lbl = f"#{num}"
            else:
                lbl = f"`{str(r.get('uid') or '-')[:8]}`"
            title = (r.get("title") or "").replace("\n", " ").replace("|", "\\|")
            title = title[:36] + "…" if len(title) > 36 else title
            wt = (
                f"{_fmt_stage_min(r.get('wait_ci_sec', 0.0))}/"
                f"{_fmt_stage_min(r.get('wait_approval_sec', 0.0))}/"
                f"{_fmt_stage_min(r.get('wait_owner_sec', 0.0))}/"
                f"{_fmt_stage_min(r.get('wait_other_sec', 0.0))}"
            )
            pt = (
                f"{r.get('worker_pct', 0.0):.1f}/"
                f"{r.get('bot_pct', 0.0):.1f}/"
                f"{r.get('wait_pct', 0.0):.1f}/"
                f"{r.get('unattributed_pct', 0.0):.1f}%"
            )
            lines.append(
                _md_row(
                    lbl,
                    r.get("bot", "Unknown"),
                    title or "-",
                    f"`{r.get('status', '-')}`",
                    _fmt_stage_min(r.get("e2e_sec", 0.0)),
                    _fmt_stage_min(r.get("worker_wall_sec", 0.0)),
                    _fmt_stage_min(r.get("worker_person_sec", 0.0)),
                    f"{r.get('concurrency', 0.0):.2f}×",
                    _fmt_stage_min(r.get("bot_coord_sec", 0.0)),
                    _fmt_stage_min(r.get("ext_wait_sec", 0.0)),
                    wt,
                    _fmt_stage_min(r.get("unattributed_sec", 0.0)),
                    pt,
                )
            )
        if len(rows) > 20:
            lines.append(
                f"- 其余 {len(rows) - 20} 个 Item 已省略"
                f"（全量 {len(rows)} 个，按 E2E 墙钟降序展示 Top 20）。"
            )

    table(
        lc.get("items") or [],
        "#### 3.6.2 当日 Done 全生命周期 Item 明细（按 E2E 墙钟 Top 20）",
    )
    table(
        dw.get("items") or [],
        "#### 3.6.3 当日窗口 Item 明细（当日 Done + 高耗时活跃，按 E2E 墙钟 Top 20）",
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


CACHE_DROP_CAUSE_PRIORITY = (
    "MODEL_SWITCH", "POOL_FLIP", "COMPACT_REBUILD", "TTL_EXPIRED",
    "PREFIX_MUTATED", "SAME_PREFIX_OTHER",
)

SMALL_FAST_SHORT_PROMPT_TOKENS = 5000


def _usage_has_tools(d):
    up = d.get("up_parts")
    return bool(isinstance(up, dict) and up.get("tools"))


def _usage_byte_counts(d):
    """Extract numeric up_parts system/tools byte sizes without coercing string schemas."""
    up = d.get("up_parts")
    if not isinstance(up, dict):
        return None, None
    sys_raw = up.get("system")
    sys_bytes = (
        sys_raw
        if isinstance(sys_raw, int) and not isinstance(sys_raw, bool) and sys_raw > 0
        else None
    )
    if "tools" not in up or up.get("tools") is None:
        tools_bytes = 0
    else:
        tools_raw = up.get("tools")
        tools_bytes = (
            tools_raw
            if isinstance(tools_raw, int) and not isinstance(tools_raw, bool) and tools_raw >= 0
            else None
        )
    return sys_bytes, tools_bytes


def _is_auxiliary_probe(
    sys_bytes, tools_bytes, max_sys, has_tools, cw, cr, vin, session_has_main
):
    """Single structural helper probe criterion with legacy fallback for non-numeric up_parts."""
    if sys_bytes is not None and tools_bytes is not None:
        if max_sys < 10000:
            return False
        return 0 < sys_bytes < 5000 and tools_bytes < 1000
    if not session_has_main or has_tools:
        return False
    return (cw + cr + vin) < SMALL_FAST_SHORT_PROMPT_TOKENS


def _usage_model_key(d):
    return str(d.get("model") or d.get("served") or "unknown").strip().lower() or "unknown"


def _usage_pool_key(d):
    return (
        str(d.get("provider") or "").strip().lower(),
        str(d.get("providerAccount") or d.get("provider_account") or "").strip().lower(),
    )


def _usage_up_parts_sig(d):
    up = d.get("up_parts")
    if isinstance(up, dict) and up:
        return json.dumps(up, sort_keys=True, ensure_ascii=False)
    return None


def _classify_cache_drop_cause(prev_model, prev_pool, prev_up, curr_model, curr_pool, curr_up, compact_hit, gap_s):
    """Exclusive cache-drop attribution; priority is documented in CACHE_DROP_CAUSE_PRIORITY."""
    if curr_model != prev_model:
        return "MODEL_SWITCH"
    if curr_pool != prev_pool:
        return "POOL_FLIP"
    if compact_hit:
        return "COMPACT_REBUILD"
    if gap_s > 300:
        return "TTL_EXPIRED"
    if prev_up is not None and curr_up is not None and prev_up == curr_up:
        return "SAME_PREFIX_OTHER"
    return "PREFIX_MUTATED"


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
        sys_bytes, tools_bytes = _usage_byte_counts(d)
        sess_events[sid].append((
            ts, v_cw, v_cr, v_in, served,
            _usage_model_key(d), _usage_pool_key(d), _usage_up_parts_sig(d),
            _usage_has_tools(d), sys_bytes, tools_bytes,
        ))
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
        session_has_main = any(
            has_tools or (cw + cr + vin) >= SMALL_FAST_SHORT_PROMPT_TOKENS
            for _, cw, cr, vin, _, _, _, _, has_tools, _, _ in evs
        )
        max_sys = max((sys_bytes for _, _, _, _, _, _, _, _, _, sys_bytes, _ in evs if sys_bytes is not None), default=0)
        is_aux = [
            _is_auxiliary_probe(sys_bytes, tools_bytes, max_sys, has_tools, cw, cr, vin, session_has_main)
            for _, cw, cr, vin, _, _, _, _, has_tools, sys_bytes, tools_bytes in evs
        ]

        # 1) Pure explicit cache_write split: only real main events update the main predecessor;
        #    auxiliary probe cache_write is still accounted (append), never as rebuild.
        prev_main = None
        for i, (ts, cw, cr, vin, mod, model_key, pool_key, up_sig, has_tools, sys_bytes, tools_bytes) in enumerate(evs):
            curr_ep = _parse_iso_epoch(ts)
            if is_aux[i]:
                cw_split["append"] += cw
                continue
            if prev_main is None:
                cw_split["turn1"] += cw
            elif cw >= 15000:
                cw_split["rebuild"] += cw
                cw_split["rebuild_cnt"] += 1
                cw_split["rebuild_by_model"][mod] += cw
                p_ts, _, p_cr, _, _, p_model, p_pool, p_up, _, _, _ = prev_main
                prev_ep = _parse_iso_epoch(p_ts)
                gap_s = max(0, int(curr_ep - prev_ep))
                if cr == 0 or (p_cr > 0 and cr < p_cr * 0.8):
                    cw_split["rebuild_cr_drop"] += 1
                    if model_key != p_model:
                        cause = "MODEL_SWITCH"
                    else:
                        compact_hit = any((prev_ep - 30.0) <= ct <= (curr_ep + 120.0) for ct in c_epochs)
                        cause = _classify_cache_drop_cause(
                            p_model, p_pool, p_up, model_key, pool_key, up_sig, compact_hit, gap_s
                        )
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
            prev_main = (ts, cw, cr, vin, mod, model_key, pool_key, up_sig, has_tools, sys_bytes, tools_bytes)

        # 2) Unified per-family uncached prompt split:
        #    gpt/claude bill cache creation in `cache_write`; other families bill uncached prompt in `in`.
        #    Auxiliary probes are accounted but never update the main/family predecessor.
        seen_fams = set()
        prev_main = None
        for i, (ts, cw, cr, vin, mod, model_key, pool_key, up_sig, has_tools, sys_bytes, tools_bytes) in enumerate(evs):
            fam = _model_family(mod)
            if fam not in fam_split:
                continue
            fb = fam_split[fam]
            uncached = cw if cw > 0 else vin
            curr_ep = _parse_iso_epoch(ts)
            if is_aux[i]:
                fb["append"] += uncached
                continue
            if prev_main is None:
                fb["turn1"] += uncached
            elif uncached >= 15000:
                p_ts, _, p_cr, _, _, p_model, p_pool, p_up, _, _, _ = prev_main
                p_ep = _parse_iso_epoch(p_ts)
                gap_s = max(0, int(curr_ep - p_ep))
                fb["rebuild"] += uncached
                fb["rebuild_cnt"] += 1
                if cr == 0 or (p_cr > 0 and cr < p_cr * 0.8):
                    fb["rebuild_cr_drop"] += 1
                    if model_key != p_model:
                        cause = "MODEL_SWITCH"
                    else:
                        compact_hit = any((p_ep - 30.0) <= ct <= (curr_ep + 120.0) for ct in c_epochs)
                        cause = _classify_cache_drop_cause(
                            p_model, p_pool, p_up, model_key, pool_key, up_sig, compact_hit, gap_s
                        )
                    fb["drop_causes"][cause] += 1
                    fb["drop_cause_tokens"][cause] += uncached
                else:
                    fb["rebuild_huge_new"] += 1
                if uncached > fb["max_rebuild"][0]:
                    fb["max_rebuild"] = (uncached, mod, gap_s)
            elif fam not in seen_fams:
                fb["turn1"] += uncached
            else:
                fb["append"] += uncached
            seen_fams.add(fam)
            prev_main = (ts, cw, cr, vin, mod, model_key, pool_key, up_sig, has_tools, sys_bytes, tools_bytes)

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


_REWORK_REVIEW_HINT_RE = re.compile(
    r"审阅|审核|审查|复核|复验|裁决|终裁|终核|核验|只读|反证|盲抽|盲审|Find|Verify|(?<![A-Za-z0-9])L[1-3](?![0-9])|review",
    re.I,
)
_REWORK_DESIGN_HINT_RE = re.compile(
    r"设计|规划|方案|架构|调研|Stage\s*1|事实包|证据包|取证|盘点|底稿|切片|探路|选型", re.I
)
_REWORK_OPS_HINT_RE = re.compile(
    r"运维|巡检|清理|部署|发布|推送|(?<![A-Za-z0-9])CI(?![A-Za-z0-9])|收口|交付|压测|灰度|健康|回读|终态",
    re.I,
)
_REWORK_GOV_HINT_RE = re.compile(
    r"治理|规则|台账|流程|文档|跟踪|分工|复盘|汇报|协调|规范|检查|守则|策略", re.I
)


def classify_rework_candidates(candidates, stage_durations=None):
    """Split keyword candidates into real coding rework (linked to 3.4 rework dispatches) vs non-coding noise."""
    stage_items = (stage_durations or {}).get("items") or []
    by_bot_num = {}
    by_num = {}
    for row in stage_items:
        num = row.get("number")
        if num is None:
            continue
        by_bot_num[(row.get("bot"), num)] = row
        by_num.setdefault(num, row)
    stage_available = bool(stage_items)
    coding, non_coding = [], []
    cat_counts = Counter()
    for cand in candidates:
        row = by_bot_num.get((cand.get("bot"), cand.get("number"))) or by_num.get(cand.get("number"))
        stages = (row or {}).get("stages") or {}
        rework_sec = stages.get("rework", 0.0) if row else 0.0
        title = cand.get("title") or ""
        snippet = cand.get("snippet") or ""
        text = f"{title}\n{snippet}"
        rec = dict(cand)
        if row and rework_sec > 0:
            rec["category"] = "编码返工"
            rec["category_reason"] = "已关联 3.4 真实返工调度"
            rec["rework_min"] = rework_sec / 60.0
            coding.append(rec)
            cat_counts["编码返工"] += 1
            continue
        if _REWORK_REVIEW_HINT_RE.search(text) or (row and stages.get("review", 0.0) > 0):
            cat = "评审/审核类"
        elif _REWORK_DESIGN_HINT_RE.search(text) or (row and stages.get("design", 0.0) > 0):
            cat = "设计/规划类"
        elif _REWORK_GOV_HINT_RE.search(text):
            cat = "治理/非编码类"
        elif _REWORK_OPS_HINT_RE.search(text) or (
            row and (stages.get("closeout", 0.0) > 0 or stages.get("other", 0.0) > 0)
        ):
            cat = "运维/交付类"
        elif not stage_available:
            cat = "仅关键词（无 3.4 调度可核）"
        else:
            cat = "仅关键词（无真实返工调度）"
        rec["category"] = cat
        rec["category_reason"] = (
            "3.4 无返工调度（分类据标题/阶段兜底）" if row else "3.4 无该 Item 调度记录"
        )
        rec["rework_min"] = 0.0
        non_coding.append(rec)
        cat_counts[cat] += 1
    return {
        "coding": coding,
        "non_coding": non_coding,
        "cat_counts": dict(cat_counts),
        "total_keyword": len(candidates),
        "coding_count": len(coding),
        "non_coding_count": len(non_coding),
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


def _is_ssot_read_path(path_str):
    p = str(path_str or "").strip()
    if not p or not p.startswith("/"):
        return False
    low = p.lower()
    if any(seg in low for seg in ("/proc/", "/sys/", "/dev/", "node_modules/", "/.git/", "__pycache__/", "/.cache/")):
        return False
    base = Path(p).name
    if not base or len(base) <= 2:
        return False
    ext = Path(base).suffix.lower()
    if ext not in _SSOT_READ_EXTS and base not in _SSOT_READ_BASENAMES:
        return False
    if low.startswith(("/tmp/", "/var/tmp/")):
        return False
    return True


def normalize_tool_error(text):
    """Normalize variable paths/line numbers/timestamps into a stable tool-error pattern + raw snippet."""
    s = str(text or "").strip()
    if not s:
        return "", ""
    raw_snip = re.sub(r"\s+", " ", s)[:200]
    s = re.sub(r"</?tool_use_error>", "", s).strip()
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    if not lines:
        return "", raw_snip
    chosen = lines[0]
    if re.match(r"^Exit code\s+\d+$", lines[0], re.I):
        rest = lines[1:]
        cand = ""
        for ln in rest:
            if ln.startswith(("Next step:", "Usage:", "Options:", "Arguments:", "Valid flags:")):
                continue
            cand = ln
            break
        exc_lines = [x for x in rest if re.match(r"^[A-Za-z_][\w.]*(?:Error|Exception):", x)]
        if exc_lines:
            cand = exc_lines[-1]
        elif rest and rest[0].startswith(("{", "[")):
            try:
                jo = json.loads("\n".join(rest))
                if isinstance(jo, dict):
                    err = jo.get("error")
                    if isinstance(err, dict):
                        cand = str(err.get("message") or err.get("code") or json.dumps(err, ensure_ascii=False))
                    elif err:
                        cand = str(err)
                    elif jo.get("message"):
                        cand = str(jo.get("message"))
            except Exception:
                pass
        chosen = f"{lines[0]}: {cand}" if cand else lines[0]
    m = re.search(r"\[pre_read_guard\]\s*(拦截[^：:，,。\s]+)", s)
    if m:
        chosen = f"PreToolUse:Read hook error: [pre_read_guard] {m.group(1)}"
    if chosen.startswith("API Error:"):
        m2 = re.search(r"\[([A-Z][A-Z0-9_]+)\]", s)
        if m2:
            chosen = f"API Error: [{m2.group(1)}]"
    chosen = re.sub(r"https?://\S+", "<url>", chosen)
    chosen = re.sub(
        r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
        "<uuid>", chosen,
    )
    chosen = re.sub(
        r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?",
        "<ts>", chosen,
    )
    chosen = re.sub(r"(?:/[A-Za-z0-9_.\-]+){2,}", "<path>", chosen)
    chosen = re.sub(r"\b\d[\d,]*(?:\.\d+)?\b", "<N>", chosen)
    chosen = re.sub(r"\s+", " ", chosen).strip()
    if re.match(r"^Exit code <N>:\s*total <N>(?:\s|$)", chosen):
        return "", raw_snip
    return chosen[:180], raw_snip


def parse_implicated_bots(raw_text):
    names = "|".join(re.escape(x) for x in ALERT_BOT_NAMES if x)
    if not names:
        return []
    name_re = re.compile(r"(?<![A-Za-z0-9_])(" + names + r")(?![A-Za-z0-9_])")
    found = set()
    for line in str(raw_text or "").splitlines():
        m = re.search(r"(?:^|\s)(?:涉事\s*)?bot\s*[：:]\s*(.+)$", line.strip(), re.I)
        if not m:
            continue
        seg = m.group(1)
        seg = re.split(r"[；;。]", seg, maxsplit=1)[0]
        found.update(name_re.findall(seg))
    return sorted(found)


def _load_session_bot_map(bot_states=None):
    """Map Worker/agent session IDs back to their owning Bot via Orca chat/dispatch metadata."""
    chat_to_bot = {}
    for state in bot_states or []:
        b = state.get("bot") if isinstance(state, dict) else None
        if not b:
            continue
        for chat in state.get("chats") or []:
            cid = chat.get("id") if isinstance(chat, dict) else None
            if cid:
                chat_to_bot[cid] = b
    parent_map = {}
    if ORCHESTRATION_DB and os.path.exists(ORCHESTRATION_DB):
        try:
            con = _open_orca_sqlite_ro(ORCHESTRATION_DB)
            try:
                rows = con.execute(
                    "SELECT assignee_orca_session_id, creator_orca_session_id FROM dispatch_contexts "
                    "WHERE assignee_orca_session_id IS NOT NULL AND creator_orca_session_id IS NOT NULL"
                ).fetchall()
            finally:
                con.close()
            for child, parent in rows:
                if child and parent:
                    parent_map.setdefault(child, set()).add(parent)
        except Exception:
            parent_map = {}
    out = {}
    for sid in set(parent_map) | set(chat_to_bot):
        cur_set = {sid}
        seen = set()
        resolved = None
        for _ in range(10):
            nxt = set()
            for cur in cur_set:
                if cur in seen:
                    continue
                seen.add(cur)
                if cur in chat_to_bot:
                    resolved = chat_to_bot[cur]
                    break
                nxt.update(parent_map.get(cur, ()))
            if resolved or not nxt:
                break
            cur_set = nxt
        if resolved:
            out[sid] = resolved
    return out


def _load_native_chat_map(db_path=None):
    """Map Claude native session IDs (.jsonl stems) to Orca chat IDs from agent-session-domain.db."""
    resolved_db = AGENT_SESSION_DB if db_path is None else db_path
    out = {}
    if not resolved_db or not os.path.exists(resolved_db):
        return out
    try:
        con = _open_orca_sqlite_ro(resolved_db)
        try:
            rows = con.execute(
                "SELECT session_id, record_json FROM agent_session_records "
                "WHERE session_id IS NOT NULL AND record_json IS NOT NULL"
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return out
    for chat_id, raw in rows:
        if not chat_id or not raw:
            continue
        try:
            rec = json.loads(raw)
        except Exception:
            continue
        for link in rec.get("providerHandleChain") or []:
            if not isinstance(link, dict):
                continue
            handle = link.get("handle") or {}
            native = handle.get("sessionId") if isinstance(handle, dict) else None
            if native:
                out[str(native)] = str(chat_id)
    return out


def _classify_overload_session(sid, chat_meta, refused_meta):
    if refused_meta:
        return (
            "refused 僵尸会话",
            "建议新开 chat 换新并清理/归档旧会话（cleanup 被拒：核查 running workers / unread mail / 未回复请求）",
        )
    if chat_meta and chat_meta.get("closed"):
        return "已关闭会话", "建议归档/清理"
    if chat_meta:
        return "真活跃长会话", "建议按 extract_handoff_card.py 交割后新开 chat 换新"
    return "历史/未知状态会话", "建议核查会话状态，归档或新开 chat 换新"


def load_cleanup_refused_state(path=None):
    p = Path(path) if path is not None else CLEANUP_STATE_PATH
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    refused = data.get("refused_chats") if isinstance(data, dict) else None
    return refused if isinstance(refused, dict) else {}


def collect_context_noise(date_str, bot_states=None, refused_state_path=None, native_chat_map=None):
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
    chat_meta = {}
    for state in bot_states or []:
        b_lbl = state.get("bot") if isinstance(state, dict) else None
        for chat in ((state.get("chats") or []) if isinstance(state, dict) else []):
            cid = chat.get("id") if isinstance(chat, dict) else None
            if cid:
                chat_meta[cid] = {
                    "bot": b_lbl or "",
                    "title": chat.get("subject") or chat.get("title") or "",
                    "closed": bool(chat.get("closed")),
                    "lastActivityAt": chat.get("lastActivityAt"),
                }
    session_bot_map = _load_session_bot_map(bot_states)
    native_chat_map = _load_native_chat_map() if native_chat_map is None else native_chat_map
    refused_state = load_cleanup_refused_state(refused_state_path)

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
    # Cross-Bot SSOT candidate telemetry (target day, Bot + Worker sessions)
    ssot_reads = {}
    ssot_errors = {}
    overload_sessions = []
    overload_worker_count = 0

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
            session_bot = bot_name or session_bot_map.get(native_chat_map.get(jf.stem) or jf.stem)

            has_day_row = False
            session_title = ""
            got_first = False
            max_in_sess = 0
            compact_cnt = 0
            seen_tids = set()
            seen_error_ids = set()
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
                                not session_title
                                and ('"custom-title"' in line or '"agent-name"' in line)
                            )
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
                        if not session_title and obj.get("type") in ("custom-title", "agent-name"):
                            t_val = str(obj.get("customTitle") or obj.get("agentName") or "").strip()
                            if t_val:
                                session_title = t_val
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
                                                imp = parse_implicated_bots(raw_u)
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
                                            if row_today and _is_ssot_read_path(fp_str):
                                                rrec = ssot_reads.get(fp_str)
                                                if rrec is None:
                                                    rrec = {"reads": 0, "sessions": set(), "bots": set()}
                                                    ssot_reads[fp_str] = rrec
                                                rrec["reads"] += 1
                                                rrec["sessions"].add(jf.stem)
                                                if session_bot:
                                                    rrec["bots"].add(session_bot)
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
                                    rc = blk.get("content", "")
                                    if isinstance(rc, list):
                                        text_s = "\n".join(
                                            str(b.get("text") or "")
                                            for b in rc
                                            if isinstance(b, dict) and b.get("type") == "text"
                                        )
                                        if not text_s:
                                            text_s = json.dumps(rc, ensure_ascii=False)
                                    elif isinstance(rc, str):
                                        text_s = rc
                                    else:
                                        text_s = json.dumps(rc, ensure_ascii=False)
                                    if bool(blk.get("is_error")) or "<tool_use_error>" in text_s:
                                        if not tid or tid not in seen_error_ids:
                                            if tid:
                                                seen_error_ids.add(tid)
                                            pat, rep = normalize_tool_error(text_s)
                                            if pat:
                                                erec = ssot_errors.get(pat)
                                                if erec is None:
                                                    erec = {"count": 0, "sessions": set(), "bots": set(), "rep": rep}
                                                    ssot_errors[pat] = erec
                                                erec["count"] += 1
                                                erec["sessions"].add(jf.stem)
                                                if session_bot:
                                                    erec["bots"].add(session_bot)
                                                if not erec["rep"]:
                                                    erec["rep"] = rep
                                    meta = id_map.get(tid)
                                    if meta and meta[0] == "Read":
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
            if has_day_row and sz_mb > SESSION_REDLINE_MB:
                if bot_name is not None:
                    chat_id = native_chat_map.get(jf.stem) or jf.stem
                    cm = chat_meta.get(chat_id) or chat_meta.get(jf.stem) or {}
                    rm = refused_state.get(chat_id) or refused_state.get(jf.stem)
                    status_lbl, action_lbl = _classify_overload_session(jf.stem, cm, rm)
                    overload_sessions.append({
                        "bot": bot_name,
                        "sid": jf.stem,
                        "sid_short": jf.stem[:10],
                        "size_mb": sz_mb,
                        "compacts": compact_cnt,
                        "title": (rm or {}).get("title") or cm.get("title") or session_title or "(无标题)",
                        "status": status_lbl,
                        "action": action_lbl,
                    })
                else:
                    overload_worker_count += 1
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
    ssot_co_read = []
    for path_str, rec in ssot_reads.items():
        if len(rec["sessions"]) >= SSOT_MIN_SESSIONS or len(rec["bots"]) >= SSOT_MIN_SESSIONS:
            ssot_co_read.append({
                "path": path_str,
                "reads": rec["reads"],
                "sessions": len(rec["sessions"]),
                "bots": sorted(rec["bots"]),
            })
    ssot_co_read.sort(key=lambda x: (-x["reads"], -x["sessions"], x["path"]))
    ssot_co_read = ssot_co_read[:SSOT_CO_READ_TOP_N]
    ssot_tool_errors = []
    for pattern, rec in ssot_errors.items():
        if len(rec["sessions"]) >= SSOT_MIN_SESSIONS:
            ssot_tool_errors.append({
                "pattern": pattern,
                "count": rec["count"],
                "sessions": len(rec["sessions"]),
                "bots": sorted(rec["bots"]),
                "representative": rec["rep"],
            })
    ssot_tool_errors.sort(key=lambda x: (-x["count"], -x["sessions"], x["pattern"]))
    ssot_tool_errors = ssot_tool_errors[:SSOT_ERROR_TOP_N]
    status_order = {"真活跃长会话": 0, "refused 僵尸会话": 1, "已关闭会话": 2, "历史/未知状态会话": 3}
    overload_sessions.sort(key=lambda r: (status_order.get(r["status"], 9), -r["size_mb"], r["sid"]))
    overload_summary = {
        "total": len(overload_sessions),
        "active": sum(1 for r in overload_sessions if r["status"] == "真活跃长会话"),
        "refused": sum(1 for r in overload_sessions if r["status"].startswith("refused")),
        "closed": sum(1 for r in overload_sessions if r["status"] in ("已关闭会话", "历史/未知状态会话")),
        "worker_over5mb": overload_worker_count,
    }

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
        "ssot_co_read": ssot_co_read,
        "ssot_tool_errors": ssot_tool_errors,
        "overload_sessions": overload_sessions,
        "overload_summary": overload_summary,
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


def _model_tier_share(csv_data, by_me):
    cost_by_fam = Counter()
    calls_by_fam = Counter()
    available = (
        bool(csv_data.get("ok"))
        and csv_data.get("source") != "unavailable"
        and not csv_data.get("cost_unavailable")
    )
    if available:
        for key, st in (csv_data.get("by_model") or {}).items():
            mod = str(key).split("/", 1)[-1]
            fam = _model_family(mod)
            cost_by_fam[fam] += st.get("cost", 0.0)
            calls_by_fam[fam] += st.get("calls", 0)
    else:
        for (mod, _eff), st in (by_me or {}).items():
            fam = _model_family(mod)
            calls_by_fam[fam] += st.get("calls", 0)
    return cost_by_fam, calls_by_fam, available


def _aggregate_family_drop_causes(fam_split):
    dc = Counter()
    dct = Counter()
    for fb in (fam_split or {}).values():
        if isinstance(fb, dict):
            dc.update(fb.get("drop_causes") or {})
            dct.update(fb.get("drop_cause_tokens") or {})
    return dc, dct


def render_cache_rebuild_section(cw_split):
    cw_split = cw_split or {}
    cw_tot = cw_split.get("turn1", 0) + cw_split.get("append", 0) + cw_split.get("rebuild", 0)
    fam_split = cw_split.get("fam_split") or {}
    all_dc, all_dct = _aggregate_family_drop_causes(fam_split)
    all_drop_tot = sum(all_dc.values())
    lines = ["", f"### 6.5 当日缓存重建与骤降拆解（`gpt` `cache_write` + `{MODEL_FAMILY_GEMINI}` 未命中 `in` 同步统计）"]
    if cw_tot > 0:
        t1, ap, rb = cw_split["turn1"], cw_split["append"], cw_split["rebuild"]
        top_rb_mod = ", ".join(
            f"`{m}` {v/1e6:.2f}M" for m, v in cw_split["rebuild_by_model"].most_common(3)
        ) or "(none)"
        mx_cw, mx_mod, mx_gap = cw_split["max_rebuild"]
        drop_tot = cw_split["rebuild_cr_drop"]
        lines.extend([
            f"- 总 `cache_write`：**{cw_tot/1e6:.2f}M tok**（Turn-1 冷启 `{t1/1e6:.2f}M` / {t1*100/cw_tot:.1f}% · 正常增量 `{ap/1e6:.2f}M` / {ap*100/cw_tot:.1f}% · **中途重建 `{rb/1e6:.2f}M` / {rb*100/cw_tot:.1f}%**）",
            f"- 中途重建（单次 `≥15k`）：共 **{cw_split['rebuild_cnt']} 次**（缓存骤降 `{drop_tot}` 次 · 单轮巨型新增 `{cw_split['rebuild_huge_new']}` 次）；模型分布：{top_rb_mod}",
            f"- 单次最大重建：**{mx_cw:,} tok**（`{mx_mod}`，距上轮间隔 `{mx_gap}s`）" if mx_cw else "- 单次最大重建：0",
        ])
    else:
        lines.append("- 当日无显式 `cache_write` 记录")
    if all_drop_tot > 0:
        lines.append(
            "- 全模型缓存骤降归因（从 `gpt`/`" + MODEL_FAMILY_GEMINI + "`/`" + MODEL_FAMILY_DEEPSEEK +
            "` 模型族聚合；互斥，按序命中）：`MODEL_SWITCH` > `POOL_FLIP` > `COMPACT_REBUILD` > "
            "`TTL_EXPIRED` > `PREFIX_MUTATED` > `SAME_PREFIX_OTHER`；"
            "`MODEL_SWITCH` 比较请求 `model`（避免同模型跨池 served 名不同误判），"
            "`POOL_FLIP` 比较 `provider`/`providerAccount`，`PREFIX_MUTATED` 比较 `up_parts.system/tools`。"
        )
        for cause, desc in (
            ("MODEL_SWITCH", "相邻轮次请求模型变化（`model` 优先）"),
            ("POOL_FLIP", f"相邻轮次池/账号变化（`provider`/`providerAccount`，如 {TEAM_POOL_PROVIDER} ↔ {PRIMARY_PROVIDER}）"),
            ("COMPACT_REBUILD", "命中同会话 .jsonl compact_boundary"),
            ("TTL_EXPIRED", "同模型同池相邻轮次间隔 >300s"),
            ("PREFIX_MUTATED", "同模型同池间隔 ≤300s 且 `up_parts.system/tools` 变化"),
            ("SAME_PREFIX_OTHER", "同模型同池间隔 ≤300s 且 `up_parts` 未见变化"),
        ):
            cnt = all_dc.get(cause, 0)
            tok = all_dct.get(cause, 0)
            pct = cnt * 100.0 / all_drop_tot
            lines.append(f"  - `{cause}`（{desc}）：**{cnt} 次**（{pct:.1f}%），重写 `{tok/1e6:.2f}M tok`")
    else:
        lines.append("- 全模型缓存骤降归因：0 次")
    lines.extend([
        "",
        f"- **`gpt` vs `{MODEL_FAMILY_GEMINI}`（及 `{MODEL_FAMILY_DEEPSEEK}`）中途缓存重建/骤降对照**（`gpt` 计 `cache_write`，`{MODEL_FAMILY_GEMINI}`/`{MODEL_FAMILY_DEEPSEEK}` 因 `cache_write=0` 计未命中 `in ≥15k`）：",
        "| 模型族 | 计费口径 | Turn-1 冷启 | 中途重建 `≥15k` | 缓存骤降 `cr_drop` | `MODEL_SWITCH` | `POOL_FLIP` | `TTL_EXPIRED` | `COMPACT_REBUILD` | `PREFIX_MUTATED` | `SAME_PREFIX_OTHER` | 单轮巨型新增 | 单次最大重建 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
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
            f"**{fb['rebuild_cr_drop']}次** | {f_dc.get('MODEL_SWITCH', 0)} | {f_dc.get('POOL_FLIP', 0)} | "
            f"{f_dc.get('TTL_EXPIRED', 0)} | {f_dc.get('COMPACT_REBUILD', 0)} | "
            f"{f_dc.get('PREFIX_MUTATED', 0)} | {f_dc.get('SAME_PREFIX_OTHER', 0)} | "
            f"{fb['rebuild_huge_new']} | {f_mx} |"
        )
    return lines


def render_three_dimension_overview(
    date_str, csv_data, total_usage, by_me, hit_pct_val, north_star, cw_split,
    stage_durations, noise, anomalies, rework_class,
    interaction_e2e=None, task_e2e=None, help_probes=None,
):
    lines = ["", "## 0. 三维度指标总览（成本 / 工作效率 / 效果）"]
    source = csv_data.get("source") or "unavailable"
    cost_ok = bool(csv_data.get("ok")) and source != "unavailable" and not csv_data.get("cost_unavailable")
    total_cost = csv_data.get("total_cost", 0.0) if cost_ok else None
    src_note = "Magpie CSV" if source == "magpie_csv" else (
        "降级估算·非 Magpie CSV" if source == "usage_fallback" else "采集失败/不可用"
    )
    if cost_ok and total_cost is not None:
        team_cost = csv_data.get("team_pool_cost", 0.0)
        personal_cost = csv_data.get("personal_pool_cost", 0.0)
        if personal_cost <= 0 and total_cost > 0 and team_cost > 0:
            personal_cost = max(0.0, total_cost - team_cost)
        team_pct = team_cost * 100.0 / total_cost if total_cost > 0 else 0.0
        personal_pct = personal_cost * 100.0 / total_cost if total_cost > 0 else 0.0
        cost_line = (
            f"- 当日总费用：**${total_cost:.2f}**（数据源：{src_note}） · "
            f"个人池 `{PRIMARY_PROVIDER}`：${personal_cost:.2f}（{personal_pct:.1f}%） · "
            f"团队池 `{TEAM_POOL_PROVIDER}`：${team_cost:.2f}（{team_pct:.1f}%）"
        )
    else:
        cost_line = (
            f"- 当日总费用：**N/A（成本采集失败/不可用，见顶部警告）**（数据源：{src_note}） · "
            "个人池/团队池占比：N/A"
        )
    lines.extend(["", "### 0.1 一、成本（Token 账单与北极星）", cost_line])
    hit_str = f"{hit_pct_val:.2f}%" if (total_usage.get("in", 0) + total_usage.get("cw", 0) + total_usage.get("cr", 0)) else "N/A"
    dc, dct = _aggregate_family_drop_causes((cw_split or {}).get("fam_split") or {})
    drop_tot = sum(dc.values())
    if drop_tot:
        cause_parts = [
            f"`{k}` {dc.get(k, 0)}次({dct.get(k, 0)/1e6:.2f}M)"
            for k in ("MODEL_SWITCH", "POOL_FLIP", "COMPACT_REBUILD", "TTL_EXPIRED", "PREFIX_MUTATED", "SAME_PREFIX_OTHER")
            if dc.get(k, 0) > 0
        ]
        drop_str = f"**{drop_tot} 次**；主因：" + " / ".join(cause_parts)
        flip_vs_prefix = f"`POOL_FLIP`={dc.get('POOL_FLIP', 0)} vs `PREFIX_MUTATED`={dc.get('PREFIX_MUTATED', 0)}"
    else:
        drop_str = "0 次"
        flip_vs_prefix = "`POOL_FLIP`=0 vs `PREFIX_MUTATED`=0"
    lines.append(f"- 整体缓存命中率：**{hit_str}** · 中途缓存骤降：{drop_str}（{flip_vs_prefix}）")
    if cost_ok and north_star.get("usd_per_done") is not None:
        usd_done = f"**${north_star['usd_per_done']:.2f}/Item**"
    else:
        usd_done = "**N/A**"
    lines.append(
        f"- 北极星效率：`$/Done Item` = {usd_done}（Done **{north_star.get('tot_done', 0)}** 项 · "
        f"新建 {north_star.get('tot_created', 0)} · 取消 {north_star.get('tot_canceled', 0)} · 在途 {north_star.get('tot_active', 0)}）"
    )
    cost_by_fam, calls_by_fam, fam_cost_ok = _model_tier_share(csv_data, by_me)
    if cost_by_fam or calls_by_fam:
        call_tot = sum(calls_by_fam.values()) or 1
        cost_tot = sum(cost_by_fam.values()) or 1.0
        parts = []
        for fam in sorted(set(cost_by_fam) | set(calls_by_fam), key=lambda x: (-cost_by_fam.get(x, 0), -calls_by_fam.get(x, 0))):
            if fam_cost_ok and cost_by_fam:
                parts.append(
                    f"`{fam}` 成本 {cost_by_fam.get(fam, 0.0)*100.0/cost_tot:.1f}% / 调用 {calls_by_fam.get(fam, 0)*100.0/call_tot:.1f}%"
                )
            else:
                parts.append(f"`{fam}` 调用 {calls_by_fam.get(fam, 0)*100.0/call_tot:.1f}%（成本不可用）")
        lines.append("- 模型 tier 占比：" + "；".join(parts))
    else:
        lines.append("- 模型 tier 占比：N/A（无模型用量记录）")

    lines.extend(["", "### 0.2 二、工作效率（工作热点时长、阻塞与 SSOT 共性）"])
    lines.extend(_render_overview_e2e_lines(interaction_e2e, task_e2e, help_probes))
    stg = (stage_durations or {}).get("stages") or {}
    stage_parts = []
    for key in STAGE_ORDER:
        s = stg.get(key) or {}
        stage_parts.append(
            f"{STAGE_LABELS[key]} {_fmt_stage_min(s.get('total_sec'))}分({s.get('pct', 0.0):.1f}%)"
        )
    lines.append(
        f"- 阶段耗时分布（有效终态 **{stage_durations.get('settled_count', 0)} 条** / Item **{stage_durations.get('item_count', 0)} 个**，"
        f"累计有效活跃 **{_fmt_stage_min(stage_durations.get('total_active_sec'))} 分**；"
        f"已剔除假账/无有效执行 **{stage_durations.get('filtered_count', 0)} 条** / "
        f"{_fmt_stage_min((stage_durations.get('filtered_system_wake_sec', 0.0) + stage_durations.get('filtered_failed_no_exec_sec', 0.0)))} 分）："
        + " / ".join(stage_parts)
    )
    top_items = (stage_durations or {}).get("items") or []
    if top_items:
        hot = "；".join(
            f"#{r.get('number')}({r.get('bot')}, {_fmt_stage_min(r.get('worker_total_sec'))}分)"
            for r in top_items[:3]
        )
        rc_ratio = stage_durations.get("review_code_ratio")
        rc_txt = f"{rc_ratio:.2f}" if isinstance(rc_ratio, (int, float)) else "N/A"
        lines.append(
            f"- 工作热点 Top 3 Item：{hot} · 审核/编码耗时比={rc_txt} · "
            f"返工耗时占比={stage_durations.get('rework_share_pct', 0.0):.1f}%"
        )
    else:
        lines.append("- 工作热点：无有效阶段耗时数据")
    sl = (anomalies or {}).get("stalled_live") or {}
    sl_txt = (
        f"实时死锁扫描 `findingCount={sl.get('findingCount', 0)}`（scanned={sl.get('scannedWaitingItems', 0)}, errors={len(sl.get('errors') or [])}）"
        if sl.get("ok") else f"实时死锁扫描失败（{sl.get('error', 'unknown')}）"
    )
    lines.append(
        f"- 阻塞/空转：{sl_txt} · 当日空转告警触发 **{len(noise.get('stalled_alerts') or [])} 次** · "
        f"运行中调度 {stage_durations.get('running_count', 0)} 条 · Owner 纠偏 {len(noise.get('owner_corrections') or [])} 条"
    )
    ov = noise.get("overload_summary") or {}
    lines.append(
        f"- 跨 Bot SSOT 共性候选：共读文件 **{len(noise.get('ssot_co_read') or [])} 个** · "
        f"高频工具错误 **{len(noise.get('ssot_tool_errors') or [])} 类**；"
        f">5MB 单 Bot 超载会话 **{ov.get('total', 0)} 个**"
        f"（真活跃 {ov.get('active', 0)} / refused 僵尸 {ov.get('refused', 0)} / 已关闭或历史 {ov.get('closed', 0)}；"
        f"另有 Worker >5MB 会话 {ov.get('worker_over5mb', 0)} 个）"
    )

    lines.extend(["", "### 0.3 三、效果（返工与工作质量）"])
    rc = rework_class or {}
    lines.append(
        f"- 返工率/编码返工候选：3.4 返工耗时占比 **{stage_durations.get('rework_share_pct', 0.0):.1f}%** · "
        f"已关联真实返工调度的编码返工候选 **{rc.get('coding_count', 0)} 项**；"
        f"关键词候选共 {rc.get('total_keyword', 0)} 项，其中非编码/运维/治理/仅关键词 **{rc.get('non_coding_count', 0)} 项**已分离"
    )
    rl = (stage_durations or {}).get("review_levels") or {}
    lines.append(
        f"- Review 覆盖：审核调度 **{stage_durations.get('review_dispatches', 0)} 条** · 覆盖 Item **{stage_durations.get('review_items', 0)} 个**"
        f"（覆盖率 **{stage_durations.get('review_coverage_pct', 0.0):.1f}%**） · 分层："
        f"L1 {rl.get('L1', {}).get('dispatches', 0)} 条 / L2 {rl.get('L2', {}).get('dispatches', 0)} 条 / "
        f"L3 {rl.get('L3', {}).get('dispatches', 0)} 条 / 未标注 {rl.get('unlabeled', {}).get('dispatches', 0)} 条"
    )
    lines.append(
        f"- 逃逸/回归概览：外部打回 **{len(north_star.get('external_rejects') or [])} 项** · "
        f"Done 重开 **{len(north_star.get('reopened_items') or [])} 项** · 当日取消 **{len(north_star.get('canceled_items') or [])} 项** · "
        f"单 Item ≥2 次返工事件 **{len(north_star.get('multi_event_rework') or [])} 项** · "
        f"同 MR 多次返工 **{len(north_star.get('multi_rework_mrs') or [])} 个**"
    )
    return lines


def render_ssot_and_overload(noise):
    lines = [
        "",
        "### 6.9 跨 Bot 上下文共性提取（SSOT 候选）",
        f"- 扫描范围：同日 {len(BOTS)} Bot（{'/'.join(BOTS)}）与 Worker `.jsonl` 会话日志（流式逐行 + 当日时间窗过滤）；"
        "共读仅统计标准 `Read` tool_use 的真实文件/脚本/文档路径（排除临时短路径与缓存噪音）；"
        "工具错误按路径/行号/时间戳/UUID 等变量归一化后跨会话聚合。",
        "",
        f"#### 6.9.1 高频共读文件 Top {SSOT_CO_READ_TOP_N}（≥2 独立会话或 ≥2 Bot）",
        "| # | 文件路径 | 总 Read 次数 | 涉及 Bot | 独立会话数 |",
        "|---:|---|---:|---|---:|",
    ]
    co_reads = noise.get("ssot_co_read") or []
    if co_reads:
        for idx, r in enumerate(co_reads, 1):
            bots = "、".join(r.get("bots") or []) or "Worker/未归属"
            p = str(r.get("path") or "").replace("|", "\\|")
            lines.append(f"| {idx} | `{p}` | {r.get('reads', 0)} | {bots} | {r.get('sessions', 0)} |")
    else:
        lines.append("| - | (无跨会话共读文件) | 0 | - | 0 |")
    lines.extend([
        "",
        f"#### 6.9.2 高频重复工具错误/踩坑模式 Top {SSOT_ERROR_TOP_N}（归一化后跨 ≥2 会话）",
        "| # | 归一化错误模式 | 出现次数 | 涉及 Bot | 会话数 | 代表性错误摘要 |",
        "|---:|---|---:|---|---:|---|",
    ])
    errs = noise.get("ssot_tool_errors") or []
    if errs:
        for idx, e in enumerate(errs, 1):
            bots = "、".join(e.get("bots") or []) or "Worker/未归属"
            pat = str(e.get("pattern") or "").replace("|", "\\|")
            rep = str(e.get("representative") or "").replace("|", "\\|").replace("\n", " ")[:180]
            lines.append(
                f"| {idx} | `{pat}` | {e.get('count', 0)} | {bots} | {e.get('sessions', 0)} | {rep} |"
            )
    else:
        lines.append("| - | (无跨会话重复工具错误) | 0 | - | 0 | - |")
    lines.extend([
        "- 说明：6.9.1/6.9.2 为 SSOT / Skill 沉淀候选，供 Stage 2 判断是否下沉共享规则或技能。",
        "",
        "### 6.10 单 Bot 超载预警清单（>5MB 活跃会话）",
    ])
    ov = noise.get("overload_summary") or {}
    lines.append(
        f"- 同日活跃 `>5MB` 单 Bot 会话：**{ov.get('total', 0)} 个**（真活跃长会话 **{ov.get('active', 0)}** · "
        f"`refused` 僵尸会话 **{ov.get('refused', 0)}** · 已关闭/历史会话 **{ov.get('closed', 0)}**）；"
        f"另有 Worker >5MB 会话 {ov.get('worker_over5mb', 0)} 个（随任务收尾，不纳入单 Bot 清单）。"
    )
    lines.extend([
        "| Bot | 会话标题 | 会话 ID | 文件大小 MB | 压缩次数 | 状态 | 建议动作 |",
        "|---|---|---|---:|---:|---|---|",
    ])
    overloads = noise.get("overload_sessions") or []
    if overloads:
        for r in overloads:
            title = str(r.get("title") or "(无标题)").replace("|", "\\|").replace("\n", " ")[:90]
            lines.append(
                f"| {r.get('bot')} | {title} | `{r.get('sid')}` | {r.get('size_mb', 0.0):.2f} | "
                f"{r.get('compacts', 0)} | {r.get('status')} | {r.get('action')} |"
            )
    else:
        lines.append("| - | (无 >5MB 单 Bot 活跃会话) | - | 0.00 | 0 | - | - |")
    return lines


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
    csv_data = load_magpie_csv(args.date)
    cost_available = bool(csv_data.get("ok")) and csv_data.get("source") != "unavailable" and not csv_data.get("cost_unavailable")
    cost_total_usd, _ = build_cost_top10(csv_data, {})
    north_star = collect_north_star(args.date, cost_total_usd if cost_available else 0.0)
    if not cost_available:
        north_star["usd_per_done"] = None
    bot_states, wt_txt, work_txt, tags_found = collect_orca_state(all_items_by_bot=north_star["all_items_by_bot"])
    native_chat_map = _load_native_chat_map()
    noise = collect_context_noise(args.date, bot_states=bot_states, native_chat_map=native_chat_map)
    total, by_me, by_hour, cw_split = parse_usage(args.date, compact_ts_map=noise["compact_ts_map"])
    cost_total_usd, cost_top10 = build_cost_top10(csv_data, noise["sid_role_map"])
    if not cost_available:
        cost_total_usd = 0.0
    team_pool_pct = (csv_data["team_pool_cost"] * 100.0 / cost_total_usd) if (cost_available and cost_total_usd > 0) else 0.0

    if is_today_date:
        _, magpie_sec1, _ = run_cmd([MAGPIE, "usage", "today"], timeout=25)
        sec1_title = "## 1. Magpie `usage today` 官方汇总"
    else:
        magpie_sec1 = format_csv_day_summary(args.date, csv_data)
        sec1_title = f"## 1. Magpie `usage --csv` 目标自然日汇总（{args.date} 00:00–24:00 Asia/Shanghai）"

    _, magpie_quotas, _ = run_cmd([MAGPIE, "quota"], timeout=25)
    anomalies = collect_process_anomalies(args.date, out_path=args.out)
    prev_date, prev_kpi = load_prev_day_kpis(args.date, out_path=args.out)

    hit_pct_val = (total["cr"] * 100.0 / (total["in"] + total["cw"] + total["cr"])) if (total["in"] + total["cw"] + total["cr"]) else 0.0
    usd_per_done_str = f"${north_star['usd_per_done']:.2f}/Item" if north_star["usd_per_done"] is not None else "N/A (0 Done)"
    cost_context = collect_cost_context(csv_data.get("sessions") or {}, bot_states, north_star["all_items_by_bot"])
    item_mr_costs = build_item_mr_costs(csv_data, cost_context)
    stage_durations = collect_stage_durations(args.date, all_items_by_bot=north_star["all_items_by_bot"])
    rework_class = classify_rework_candidates(north_star["candidates"], stage_durations)
    interaction_e2e, help_probes, task_e2e = collect_e2e_bundle(args.date, native_chat_map=native_chat_map)

    if cost_available:
        cost_head_line = (
            f"- `usage.jsonl` 命中行数：{total['calls']} calls · {len(total['sessions'])} sessions · "
            f"errors={total['err']} · 整体缓存命中率={fmt_hit(total)} · "
            f"当日估算总费：**${cost_total_usd:.2f}**（团队池占比 {team_pool_pct:.1f}%）"
        )
    else:
        cost_head_line = (
            f"- `usage.jsonl` 命中行数：{total['calls']} calls · {len(total['sessions'])} sessions · "
            f"errors={total['err']} · 整体缓存命中率={fmt_hit(total)} · "
            "当日估算总费：**N/A（成本采集失败/不可用，见顶部警告）**（团队池占比 N/A）"
        )

    lines = [
        f"# 每日复盘 Stage 1 原始事实包（{args.date}）",
        f"- 采集时间：{dt.datetime.now(SH_TZ).strftime('%Y-%m-%d %H:%M:%S')} (Asia/Shanghai)",
        cost_head_line,
    ]
    lines.extend(format_cost_warning(csv_data))
    lines.extend(render_three_dimension_overview(
        args.date, csv_data, total, by_me, hit_pct_val, north_star, cw_split,
        stage_durations, noise, anomalies, rework_class,
        interaction_e2e=interaction_e2e, task_e2e=task_e2e, help_probes=help_probes,
    ))
    lines.extend([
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
        (
            f"- 单位有效交付成本（`$/Done Item`）：**{usd_per_done_str}**"
            f"（总费 `${cost_total_usd:.2f}` ÷ `{north_star['tot_done']}` Done）"
            if cost_available else
            f"- 单位有效交付成本（`$/Done Item`）：**N/A（成本采集失败/不可用）**"
            f"（Done `{north_star['tot_done']}` 项）"
        ),
        (
            f"- 返工/重开/重判候选 Item：**{len(north_star['candidates'])} 项**（其中已关联 3.4 真实返工调度的编码返工 "
            f"**{rework_class['coding_count']} 项**，非编码/运维/治理/仅关键词 **{rework_class['non_coding_count']} 项**已分离；供 Stage 2 核实并计算 R1 一次通过率）"
        ),
        "",
        "| Bot | 当日新建 | 当日 Done | 当日取消 | 当前在途 | 返工/重开候选 |",
        "|---|---:|---:|---:|---:|---:|",
    ])
    for b in BOTS:
        pb = north_star["per_bot"][b]
        lines.append(
            f"| {b} | {pb['created']} | {pb['done']} | {pb['canceled']} | {pb['active']} | {len(pb['rework_candidates'])} |"
        )
    if north_star["candidates"]:
        lines.extend([
            "",
            "### 2.5.1 当日返工/重开/重判候选列表（已关联 3.4 真实返工调度分类）",
            f"- 分类汇总：关键词候选共 **{rework_class['total_keyword']} 项**；编码返工（3.4 有真实返工调度）**{rework_class['coding_count']} 项**；"
            f"非编码/运维/治理/仅关键词 **{rework_class['non_coding_count']} 项**（"
            + "、".join(f"{k} {v}" for k, v in sorted(rework_class["cat_counts"].items()) if k != "编码返工")
            + "）。",
            "#### 2.5.1a 编码返工候选（3.4 真实返工调度）",
            "| Bot | Item | 状态 | 真实返工(分) | 命中关键词 | 来源 | 标题 / 摘要 |",
            "|---|---:|---|---:|---|---|---|",
        ])
        for c in rework_class["coding"][:30]:
            kws = ", ".join(f"`{k}`" for k in c["keywords"])
            srcs = "/".join(c["sources"])
            desc = c["title"].replace("|", "\\|")
            lines.append(
                f"| {c['bot']} | #{c['number']} | `{c['status']}` | {c.get('rework_min', 0.0):.1f} | {kws} | {srcs} | {desc} |"
            )
        if not rework_class["coding"]:
            lines.append("| - | - | - | - | - | - | 无（关键词候选均无 3.4 真实返工调度） |")
        elif len(rework_class["coding"]) > 30:
            lines.append(f"- （其余 {len(rework_class['coding']) - 30} 项已省略，全量共 {len(rework_class['coding'])} 项）")
        if rework_class["non_coding"]:
            lines.extend([
                "",
                "#### 2.5.1b 非编码/运维/治理/仅关键词候选（已从编码返工表分离）",
                "| Bot | Item | 状态 | 分类 | 命中关键词 | 来源 | 标题 / 摘要 |",
                "|---|---:|---|---|---|---|---|",
            ])
            for c in rework_class["non_coding"][:30]:
                kws = ", ".join(f"`{k}`" for k in c["keywords"])
                srcs = "/".join(c["sources"])
                desc = c["title"].replace("|", "\\|")
                lines.append(
                    f"| {c['bot']} | #{c['number']} | `{c['status']}` | {c['category']} | {kws} | {srcs} | {desc} |"
                )
            if len(rework_class["non_coding"]) > 30:
                lines.append(f"- （其余 {len(rework_class['non_coding']) - 30} 项已省略，全量共 {len(rework_class['non_coding'])} 项）")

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
            f"{in_m} | {cr_m} | {cw_m} | {out_m} | {out_c} | {reas_pct} | {p50} | {p90} | "
            f"{f'${est_usd:.2f}' if cost_available else 'N/A'} |"
        )
        if st["out"] > 0 or est_usd > 0:
            effort_summary_rows.append((_model_family(m), m, e, st["calls"], out_c, reas_pct, p50, est_usd))

    if omitted_calls > 0:
        omitted_cost_str = f"估算 `${omitted_usd:.2f}`" if cost_available else "估算 N/A（成本采集失败/不可用）"
        lines.append(f"- 其余零星调用（`<5 calls` 且 `<$0.50`）：{omitted_calls} calls，{omitted_cost_str}")

    # Compact effort comparison callout for gpt / configured model family aliases
    comp_parts = []
    for fam_tag in ("gpt", MODEL_FAMILY_GEMINI, MODEL_FAMILY_DEEPSEEK):
        f_rows = [r for r in effort_summary_rows if r[0] == fam_tag]
        if f_rows:
            segs = [
                f"`{fam_tag}:{e}`({calls}c, out/c={out_c}, reas={reas_p}, P50={p50}, "
                f"{f'${usd:.2f}/${usd/calls:.4f}/c' if cost_available else 'USD N/A'})"
                for _, _, e, calls, out_c, reas_p, p50, usd in sorted(f_rows, key=lambda x: -x[3])
            ]
            comp_parts.append(f"  - **{fam_tag}**：" + " vs ".join(segs))
    if comp_parts:
        lines.append("- 模型强度对照速览：")
        lines.extend(comp_parts)

    cost_top_heading = (
        f"### 3.2 当日成本 Top 10 归因榜（按 Session × 角色/目录，总计 ≈ `${cost_total_usd:.2f}`）"
        if cost_available else
        "### 3.2 当日成本 Top 10 归因榜（按 Session × 角色/目录，总计 ≈ N/A：成本采集失败/不可用）"
    )
    lines.extend([
        "",
        cost_top_heading,
        "| # | Session | 角色 / 目录 | 主模型 | calls | 估算 USD | 占比 |",
        "|---:|---|---|---|---:|---:|---:|",
    ])
    if not cost_available:
        lines.append("| - | (成本采集失败/不可用) | - | - | 0 | N/A | N/A |")
    elif cost_top10:
        for idx, row in enumerate(cost_top10, 1):
            lines.append(
                f"| {idx} | `{row['sid']}` | {row['role']} | `{row['model']}` | {row['calls']} | ${row['cost']:.2f} | {row['share']:.1f}% |"
            )
    else:
        lines.append("| - | (无记录) | - | - | 0 | $0.00 | 0.0% |")

    lines.extend(render_item_mr_costs(item_mr_costs))
    lines.extend(render_stage_durations(stage_durations))
    lines.extend(render_interaction_e2e(interaction_e2e, help_probes) + render_task_e2e(task_e2e))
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
    lines.extend(render_cache_rebuild_section(cw_split))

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
            ("总费用 (USD)", cost_total_usd if cost_available else None, prev_kpi.get("total_usd"), lambda v: f"${v:.2f}", "", False),
            (TEAM_POOL_LABEL, team_pool_pct if cost_available else None, prev_kpi.get("team_pool_pct"), lambda v: f"{v:.1f}%", "", True),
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
            if curr_v is None:
                p_disp = fval(prev_v) if prev_v is not None else "-"
                lines.append(f"| {lbl} | {p_disp} | N/A（成本采集失败/不可用） | - |")
                continue
            p_str, d_str = _fmt_delta(curr_v, prev_v, fval, unit=unit, pp=is_pp)
            lines.append(f"| {lbl} | {p_str} | {fval(curr_v)}{unit if unit and not fval(curr_v).endswith(unit) else ''} | {d_str} |")
    else:
        lines.append(f"- 未找到前一日 `daily-facts-{prev_date}.md`，跳过环比对比。")

    lines.extend(render_ssot_and_overload(noise))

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
        scost = csv_sessions.get(sid, {}).get("cost", 0.0) if cost_available else None
        scomp = compact_by_sid.get(sid, 0)
        if (cost_available and scost is not None and scost > SPIKE_COST_USD) or scomp >= SPIKE_COMPACT_CNT:
            role = noise["sid_role_map"].get(sid) or f"{csv_sessions.get(sid, {}).get('agent') or 'other'}/ephemeral"
            rec = {"role": role, "sid": sid[:8], "cost": scost, "compacts": scomp}
            spike_sessions.append(rec)
            if role.startswith("Bot:"):
                b_lbl = role.split(":", 1)[1].split("/", 1)[0]
                if b_lbl in BOTS:
                    spike_by_bot[b_lbl].append(rec)
    spike_sessions.sort(key=lambda x: (-(x["cost"] if x["cost"] is not None else -1.0), -x["compacts"]))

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
            cost_disp = f"${sp['cost']:.2f}" if sp.get("cost") is not None else "N/A"
            lines.append(f"  - [{sp['role']} | `{sp['sid']}` | {cost_disp} | 压缩 {sp['compacts']} 次]")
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
            sp_parts = []
            for s in b_sp[:4]:
                cost_txt = f"${s['cost']:.2f}" if s.get("cost") is not None else "N/A"
                sp_parts.append(f"`{s['sid']}`({cost_txt}/压{s['compacts']}次)")
            sf_parts.append("尖峰会话:" + ",".join(sp_parts))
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
