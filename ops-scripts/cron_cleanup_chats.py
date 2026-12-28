#!/usr/bin/env python3
"""Zero-token 6-hour Orca sub-chat cleanup cron gate.


Features:
  - Explicit cron-safe PATH & ORCA_CLI_COMMAND setup
  - Non-blocking flock re-entrancy guard
  - Enforces 5 hard protection redlines with strict fail-safe on CLI/JSON parse errors
  - Enforces cleanup rules (periodic/one-shot runs, bot notify/cron >=30m, cross-bot handoff / project sub-chat / collab / sync >=15m, idle >24h)
  - Removes expired disabled --once automations after >=24h grace, protecting enabled/recurring/Stage2
    registry/active-run entries; corrupt registry fails closed
  - Tracks first_refused_at for refused chats in live state and auto-clears on close/recovery
  - Isolates >24h refused zombies at one admission boundary (read-only diagnostics; never wake/remind refused chats)
  - Sends at most one light long-session reminder per 30m run for truly active non-refused chats
    (.jsonl >5MB, or Home Chat with compacts>=1 and >4MB), 09:00-22:30 CST, per-chat/day dedupe
  - Batch closes <=100 chat IDs per call in --live mode only and aggregates refused reasons
  - Writes structured logs to memory/archive/cron-cleanup.log (0 Token when no alert)
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable



def _load_local_profile() -> dict[str, Any]:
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
_CFG = _PROFILE.get("cleanup") if isinstance(_PROFILE.get("cleanup"), dict) else {}
_COLLECT_CFG = _PROFILE.get("collect") if isinstance(_PROFILE.get("collect"), dict) else {}
_BOTS_MAP = _PROFILE.get("bots") if isinstance(_PROFILE.get("bots"), dict) else {}

HOME = str(_PROFILE.get("home") or os.path.expanduser("~"))
ORCA_ROOT = os.environ.get("ORCA_ROOT") or str(_PROFILE.get("orca_root") or os.path.join(HOME, ".orca"))
UTILITY_BOT_DIR = os.environ.get("ORCA_UTILITY_BOT_DIR") or str(_PROFILE.get("utility_bot_dir") or os.path.join(ORCA_ROOT, "bots", "utility"))
DEFAULT_BOTS = list(_CFG.get("default_bots") or ["utility", "planner", "lead"])
DEFAULT_LOG_FILE = os.environ.get(
    "ORCA_CLEANUP_LOG",
    str(_CFG.get("log_file") or os.path.join(UTILITY_BOT_DIR, "memory", "archive", "cron-cleanup.log")),
)
DEFAULT_LOCK_FILE = "/tmp/orca-cron-cleanup-chats.lock"
DEFAULT_STATE_FILE = os.environ.get(
    "ORCA_CLEANUP_STATE",
    str(_CFG.get("state_file") or os.path.join(ORCA_ROOT, "state", "cron-cleanup-state.json")),
)
CLAUDE_PROJECTS_DIR = os.environ.get("CLAUDE_PROJECTS_DIR") or str(
    _COLLECT_CFG.get("claude_projects_dir") or os.path.join(HOME, ".claude", "projects")
)
AGENT_SESSION_DB = os.environ.get("ORCA_AGENT_SESSION_DB") or str(
    _COLLECT_CFG.get("agent_session_db") or _CFG.get("agent_session_db") or os.path.join(ORCA_ROOT, "agent-session-domain.db")
)
PROFILE_STATE_DB = os.environ.get("ORCA_PROFILE_STATE_DB") or str(_CFG.get("profile_state_db") or os.path.join(ORCA_ROOT, "profiles", "local-default", "profile-state.db"))
ORCHESTRATION_DB = os.environ.get("ORCA_ORCHESTRATION_DB") or str(_CFG.get("orchestration_db") or os.path.join(ORCA_ROOT, "orchestration.db"))
BOT_SESSION_PROJECTS: dict[str, str] = {}
for _src in (_COLLECT_CFG, _PROFILE.get("stage1") if isinstance(_PROFILE.get("stage1"), dict) else {}):
    for _row in (_src.get("bot_dirs") or []):
        if isinstance(_row, (list, tuple)) and len(_row) >= 2:
            _label = str(_row[0])
            _proj = str(_row[2]) if len(_row) >= 3 else re.sub(r"[^A-Za-z0-9]", "-", str(_row[1]))
            if _label and _proj:
                BOT_SESSION_PROJECTS[_label] = _proj
SOURCE_TAG = str(_CFG.get("source_tag") or "cron_cleanup_chats.py")
ORCA_FROM_HANDLE = "cron-cleanup-gate"

CST = dt.timezone(dt.timedelta(hours=8))
SAFE_PATH_DIRS = [
    os.path.join(ORCA_ROOT, "cli", "bin"),
    os.path.join(HOME, ".local", "bin"),
    os.path.join(HOME, ".local", "lib", "node", "bin"),
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
]

ACTIVE_WINDOW_MS = 5 * 60 * 1000         # Redline 3: active within 5 minutes
BOT_COLLAB_IDLE_MS = 15 * 60 * 1000      # Rule 2a: internal collab / sync / tmp idle >= 15 minutes
ONE_SHOT_RUN_IDLE_MS = 30 * 60 * 1000    # Rule 1b: inactive/disabled/one-shot/shell run idle >= 30 minutes
FAST_NOTIFY_IDLE_MS = 30 * 60 * 1000     # Rule 2b: one-way bot notify / cron self-heal idle >= 30 minutes
GENERAL_IDLE_MS = 24 * 60 * 60 * 1000    # Rule 3: idle > 24 hours
AUTOMATION_ONCE_GRACE_MS = 24 * 60 * 60 * 1000
BROADCAST_TITLE_MARKER = "全队事务播报"
DAILY_REVIEW_TITLE_MARKER = "每日全天效率与质量复盘"
BROADCAST_MIN_PROTECT_MS = 2 * 60 * 60 * 1000
REFUSED_ZOMBIE_MS = 24 * 60 * 60 * 1000  # refused > 24h -> read-only zombie isolation
LONG_SESSION_REMINDER_PREFIX = "[长会话轻提醒]"
LONG_SESSION_SIZE_BYTES = 5 * 1024 * 1024
LONG_SESSION_HOME_MIN_BYTES = 4 * 1024 * 1024
LONG_SESSION_COMPACT_MIN = 1
REMINDER_WORK_START_MIN = 9 * 60
REMINDER_WORK_END_MIN = 22 * 60 + 30
CLOSE_BATCH_SIZE = 100
TERMINAL_AUTOMATION_RUN_STATUSES = frozenset(
    {
        "completed",
        "dispatch_failed",
        "skipped_precheck",
        "skipped_missed",
        "skipped_unavailable",
        "skipped_needs_interactive_auth",
    }
)

WORKING_STATES = {"working", "running", "busy", "active"}
CLOSED_ITEM_STATUSES = {"done", "cancelled", "canceled", "closed"}

RUN_SUFFIX_RE = re.compile(r"^(?P<base>.+?)\s+run\s+(?P<num>\d+)\s*$", re.IGNORECASE)
HOURLY_BROADCAST_RE = re.compile(r"^\d{2}:\d{2}\s+全队事务播报")
DAILY_REVIEW_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
ONE_SHOT_OR_SHELL_RUN_RE = re.compile(
    r"(?:SLA|\bDEV\b|复检|复查|回查|回读|检查点|触发壳|单次|一次性|播报|\b(?:Item|MR|PR|Issue)\s*[:#!]?\s*\d+\b)",
    re.IGNORECASE,
)
TIER_TAG_RE = re.compile(r"\[(?:tier|review):[^\]]+\]", re.IGNORECASE)
_BOT_PREFIX_NAMES = [str(x) for x in (_CFG.get("bot_prefix_names") or ["utility", "planner", "lead", "worker", "your owner's agent"])]
BOT_PREFIX_RE = re.compile(r"^(?:" + "|".join(re.escape(x) for x in _BOT_PREFIX_NAMES) + r")\s*:\s*", re.IGNORECASE)
_BOT_HANDOFF_NAMES = [str(x) for x in dict.fromkeys(list(_BOTS_MAP.values()) + _BOT_PREFIX_NAMES + DEFAULT_BOTS) if x and x != "your owner's agent"]
BOT_HANDOFF_PREFIX_RE = re.compile(r"^(" + "|".join(re.escape(x) for x in _BOT_HANDOFF_NAMES) + r")\s*[:：]\s*", re.IGNORECASE)
REVIEW_TAG_RE = re.compile(r"\[review\s*:", re.IGNORECASE)
AGENT_MAIL_RE = re.compile(r"^────\s*From:\s*(?:ORCA_SESSION_ID|STRUCTWORKER_)", re.IGNORECASE)
OWNER_AGENT_PREFIX = "your owner's agent"
BRIDGE_CHAT_PREFIX = "fei" + "shu-bridge:"
BRIDGE_SENDER_ADDRESS = "fei" + "shu-bridge"
HOUSEKEEPING_TEXT_PREFIXES = ("Tidy-up: tidy your memory", "Look around: find what is waiting", "[长会话轻提醒]")
_UTILITY_BOT_NAME = str(_BOTS_MAP.get("utility") or "utility")
_NOTIFY_PREFIX_NAMES = [
    str(x)
    for x in (
        _CFG.get("notify_prefix_names")
        or [_UTILITY_BOT_NAME, "cron-health-patrol", "cron-canary-gate", "cron-cleanup-gate", "ci-watcher"]
    )
    if x
]
FAST_NOTIFY_PREFIX_RE = re.compile(
    r"^(?:(?:" + "|".join(re.escape(x) for x in _NOTIFY_PREFIX_NAMES) + r")|cron-[a-z0-9_-]+)\s*:\s*",
    re.IGNORECASE,
)
ITEM_REF_RE = re.compile(r"\bitem\s*[:#]?\s*(\d+)\b", re.IGNORECASE)
MR_BANG_RE = re.compile(r"(?:^|[^\w])!(\d{2,6})\b")
MR_WORD_RE = re.compile(r"\bMR\s*#?\s*(\d{2,6})\b", re.IGNORECASE)
MR_URL_RE = re.compile(r"/merge_requests/(\d+)")

BOT_SYNC_KEYWORDS = (
    "规范同步",
    "规则同步",
    "规则扩展",
    "补充指令",
    "索引化瘦身",
    "复盘自省",
    "复盘征集",
    "复盘事实征集",
    "轻量同步",
)
OWNER_BOTS = set(str(x) for x in (_CFG.get("owner_bots") or ["utility", "planner"]))
INTERNAL_COLLAB_BOTS = set(str(x) for x in (_CFG.get("internal_collab_bots") or ["lead", "worker"]))
PLANNER_BOT = str(_BOTS_MAP.get("planner") or "planner")
OWNER_PROSE_HINTS = ("我", "你", "一下", "么", "吗", "？", "?", "吧", "说来", "好奇", "刚才", "咱们")


def build_cron_env(strip_session_id: bool = False) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("HOME", HOME)
    env.setdefault("TZ", "Asia/Shanghai")
    existing = [p for p in env.get("PATH", "").split(":") if p]
    merged: list[str] = []
    for d in SAFE_PATH_DIRS + existing:
        if d not in merged:
            merged.append(d)
    env["PATH"] = ":".join(merged)
    orca_bin = env.get("ORCA_CLI_COMMAND") or os.path.join(ORCA_ROOT, "cli", "bin", "orca")
    if not os.path.exists(orca_bin):
        orca_bin = "orca"
    env["ORCA_CLI_COMMAND"] = orca_bin
    if strip_session_id:
        for key in list(env.keys()):
            if key in {
                "ORCA_AGENT_SESSION_ID",
                "ORCA_TERMINAL_HANDLE",
                "ORCA_STRUCTURED_SESSION",
                "ORCA_BOT_TOOLS_TOKEN",
            } or key.startswith("CLAUDE_CODE_"):
                env.pop(key, None)
    return env


def get_orca_bin(env: dict[str, str]) -> str:
    return env.get("ORCA_CLI_COMMAND") or os.path.join(ORCA_ROOT, "cli", "bin", "orca")


def run_cmd_default(
    cmd: list[str],
    timeout: int = 45,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return -1, "", str(exc)


def parse_orca_json_output(rc: int, stdout: str, stderr: str, label: str) -> dict[str, Any]:
    if rc != 0:
        raise RuntimeError(f"{label} failed (rc={rc}): {(stderr or stdout).strip()[:300]}")
    if not stdout or not stdout.strip():
        raise RuntimeError(f"{label} returned empty stdout")
    try:
        data = json.loads(stdout)
    except Exception as exc:
        raise RuntimeError(f"{label} returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise RuntimeError(f"{label} returned non-ok payload")
    result = data.get("result")
    if not isinstance(result, dict):
        raise RuntimeError(f"{label} missing result object")
    return result


PARENT_SESSION_RE = re.compile(r"structured-agent-session-([0-9a-f-]{36})", re.IGNORECASE)


def extract_worktree_sessions(
    wt_result: dict[str, Any],
) -> tuple[set[str], set[str], set[str]]:
    """Return (working_session_ids, person_session_ids, automation_session_ids)."""
    worktrees = wt_result.get("worktrees")
    if not isinstance(worktrees, list):
        raise RuntimeError("worktree ps result missing worktrees list")

    working_ids: set[str] = set()
    person_ids: set[str] = set()
    automation_ids: set[str] = set()

    for wt in worktrees:
        if not isinstance(wt, dict):
            continue
        origin_chat_id = str((wt.get("botOwner") or {}).get("originChatSessionId") or "").strip()
        wt_has_working_agent = False
        for ag in wt.get("agents") or []:
            if not isinstance(ag, dict):
                continue
            sid = str(ag.get("orcaSessionId") or "").strip()
            state = str(ag.get("state") or "").lower()
            act_state = str((ag.get("activity") or {}).get("status") or "").lower()
            main_state = str((ag.get("mainAgent") or {}).get("state") or "").lower()
            is_working = (
                state in WORKING_STATES
                or act_state in WORKING_STATES
                or main_state in WORKING_STATES
            )
            if is_working:
                wt_has_working_agent = True
                if sid:
                    working_ids.add(sid)
                parent_pk = str(ag.get("parentPaneKey") or "")
                m_parent = PARENT_SESSION_RE.search(parent_pk)
                if m_parent:
                    working_ids.add(m_parent.group(1))
            if not sid:
                continue
            blr = ag.get("botLatestRequest") or {}
            if isinstance(blr, dict):
                src = str(blr.get("from") or "").lower()
                if src == "person":
                    req_text = str(blr.get("text") or "").strip()
                    if not req_text.startswith(LONG_SESSION_REMINDER_PREFIX):
                        person_ids.add(sid)
                elif src == "automation":
                    automation_ids.add(sid)
        if wt_has_working_agent and origin_chat_id:
            working_ids.add(origin_chat_id)

    return working_ids, person_ids, automation_ids


def normalize_auto_base(name: str) -> str:
    s = TIER_TAG_RE.sub("", name or "").strip()
    return re.sub(r"\s+", " ", s)


def extract_targeted_automation_chats(auto_result: dict[str, Any]) -> set[str]:
    targeted: set[str] = set()
    for a in auto_result.get("automations") or []:
        if not isinstance(a, dict) or not a.get("enabled"):
            continue
        bot_obj = a.get("bot") or {}
        if not isinstance(bot_obj, dict):
            continue
        runs_in = str(bot_obj.get("runsIn") or "")
        if runs_in.startswith("chat:"):
            cid = runs_in.split(":", 1)[1].strip()
            if cid:
                targeted.add(cid)
        elif runs_in == "chat":
            chat_obj = bot_obj.get("chat") or {}
            if isinstance(chat_obj, dict):
                cid = str(chat_obj.get("sessionId") or chat_obj.get("id") or "").strip()
                if cid:
                    targeted.add(cid)
    return targeted


def extract_enabled_recurring_automation_bases(auto_result: dict[str, Any]) -> set[str]:
    """Return normalized names of enabled, non-once (recurring) automations."""
    bases: set[str] = set()
    for a in auto_result.get("automations") or []:
        if not isinstance(a, dict) or not a.get("enabled"):
            continue
        if a.get("once"):
            continue
        base = normalize_auto_base(str(a.get("name") or ""))
        if base:
            bases.add(base)
    return bases


def is_active_recurring_run_base(
    base: str,
    enabled_recurring_auto_bases: set[str] | None,
) -> bool:
    """Return True only when a `run N` base is a real active recurring automation (not one-shot/shell/disabled)."""
    if ONE_SHOT_OR_SHELL_RUN_RE.search(base or ""):
        return False
    if enabled_recurring_auto_bases is None:
        return True
    if base in enabled_recurring_auto_bases:
        return True
    if base.endswith("…"):
        prefix = base[:-1].strip()
        if len(prefix) >= 8 and any(b.startswith(prefix) for b in enabled_recurring_auto_bases):
            return True
    return False


def _resolve_planner_patrol_file(env_vars: tuple[str, ...], cfg_key: str, filename: str) -> str:
    explicit = next((os.environ[k] for k in env_vars if os.environ.get(k)), "") or str(_CFG.get(cfg_key) or "")
    if explicit:
        return os.path.expanduser(explicit)
    stage1_cfg = _PROFILE.get("stage1") if isinstance(_PROFILE.get("stage1"), dict) else {}
    for entry in stage1_cfg.get("bot_dirs") or []:
        if isinstance(entry, (list, tuple)) and len(entry) >= 2 and str(entry[0]) == PLANNER_BOT:
            return os.path.join(str(entry[1]), "patrol", filename)
    return os.path.join(ORCA_ROOT, "bots", "bot", "patrol", filename)

def resolve_stage2_registry_file() -> str:
    return _resolve_planner_patrol_file(("ORCA_STAGE2_REGISTRY_FILE",), "stage2_registry_file", "stage2_registry.json")


def resolve_broadcast_state_file() -> str:
    return _resolve_planner_patrol_file(("BROADCAST_STATE_FILE", "ORCA_BROADCAST_STATE_FILE"), "broadcast_state_file", "hourly_broadcast_state.json")


def _collect_registry_automation_ids(obj: Any, out: set[str]) -> None:
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key in ("id", "stage1_id") and isinstance(val, str) and val.strip():
                out.add(val.strip().lower())
            _collect_registry_automation_ids(val, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_registry_automation_ids(item, out)


def load_stage2_registry_automation_ids(path: str) -> tuple[set[str], str, bool]:
    """Return (ids, warning, corrupt). Missing/corrupt registries are fail-closed."""
    if not path:
        return set(), "stage2_registry_missing: path not configured", False
    if not os.path.exists(path):
        return set(), f"stage2_registry_missing: {path}", False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("registry root is not a JSON object")
    except Exception as exc:
        return set(), f"stage2_registry_corrupt: {path}: {exc}", True
    ids: set[str] = set()
    _collect_registry_automation_ids(data, ids)
    return ids, "", False


def _is_positive_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def _automation_expiry_reference(automation: dict[str, Any]) -> tuple[int | None, str]:
    once = automation.get("once")
    if not isinstance(once, dict) or not once:
        return None, "not_once"
    if automation.get("rrule") not in (None, ""):
        return None, "not_once"
    by = once.get("by")
    if not _is_positive_number(by):
        return None, "once_invalid_expiry"
    refs = [int(by)]
    for key in ("lastRunAt", "updatedAt"):
        val = automation.get(key)
        if val is None:
            continue
        if not _is_positive_number(val):
            return None, f"{key}_invalid"
        refs.append(int(val))
    return max(refs), ""


def cleanup_expired_once_automations(
    automations: list[Any],
    *,
    orca_bin: str,
    now_ms: int,
    live: bool,
    registry_file: str,
    env: dict[str, str],
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> dict[str, Any]:
    """Remove expired, disabled, non-whitelisted --once automations with fail-closed gates."""
    result: dict[str, Any] = {
        "registryFile": registry_file,
        "registryIds": [],
        "registryProtected": [],
        "scanned": len(automations),
        "candidates": [],
        "removed": [],
        "skipped": [],
        "warnings": [],
        "errors": [],
    }
    registry_ids, registry_msg, registry_corrupt = load_stage2_registry_automation_ids(registry_file)
    result["registryIds"] = sorted(registry_ids)
    if registry_corrupt:
        result["errors"].append(registry_msg)
        result["warnings"].append(registry_msg)
    elif registry_msg:
        result["warnings"].append(registry_msg)
    registry_available = not registry_corrupt and not registry_msg
    if not registry_available:
        for a in automations:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("id") or "").strip()
            result["skipped"].append(
                {
                    "id": aid,
                    "name": str(a.get("name") or ""),
                    "reason": "stage2_registry_corrupt" if registry_corrupt else "stage2_registry_missing",
                }
            )
        return result

    for a in automations:
        if not isinstance(a, dict):
            result["skipped"].append({"id": "", "name": "", "reason": "malformed_entry"})
            continue
        aid = str(a.get("id") or "").strip()
        name = str(a.get("name") or "")
        if not aid:
            result["skipped"].append({"id": "", "name": name, "reason": "malformed_entry"})
            continue
        if aid.lower() in registry_ids:
            result["registryProtected"].append(aid)
            result["skipped"].append({"id": aid, "name": name, "reason": "stage2_registry"})
            continue
        if a.get("enabled") is not False:
            result["skipped"].append(
                {
                    "id": aid,
                    "name": name,
                    "reason": "enabled" if a.get("enabled") is True else "enabled_unknown",
                }
            )
            continue
        ref_ms, ref_err = _automation_expiry_reference(a)
        if ref_ms is None:
            result["skipped"].append({"id": aid, "name": name, "reason": ref_err})
            continue
        elapsed_ms = now_ms - ref_ms
        if elapsed_ms < AUTOMATION_ONCE_GRACE_MS:
            result["skipped"].append({"id": aid, "name": name, "reason": "once_grace"})
            continue

        rc, out, err = cmd_runner(
            [orca_bin, "automations", "runs", "--id", aid, "--json"], timeout=30, env=env
        )
        try:
            runs_res = parse_orca_json_output(rc, out, err, f"orca automations runs({aid[:8]})")
            runs = runs_res.get("runs")
            if not isinstance(runs, list):
                raise RuntimeError("automations runs result missing runs list")
        except Exception as exc:
            result["errors"].append(str(exc))
            result["skipped"].append({"id": aid, "name": name, "reason": "runs_unavailable"})
            continue
        active_statuses: list[str] = []
        malformed_run = False
        for run in runs:
            if not isinstance(run, dict):
                malformed_run = True
                break
            status = str(run.get("status") or "").strip().lower()
            if status not in TERMINAL_AUTOMATION_RUN_STATUSES:
                active_statuses.append(status or "unknown")
        if malformed_run:
            result["errors"].append(f"orca automations runs({aid[:8]}) returned malformed run entry")
            result["skipped"].append({"id": aid, "name": name, "reason": "runs_unavailable"})
            continue
        if active_statuses:
            result["skipped"].append(
                {
                    "id": aid,
                    "name": name,
                    "reason": f"active_run:{','.join(sorted(set(active_statuses)))}",
                }
            )
            continue

        candidate = {
            "id": aid,
            "name": name,
            "expiredHours": round(elapsed_ms / 3600000.0, 2),
            "referenceAt": ref_ms,
            "onceBy": int(a["once"]["by"]),
        }
        result["candidates"].append(candidate)
        if not live:
            continue
        rc, out, err = cmd_runner(
            [orca_bin, "automations", "remove", "--id", aid, "--json"], timeout=30, env=env
        )
        try:
            parse_orca_json_output(rc, out, err, f"orca automations remove({aid[:8]})")
        except Exception as exc:
            result["errors"].append(str(exc))
            result["skipped"].append({"id": aid, "name": name, "reason": "remove_failed"})
            continue
        result["removed"].append(candidate)
    return result


def normalize_text(text: str) -> str:
    s = BOT_PREFIX_RE.sub("", text or "")
    s = TIER_TAG_RE.sub("", s)
    s = re.sub(r"\s+", "", s).lower()
    return s


def extract_mr_numbers(text: str) -> set[str]:
    nums: set[str] = set()
    if not text:
        return nums
    for pat in (MR_BANG_RE, MR_WORD_RE, MR_URL_RE):
        for m in pat.finditer(text):
            nums.add(m.group(1))
    return nums


def extract_item_numbers(text: str) -> set[int]:
    nums: set[int] = set()
    if not text:
        return nums
    for m in ITEM_REF_RE.finditer(text):
        try:
            nums.add(int(m.group(1)))
        except ValueError:
            continue
    return nums


def is_open_item(item: dict[str, Any]) -> bool:
    status = str(item.get("status") or "").strip().lower()
    # Fail-safe: unknown/missing status is treated as open.
    return status not in CLOSED_ITEM_STATUSES


def is_broadcast_chat(title: str) -> bool: return BROADCAST_TITLE_MARKER in (title or "")


def periodic_group_key(title: str) -> tuple[str | None, int]:
    """Return (group_key, run_number) for periodic patrol/broadcast chats."""
    t = (title or "").strip()
    if HOURLY_BROADCAST_RE.match(t):
        return "__hourly_broadcast__", 0
    m = RUN_SUFFIX_RE.match(t)
    if m:
        base = normalize_auto_base(m.group("base"))
        return f"run:{base}", int(m.group("num"))
    if DAILY_REVIEW_TITLE_MARKER in t:
        dm = DAILY_REVIEW_DATE_RE.search(t)
        return "__daily_review__", int("".join(dm.groups())) if dm else 0
    return None, 0


def is_fast_notify_chat(title: str) -> bool:
    return bool(FAST_NOTIFY_PREFIX_RE.match((title or "").strip()))


def is_cross_bot_handoff_title(bot: str, title: str) -> bool:
    m = BOT_HANDOFF_PREFIX_RE.match((title or "").strip())
    return bool(m and m.group(1).strip().lower() != (bot or "").strip().lower())


def is_project_subchat_chat(title: str, last_asked: str = "") -> bool:
    t = (title or "").strip()
    if not t or t.lower().startswith(OWNER_AGENT_PREFIX) or t.lower().startswith(BRIDGE_CHAT_PREFIX):
        return False
    if REVIEW_TAG_RE.search(t) or ITEM_REF_RE.search(t):
        return True
    return bool(AGENT_MAIL_RE.match((last_asked or "").strip()))


def _is_bridge_sender(sender: Any) -> bool:
    if not isinstance(sender, dict):
        return False
    party = sender.get("party") if isinstance(sender.get("party"), dict) else {}
    return any(str(v or "").strip().lower().startswith(BRIDGE_SENDER_ADDRESS)
               for v in (sender.get("name"), party.get("address"), party.get("terminalHandle")))


def _journal_message_kind(body: Any) -> str:
    if not isinstance(body, dict):
        return "invalid"
    blocks = body.get("blocks") if isinstance(body.get("blocks"), list) else []
    text = " ".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict)).strip()
    if body.get("origin") == "restart-continuation" or any(text.startswith(p) for p in HOUSEKEEPING_TEXT_PREFIXES):
        return "housekeeping"
    if body.get("typedBy"):
        return "human"
    fr = body.get("from")
    if isinstance(fr, dict) and fr.get("kind") == "agent":
        senders = fr.get("senders") if isinstance(fr.get("senders"), list) else []
        if not senders:
            return "unknown"
        return "human" if any(_is_bridge_sender(s) for s in senders) else "bot_agent"
    if body.get("origin") == "automation-run" or body.get("automationRun"):
        return "automation"
    return "unknown"


def _is_bot_initiated_by_journal(bodies: list[Any]) -> bool:
    kinds = [_journal_message_kind(b) for b in bodies]
    if not kinds or any(k in ("human", "invalid") for k in kinds):
        return False
    non = [k for k in kinds if k != "housekeeping"]
    return bool(non) and non[0] in ("bot_agent", "automation") and all(k in ("bot_agent", "automation") for k in non)


def load_bot_initiated_chat_ids(
    chats: list[dict[str, Any]], *, session_db_path: str | None = None, orch_db_path: str | None = None, profile_db_path: str | None = None
) -> set[str]:
    """Read-only: chat IDs whose native journal first non-housekeeping input is Bot/Agent/Automation with no human participation."""
    cids = list(dict.fromkeys(str(c.get("id") or "").strip() for c in chats
                              if isinstance(c, dict) and c.get("id") and not c.get("closed")))
    cids = [c for c in cids if c]
    if not cids:
        return set()
    rows_by_sid: dict[str, list[Any]] = {}
    try:
        for i in range(0, len(cids), 400):
            batch = cids[i:i + 400]
            ph = ",".join("?" * len(batch))
            rows = _sqlite_rows(session_db_path or AGENT_SESSION_DB,
                f"SELECT session_id, payload_json FROM journal_items WHERE hidden=0 AND kind='message' AND message_role='user' AND session_id IN ({ph}) ORDER BY session_id, sequence, sequence_index, ordinal",
                tuple(batch))
            for sid, pj in rows:
                try:
                    parsed = json.loads(pj)
                    body = parsed.get("body") if isinstance(parsed, dict) else None
                except Exception:
                    body = None
                rows_by_sid.setdefault(str(sid), []).append(body)
    except Exception:
        return set()
    return {cid for cid in cids if _is_bot_initiated_by_journal(rows_by_sid.get(cid, []))}


def is_excluded_from_text_item_protection(title: str) -> bool:
    """Periodic/one-shot runs, one-way bot/cron notifications, sync & tmp chats never get text-based item protection."""
    t = (title or "").strip()
    grp, _ = periodic_group_key(t)
    if grp is not None:
        return True
    if FAST_NOTIFY_PREFIX_RE.match(t):
        return True
    if t.lower().startswith("tmp-"):
        return True
    if any(kw in t for kw in BOT_SYNC_KEYWORDS):
        return True
    return False


def is_owner_participated_chat(
    bot: str,
    chat: dict[str, Any],
    person_session_ids: set[str],
    automation_session_ids: set[str],
) -> bool:
    cid = str(chat.get("id") or "")
    if cid in person_session_ids:
        return True
    if bot not in OWNER_BOTS:
        return False

    title = str(chat.get("title") or "").strip()
    last_asked = str(chat.get("lastAsked") or "").strip()
    grp, _ = periodic_group_key(title)
    if grp is not None:
        return False
    if BOT_PREFIX_RE.match(title) or FAST_NOTIFY_PREFIX_RE.match(title):
        return False
    if title.lower().startswith("tmp-"):
        return False
    if any(kw in title for kw in BOT_SYNC_KEYWORDS):
        return False
    if cid in automation_session_ids:
        return False

    # Plain human message in lastAsked (not agent mail, automatic reminder, or periodic/automation prompt)
    if last_asked and not last_asked.startswith("──── From:") and not last_asked.startswith(LONG_SESSION_REMINDER_PREFIX):
        if not re.match(r"^(?:执行|每\s*\d+|初期|单次|跟进|检查|读取执行卡|\[tier:)", last_asked):
            return True

    # Conversational Owner-initiated thread title on planner/utility
    if any(h in title for h in OWNER_PROSE_HINTS):
        return True
    return False


def build_open_item_index(
    bot: str,
    items: list[dict[str, Any]],
    all_open_item_numbers: set[int],
    chats_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    direct_chat_ids: set[str] = set()
    bot_open_numbers: set[int] = set()
    open_items_meta: list[dict[str, Any]] = []

    for it in items:
        if not isinstance(it, dict) or not is_open_item(it):
            continue
        num = it.get("number")
        if isinstance(num, int):
            bot_open_numbers.add(num)
        chat_obj = it.get("chat") or {}
        cid = str(chat_obj.get("id") or "").strip()
        is_home_item = str(chat_obj.get("kind") or "").lower() == "home"
        if cid:
            direct_chat_ids.add(cid)
        title = str(it.get("title") or "")
        norm_title = normalize_text(title)
        mrs = extract_mr_numbers(title)
        for lk in it.get("links") or []:
            if isinstance(lk, dict) and lk.get("kind") == "url":
                mrs |= extract_mr_numbers(str(lk.get("ref") or ""))
        direct_chat = chats_by_id.get(cid)
        item_chat_act = int((direct_chat or {}).get("lastActivityAt") or 0)
        open_items_meta.append(
            {
                "number": num,
                "chatId": cid,
                "isHome": is_home_item,
                "directChatOpen": bool(direct_chat is not None),
                "chatLastActivityAt": item_chat_act,
                "title": title,
                "normTitle": norm_title,
                "mrs": mrs,
            }
        )

    return {
        "bot": bot,
        "directChatIds": direct_chat_ids,
        "botOpenNumbers": bot_open_numbers,
        "allOpenNumbers": all_open_item_numbers,
        "items": open_items_meta,
    }


def match_open_item_reason(
    bot: str,
    chat: dict[str, Any],
    item_index: dict[str, Any],
    *,
    age_ms: int | None = None,
) -> str | None:
    cid = str(chat.get("id") or "")
    if cid in item_index["directChatIds"]:
        return "open_item_direct_chat"

    title = str(chat.get("title") or "")
    # Never let periodic/one-shot run chats, one-way notifications, cron self-heal, sync or tmp chats
    # inherit permanent protection merely by mentioning an Item or MR number in prose.
    if is_excluded_from_text_item_protection(title):
        return None

    last_asked = str(chat.get("lastAsked") or "")
    chat_act = int(chat.get("lastActivityAt") or 0)
    norm_chat_title = normalize_text(title)
    is_stale = age_ms is not None and age_ms > GENERAL_IDLE_MS

    # Only match open items owned by THIS bot (never cross-protect another bot's unrelated sub-chat).
    chat_mrs = extract_mr_numbers(title)
    ref_nums = extract_item_numbers(title) | extract_item_numbers(last_asked)

    for meta in item_index["items"]:
        it_num = meta["number"]
        it_norm = meta["normTitle"]
        missing_or_home = meta["isHome"] or (not meta["directChatOpen"])
        is_newer_rollover = (not is_stale) and (chat_act >= meta["chatLastActivityAt"])

        # Direct title overlap for an active dedicated project main chat / rolled-over item chat
        if len(it_norm) >= 10 and len(norm_chat_title) >= 10:
            if (missing_or_home or is_newer_rollover) and (
                it_norm in norm_chat_title or norm_chat_title in it_norm
            ):
                return f"open_item_title:#{it_num}"

        # Text-based ref / MR / rollover heuristics apply only while chat is active (<= 24h idle)
        if is_stale:
            continue

        # Explicit Item #N reference protects only when the item has no separate open direct chat (Home or rolled-over)
        if isinstance(it_num, int) and it_num in ref_nums and missing_or_home:
            return f"open_item_ref:{it_num}"

        # Active rollover or Home-owned item dedicated project sub-chat matching MR or title prefix
        if missing_or_home or is_newer_rollover:
            if chat_mrs and (chat_mrs & meta["mrs"]):
                return f"open_item_mr:#{it_num}"
            prefix_len = min(10, len(it_norm))
            if prefix_len >= 6 and it_norm[:prefix_len] in norm_chat_title:
                if missing_or_home or not BOT_PREFIX_RE.match(title):
                    return f"open_item_rollover:#{it_num}"
    return None


def classify_bot_chats(
    bot: str,
    chats: list[dict[str, Any]],
    items: list[dict[str, Any]],
    *,
    now_ms: int,
    working_session_ids: set[str],
    person_session_ids: set[str],
    automation_session_ids: set[str],
    targeted_auto_chat_ids: set[str],
    all_open_item_numbers: set[int],
    enabled_recurring_auto_bases: set[str] | None = None,
    self_session_id: str = "",
    broadcast_state_chat_id: str = "", broadcast_state_created_ms: int = 0,
    broadcast_meta: dict[str, dict[str, Any]] | None = None, broadcast_guard_fail_closed: bool = False,
    bot_initiated_chat_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Classify all non-closed chats of a bot into protected / kept / close candidates."""
    open_chats = [c for c in chats if isinstance(c, dict) and not c.get("closed")]
    initiated_ids = bot_initiated_chat_ids or set()
    chats_by_id = {str(c.get("id") or ""): c for c in open_chats if c.get("id")}
    item_index = build_open_item_index(bot, items, all_open_item_numbers, chats_by_id)

    # First pass: group periodic runs across ALL open chats of this bot
    periodic_groups: dict[str, list[tuple]] = {}
    for c in open_chats:
        cid, title_c = str(c.get("id") or "").strip(), str(c.get("title") or "")
        grp, run_num = periodic_group_key(title_c)
        if grp and cid:
            act = int(c.get("lastActivityAt") or 0) if isinstance(c.get("lastActivityAt"), (int, float)) else 0
            meta = (broadcast_meta or {}).get(cid) or {} if grp == "__hourly_broadcast__" else {}
            created_ms = int(meta.get("createdAtMs") or c.get("createdAt") or (broadcast_state_created_ms if broadcast_state_chat_id and cid == broadcast_state_chat_id else 0) or 0) if grp == "__hourly_broadcast__" else None
            periodic_groups.setdefault(grp, []).append((act, run_num, cid, created_ms) if grp == "__hourly_broadcast__" else (act, run_num, cid))

    active_latest_periodic_ids: set[str] = set()
    inactive_or_oneshot_run_ids: set[str] = set()
    old_periodic_ids: set[str] = set()
    for grp, entries in periodic_groups.items():
        if grp == "__hourly_broadcast__":
            entries.sort(key=lambda e: (e[3], int(bool(broadcast_state_chat_id and e[2] == broadcast_state_chat_id)), e[0], e[2]), reverse=True)
        elif grp == "__daily_review__":
            entries.sort(key=lambda e: (e[1], e[0], e[2]), reverse=True)
        else:
            entries.sort(reverse=True)
        latest_cid = entries[0][2]
        if grp == "__hourly_broadcast__":
            active_latest_periodic_ids.add(latest_cid)
        elif grp.startswith("run:"):
            base = grp.split(":", 1)[1]
            if is_active_recurring_run_base(base, enabled_recurring_auto_bases):
                active_latest_periodic_ids.add(latest_cid)
            else:
                inactive_or_oneshot_run_ids.add(latest_cid)
        else:
            active_latest_periodic_ids.add(latest_cid)
        old_periodic_ids.update(e[2] for e in entries[1:])

    protected: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []

    for c in open_chats:
        cid = str(c.get("id") or "").strip()
        title = str(c.get("title") or "")
        raw_act = c.get("lastActivityAt")

        # Fail-safe on malformed chat entry
        if not cid or not isinstance(raw_act, (int, float)) or raw_act <= 0:
            protected.append({"id": cid, "title": title, "reason": "malformed_metadata"})
            continue

        age_ms = now_ms - int(raw_act)
        reasons: list[str] = []

        # Redline 1: Home
        if c.get("home") is True:
            reasons.append("home")
        # Redline 2: Self
        if c.get("self") is True or (self_session_id and cid == self_session_id):
            reasons.append("self")
        # Redline 3: Working or active <5m (or targeted by enabled automation)
        if cid in working_session_ids:
            reasons.append("working")
        if age_ms < ACTIVE_WINDOW_MS:
            reasons.append("active_under_5m")
        if cid in targeted_auto_chat_ids:
            reasons.append("automation_target")
        # Redline 4: Open Item
        item_reason = match_open_item_reason(bot, c, item_index, age_ms=age_ms)
        if item_reason:
            reasons.append(item_reason)
        # Redline 5: Owner participated
        if is_owner_participated_chat(bot, c, person_session_ids, automation_session_ids):
            reasons.append("owner_participated")
        if broadcast_state_chat_id and cid == broadcast_state_chat_id:
            reasons.append("latest_broadcast_state")

        if reasons:
            protected.append(
                {
                    "id": cid,
                    "title": title,
                    "ageHours": round(age_ms / 3600000.0, 2),
                    "reason": ",".join(reasons),
                }
            )
            continue

        # Not protected -> evaluate cleanup rules
        is_fast_notify = is_fast_notify_chat(title)
        is_sync_or_tmp = title.lower().startswith("tmp-") or any(kw in title for kw in BOT_SYNC_KEYWORDS)
        close_rule: str | None = None
        guard_reason: str | None = None
        if cid in old_periodic_ids:
            if is_broadcast_chat(title):
                meta = (broadcast_meta or {}).get(cid) or {}
                last_out = max(int(raw_act), int(meta["lastOutputAtMs"]) if _is_positive_number(meta.get("lastOutputAtMs")) else 0)
                created_ms = int(meta.get("createdAtMs") or c.get("createdAt") or 0)
                guard_reason = ("broadcast_meta_unavailable" if broadcast_guard_fail_closed else "broadcast_unread" if meta.get("unread") is True or c.get("unread") is True else
                    "broadcast_created_under_2h" if created_ms > 0 and now_ms - created_ms < BROADCAST_MIN_PROTECT_MS else "broadcast_output_under_2h" if now_ms - last_out < BROADCAST_MIN_PROTECT_MS else None)
            if guard_reason is None: close_rule = "rule1_old_periodic_run"
        elif cid in inactive_or_oneshot_run_ids:
            if age_ms >= ONE_SHOT_RUN_IDLE_MS:
                close_rule = "rule1_inactive_or_oneshot_run_30m"
        elif cid not in active_latest_periodic_ids:
            if is_sync_or_tmp and cid in initiated_ids and age_ms >= BOT_COLLAB_IDLE_MS:
                close_rule = "rule2_bot_sync_or_tmp_15m"
            elif is_fast_notify:
                if age_ms >= FAST_NOTIFY_IDLE_MS:
                    close_rule = "rule2_bot_notify_or_cron_30m"
            elif is_cross_bot_handoff_title(bot, title) and cid in initiated_ids and age_ms >= BOT_COLLAB_IDLE_MS:
                close_rule = "rule2_bot_cross_bot_or_project_15m"
            elif is_project_subchat_chat(title, str(c.get("lastAsked") or "")) and cid in initiated_ids and age_ms >= BOT_COLLAB_IDLE_MS:
                close_rule = "rule2_bot_cross_bot_or_project_15m"
            elif bot in INTERNAL_COLLAB_BOTS and cid in initiated_ids and age_ms >= BOT_COLLAB_IDLE_MS:
                close_rule = "rule2_bot_internal_collab_15m"

        if close_rule is None and cid not in active_latest_periodic_ids and age_ms > GENERAL_IDLE_MS:
            close_rule = "rule3_idle_over_24h"

        if close_rule:
            candidates.append(
                {
                    "id": cid,
                    "title": title,
                    "ageHours": round(age_ms / 3600000.0, 2),
                    "rule": close_rule,
                }
            )
        else:
            if guard_reason is not None:
                kept_reason = guard_reason
            elif cid in active_latest_periodic_ids:
                kept_reason = "latest_periodic_run"
            elif cid in inactive_or_oneshot_run_ids:
                kept_reason = "oneshot_run_under_30m"
            elif is_fast_notify:
                kept_reason = "notify_under_30m"
            else:
                kept_reason = "under_24h"
            kept.append(
                {
                    "id": cid,
                    "title": title,
                    "ageHours": round(age_ms / 3600000.0, 2),
                    "reason": kept_reason,
                }
            )

    return {
        "bot": bot,
        "totalOpen": len(open_chats),
        "protected": protected,
        "kept": kept,
        "candidates": candidates,
    }


def send_handoff(
    orca_bin: str,
    to_addr: str,
    subject: str,
    body: str,
    *,
    new_chat: bool,
    env: dict[str, str],
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> tuple[bool, str]:
    fd, tmp_path = tempfile.mkstemp(prefix="orca_cron_alert_", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        cmd = [
            orca_bin,
            "orchestration",
            "send",
            "--from",
            ORCA_FROM_HANDLE,
            "--to",
            to_addr,
            "--type",
            "handoff",
            "--subject",
            subject,
            "--body-file",
            tmp_path,
            "--json",
        ]
        if new_chat:
            cmd.extend(["--chat", "new"])
        rc, out, err = cmd_runner(cmd, timeout=30, env=env)
        if rc != 0:
            return False, f"rc={rc}: {(err or out).strip()[:300]}"
        return True, out.strip()[:300]
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def close_chats_batched(
    orca_bin: str,
    bot: str,
    chat_ids: list[str],
    *,
    env: dict[str, str],
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for i in range(0, len(chat_ids), CLOSE_BATCH_SIZE):
        batch = chat_ids[i : i + CLOSE_BATCH_SIZE]
        cmd = [orca_bin, "bot", "chats", "close", *batch, "--bot", bot, "--json"]
        rc, out, err = cmd_runner(cmd, timeout=45, env=env)
        parsed = None
        try:
            parsed = json.loads(out) if out and out.strip() else None
        except Exception:
            parsed = None

        # Orca `bot chats close --json` returns ok=true with per-chat status ("closed"|"refused")
        # and may exit non-zero when server-side safety guards refuse a chat.
        ok = isinstance(parsed, dict) and parsed.get("ok") is True
        if not ok and rc == 0 and parsed is None:
            ok = False
        closed_count = 0
        refused_count = 0
        closed_chats: list[str] = []
        refused_by_reason: dict[str, int] = {}
        refused_chats: list[dict[str, str]] = []
        if ok:
            res_chats = (parsed.get("result") or {}).get("chats") or []
            if isinstance(res_chats, list):
                for entry in res_chats:
                    if not isinstance(entry, dict):
                        continue
                    st = str(entry.get("status") or "").lower()
                    if st == "closed":
                        closed_count += 1
                        cid = str(entry.get("chatId") or "").strip()
                        if cid:
                            closed_chats.append(cid)
                    elif st == "refused":
                        refused_count += 1
                        reason = str(entry.get("reason") or "unknown").strip() or "unknown"
                        refused_by_reason[reason] = refused_by_reason.get(reason, 0) + 1
                        refused_chats.append(
                            {
                                "id": str(entry.get("chatId") or ""),
                                "reason": reason,
                                "title": str(entry.get("title") or ""),
                            }
                        )
        results.append(
            {
                "bot": bot,
                "requested": len(batch),
                "closed": closed_count,
                "refused": refused_count,
                "closedChats": closed_chats,
                "refusedByReason": refused_by_reason,
                "refusedChats": refused_chats,
                "ids": batch,
                "ok": ok,
                "error": "" if ok else (err or out).strip()[:300],
                "response": parsed,
            }
        )
    return results


def load_cleanup_state(path: str | None) -> tuple[dict[str, Any], str]:
    empty = {"version": 1, "refused_chats": {}, "owner_participated_chats": {}}
    if not path or not os.path.exists(path):
        return empty, ""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("state root is not a JSON object")
        refused = data.get("refused_chats")
        if refused is not None and not isinstance(refused, dict):
            raise ValueError("refused_chats is not an object")
        owners = data.get("owner_participated_chats")
        if owners is not None and not isinstance(owners, dict):
            raise ValueError("owner_participated_chats is not an object")
        data["version"] = 1
        data["refused_chats"] = dict(refused or {})
        data["owner_participated_chats"] = dict(owners or {})
        return data, ""
    except Exception as exc:
        return empty, f"cleanup_state_corrupt: {path}: {exc}"


def save_cleanup_state(path: str, state: dict[str, Any]) -> None:
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".cron-cleanup-state.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def parse_close_results(bot_plans: dict[str, dict[str, Any]] | None) -> tuple[set[str], dict[str, dict[str, Any]]]:
    """Single normalized closeResults parser: explicit closed/refused; failed/unclear ignored."""
    closed_ids: set[str] = set()
    refused_entries: dict[str, dict[str, Any]] = {}
    for bot, plan in (bot_plans or {}).items():
        if not isinstance(plan, dict) or "error" in plan:
            continue
        for cr in plan.get("closeResults") or []:
            if not isinstance(cr, dict) or not cr.get("ok"):
                continue
            closed = {str(cid) for cid in (cr.get("closedChats") or []) if cid}
            refused_list = [
                entry
                for entry in (cr.get("refusedChats") or [])
                if isinstance(entry, dict) and entry.get("id")
            ]
            refused_ids = {str(entry["id"]) for entry in refused_list}
            for entry in refused_list:
                cid = str(entry["id"]).strip()
                if cid:
                    refused_entries[cid] = {
                        "bot": str(entry.get("bot") or bot),
                        "reason": str(entry.get("reason") or "unknown"),
                        "title": str(entry.get("title") or ""),
                    }
            if not closed and int(cr.get("closed") or 0) > 0:
                batch_ids = {str(cid) for cid in (cr.get("ids") or []) if cid}
                if len(batch_ids) - len(refused_ids) == int(cr.get("closed") or 0):
                    closed |= batch_ids - refused_ids
            closed_ids.update(closed)
    return closed_ids, refused_entries


def _carry_live_state_entries(
    prev_raw: Any,
    bot_plans: dict[str, dict[str, Any]] | None,
    bot_chats_map: dict[str, list[dict[str, Any]]] | None,
    failed_bots: set[str],
    closed_ids: set[str],
) -> dict[str, dict[str, Any]]:
    """Keep entries for failed/unqueried bots; evict explicit closes or absent open-list chats."""
    prev = prev_raw if isinstance(prev_raw, dict) else {}
    kept: dict[str, dict[str, Any]] = {}
    for cid, raw in prev.items():
        if not isinstance(raw, dict):
            continue
        cid_s = str(cid or "").strip()
        if not cid_s:
            continue
        bot = str(raw.get("bot") or "")
        if bot in failed_bots or bot not in (bot_plans or {}):
            kept[cid_s] = dict(raw)
            continue
        if cid_s in closed_ids:
            continue
        chats = (bot_chats_map or {}).get(bot)
        if isinstance(chats, list):
            open_ids = {
                str(c.get("id") or "") for c in chats
                if isinstance(c, dict) and not c.get("closed")
            }
            if cid_s not in open_ids:
                continue
        kept[cid_s] = dict(raw)
    return kept


def reconcile_refused_chats(
    state: dict[str, Any] | None,
    bot_plans: dict[str, dict[str, Any]] | None,
    bot_chats_map: dict[str, list[dict[str, Any]]] | None,
    failed_bots: set[str],
    now_ms: int,
    *,
    parsed_close: tuple[set[str], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Single refused reconciliation used by reminder admission, diagnostics and persistence."""
    closed_ids, refused_entries = parsed_close if parsed_close is not None else parse_close_results(bot_plans)
    prev_raw = (state or {}).get("refused_chats") if isinstance(state, dict) else None
    next_refused = _carry_live_state_entries(
        prev_raw, bot_plans, bot_chats_map, failed_bots, closed_ids
    )

    for cid, info in refused_entries.items():
        prev_entry = next_refused.get(cid) if isinstance(next_refused.get(cid), dict) else {}
        first = prev_entry.get("first_refused_at")
        if not _is_positive_number(first):
            first = now_ms
        next_refused[cid] = {
            "bot": str(prev_entry.get("bot") or info.get("bot") or ""),
            "first_refused_at": int(first),
            "last_refused_at": int(now_ms),
            "reason": str(info.get("reason") or prev_entry.get("reason") or "unknown"),
            "title": str(info.get("title") or prev_entry.get("title") or ""),
        }
    return next_refused


def reconcile_owner_participated_chats(
    state: dict[str, Any] | None,
    bot_plans: dict[str, dict[str, Any]] | None,
    bot_chats_map: dict[str, list[dict[str, Any]]] | None,
    failed_bots: set[str],
    closed_ids: set[str],
) -> dict[str, dict[str, Any]]:
    prev_raw = (state or {}).get("owner_participated_chats") if isinstance(state, dict) else None
    return _carry_live_state_entries(
        prev_raw, bot_plans, bot_chats_map, failed_bots, closed_ids
    )


def _merge_open_owner_person_ids(
    bot: str,
    chats: list[dict[str, Any]] | None,
    person_session_ids: set[str],
    owner_entries: Any,
) -> set[str]:
    merged = set(person_session_ids)
    open_ids = {
        str(c.get("id") or "").strip()
        for c in (chats or [])
        if isinstance(c, dict) and not c.get("closed") and str(c.get("id") or "").strip()
    }
    if isinstance(owner_entries, dict):
        for cid, raw in owner_entries.items():
            if not isinstance(raw, dict) or str(raw.get("bot") or "") != bot:
                continue
            cid_s = str(cid or "").strip()
            if cid_s in open_ids:
                merged.add(cid_s)
    return merged


def summarize_refused_view(refused_chats: dict[str, dict[str, Any]], now_ms: int) -> dict[str, Any]:
    zombies: list[dict[str, Any]] = []
    by_bot: dict[str, list[dict[str, Any]]] = {}
    refused_ids: set[str] = set()
    for cid, raw in (refused_chats or {}).items():
        if not isinstance(raw, dict):
            continue
        cid_s = str(cid or "").strip()
        if not cid_s:
            continue
        refused_ids.add(cid_s)
        first = raw.get("first_refused_at")
        age_ms = int(now_ms) - int(first) if _is_positive_number(first) else 0
        if _is_positive_number(first) and age_ms > REFUSED_ZOMBIE_MS:
            z = {
                "id": cid_s,
                "bot": str(raw.get("bot") or ""),
                "firstRefusedAt": int(first),
                "refusedHours": round(age_ms / 3600000.0, 2),
                "reason": str(raw.get("reason") or "unknown"),
                "title": str(raw.get("title") or ""),
            }
            zombies.append(z)
            by_bot.setdefault(str(z["bot"]), []).append(z)
    zombies.sort(key=lambda z: (-z["refusedHours"], z["bot"], z["id"]))
    for vals in by_bot.values():
        vals.sort(key=lambda z: (-z["refusedHours"], z["id"]))
    return {
        "refusedIds": refused_ids,
        "zombieIds": {z["id"] for z in zombies},
        "zombies": zombies,
        "byBot": by_bot,
    }


def _open_orca_sqlite_ro(path: str):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    try:
        con.execute("PRAGMA query_only=ON")
    except sqlite3.Error:
        pass
    return con


def _sqlite_rows_node(path: str, sql: str, args: tuple = ()) -> list[tuple]:
    node = os.environ.get("NODE_BIN") or shutil.which("node") or os.path.expanduser("~/.local/bin/node")
    code = ("const{DatabaseSync}=require('node:sqlite');const fs=require('fs');"
            "const d=JSON.parse(fs.readFileSync(0,'utf8'));"
            "const db=new DatabaseSync(d.p,{readOnly:true});"
            "try{db.exec('PRAGMA busy_timeout=2000');}catch(e){}"
            "const rows=db.prepare(d.q).all(...d.a);db.close();"
            "process.stdout.write(JSON.stringify(rows.map(r=>Object.values(r))));")
    proc = subprocess.run([node, "-e", code], input=json.dumps({"p": path, "q": sql, "a": list(args)}),
                          capture_output=True, text=True, timeout=5)
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "node sqlite failed").strip()[:300])
    return [tuple(r) for r in json.loads(proc.stdout or "[]")]


def _sqlite_rows(path: str, sql: str, args: tuple = ()) -> list[tuple]:
    try:
        con = _open_orca_sqlite_ro(path)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()
    except Exception as exc:
        try:
            return _sqlite_rows_node(path, sql, args)
        except Exception:
            raise exc


def load_broadcast_chat_metadata(
    bot_chats_map: dict[str, list[dict[str, Any]]], *, session_db_path: str | None = None, profile_db_path: str | None = None,
) -> tuple[dict[str, dict[str, Any]], bool]:
    chats = {str(c.get("id") or "").strip(): c for cs in (bot_chats_map or {}).values() for c in (cs or [])
             if isinstance(c, dict) and not c.get("closed") and c.get("id") and BROADCAST_TITLE_MARKER in str(c.get("title") or "")}
    if not chats:
        return {}, False
    ids, ph = tuple(chats), ",".join("?" * len(chats))
    created, ack_map, manual_map, meta, session_ok = {}, {}, {}, {}, True
    try:
        rows = _sqlite_rows(session_db_path or AGENT_SESSION_DB,
            f"SELECT session_id, json_extract(record_json, '$.createdAt') FROM agent_session_records WHERE session_id IN ({ph})", ids)
        created = {str(s): int(c) for s, c in rows if _is_positive_number(c)}
        ui = json.loads(_sqlite_rows(profile_db_path or PROFILE_STATE_DB, "SELECT payload FROM profile_state_documents WHERE domain='ui'")[0][0])
        ack_map, manual_map = ui.get("acknowledgedAgentsByPaneKey") or {}, ui.get("manuallyUnreadTurnsByPaneKey") or {}
    except Exception:
        session_ok = False
    for cid, chat in chats.items():
        last_out = int(chat["lastActivityAt"]) if _is_positive_number(chat.get("lastActivityAt")) else 0
        prefix = f"structured-agent-session-{cid}:"
        acks = [int(v) for k, v in ack_map.items() if isinstance(k, str) and k.startswith(prefix) and _is_positive_number(v)]
        manual = any(isinstance(k, str) and k.startswith(prefix) and bool(v) for k, v in manual_map.items())
        meta[cid] = {"createdAtMs": created.get(cid), "lastOutputAtMs": last_out or None,
                     "unread": manual or not acks or (last_out > 0 and max(acks) < last_out)}
    return meta, not session_ok


def load_chat_native_session_map(db_path: str | None = None) -> dict[str, list[str]]:
    """Map Orca chat/session IDs to Claude native .jsonl session IDs (read-only)."""
    path = db_path if db_path is not None else AGENT_SESSION_DB
    out: dict[str, list[str]] = {}
    if not path or not os.path.exists(path):
        return out
    try:
        con = _open_orca_sqlite_ro(path)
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
        if not isinstance(rec, dict):
            continue
        cid = str(chat_id)
        ids = out.setdefault(cid, [])
        for link in rec.get("providerHandleChain") or []:
            if not isinstance(link, dict):
                continue
            handle = link.get("handle") or {}
            if not isinstance(handle, dict):
                continue
            native = handle.get("sessionId")
            if native and str(native) not in ids:
                ids.append(str(native))
    return out


def _count_jsonl_compacts(path: str) -> int:
    count = 0
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                if "compact_boundary" not in line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("subtype") == "compact_boundary":
                    count += 1
    except OSError:
        return 0
    return count


def _resolve_chat_session_meta(
    bot: str,
    chat_id: str,
    *,
    session_map: dict[str, list[str]],
    projects_dir: str | None = None,
    bot_project_map: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    base = projects_dir if projects_dir is not None else CLAUDE_PROJECTS_DIR
    native_ids = session_map.get(str(chat_id)) or []
    if not native_ids:
        return None
    project_map = bot_project_map if bot_project_map is not None else BOT_SESSION_PROJECTS
    proj = project_map.get(bot)
    found: list[tuple[str, str]] = []
    if proj:
        pdir = proj if os.path.isabs(proj) else os.path.join(base, proj)
        for nid in native_ids:
            fp = os.path.join(pdir, f"{nid}.jsonl")
            if os.path.isfile(fp):
                found.append((fp, nid))
    if not found and base and os.path.isdir(base):
        for nid in native_ids:
            try:
                with os.scandir(base) as it:
                    for entry in it:
                        if not entry.is_dir():
                            continue
                        fp = os.path.join(entry.path, f"{nid}.jsonl")
                        if os.path.isfile(fp):
                            found.append((fp, nid))
                            break
            except OSError:
                continue
    for fp, nid in found:
        try:
            size = os.path.getsize(fp)
        except OSError:
            continue
        return {
            "path": fp,
            "nativeSessionId": nid,
            "sizeBytes": int(size),
            "compacts": _count_jsonl_compacts(fp) if size > LONG_SESSION_HOME_MIN_BYTES else 0,
        }
    return None


def _default_session_meta_resolver() -> Callable[[str, str], dict[str, Any] | None]:
    cache: dict[str, Any] = {"map": None}

    def resolve(bot: str, chat_id: str) -> dict[str, Any] | None:
        if cache["map"] is None:
            cache["map"] = load_chat_native_session_map()
        return _resolve_chat_session_meta(bot, chat_id, session_map=cache["map"])

    return resolve


def _cst_date(now_ms: int) -> str:
    return dt.datetime.fromtimestamp(now_ms / 1000.0, tz=CST).strftime("%Y-%m-%d")


def _is_reminder_work_time(now_ms: int) -> bool:
    local = dt.datetime.fromtimestamp(now_ms / 1000.0, tz=CST)
    minutes = local.hour * 60 + local.minute
    return REMINDER_WORK_START_MIN <= minutes <= REMINDER_WORK_END_MIN


def load_long_session_reminder_keys(state: dict[str, Any] | None, today: str) -> set[str]:
    if not isinstance(state, dict):
        return set()
    raw = state.get("long_session_reminders")
    if not isinstance(raw, dict):
        return set()
    entries = raw.get(today)
    if not isinstance(entries, dict):
        return set()
    return {str(k) for k in entries.keys()}


def update_long_session_reminder_state(
    state: dict[str, Any],
    today: str,
    dedupe_key: str | None = None,
    record: dict[str, Any] | None = None,
) -> None:
    raw = state.get("long_session_reminders")
    entries: dict[str, Any] = {}
    if isinstance(raw, dict):
        cur = raw.get(today)
        if isinstance(cur, dict):
            entries = dict(cur)
    if dedupe_key and record is not None:
        entries[dedupe_key] = record
    state["long_session_reminders"] = {today: entries}


def build_long_session_reminder_message(candidate: dict[str, Any]) -> str:
    size_mb = float(candidate.get("sizeBytes") or 0) / (1024.0 * 1024.0)
    compacts = int(candidate.get("compacts") or 0)
    return (
        f"{LONG_SESSION_REMINDER_PREFIX} 本会话 .jsonl 当前体积 {size_mb:.2f}MB，压缩次数 {compacts} 次。"
        "建议手头任务交割后用 extract_handoff_card.py 生成交接卡并换新 chat"
        "（Home 用 `orca bot new-chat`，子对话用 `--chat new`），避免继续在长上下文上追加。"
    )


def plan_long_session_reminders(
    bots: list[str],
    bot_chats_map: dict[str, list[dict[str, Any]]],
    *,
    now_ms: int,
    refused_admission: dict[str, Any] | None = None,
    close_candidate_ids: set[str] | None = None,
    automation_session_ids: set[str] | None = None,
    self_session_id: str = "",
    already_reminded_keys: set[str] | None = None,
    session_meta_resolver: Callable[[str, str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    today = _cst_date(now_ms)
    work_time = _is_reminder_work_time(now_ms)
    refused_ids = set((refused_admission or {}).get("refusedIds") or [])
    closed_ids = set(close_candidate_ids or [])
    auto_ids = set(automation_session_ids or [])
    already = set(already_reminded_keys or [])
    resolver = session_meta_resolver or _default_session_meta_resolver()
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()

    for bot in bots:
        chats = bot_chats_map.get(bot) or []
        for chat in chats:
            if not isinstance(chat, dict) or chat.get("closed"):
                continue
            cid = str(chat.get("id") or "").strip()
            if not cid or cid in refused_ids or cid in closed_ids:
                continue
            if chat.get("self") is True or (self_session_id and cid == self_session_id):
                continue
            if cid in auto_ids:
                continue
            title = str(chat.get("title") or "")
            if is_excluded_from_text_item_protection(title):
                continue
            key = f"{bot}|{cid}"
            if key in seen:
                continue
            raw_act = chat.get("lastActivityAt")
            if not isinstance(raw_act, (int, float)) or isinstance(raw_act, bool) or raw_act <= 0:
                continue
            age_ms = int(now_ms) - int(raw_act)
            if age_ms > ACTIVE_WINDOW_MS:
                continue
            try:
                meta = resolver(bot, cid)
            except Exception:
                meta = None
            if not isinstance(meta, dict):
                continue
            size_bytes = meta.get("sizeBytes")
            path = meta.get("path")
            if size_bytes is None and path:
                try:
                    size_bytes = os.path.getsize(str(path))
                except OSError:
                    size_bytes = None
            if not isinstance(size_bytes, (int, float)) or isinstance(size_bytes, bool):
                continue
            size_bytes = int(size_bytes)
            if size_bytes <= LONG_SESSION_HOME_MIN_BYTES:
                continue
            compacts = meta.get("compacts")
            if compacts is None and path:
                compacts = _count_jsonl_compacts(str(path))
            compacts = int(compacts or 0)
            is_home = chat.get("home") is True
            if size_bytes > LONG_SESSION_SIZE_BYTES:
                rule = "jsonl_gt_5mb"
            elif is_home and compacts >= LONG_SESSION_COMPACT_MIN:
                rule = "home_compacts_gt_4mb"
            else:
                continue
            seen.add(key)
            candidates.append(
                {
                    "bot": bot,
                    "chatId": cid,
                    "title": str(chat.get("title") or ""),
                    "isHome": is_home,
                    "sizeBytes": size_bytes,
                    "sizeMB": round(size_bytes / (1024.0 * 1024.0), 2),
                    "compacts": compacts,
                    "lastActivityAt": int(raw_act),
                    "lastActivityAgoHours": round(max(0, age_ms) / 3600000.0, 2),
                    "hitRule": rule,
                    "dedupeKey": key,
                    "alreadyReminded": key in already,
                }
            )

    candidates.sort(key=lambda c: (-c["sizeBytes"], -c["lastActivityAt"], c["bot"], c["chatId"]))
    eligible = [c for c in candidates if not c["alreadyReminded"]]
    selected = eligible[0] if (work_time and eligible) else None
    if not work_time:
        suppressed = "outside_work_hours"
    elif not candidates:
        suppressed = "no_candidates"
    elif not eligible:
        suppressed = "already_reminded"
    else:
        suppressed = ""
    return {
        "date": today,
        "workHours": work_time,
        "candidates": candidates,
        "selected": selected,
        "selectedKey": selected["dedupeKey"] if selected else "",
        "message": build_long_session_reminder_message(selected) if selected else None,
        "suppressed": suppressed,
    }


def send_long_session_reminder(
    orca_bin: str,
    chat_id: str,
    text: str,
    *,
    env: dict[str, str],
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> tuple[bool, str]:
    cmd = [orca_bin, "agent", "send", f"orca_session_id:{chat_id}", text, "--json"]
    rc, out, err = cmd_runner(cmd, timeout=30, env=env)
    if rc != 0:
        return False, f"rc={rc}: {(err or out).strip()[:300]}"
    if out and out.strip():
        try:
            payload = json.loads(out)
            if isinstance(payload, dict) and payload.get("ok") is False:
                return False, f"non-ok: {out.strip()[:300]}"
        except Exception:
            pass
    return True, out.strip()[:300]


def execute_cleanup(
    *,
    bots: list[str],
    live: bool,
    now_ms: int | None = None,
    env: dict[str, str] | None = None,
    state_file: str | None = None,
    stage2_registry_file: str | None = None,
    broadcast_state_file: str | None = None, session_db_path: str | None = None, profile_db_path: str | None = None,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
    session_meta_resolver: Callable[[str, str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    run_env = env if env is not None else build_cron_env(strip_session_id=False)
    send_env = dict(run_env)
    send_env.pop("ORCA_AGENT_SESSION_ID", None)
    send_env.pop("ORCA_TERMINAL_HANDLE", None)
    orca_bin = get_orca_bin(run_env)
    now_ts_ms = now_ms if now_ms is not None else int(time.time() * 1000)
    now_str = dt.datetime.fromtimestamp(now_ts_ms / 1000.0, tz=CST).strftime("%Y-%m-%d %H:%M:%S")

    summary: dict[str, Any] = {
        "ok": True,
        "mode": "live" if live else "dry-run",
        "timestamp": now_str,
        "source": SOURCE_TAG,
        "errors": [],
        "warnings": [],
        "bots": {},
        "totalCandidates": 0,
        "totalClosedBatches": 0,
        "automationsScanned": 0,
        "automationsCandidates": 0,
        "automationsRemoved": 0,
        "automationsPreview": [],
        "automationsRemovedList": [],
        "automationsSkipped": [],
        "automationsRegistryFile": "",
        "automationsRegistryProtected": 0,
        "refusedZombies": [],
        "refusedZombieCount": 0,
        "reminderDate": "",
        "reminderWorkHours": False,
        "reminderCandidates": [],
        "reminderSelected": None,
        "reminderPreview": None,
        "reminderSent": False,
        "reminderSuppressed": "",
    }

    # 1. Fetch worktree ps --since 24h --json (fail-safe: abort cleanup if failed)
    rc, out, err = cmd_runner(
        [orca_bin, "worktree", "ps", "--since", "24h", "--json"],
        timeout=45,
        env=run_env,
    )
    try:
        wt_res = parse_orca_json_output(rc, out, err, "orca worktree ps")
        working_ids, person_ids, automation_ids = extract_worktree_sessions(wt_res)
    except Exception as exc:
        summary["ok"] = False
        summary["errors"].append(f"worktree_ps: {exc}")
        return summary

    # 2b. Fetch enabled automations targeting specific chats & recurring automation bases (extra safety net)
    targeted_auto_chat_ids: set[str] = set()
    enabled_recurring_auto_bases: set[str] = set()
    automations_for_cleanup: list[Any] | None = None
    rc, out, err = cmd_runner([orca_bin, "automations", "list", "--json"], timeout=30, env=run_env)
    try:
        auto_res = parse_orca_json_output(rc, out, err, "orca automations list")
        targeted_auto_chat_ids = extract_targeted_automation_chats(auto_res)
        enabled_recurring_auto_bases = extract_enabled_recurring_automation_bases(auto_res)
        raw_automations = auto_res.get("automations")
        if isinstance(raw_automations, list):
            automations_for_cleanup = raw_automations
        else:
            summary["ok"] = False
            summary["errors"].append("automations_cleanup: automations list missing")
    except Exception as exc:
        # Fail-safe: abort cleanup if automations list fails so we never close a chat with an active automation
        summary["ok"] = False
        summary["errors"].append(f"automations_list: {exc}")
        return summary

    # 3. Collect chats & items for all bots first (fail-safe per bot & global open item numbers)
    bot_chats_map: dict[str, list[dict[str, Any]]] = {}
    bot_items_map: dict[str, list[dict[str, Any]]] = {}
    failed_bots: set[str] = set()
    all_open_item_numbers: set[int] = set()

    for b in bots:
        rc1, out1, err1 = cmd_runner(
            [orca_bin, "bot", "chats", "--bot", b, "--json"], timeout=30, env=run_env
        )
        rc2, out2, err2 = cmd_runner(
            [orca_bin, "bot", "item", "list", "--bot", b, "--json"], timeout=30, env=run_env
        )
        try:
            chats_res = parse_orca_json_output(rc1, out1, err1, f"bot chats({b})")
            items_res = parse_orca_json_output(rc2, out2, err2, f"bot item list({b})")
            chats_list = chats_res.get("chats")
            items_list = items_res.get("items")
            if not isinstance(chats_list, list) or not isinstance(items_list, list):
                raise RuntimeError(f"bot({b}) returned non-list chats/items")
            bot_chats_map[b] = chats_list
            bot_items_map[b] = items_list
            for it in items_list:
                if isinstance(it, dict) and is_open_item(it) and isinstance(it.get("number"), int):
                    all_open_item_numbers.add(it["number"])
        except Exception as exc:
            failed_bots.add(b)
            summary["ok"] = False
            summary["errors"].append(str(exc))
            summary["bots"][b] = {"error": str(exc), "candidates": [], "closed": []}

    # If planner or utility item list failed, fail-safe: don't close cross-referenced chats on other bots either
    if failed_bots & OWNER_BOTS:
        summary["errors"].append("fail_safe_abort: owner-bot item list unavailable")
        return summary

    self_sid = str(run_env.get("ORCA_AGENT_SESSION_ID") or "")

    # Load cleanup state before Step 4 so persisted Owner facts protect chats from closing.
    state_obj: dict[str, Any] = {
        "version": 1, "refused_chats": {}, "owner_participated_chats": {}
    }
    state_warn = ""
    if state_file:
        state_obj, state_warn = load_cleanup_state(state_file)
        if state_warn:
            summary["warnings"].append(state_warn)
    prev_owner_entries = state_obj.get("owner_participated_chats")

    try:
        with open(broadcast_state_file if broadcast_state_file is not None else resolve_broadcast_state_file(), "r", encoding="utf-8") as fh:
            b_state = json.load(fh)
        b_state = b_state if isinstance(b_state, dict) else {}
    except Exception:
        b_state = {}
    b_state_chat_id = str(b_state.get("chatId") or "").strip()
    b_state_created_ms = int(b_state["createdAtMs"]) if _is_positive_number(b_state.get("createdAtMs")) else 0
    broadcast_meta, broadcast_fail_closed = load_broadcast_chat_metadata(bot_chats_map, session_db_path=session_db_path, profile_db_path=profile_db_path)
    bot_initiated_chat_ids = load_bot_initiated_chat_ids(
        [c for cs in bot_chats_map.values() for c in (cs or []) if isinstance(c, dict)],
        session_db_path=session_db_path,
    )

    # 4. Classify and optionally close in batches of <=100
    for b in bots:
        if b in failed_bots:
            continue
        bot_person_ids = _merge_open_owner_person_ids(
            b, bot_chats_map[b], person_ids, prev_owner_entries
        )
        plan = classify_bot_chats(
            b,
            bot_chats_map[b],
            bot_items_map[b],
            now_ms=now_ts_ms,
            working_session_ids=working_ids,
            person_session_ids=bot_person_ids,
            automation_session_ids=automation_ids,
            targeted_auto_chat_ids=targeted_auto_chat_ids,
            all_open_item_numbers=all_open_item_numbers,
            enabled_recurring_auto_bases=enabled_recurring_auto_bases,
            self_session_id=self_sid,
            broadcast_state_chat_id=b_state_chat_id, broadcast_state_created_ms=b_state_created_ms, broadcast_meta=broadcast_meta, broadcast_guard_fail_closed=broadcast_fail_closed,
            bot_initiated_chat_ids=bot_initiated_chat_ids,
        )
        candidate_ids = [c["id"] for c in plan["candidates"]]
        summary["totalCandidates"] += len(candidate_ids)

        close_results: list[dict[str, Any]] = []
        if live and candidate_ids:
            close_results = close_chats_batched(
                orca_bin, b, candidate_ids, env=run_env, cmd_runner=cmd_runner
            )
            summary["totalClosedBatches"] += len(close_results)
            for cr in close_results:
                if not cr["ok"]:
                    summary["ok"] = False
                    summary["errors"].append(f"close({b}): {cr['error']}")

        plan["closeResults"] = close_results
        summary["bots"][b] = plan

    # 4b. Refused admission (read-only zombie diagnostic) + long-session light reminders
    parsed_close = parse_close_results(summary["bots"])
    next_refused = reconcile_refused_chats(
        state_obj,
        summary["bots"],
        bot_chats_map,
        failed_bots,
        now_ts_ms,
        parsed_close=parsed_close,
    )
    next_owner = reconcile_owner_participated_chats(
        state_obj, summary["bots"], bot_chats_map, failed_bots, parsed_close[0]
    )
    state_obj["owner_participated_chats"] = next_owner
    refused_admission = summarize_refused_view(next_refused, now_ts_ms)
    summary["refusedZombies"] = refused_admission["zombies"]
    summary["refusedZombieCount"] = len(refused_admission["zombies"])
    for b, info in summary["bots"].items():
        if isinstance(info, dict) and "error" not in info:
            info["refusedZombies"] = refused_admission["byBot"].get(b, [])

    reminder_date = _cst_date(now_ts_ms)
    already_reminded = load_long_session_reminder_keys(state_obj, reminder_date)
    close_candidate_ids = {
        str(c.get("id") or "").strip()
        for info in summary["bots"].values()
        if isinstance(info, dict) and "error" not in info
        for c in (info.get("candidates") or [])
        if isinstance(c, dict) and str(c.get("id") or "").strip()
    }
    reminder_plan = plan_long_session_reminders(
        bots,
        bot_chats_map,
        now_ms=now_ts_ms,
        refused_admission=refused_admission,
        close_candidate_ids=close_candidate_ids,
        automation_session_ids=automation_ids,
        self_session_id=self_sid,
        already_reminded_keys=already_reminded,
        session_meta_resolver=session_meta_resolver,
    )
    if state_warn:
        reminder_plan.update(selected=None, selectedKey="", message=None, suppressed="state_warn")
    summary["reminderDate"] = reminder_plan["date"]
    summary["reminderWorkHours"] = reminder_plan["workHours"]
    summary["reminderCandidates"] = reminder_plan["candidates"]
    summary["reminderSelected"] = reminder_plan["selected"]
    summary["reminderSuppressed"] = reminder_plan["suppressed"]
    reminder_sent_record: dict[str, Any] | None = None
    reminder_selected_key = reminder_plan["selectedKey"]
    if reminder_plan["selected"] is not None:
        selected = reminder_plan["selected"]
        message = reminder_plan["message"]
        summary["reminderPreview"] = message
        if live:
            selected_bot = str(selected["bot"])
            selected_cid = str(selected["chatId"])
            selected_chat = next(
                (
                    c for c in bot_chats_map.get(selected_bot, [])
                    if isinstance(c, dict) and str(c.get("id") or "").strip() == selected_cid
                ),
                None,
            )
            selected_person_ids = _merge_open_owner_person_ids(
                selected_bot,
                bot_chats_map.get(selected_bot, []),
                person_ids,
                state_obj.get("owner_participated_chats"),
            )
            selected_is_owner = isinstance(selected_chat, dict) and is_owner_participated_chat(
                selected_bot, selected_chat, selected_person_ids, automation_ids
            )
            if not selected_is_owner:
                info = summary["bots"].get(selected_bot)
                if isinstance(info, dict):
                    for prot in info.get("protected") or []:
                        if not isinstance(prot, dict) or str(prot.get("id") or "").strip() != selected_cid:
                            continue
                        if "owner_participated" in str(prot.get("reason") or "").split(","):
                            selected_is_owner = True
                            break

            can_send = True
            if selected_is_owner:
                if state_file is None:
                    can_send = False
                    summary["reminderSuppressed"] = "owner_state_unavailable"
                else:
                    merged_owners = dict(next_owner)
                    merged_owners[selected_cid] = {
                        "bot": selected_bot,
                        "recorded_at": now_ts_ms,
                    }
                    pre_state = dict(state_obj)
                    pre_state["version"] = 1
                    pre_state["refused_chats"] = next_refused
                    pre_state["owner_participated_chats"] = merged_owners
                    try:
                        save_cleanup_state(state_file, pre_state)
                    except Exception as exc:
                        can_send = False
                        summary["ok"] = False
                        summary["reminderSuppressed"] = "owner_state_write_failed"
                        summary["errors"].append(f"owner_state_write: {exc}")
                    else:
                        state_obj = pre_state
                        next_owner = merged_owners
            if can_send:
                sent, detail = send_long_session_reminder(
                    orca_bin,
                    selected_cid,
                    message,
                    env=send_env,
                    cmd_runner=cmd_runner,
                )
                summary["reminderSent"] = sent
                if sent:
                    reminder_sent_record = {
                        "bot": selected_bot,
                        "chatId": selected_cid,
                        "sentAtMs": now_ts_ms,
                        "sizeMB": selected["sizeMB"],
                        "compacts": selected["compacts"],
                    }
                else:
                    summary["ok"] = False
                    summary["reminderSuppressed"] = "send_failed"
                    summary["errors"].append(f"reminder_send: {detail}")

    # 5. Clean up expired disabled --once automations (hard whitelist + grace + active-run gates)
    registry_path = (
        stage2_registry_file if stage2_registry_file is not None else resolve_stage2_registry_file()
    )
    auto_cleanup: dict[str, Any] = {
        "registryFile": registry_path,
        "registryIds": [],
        "registryProtected": [],
        "scanned": 0,
        "candidates": [],
        "removed": [],
        "skipped": [],
        "warnings": [],
        "errors": [],
    }
    if automations_for_cleanup is not None:
        auto_cleanup = cleanup_expired_once_automations(
            automations_for_cleanup,
            orca_bin=orca_bin,
            now_ms=now_ts_ms,
            live=live,
            registry_file=registry_path,
            env=run_env,
            cmd_runner=cmd_runner,
        )
    summary["automationsScanned"] = int(auto_cleanup["scanned"])
    summary["automationsCandidates"] = len(auto_cleanup["candidates"])
    summary["automationsRemoved"] = len(auto_cleanup["removed"])
    summary["automationsPreview"] = auto_cleanup["candidates"]
    summary["automationsRemovedList"] = auto_cleanup["removed"]
    summary["automationsSkipped"] = auto_cleanup["skipped"]
    summary["automationsRegistryFile"] = auto_cleanup["registryFile"]
    summary["automationsRegistryProtected"] = len(auto_cleanup["registryProtected"])
    summary["warnings"].extend(auto_cleanup["warnings"])
    for err_msg in auto_cleanup["errors"]:
        summary["ok"] = False
        summary["errors"].append(f"automations_cleanup: {err_msg}")

    # 6. Persist refused-chat first_refused_at tracking, Owner facts, reminders and last automation audit (live only)
    if live and state_file:
        state_obj["refused_chats"] = next_refused
        state_obj["owner_participated_chats"] = next_owner
        state_obj["version"] = 1
        state_obj["updated_at"] = now_str
        state_obj["automation_cleanup"] = {
            "timestamp": now_str,
            "scanned": summary["automationsScanned"],
            "candidates": auto_cleanup["candidates"],
            "removed": auto_cleanup["removed"],
            "skipped": auto_cleanup["skipped"],
            "registry_file": registry_path,
            "warnings": auto_cleanup["warnings"],
            "errors": auto_cleanup["errors"],
        }
        update_long_session_reminder_state(
            state_obj,
            reminder_date,
            reminder_selected_key if reminder_sent_record is not None else None,
            reminder_sent_record,
        )
        try:
            save_cleanup_state(state_file, state_obj)
        except Exception as exc:
            summary["ok"] = False
            summary["errors"].append(f"state_write: {exc}")

    return summary


def format_log_entry(summary: dict[str, Any], verbose: bool = False) -> str:
    parts = [
        f"[{summary['timestamp']}] [cron_cleanup_chats] mode={summary['mode']} ok={summary['ok']} "
        f"candidates={summary['totalCandidates']}"
    ]
    for b, info in summary.get("bots", {}).items():
        if "error" in info:
            parts.append(f"  - {b}: ERROR {info['error']}")
            continue
        cands = info.get("candidates") or []
        prot = info.get("protected") or []
        kept = info.get("kept") or []
        crs = info.get("closeResults") or []
        closed_n = sum(int(r.get("closed") or 0) for r in crs)
        refused_n = sum(int(r.get("refused") or 0) for r in crs)
        extra = f" closed={closed_n} refused={refused_n}" if crs else ""
        parts.append(
            f"  - {b}: open={info.get('totalOpen', 0)} protected={len(prot)} "
            f"kept={len(kept)} close_candidates={len(cands)}{extra}"
        )
        for c in cands:
            parts.append(
                f"      CLOSE [{c['rule']}] {c['id'][:8]} ({c['ageHours']}h) {c['title']}"
            )
        if refused_n > 0:
            reason_ids: dict[str, list[str]] = {}
            reason_counts: dict[str, int] = {}
            for r in crs:
                for reason, cnt in (r.get("refusedByReason") or {}).items():
                    reason_counts[reason] = reason_counts.get(reason, 0) + int(cnt)
                for rc_entry in r.get("refusedChats") or []:
                    reason = str(rc_entry.get("reason") or "unknown")
                    cid_short = str(rc_entry.get("id") or "")[:8]
                    if cid_short:
                        reason_ids.setdefault(reason, []).append(cid_short)
            for reason, cnt in sorted(reason_counts.items(), key=lambda kv: (-kv[1], kv[0])):
                ids_list = reason_ids.get(reason) or []
                shown = ", ".join(ids_list)
                id_note = f" (ids: {shown})" if shown else ""
                parts.append(f"      REFUSED_SUMMARY: [x{cnt}] {reason}{id_note}")
        if verbose:
            for p in prot:
                parts.append(
                    f"      KEEP(PROT:{p['reason']}) {p['id'][:8]} ({p.get('ageHours', '?')}h) {p['title']}"
                )
    zombies = summary.get("refusedZombies") or []
    if "refusedZombieCount" in summary or "refusedZombies" in summary:
        if zombies:
            z_items = ", ".join(
                f"{z.get('bot', '')}:{z.get('id', '')}" for z in zombies if isinstance(z, dict)
            )
            parts.append(
                f"  - refused_zombies: count={len(zombies)} ids: {z_items} "
                "(read-only diagnostic; isolated from wake/reminder)"
            )
        else:
            parts.append("  - refused_zombies: count=0 ids: none")
    if "reminderCandidates" in summary:
        rem_cands = summary.get("reminderCandidates") or []
        selected = summary.get("reminderSelected")
        selected = selected if isinstance(selected, dict) else None
        sel_short = str(selected.get("chatId") or "")[:8] if selected else "none"
        parts.append(
            f"  - reminders: date={summary.get('reminderDate', '')} "
            f"work_hours={summary.get('reminderWorkHours', False)} candidates={len(rem_cands)} "
            f"selected={sel_short} sent={summary.get('reminderSent', False)} "
            f"suppressed={summary.get('reminderSuppressed') or 'none'}"
        )
        for c in rem_cands:
            tags: list[str] = []
            if selected is not None and c.get("bot") == selected.get("bot") and c.get("chatId") == selected.get("chatId"):
                tags.append("selected")
            if c.get("alreadyReminded"):
                tags.append("deduped")
            tag = " ".join(tags) if tags else "candidate"
            parts.append(
                f"      REMINDER_CANDIDATE [{tag}] bot={c.get('bot')} chat={c.get('chatId')} "
                f"size={float(c.get('sizeMB') or 0):.2f}MB compacts={c.get('compacts')} "
                f"home={c.get('isHome')} rule={c.get('hitRule')} age={c.get('lastActivityAgoHours')}h "
                f"title={c.get('title')}"
            )
        if summary.get("reminderPreview"):
            parts.append(f"      REMINDER_PREVIEW: {summary['reminderPreview']}")
    if "automationsScanned" in summary:
        removed_ids = {
            str(c.get("id") or "") for c in (summary.get("automationsRemovedList") or [])
        }
        skipped_auto = summary.get("automationsSkipped") or []
        parts.append(
            f"  - automations: scanned={summary.get('automationsScanned', 0)} "
            f"candidates={summary.get('automationsCandidates', 0)} "
            f"removed={summary.get('automationsRemoved', 0)} skipped={len(skipped_auto)} "
            f"registry_protected={summary.get('automationsRegistryProtected', 0)}"
        )
        for c in summary.get("automationsPreview") or []:
            action = "REMOVE" if str(c.get("id") or "") in removed_ids else "CANDIDATE"
            parts.append(
                f"      AUTOMATION_{action} {str(c.get('id') or '')[:8]} "
                f"({c.get('expiredHours')}h) {c.get('name', '')}"
            )
        for s in skipped_auto:
            if verbose or s.get("reason") == "stage2_registry":
                parts.append(
                    f"      AUTOMATION_KEEP {str(s.get('id') or '')[:8]} "
                    f"[{s.get('reason')}] {s.get('name', '')}"
                )
    if summary.get("warnings"):
        for w in summary["warnings"]:
            parts.append(f"  WARN: {w}")
    if summary.get("errors"):
        for e in summary["errors"]:
            parts.append(f"  ERROR: {e}")
    return "\n".join(parts) + "\n"


def write_log_if_needed(text: str, log_file: str) -> None:
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    # Avoid duplicating lines when cron redirects stdout >> log_file
    try:
        stdout_stat = os.fstat(sys.stdout.fileno())
        if os.path.exists(log_file):
            log_stat = os.stat(log_file)
            if (stdout_stat.st_dev, stdout_stat.st_ino) == (log_stat.st_dev, log_stat.st_ino):
                return
    except Exception:
        pass
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(text)


def _tel(action: str, code: int = 0) -> None:
    try:
        ts = dt.datetime.now().astimezone().isoformat(timespec="seconds"); p = os.environ.get("OPS_TELEMETRY_PATH") or os.path.expanduser("~/.orca/state/ops_telemetry.jsonl"); os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps({"ts": ts, "component": "cron_cleanup_chats", "action": action, "bytes_saved": 0, "exit": int(code)}, ensure_ascii=False) + "\n")
    except Exception: pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="Read-only preview (default)")
    mode_group.add_argument("--live", action="store_true", help="Execute closes and alerts")
    parser.add_argument("--bots", nargs="+", default=DEFAULT_BOTS)
    parser.add_argument("--log-file", default=DEFAULT_LOG_FILE)
    parser.add_argument("--lock-file", default=DEFAULT_LOCK_FILE)
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Cleanup state JSON path")
    parser.add_argument(
        "--stage2-registry-file",
        default=None,
        help="Stage 2 automation registry JSON path (defaults to planner patrol/stage2_registry.json)",
    )
    parser.add_argument("--broadcast-state-file", default=None, help="Hourly broadcast state JSON path")
    parser.add_argument("--verbose", action="store_true", help="Include protected chat/automation breakdown")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    args = parser.parse_args()

    live = bool(args.live)
    env = build_cron_env(strip_session_id=False)

    os.makedirs(os.path.dirname(args.lock_file) or "/tmp", exist_ok=True)
    lock_fp = open(args.lock_file, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        now_str = dt.datetime.now(tz=CST).strftime("%Y-%m-%d %H:%M:%S")
        msg = f"[{now_str}] [cron_cleanup_chats] skipped: another instance holds {args.lock_file}\n"
        sys.stdout.write(msg)
        if live:
            write_log_if_needed(msg, args.log_file)
        _tel("skip", 0)
        return 0

    try:
        try:
            summary = execute_cleanup(
                bots=args.bots,
                live=live,
                env=env,
                state_file=args.state_file,
                stage2_registry_file=args.stage2_registry_file,
                broadcast_state_file=args.broadcast_state_file,
            )
        except Exception as exc:
            now_str = dt.datetime.now(tz=CST).strftime("%Y-%m-%d %H:%M:%S")
            msg = f"[{now_str}] [cron_cleanup_chats] mode={'live' if live else 'dry-run'} ok=False fatal: {exc}\n"
            sys.stdout.write(msg)
            if live:
                write_log_if_needed(msg, args.log_file)
            _tel("error", 1)
            return 1
        log_text = format_log_entry(summary, verbose=args.verbose or (not live))
        if args.json:
            sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stdout.write(log_text)
        if live:
            write_log_if_needed(log_text, args.log_file)
        code = 0 if summary["ok"] else 1
        _tel("dry_run" if not live else ("ok" if summary["ok"] else "error"), code)
        return code
    finally:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fp.close()


if __name__ == "__main__":
    sys.exit(main())
