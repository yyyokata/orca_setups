#!/usr/bin/env python3
"""Zero-token 6-hour Orca sub-chat cleanup cron gate.


Features:
  - Explicit cron-safe PATH & ORCA_CLI_COMMAND setup
  - Non-blocking flock re-entrancy guard
  - Enforces 5 hard protection redlines with strict fail-safe on CLI/JSON parse errors
  - Enforces cleanup rules (periodic/one-shot runs, bot notify/cron >=30m, untitled non-Home >=2h,
    cross-bot handoff / project sub-chat / collab / sync >=15m, owner chat >=6h, idle >24h)
  - Removes expired disabled --once automations after >=24h grace, protecting enabled/recurring/Stage2
    registry/active-run entries; corrupt registry fails closed
  - Tracks first_refused_at for refused chats in live state and auto-clears on close/recovery
  - Classifies >24h refused zombies into categories (open_bot_request_replyable /
    virtual_handle_terminal_not_found / orphan_blocked_task_fenced / ...); auto-settles only
    open_bot_request_replyable (>=2h grace); for genuine orphan_blocked_task_fenced chats with
    active_dc==0 and idle >=2h sends one concise self-clean wake to the original chat through a
    real native Orca sender (never task-update, never impersonating the target), records the
    sent message id in state to prevent repeat wakes, and skips fruitless close retries
  - Auto-rolls over idle over-limit Bot Home chats (>=4MB or >=1 compact, idle >=15m,
    0 running workers, no unanswered user turn/unread mail) via extract_handoff_card.py
    + `orca bot new-chat` + 1-line status pointer
  - Batch closes <=100 chat IDs per call in --live mode only and aggregates refused reasons
  - Writes structured logs to memory/archive/cron-cleanup.log (0 Token when no alert)
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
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
DEFAULT_BOT_CHATS_SNAPSHOT = os.environ.get("ORCA_BOT_CHATS_SNAPSHOT") or os.path.join(
    ORCA_ROOT, "state", "bot-chats-snapshot.json"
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
HANDOFF_CARD_SCRIPT = os.environ.get(
    "ORCA_HANDOFF_CARD_SCRIPT",
    os.path.join(ORCA_ROOT, "bots", "shared-rules", "extract_handoff_card.py"),
)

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
UNTITLED_CHAT_IDLE_MS = 2 * 3600 * 1000  # Rule 2c: untitled / "(untitled)" non-Home chat idle >= 2 hours
OWNER_CHAT_IDLE_MS = 1 * 3600 * 1000     # Rule 3: owner-participated chat idle >= 1 hour
LONG_WAIT_ARCHIVE_IDLE_MS = 1 * 3600 * 1000
LONG_WAIT_ARCHIVE_MARKER = "[长等单归档]"
LONG_WAIT_MIGRATE_STATUSES = frozenset({"waiting", "planned"})
GENERAL_IDLE_MS = 24 * 60 * 60 * 1000    # Rule 3: idle > 24 hours
AUTOMATION_ONCE_GRACE_MS = 24 * 60 * 60 * 1000
BROADCAST_TITLE_MARKER = "全队事务播报"
DAILY_REVIEW_TITLE_MARKER = "每日全天效率与质量复盘"
BROADCAST_MIN_PROTECT_MS = 2 * 60 * 60 * 1000
BROADCAST_UNREAD_MAX_PROTECT_MS = 6 * 60 * 60 * 1000
REFUSED_ZOMBIE_MS = 24 * 60 * 60 * 1000  # refused > 24h -> zombie classification / auto-settle
ORPHAN_WAKE_GRACE_H = 2.0                # orphan blocked task self-clean wake grace (hours, idle)
MAIL_SETTLE_GRACE_H = 2.0                # mail self-clean wake target idle/grace (hours, scaled)
MAIL_FENCED_CLOSED_NOTE = "目标已关受 Orca `consumer_fenced` 锁定，需 UI 手动关闭"
INBOUND_FENCED_CLOSED_NOTE = "源发送方会话已关闭，`reply` 必返 `session_caller_not_live`，跳过无效重试"
LONG_SESSION_REMINDER_PREFIX = "[长会话轻提醒]"
HOME_AUTO_RESET_BYTES = 4 * 1024 * 1024
HOME_AUTO_RESET_COMPACTS = 1
HOME_AUTO_RESET_IDLE_MS = 15 * 60 * 1000
OVERLIMIT_SUBCHAT_BYTES, OVERLIMIT_SUBCHAT_COMPACTS, OVERLIMIT_SUBCHAT_IDLE_MS = 5 * 1024 * 1024, 2, 30 * 60 * 1000
CLOSE_BATCH_SIZE = 100
RELAY_CLOSE_GRACE_MS = 5 * 60 * 1000
RELAY_SCAN_WINDOW_MS = 48 * 60 * 60 * 1000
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
META_PREFIX_RE = re.compile(
    r"^\s*(?:(?:\[(?:scope|review|tier|action|round|bucket|m)\s*:[^\]]*\]|"
    r"(?:scope|review|tier|action|round|bucket|m)\s*:\s*[A-Za-z0-9_.-]+)\s*)+",
    re.IGNORECASE,
)
_BOT_PREFIX_NAMES = [str(x) for x in (_CFG.get("bot_prefix_names") or ["utility", "planner", "lead", "worker", "your owner's agent"])]
BOT_PREFIX_RE = re.compile(r"^(?:" + "|".join(re.escape(x) for x in _BOT_PREFIX_NAMES) + r")\s*:\s*", re.IGNORECASE)
_BOT_HANDOFF_NAMES = [str(x) for x in dict.fromkeys(list(_BOTS_MAP.values()) + _BOT_PREFIX_NAMES + DEFAULT_BOTS) if x and x != "your owner's agent"]
BOT_HANDOFF_PREFIX_RE = re.compile(r"^(" + "|".join(re.escape(x) for x in _BOT_HANDOFF_NAMES) + r")\s*[:：]\s*", re.IGNORECASE)
REVIEW_TAG_RE = re.compile(r"\[review\s*:", re.IGNORECASE)
OWNER_AGENT_PREFIX = "your owner's agent"
BRIDGE_CHAT_PREFIX = "fei" + "shu-bridge:"
BRIDGE_SENDER_ADDRESS = "fei" + "shu-bridge"
HOUSEKEEPING_TEXT_PREFIXES = ("Tidy-up: tidy your memory", "Look around: find what is waiting", "[长会话轻提醒]")
_UTILITY_BOT_NAME = str(_BOTS_MAP.get("utility") or "utility")
_NOTIFY_PREFIX_NAMES = list(dict.fromkeys(
    [str(x) for x in (_CFG.get("notify_prefix_names") or [_UTILITY_BOT_NAME, "cron-health-patrol", "cron-canary-gate", "cron-cleanup-gate", "ci-watcher"]) if x]
    + ["orca:background-tasks"]
))
FAST_NOTIFY_PREFIX_RE = re.compile(
    r"^(?:(?:(?:" + "|".join(re.escape(x) for x in _NOTIFY_PREFIX_NAMES) + r")|cron-[a-z0-9_-]+)\s*:\s*|\[cron-[a-z0-9_-]+\]\s*)",
    re.IGNORECASE,
)
UNTITLED_CHAT_TITLES = frozenset({"", "(untitled)"})
ITEM_REF_RE = re.compile(r"\bitem\s*[:#]?\s*(\d+)\b", re.IGNORECASE)
MR_BANG_RE = re.compile(r"(?:^|[^\w])!(\d{2,6})\b")
MR_WORD_RE = re.compile(r"\bMR\s*#?\s*(\d{2,6})\b", re.IGNORECASE)
MR_URL_RE = re.compile(r"/merge_requests/(\d+)")

OWNER_BOTS = set(str(x) for x in (_CFG.get("owner_bots") or ["utility", "planner"]))
INTERNAL_COLLAB_BOTS = set(str(x) for x in (_CFG.get("internal_collab_bots") or ["lead", "worker"]))
PLANNER_BOT = str(_BOTS_MAP.get("planner") or "planner")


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


def extract_automation_session_ids(auto: dict[str, Any]) -> set[str]:
    """Read only schema-targeted automation session/chat fields; never recurse arbitrary keys."""
    out: set[str] = set()
    if not isinstance(auto, dict):
        return out
    def _add(val: Any) -> None:
        if isinstance(val, str) and val.strip():
            out.add(val.strip())
    _add(auto.get("sessionId"))
    bot_obj = auto.get("bot")
    if isinstance(bot_obj, dict):
        runs_in = str(bot_obj.get("runsIn") or "")
        if runs_in.startswith("chat:"):
            _add(runs_in.split(":", 1)[1])
        chat_obj = bot_obj.get("chat")
        if isinstance(chat_obj, dict):
            _add(chat_obj.get("sessionId"))
            _add(chat_obj.get("id"))
    for key in ("runContext", "sourceContext", "target"):
        ctx = auto.get(key)
        if isinstance(ctx, dict):
            for field in ("sessionId", "chatId", "targetChatId"):
                _add(ctx.get(field))
    return out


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
    s = META_PREFIX_RE.sub("", s)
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


def is_long_wait_archive_chat(title: Any) -> bool:
    return LONG_WAIT_ARCHIVE_MARKER in str(title or "")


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


def is_untitled_chat(title: str) -> bool:
    return (title or "").strip().lower() in UNTITLED_CHAT_TITLES


def is_cross_bot_handoff_title(bot: str, title: str) -> bool:
    m = BOT_HANDOFF_PREFIX_RE.match((title or "").strip())
    return bool(m and m.group(1).strip().lower() != (bot or "").strip().lower())


def is_project_subchat_chat(title: str) -> bool:
    t = (title or "").strip()
    if not t or t.lower().startswith(OWNER_AGENT_PREFIX) or t.lower().startswith(BRIDGE_CHAT_PREFIX):
        return False
    return bool(REVIEW_TAG_RE.search(t) or ITEM_REF_RE.search(t))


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


def load_chat_journal_participation(
    chats: list[dict[str, Any]], *, session_db_path: str | None = None
) -> tuple[set[str], set[str]]:
    """Read-only: return (bot_initiated_chat_ids, human_participated_chat_ids) from native journals.

    human_participated_chat_ids requires an explicit human journal message (typedBy / bridge
    sender) and is never inferred from title/lastAsked heuristics.
    """
    cids = list(dict.fromkeys(str(c.get("id") or "").strip() for c in chats
                              if isinstance(c, dict) and c.get("id") and not c.get("closed")))
    cids = [c for c in cids if c]
    if not cids:
        return set(), set()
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
        return set(), set()
    bot_ids = {cid for cid in cids if _is_bot_initiated_by_journal(rows_by_sid.get(cid, []))}
    human_ids = {cid for cid in cids if any(_journal_message_kind(b) == "human" for b in rows_by_sid.get(cid, []))}
    return bot_ids, human_ids


def _record_asker_kinds(record: Any) -> set[str]:
    if isinstance(record, str):
        try:
            record = json.loads(record)
        except Exception:
            return set()
    if not isinstance(record, dict):
        return set()
    kinds: set[str] = set()
    for key in ("askers", "askedBy"):
        vals = record.get(key)
        if isinstance(vals, list):
            for item in vals:
                if isinstance(item, dict) and isinstance(item.get("kind"), str):
                    kind = item["kind"].strip().lower()
                    if kind:
                        kinds.add(kind)
    return kinds


def load_orchestration_chat_participation(
    chats: list[dict[str, Any]], *, orch_db_path: str | None = None
) -> set[str]:
    """Read-only structured owner participation from orchestration.db messages/bot_requests."""
    cids = {str(c.get("id") or "").strip() for c in (chats or []) if isinstance(c, dict) and c.get("id")}
    cids.discard("")
    if not cids:
        return set()
    db_path = orch_db_path or ORCHESTRATION_DB
    if not os.path.isfile(db_path):
        return set()
    run_to_sid: dict[str, str] = {}
    rows: list[tuple] = []
    try:
        con = _open_orca_sqlite_ro(db_path)
        try:
            for rid, coord in con.execute("SELECT id, coordinator_orca_session_id FROM runs").fetchall():
                if coord:
                    run_to_sid[str(rid)] = str(coord).strip()
            rows = con.execute(
                "SELECT m.from_handle, m.to_handle, m.type, br.record "
                "FROM messages m LEFT JOIN bot_requests br ON br.message_id = m.id "
                "WHERE m.from_handle = 'chat-bridge'"
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return set()
    human_ids: set[str] = set()
    for from_handle, to_handle, msg_type, record in rows:
        if str(from_handle or "").strip().lower() != "chat-bridge":
            continue
        if not isinstance(msg_type, str) or not msg_type.strip():
            continue
        if "owner" not in _record_asker_kinds(record):
            continue
        target = str(to_handle or "").strip()
        cid = ""
        if target.startswith("orca_session_id:"):
            cid = target[len("orca_session_id:"):].strip()
        elif target.startswith("run:"):
            cid = run_to_sid.get(target[4:], "")
        if cid and cid in cids:
            human_ids.add(cid)
    return human_ids


def _orchestration_table_columns(con: Any, table: str) -> list[str]:
    return [str(row[1]) for row in con.execute(f"PRAGMA table_info({table})").fetchall()]


def load_bot_status_only_chat_ids(
    chats: list[dict[str, Any]], *, orch_db_path: str | None = None,
    human_participated_chat_ids: set[str] | None = None,
) -> set[str]:
    """Read-only narrow set of chats whose orchestration traffic is pure status sync.

    Uses only structural schema fields messages.type / bot_requests.purpose (plus
    explicit owner asker kinds and message sender classification).  Any schema
    mismatch raises RuntimeError with the real observed columns instead of
    silently falling back to a guessed classification.
    """
    chat_by_id = {
        str(c.get("id") or "").strip(): c for c in (chats or [])
        if isinstance(c, dict) and c.get("id") and not c.get("closed")
    }
    if not chat_by_id:
        return set()
    db_path = orch_db_path or ORCHESTRATION_DB
    if not db_path or not os.path.isfile(db_path):
        raise RuntimeError(f"orchestration_db_unavailable: {db_path}")
    try:
        con = _open_orca_sqlite_ro(db_path)
    except Exception as exc:
        raise RuntimeError(f"orchestration_db_unreadable: {type(exc).__name__}: {exc}") from exc
    try:
        required = {
            "messages": ("id", "from_handle", "to_handle", "type"),
            "bot_requests": ("message_id", "purpose", "record"),
            "runs": ("id", "coordinator_orca_session_id"),
        }
        actual_cols: dict[str, list[str]] = {}
        for table, cols in required.items():
            actual = _orchestration_table_columns(con, table)
            actual_cols[table] = actual
            missing = [c for c in cols if c not in actual]
            if missing:
                raise RuntimeError(
                    f"orchestration_schema_conflict: table={table} missing_columns={missing} actual_columns={actual}"
                )
        run_to_sid: dict[str, str] = {}
        for rid, coord in con.execute("SELECT id, coordinator_orca_session_id FROM runs").fetchall():
            if rid and coord:
                run_to_sid[str(rid)] = str(coord).strip()
        rows = con.execute(
            "SELECT m.id, m.from_handle, m.to_handle, m.type, br.purpose, br.record "
            "FROM messages m LEFT JOIN bot_requests br ON br.message_id = m.id"
        ).fetchall()
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"orchestration_schema_conflict: query_failed={type(exc).__name__}: {exc}") from exc
    finally:
        con.close()

    human_ids = {str(x).strip() for x in (human_participated_chat_ids or set()) if str(x).strip()}
    seen_ids: set[str] = set()
    disqualified: set[str] = set()
    for _mid, from_handle, to_handle, msg_type, purpose, record in rows:
        target = str(to_handle or "").strip()
        cid = ""
        if target.startswith("orca_session_id:"):
            cid = target[len("orca_session_id:"):].strip()
        elif target.startswith("run:"):
            cid = run_to_sid.get(target[len("run:"):].strip(), "")
        if not cid or cid not in chat_by_id:
            continue
        seen_ids.add(cid)
        fh = str(from_handle or "").strip().lower()
        typ = str(msg_type or "").strip().lower()
        purp = str(purpose or "").strip().lower()
        kinds = _record_asker_kinds(record)
        pure = True
        if typ != "status":
            pure = False
        if purp and purp != "status":
            pure = False
        if kinds & {"owner", "human"}:
            pure = False
        if fh == "chat-bridge" or not fh:
            pure = False
        if pure:
            cls = classify_orchestration_message(from_handle, msg_type, record)
            if cls[0] != "async":
                pure = False
        if not pure:
            disqualified.add(cid)

    eligible: set[str] = set()
    for cid in seen_ids:
        if cid in disqualified or cid in human_ids:
            continue
        title = str((chat_by_id.get(cid) or {}).get("title") or "")
        if is_fast_notify_chat(title):
            continue
        eligible.add(cid)
    return eligible


def is_excluded_from_text_item_protection(
    title: str, chat_id: str = "", bot_status_only_chat_ids: set[str] | None = None,
) -> bool:
    """Only periodic/one-shot runs, one-way notifications, tmp- and narrow pure-status sync chats are excluded."""
    t = (title or "").strip()
    grp, _ = periodic_group_key(t)
    if grp is not None:
        return True
    if FAST_NOTIFY_PREFIX_RE.match(t):
        return True
    if t.lower().startswith("tmp-"):
        return True
    if chat_id and chat_id in (bot_status_only_chat_ids or set()):
        return True
    return False


def is_owner_participated_chat(
    bot: str,
    chat: dict[str, Any],
    person_session_ids: set[str],
    automation_session_ids: set[str],
    human_participated_chat_ids: set[str] | None = None,
) -> bool:
    cid = str(chat.get("id") or "")
    if cid in person_session_ids:
        return True
    title = str(chat.get("title") or "").strip()
    human_ids = human_participated_chat_ids or set()
    if title.lower().startswith(BRIDGE_CHAT_PREFIX) and cid in human_ids:
        return True
    if bot not in OWNER_BOTS:
        return False

    grp, _ = periodic_group_key(title)
    if grp is not None:
        return False
    if BOT_PREFIX_RE.match(title) or FAST_NOTIFY_PREFIX_RE.match(title):
        return False
    if title.lower().startswith("tmp-"):
        return False
    if cid in human_ids:
        # Explicit structured human evidence (journal typedBy/bridge sender or
        # orchestration chat-bridge owner request) is authoritative.
        return True
    if cid in automation_session_ids:
        return False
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
                "status": str(it.get("status") or "").strip().lower(),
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
    bot_status_only_chat_ids: set[str] | None = None,
) -> str | None:
    cid = str(chat.get("id") or "")
    is_direct = cid in item_index["directChatIds"]
    title = str(chat.get("title") or "")
    # Never let periodic/one-shot run chats, one-way notifications, tmp or narrow status-only sync
    # chats inherit text item protection merely by mentioning an Item or MR number in prose.
    excluded = is_excluded_from_text_item_protection(
        title, chat_id=cid, bot_status_only_chat_ids=bot_status_only_chat_ids,
    )
    if excluded and not is_direct:
        return None

    last_asked = str(chat.get("lastAsked") or "")
    chat_act = int(chat.get("lastActivityAt") or 0)
    norm_chat_title = normalize_text(title)
    is_stale = age_ms is not None and age_ms > GENERAL_IDLE_MS

    # Only match open items owned by THIS bot (never cross-protect another bot's unrelated sub-chat).
    chat_mrs = extract_mr_numbers(title)
    ref_nums = extract_item_numbers(title) | extract_item_numbers(last_asked)
    title_item_nums = extract_item_numbers(title)

    for meta in item_index["items"]:
        it_num = meta["number"]
        # Items directly bound to this chat are covered by is_direct below; every OTHER
        # open item must still be checked before direct protection can short-circuit.
        if is_direct and meta.get("chatId") == cid:
            continue
        it_norm = meta["normTitle"]
        missing_or_home = meta["isHome"] or (not meta["directChatOpen"])
        is_newer_rollover = (not is_stale) and (chat_act >= meta["chatLastActivityAt"])
        # An explicit title Item # that points to other items blocks only fuzzy title/rollover matches for this item.
        fuzzy_allowed = (not title_item_nums) or (it_num in title_item_nums)

        # Direct title overlap for an active dedicated project main chat / rolled-over item chat
        if fuzzy_allowed and len(it_norm) >= 10 and len(norm_chat_title) >= 10:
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
            if fuzzy_allowed and prefix_len >= 6 and it_norm[:prefix_len] in norm_chat_title:
                if missing_or_home or not BOT_PREFIX_RE.match(title):
                    return f"open_item_rollover:#{it_num}"
    return "open_item_direct_chat" if is_direct else None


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
    human_participated_chat_ids: set[str] | None = None,
    bot_status_only_chat_ids: set[str] | None = None,
    long_wait_archive_blocked_ids: set[str] | None = None,
    long_wait_archive_gate_ok: bool = True,
    time_scale: float = 1.0,
) -> dict[str, Any]:
    """Classify all non-closed chats of a bot into protected / kept / close candidates."""
    ts = float(time_scale) if time_scale and time_scale > 0 else 1.0
    active_window_ms = int(ACTIVE_WINDOW_MS * ts)
    bot_collab_idle_ms = int(BOT_COLLAB_IDLE_MS * ts)
    one_shot_run_idle_ms = int(ONE_SHOT_RUN_IDLE_MS * ts)
    fast_notify_idle_ms = int(FAST_NOTIFY_IDLE_MS * ts)
    untitled_chat_idle_ms = int(UNTITLED_CHAT_IDLE_MS * ts)
    owner_chat_idle_ms = int(OWNER_CHAT_IDLE_MS * ts)
    long_wait_archive_idle_ms = int(LONG_WAIT_ARCHIVE_IDLE_MS * ts)
    general_idle_ms = int(GENERAL_IDLE_MS * ts)
    broadcast_min_protect_ms = int(BROADCAST_MIN_PROTECT_MS * ts)
    broadcast_unread_max_protect_ms = int(BROADCAST_UNREAD_MAX_PROTECT_MS * ts)
    open_chats = [c for c in chats if isinstance(c, dict) and not c.get("closed")]
    initiated_ids = bot_initiated_chat_ids or set()
    status_only_ids = bot_status_only_chat_ids or set()
    archive_blocked_ids = long_wait_archive_blocked_ids or set()
    chats_by_id = {str(c.get("id") or ""): c for c in open_chats if c.get("id")}
    item_index = build_open_item_index(bot, items, all_open_item_numbers, chats_by_id)
    open_items_by_chat: dict[str, list[dict[str, Any]]] = {}
    for meta in item_index["items"]:
        if meta.get("chatId"):
            open_items_by_chat.setdefault(str(meta["chatId"]), []).append(meta)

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
        is_archive_chat = is_long_wait_archive_chat(title)

        # Redline 1: Home
        if c.get("home") is True:
            reasons.append("home")
        # Redline 2: Self
        if c.get("self") is True or (self_session_id and cid == self_session_id):
            reasons.append("self")
        # Redline 3: Working or active <5m (or targeted by enabled automation)
        if cid in working_session_ids:
            reasons.append("working")
        if age_ms < active_window_ms:
            reasons.append("active_under_5m")
        if cid in targeted_auto_chat_ids:
            reasons.append("automation_target")
        if is_archive_chat:
            reasons.append("long_wait_archive_whitelist")
        # Redline 4: Open Item
        item_reason = match_open_item_reason(
            bot, c, item_index, age_ms=age_ms,
            bot_status_only_chat_ids=status_only_ids,
        )
        if item_reason:
            reasons.append(item_reason)
        # Redline 5: Owner participated (>=1h idle flows to rule3_owner_chat_idle_1h)
        owner_participated = is_owner_participated_chat(
            bot, c, person_session_ids, automation_session_ids, human_participated_chat_ids
        )
        if owner_participated and age_ms < owner_chat_idle_ms:
            reasons.append("owner_participated_under_1h")
        if broadcast_state_chat_id and cid == broadcast_state_chat_id:
            reasons.append("latest_broadcast_state")

        # Old-broadcast unread/2h/metadata fail-closed protection is decided before
        # Plan A so a direct Waiting/Planned item cannot bypass it.
        guard_reason: str | None = None
        if cid in old_periodic_ids and is_broadcast_chat(title):
            meta = (broadcast_meta or {}).get(cid) or {}
            last_out = max(int(raw_act), int(meta["lastOutputAtMs"]) if _is_positive_number(meta.get("lastOutputAtMs")) else 0)
            created_ms = int(meta.get("createdAtMs") or c.get("createdAt") or 0)
            is_unread = meta.get("unread") is True or c.get("unread") is True
            unread_guard = is_unread and now_ms - max(created_ms, last_out) < broadcast_unread_max_protect_ms
            guard_reason = ("broadcast_meta_unavailable" if broadcast_guard_fail_closed else "broadcast_unread" if unread_guard else
                "broadcast_created_under_2h" if created_ms > 0 and now_ms - created_ms < broadcast_min_protect_ms else "broadcast_output_under_2h" if now_ms - last_out < broadcast_min_protect_ms else None)
        if guard_reason:
            reasons.append(guard_reason)

        # Plan A: pure Waiting/Planned open-item chats idle >=1h may be silently archived.
        chat_items = open_items_by_chat.get(cid) or []
        plan_a_candidate = (
            long_wait_archive_gate_ok
            and item_reason == "open_item_direct_chat"
            and (age_ms <= general_idle_ms or match_open_item_reason(
                bot, c, item_index, age_ms=0,
                bot_status_only_chat_ids=status_only_ids,
            ) == "open_item_direct_chat")
            and cid not in archive_blocked_ids
            and cid not in active_latest_periodic_ids
            and bool(chat_items)
            and all(str(it.get("status") or "") in LONG_WAIT_MIGRATE_STATUSES for it in chat_items)
            and age_ms >= long_wait_archive_idle_ms
            and not any(r != "open_item_direct_chat" for r in reasons)
        )
        if reasons and not plan_a_candidate:
            protected.append(
                {
                    "id": cid,
                    "title": title,
                    "ageHours": round(age_ms / 3600000.0, 2),
                    "reason": ",".join(reasons),
                }
            )
            continue
        if plan_a_candidate:
            candidates.append({"id": cid, "title": title, "ageHours": round(age_ms / 3600000.0, 2), "rule": "rule4_long_wait_archive_1h"})
            continue

        # Not protected -> evaluate cleanup rules
        is_fast_notify = is_fast_notify_chat(title)
        is_sync_or_tmp = (
            title.lower().startswith("tmp-") or cid in status_only_ids
        ) and cid not in (human_participated_chat_ids or set()) and cid not in person_session_ids
        close_rule: str | None = None
        if cid in old_periodic_ids:
            close_rule = "rule1_old_periodic_run"
        elif cid in inactive_or_oneshot_run_ids:
            if age_ms >= one_shot_run_idle_ms:
                close_rule = "rule1_inactive_or_oneshot_run_30m"
        elif cid not in active_latest_periodic_ids:
            if is_fast_notify:
                if age_ms >= fast_notify_idle_ms:
                    close_rule = "rule2_bot_notify_or_cron_30m"
            elif is_sync_or_tmp and age_ms >= bot_collab_idle_ms:
                close_rule = "rule2_bot_sync_or_tmp_15m"
            elif is_cross_bot_handoff_title(bot, title) and cid in initiated_ids and age_ms >= bot_collab_idle_ms:
                close_rule = "rule2_bot_cross_bot_or_project_15m"
            elif is_project_subchat_chat(title) and cid in initiated_ids and age_ms >= bot_collab_idle_ms:
                close_rule = "rule2_bot_cross_bot_or_project_15m"
            elif bot in INTERNAL_COLLAB_BOTS and cid in initiated_ids and age_ms >= bot_collab_idle_ms:
                close_rule = "rule2_bot_internal_collab_15m"
            elif is_untitled_chat(title) and not owner_participated and age_ms >= untitled_chat_idle_ms:
                close_rule = "rule2_untitled_idle_2h"

        if close_rule is None and cid not in active_latest_periodic_ids:
            if owner_participated and age_ms >= owner_chat_idle_ms:
                close_rule = "rule3_owner_chat_idle_1h"
            elif age_ms > general_idle_ms:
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
            if cid in active_latest_periodic_ids:
                kept_reason = "latest_periodic_run"
            elif cid in inactive_or_oneshot_run_ids:
                kept_reason = "oneshot_run_under_30m"
            elif is_fast_notify:
                kept_reason = "notify_under_30m"
            elif is_untitled_chat(title) and not owner_participated:
                kept_reason = "untitled_under_2h"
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
    empty = {"version": 1, "refused_chats": {}, "owner_participated_chats": {}, "orphan_task_wakes": {}, "mail_settle_wakes": {}}
    if not path or not os.path.exists(path):
        return empty, ""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError("state root is not a JSON object")
        for key in ("refused_chats", "owner_participated_chats", "orphan_task_wakes", "mail_settle_wakes"):
            val = data.get(key)
            if val is not None and not isinstance(val, dict):
                raise ValueError(f"{key} is not an object")
            data[key] = dict(val or {})
        data["version"] = 1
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
    blocker_snapshot: dict[str, Any] | None = None,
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
    if isinstance(blocker_snapshot, dict):
        for cid, entry in list(next_refused.items()):
            if cid in refused_entries:
                continue
            bot = str((entry or {}).get("bot") or "")
            if bot in failed_bots or bot not in (bot_plans or {}):
                continue
            if classify_zombie_blocker(cid, blocker_snapshot)["category"] == "clear":
                next_refused.pop(cid, None)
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


def reconcile_orphan_task_wakes(
    state: dict[str, Any] | None,
    bot_plans: dict[str, dict[str, Any]] | None,
    bot_chats_map: dict[str, list[dict[str, Any]]] | None,
    failed_bots: set[str],
    closed_ids: set[str],
    blocker_snapshot: dict[str, Any] | None = None,
    *,
    state_key: str = "orphan_task_wakes",
) -> dict[str, dict[str, Any]]:
    """Keep one wake marker per unresolved episode; evict closed/absent/clear chats."""
    prev_raw = (state or {}).get(state_key) if isinstance(state, dict) else None
    if state_key == "mail_settle_wakes" and isinstance(prev_raw, dict):
        prev_raw = {k: ({**v, "bot": str(v.get("targetBot") or "")} if isinstance(v, dict) else v) for k, v in prev_raw.items()}
    kept = _carry_live_state_entries(prev_raw, bot_plans, bot_chats_map, failed_bots, closed_ids)
    if isinstance(blocker_snapshot, dict):
        open_mids = {str(q.get("mid") or "").strip() for q in (blocker_snapshot.get("openReqs") or []) if isinstance(q, dict)}
        for cid in list(kept):
            entry = kept.get(cid) or {}
            bot = str(entry.get("bot") or "")
            if state_key != "mail_settle_wakes" and (bot in failed_bots or bot not in (bot_plans or {})): continue
            mids = [str(m).strip() for m in (entry.get("msgIds") or []) if str(m).strip()]
            own_open = state_key == "mail_settle_wakes" and str(entry.get("messageId") or "").strip() in open_mids
            if not own_open:
                if mids and not any(m in open_mids for m in mids):
                    kept.pop(cid, None); continue
                sources = [s for s in (entry.get("sources") or []) if isinstance(s, dict)]
                alive = False
                for src in sources:
                    sb, sc = str(src.get("bot") or ""), str(src.get("chatId") or "").strip()
                    chats = (bot_chats_map or {}).get(sb)
                    if sc and sc not in closed_ids and (sb in failed_bots or sb not in (bot_plans or {}) or not isinstance(chats, list) or sc in {str(c.get("id") or "") for c in chats if isinstance(c, dict) and not c.get("closed")}):
                        alive = True; break
                if sources and not alive:
                    kept.pop(cid, None); continue
            if classify_zombie_blocker(cid, blocker_snapshot)["category"] == "clear": kept.pop(cid, None)
    if state_key == "mail_settle_wakes":
        for entry in kept.values(): entry.pop("bot", None)
    return kept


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


def _sqlite_rows(path: str, sql: str, args: tuple = ()) -> list[tuple]:
    con = _open_orca_sqlite_ro(path)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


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
            "compacts": _count_jsonl_compacts(fp) if size >= 256 * 1024 else 0,
        }
    return None


def _default_session_meta_resolver(session_db_path: str | None = None) -> Callable[[str, str], dict[str, Any] | None]:
    cache: dict[str, Any] = {"map": None}

    def resolve(bot: str, chat_id: str) -> dict[str, Any] | None:
        if cache["map"] is None:
            cache["map"] = load_chat_native_session_map(session_db_path)
        return _resolve_chat_session_meta(bot, chat_id, session_map=cache["map"])

    return resolve


def _query_dict_rows(con, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
    cur = con.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _nullish(d: dict[str, Any], key: str) -> Any:
    return d.get(key) if d.get(key) is not None else None


def load_orchestration_blocker_snapshot(orch_db_path: str | None = None, session_db_path: str | None = None, profile_db_path: str | None = None, relay_scan_only: bool = False) -> dict[str, Any] | None:
    """Single read-only native SQLite snapshot for zombie classification, Home safety checks, and relay scan."""
    odb, adb = orch_db_path or ORCHESTRATION_DB, session_db_path or AGENT_SESSION_DB
    if not (os.path.isfile(odb) and os.path.isfile(adb)):
        return None
    adb_con = None
    try:
        adb_con = _open_orca_sqlite_ro(adb)
        odb_con = _open_orca_sqlite_ro(odb)
    except Exception:
        if adb_con is not None:
            try:
                adb_con.close()
            except Exception:
                pass
        return None
    try:
        global_open_sessions: dict[str, int] = {}
        live_sessions: dict[str, int] = {}
        launch_dirs: dict[str, str] = {}
        open_turn_sessions: dict[str, int] = {}
        detached_runs: dict[str, int] = {}
        sessions: dict[str, dict[str, Any]] = {}
        run_to_coord: dict[str, str] = {}
        errors: list[str] = []
        ok = True
        resources: dict[str, dict[str, Any]] = {}
        contexts: dict[str, dict[str, Any]] = {}
        item_chat_ids: list[str] = []
        item_links: list[dict[str, Any]] = []
        text_hashes: list[str] = []
        actor_chat_ids: list[str] = []
        relay_msgs: list[dict[str, Any]] = []
        try:
            for (sid_lower,) in adb_con.execute(
                "SELECT lower(session_id) s FROM agent_session_tabs "
                "UNION SELECT lower(session_id) s FROM agent_session_background"
            ).fetchall():
                if sid_lower:
                    global_open_sessions[str(sid_lower)] = 1
        except Exception:
            adb_con.close()
            odb_con.close()
            return None
        for rid, coord, handle in odb_con.execute(
            "SELECT id, coordinator_orca_session_id, coordinator_handle FROM runs"
        ).fetchall():
            if coord:
                rid_s = str(rid)
                coord_s = str(coord).lower()
                run_to_coord[rid_s] = coord_s
                run_to_coord[rid_s.lower()] = coord_s
            elif not handle:
                detached_runs[str(rid)] = 1
        if not relay_scan_only:
            for sid_raw, record_json, la in adb_con.execute(
                "SELECT r.session_id, r.record_json, c.last_activity_at la "
                "FROM agent_session_records r "
                "LEFT JOIN journal_chat_state c ON c.session_id = r.session_id"
            ).fetchall():
                raw = str(sid_raw or "")
                sid_l = raw.lower()
                try:
                    rec = json.loads(record_json or "{}")
                except Exception:
                    rec = {}
                if not isinstance(rec, dict):
                    rec = {}
                lt = rec.get("lastTurn") if isinstance(rec.get("lastTurn"), dict) else {}
                loc = rec.get("location") if isinstance(rec.get("location"), dict) else {}
                live_sessions[sid_l] = 1
                launch_dir_raw = rec.get("launchDirectory")
                if launch_dir_raw:
                    launch_dirs[sid_l] = str(launch_dir_raw)
                if lt.get("state") == "open":
                    open_turn_sessions[sid_l] = 1
                lease = rec.get("lease") if isinstance(rec.get("lease"), dict) else {}
                ws_path = loc.get("workspacePath")
                if ws_path is None:
                    ws_path = loc.get("workspaceId")
                if ws_path is None:
                    ws_path = None
                sessions[raw] = {
                    "at": _nullish(lt, "at"),
                    "state": None if lt.get("state") is None else str(lt.get("state")),
                    "createdAt": _nullish(rec, "createdAt"),
                    "leaseLive": bool(lease.get("live") is True or lease.get("claimStatus") == "live"),
                    "hasBotCtx": bool(rec.get("botContextKeys") or rec.get("botContext")),
                    "wsKind": _nullish(loc, "workspaceKind"),
                    "wsPath": ws_path,
                    "launchDir": str(launch_dir_raw) if launch_dir_raw else "",
                    "conv": str(rec.get("conversationName")) if rec.get("conversationName") else "",
                    "chatStateAt": la if la is not None else None,
                }
            try:
                for row in _query_dict_rows(
                    odb_con,
                    "SELECT owner_dispatch_id, ownership_state, release_state, retained_reason, "
                    "auto_release_at, terminal_handle, updated_at FROM worker_terminal_resources",
                ):
                    resources[str(row.get("owner_dispatch_id"))] = row
                for row in _query_dict_rows(
                    odb_con,
                    "SELECT id, status, assignee_orca_session_id, creator_orca_session_id, task_id, "
                    "completed_at, progress_updated_at, last_heartbeat_at FROM dispatch_contexts",
                ):
                    contexts[str(row.get("id"))] = row
            except Exception as exc:
                ok = False
                errors.append(f"orchestration_ext:{exc}")
            open_reqs = _query_dict_rows(
                odb_con,
                "SELECT r.from_handle rf, r.message_id mid, m.from_handle mf, m.to_handle mt, "
                "m.read mread, br.to_bot_id tbi, br.record brec "
                "FROM open_bot_requests r LEFT JOIN messages m ON m.id = r.message_id "
                "LEFT JOIN bot_requests br ON br.message_id = r.message_id",
            )
            open_tasks = _query_dict_rows(
                odb_con,
                "SELECT t.id, t.run_id, t.status, r.coordinator_orca_session_id c, r.coordinator_handle h "
                "FROM tasks t JOIN runs r ON r.id = t.run_id "
                "WHERE t.status IN ('pending','ready','dispatched','blocked')",
            )
            active_dc = _query_dict_rows(
                odb_con,
                "SELECT r.coordinator_orca_session_id c, count(*) n "
                "FROM dispatch_contexts d JOIN runs r ON r.id = d.run_id "
                "WHERE d.status IN ('pending','dispatched') GROUP BY r.coordinator_orca_session_id",
            )
            unread = _query_dict_rows(
                odb_con, "SELECT to_handle th, count(*) n FROM messages WHERE read=0 GROUP BY to_handle"
            )
            try:
                bpath = os.path.join(os.path.dirname(os.path.abspath(adb)), "bot-items.sqlite")
                if not bpath or not os.path.isfile(bpath):
                    raise RuntimeError("missing bot-items")
                bcon = _open_orca_sqlite_ro(bpath)
                try:
                    item_chat_ids = list(dict.fromkeys(
                        str(r[0]) for r in bcon.execute(
                            "SELECT DISTINCT chat_id c FROM items WHERE status NOT IN ('done','canceled') "
                            "AND chat_id IS NOT NULL AND chat_id != ''"
                        ).fetchall()
                    ))
                    item_links = _query_dict_rows(
                        bcon,
                        "SELECT l.kind k, l.ref ref FROM item_links l JOIN items i ON i.uid = l.item_uid "
                        "WHERE i.status NOT IN ('done','canceled')",
                    )
                    hash_order: list[str] = []
                    hash_set: set[str] = set()
                    def _scan_text(t: Any) -> None:
                        if not t:
                            return
                        for h in re.findall(r"chat-scratch/([0-9a-f]{32})", str(t)):
                            if h not in hash_set:
                                hash_set.add(h)
                                hash_order.append(h)
                    for title, desc in bcon.execute(
                        "SELECT title, description FROM items WHERE status NOT IN ('done','canceled')"
                    ).fetchall():
                        _scan_text(title)
                        _scan_text(desc)
                    actor_order: list[str] = []
                    actor_set: set[str] = set()
                    for data, actor in bcon.execute(
                        "SELECT e.data d, e.actor a FROM item_events e JOIN items i ON i.uid = e.item_uid "
                        "WHERE i.status NOT IN ('done','canceled')"
                    ).fetchall():
                        _scan_text(data)
                        try:
                            actor_obj = json.loads(actor or "{}")
                        except Exception:
                            actor_obj = {}
                        if isinstance(actor_obj, dict) and actor_obj.get("chatId"):
                            cid = str(actor_obj["chatId"])
                            if cid not in actor_set:
                                actor_set.add(cid)
                                actor_order.append(cid)
                    text_hashes = hash_order
                    actor_chat_ids = actor_order
                finally:
                    bcon.close()
            except Exception as exc:
                ok = False
                errors.append(f"bot_items:{exc}")
        try:
            for row in _query_dict_rows(
                odb_con,
                "SELECT m.id mid, m.sequence seq, m.from_handle fh, m.to_handle th, m.subject subj, "
                "m.body body, m.created_at ct, br.to_bot_id tbi, br.record brec "
                "FROM messages m JOIN bot_requests br ON br.message_id = m.id "
                "WHERE br.from_bot_id = br.to_bot_id AND br.from_bot_id IS NOT NULL AND br.from_bot_id != '' "
                "AND br.purpose = 'handoff' AND (m.body LIKE '%[rollover-relay%' OR m.subject LIKE '%[rollover-relay%') "
                "ORDER BY m.created_at DESC, m.sequence DESC",
            ):
                rec = {}
                try:
                    rec = json.loads(row.get("brec") or "{}")
                except Exception:
                    rec = {}
                if not isinstance(rec, dict):
                    rec = {}
                bname = rec.get("toBotName") or rec.get("fromBotName") or ""
                relay_msgs.append({
                    "mid": row.get("mid"),
                    "seq": row.get("seq"),
                    "fh": row.get("fh"),
                    "th": row.get("th"),
                    "subj": row.get("subj"),
                    "body": row.get("body"),
                    "ct": row.get("ct"),
                    "tbi": row.get("tbi"),
                    "bname": str(bname) if bname else "",
                })
        except Exception as exc:
            ok = False
            errors.append(f"relay_msgs:{exc}")
        data: dict[str, Any] = {
            "ok": ok,
            "errors": errors,
            "globalOpenSessions": global_open_sessions,
            "runToCoord": run_to_coord,
            "relayMsgs": relay_msgs,
        }
        if not relay_scan_only:
            data.update({
                "liveSessions": live_sessions,
                "launchDirs": launch_dirs,
                "openTurnSessions": open_turn_sessions,
                "detachedRuns": detached_runs,
                "openReqs": open_reqs,
                "openTasks": open_tasks,
                "activeDc": active_dc,
                "unread": unread,
                "sessions": sessions,
                "resources": resources,
                "contexts": contexts,
                "itemChatIds": item_chat_ids,
                "itemLinks": item_links,
                "textHashes": text_hashes,
                "actorChatIds": actor_chat_ids,
            })
        active_bots: dict[str, str] = {}
        bots_root = os.path.join(os.path.dirname(os.path.abspath(adb)), "bots")
        if os.path.isdir(bots_root):
            for entry in os.listdir(bots_root):
                bj = os.path.join(bots_root, entry, "bot.json")
                if not os.path.isfile(bj):
                    continue
                try:
                    with open(bj, encoding="utf-8") as fh:
                        bobj = json.load(fh)
                    bid = str(bobj.get("id") or "").strip()
                    if bid:
                        active_bots[bid] = str(bobj.get("name") or entry)
                except Exception:
                    pass
        data["activeBotIds"] = active_bots
        prof_db = profile_db_path or PROFILE_STATE_DB
        if os.path.isfile(prof_db):
            try:
                prows = _sqlite_rows(prof_db, "SELECT payload FROM profile_state_documents WHERE domain='bots'")
                if prows:
                    blist = json.loads(prows[0][0])
                    if isinstance(blist, list):
                        data["pausedBotIds"] = sorted(
                            str(b.get("id") or "").strip() for b in blist
                            if isinstance(b, dict) and b.get("paused") is True and b.get("id")
                        )
            except Exception:
                pass
        return data
    except Exception:
        return None
    finally:
        try:
            adb_con.close()
        except Exception:
            pass
        try:
            odb_con.close()
        except Exception:
            pass


def _handle_to_sid(handle: str, run_to_coord: dict[str, str]) -> str:
    h = str(handle or "").strip().lower()
    if h.startswith("orca_session_id:"): return h[16:]
    if h.startswith("run:"): return str(run_to_coord.get(h[4:]) or "")
    return ""


def _session_confirmed_closed(handle: str, sid: str, snapshot: dict[str, Any]) -> bool:
    """Positive DB evidence only: session is known in agent_session_records AND absent from global tabs+background, OR handle is a detached run with NULL coordinator."""
    g_open = snapshot.get("globalOpenSessions")
    if not isinstance(g_open, dict):
        return False
    live = snapshot.get("liveSessions")
    if not isinstance(live, dict):
        return False
    if sid:
        return (sid in live) and (sid not in g_open)
    h = str(handle or "").strip().lower()
    if h.startswith("run:"):
        detached = snapshot.get("detachedRuns")
        return isinstance(detached, dict) and h[4:] in detached
    return False


def _recipient_confirmed_closed(to_handle: str, tsid: str, snapshot: dict[str, Any]) -> bool:
    return _session_confirmed_closed(to_handle, tsid, snapshot)


def _snapshot_session_title(snapshot: dict[str, Any], sid: str) -> str:
    rows = snapshot.get("sessions") if isinstance(snapshot, dict) and isinstance(snapshot.get("sessions"), dict) else {}
    for key, row in rows.items():
        if str(key or "").strip().lower() == str(sid or "").strip().lower():
            return str(row.get("conv") or "") if isinstance(row, dict) else ""
    return ""


def _iter_open_req_facts(snapshot: dict[str, Any]):
    r2c = {str(k).strip().lower(): str(v).strip().lower() for k, v in (snapshot.get("runToCoord") or {}).items()}
    for q in snapshot.get("openReqs") or []:
        if not isinstance(q, dict): continue
        fh, th, mid = str(q.get("mf") or q.get("rf") or ""), str(q.get("mt") or ""), str(q.get("mid") or "")
        fsid, tsid = _handle_to_sid(fh, r2c), _handle_to_sid(th, r2c)
        brec: dict[str, Any] = {}
        if q.get("brec"):
            try:
                parsed = json.loads(q["brec"]); brec = parsed if isinstance(parsed, dict) else {}
            except Exception: pass
        conv = brec.get("conversation")
        conv_sid = (_handle_to_sid(conv, r2c) or conv.strip().lower()) if isinstance(conv, str) and conv.strip() else ""
        yield q, fh, th, mid, fsid, tsid, conv_sid, brec


def classify_zombie_blocker(chat_id: str, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Classify a chat's close blockers into canonical categories using global DB positive evidence."""
    empty = {"category": "unknown", "activeDc": 0, "replyableMsgIds": [], "replyableOwners": [], "decommissionedReqs": [], "virtualReqs": [], "inboundOpenReqs": [], "outboundOpenReqs": [], "fencedClosedReqs": [], "inboundClosedSenderReqs": [], "taskIds": [], "taskRuns": []}
    if not isinstance(snapshot, dict):
        return empty
    cid, live, r2c = str(chat_id or "").strip().lower(), snapshot.get("liveSessions") or {}, snapshot.get("runToCoord") or {}
    active_bots = snapshot.get("activeBotIds") if isinstance(snapshot.get("activeBotIds"), dict) else {}
    paused_bots = {str(x).strip() for x in (snapshot.get("pausedBotIds") or []) if str(x).strip()}
    active_dc = sum(int(x.get("n") or 0) for x in (snapshot.get("activeDc") or []) if str(x.get("c") or "").lower() == cid)
    task_runs: list[dict[str, str]] = []
    for t in snapshot.get("openTasks") or []:
        if str(t.get("c") or "").lower() != cid or not t.get("id"):
            continue
        task_runs.append({
            "id": str(t.get("id") or "").strip(),
            "runId": str(t.get("run_id") or "").strip(),
            "coordinatorSessionId": str(t.get("c") or "").strip().lower(),
            "coordinatorHandle": str(t.get("h") or "").strip(),
        })
    tasks = [row["id"] for row in task_runs if row["id"]]
    replyable_msgs, replyable_owners, decomm_reqs, virtual_reqs = [], [], [], []
    inbound_reqs, outbound_open, fenced_closed, inbound_fenced_closed = [], [], [], []
    sessions = snapshot.get("sessions") if isinstance(snapshot.get("sessions"), dict) else {}
    session_ids = {str(k or "").strip().lower() for k in sessions}
    for q, fh, th, mid, fsid, tsid, conv_sid, brec in _iter_open_req_facts(snapshot):
        if not mid or (fsid != cid and tsid != cid and conv_sid != cid): continue
        tbi = str(q.get("tbi") or "").strip()
        to_bot_name = active_bots.get(tbi, "") or str(brec.get("toBotName") or "")
        if tbi and ((active_bots and tbi not in active_bots) or tbi in paused_bots):
            decomm_reqs.append({"messageId": mid, "toBotId": tbi, "toBotName": to_bot_name or "unknown"})
            continue
        if tsid == cid or conv_sid == cid:
            # mread=1 still leaves open_bot_requests blocking the sender; the recipient cid owns legal reply permission.
            hlow = fh.strip().lower()
            rid = hlow[4:] if hlow.startswith("run:") else ""
            sender_known = bool(fsid and (fsid in live or fsid in session_ids)) or bool(rid and (rid in r2c or rid in (snapshot.get("detachedRuns") or {})))
            req_info = {
                "messageId": mid, "fromHandle": fh, "fromSessionId": fsid,
                "fromTitle": _snapshot_session_title(snapshot, fsid),
                "toHandle": th, "toBotId": tbi, "toBotName": to_bot_name,
            }
            if sender_known and _session_confirmed_closed(fh, fsid, snapshot):
                inbound_fenced_closed.append(req_info)
            elif sender_known:
                inbound_reqs.append(req_info)
                replyable_msgs.append(mid)
                if tbi: replyable_owners.append({"messageId": mid, "toBotId": tbi, "toBotName": to_bot_name})
            else:
                virtual_reqs.append({"messageId": mid, "fromHandle": fh})
        else:
            req_info = {"messageId": mid, "toHandle": th, "toSessionId": tsid, "toBotId": tbi, "toBotName": to_bot_name}
            if _recipient_confirmed_closed(th, tsid, snapshot):
                fenced_closed.append(req_info)
            else:
                outbound_open.append(req_info)
    if active_dc > 0: cat = "active_worker"
    elif virtual_reqs: cat = "virtual_handle_terminal_not_found"
    elif decomm_reqs: cat = "decommissioned_bot_recipient"
    elif inbound_reqs: cat = "inbound_open_request_unreplied"
    elif outbound_open: cat = "outbound_waiting_open_recipient"
    elif fenced_closed: cat = "outbound_closed_recipient_fenced"
    elif inbound_fenced_closed: cat = "inbound_closed_sender_fenced"
    elif tasks: cat = "orphan_blocked_task_fenced"
    else: cat = "clear"
    return {"category": cat, "activeDc": active_dc, "replyableMsgIds": replyable_msgs, "replyableOwners": replyable_owners, "decommissionedReqs": decomm_reqs, "virtualReqs": virtual_reqs, "inboundOpenReqs": inbound_reqs, "outboundOpenReqs": outbound_open, "fencedClosedReqs": fenced_closed, "inboundClosedSenderReqs": inbound_fenced_closed, "taskIds": tasks, "taskRuns": task_runs}


def validate_time_scale(
    *,
    bots: list[str] | None,
    only_chats: set[str] | list[str] | None,
    only_phase: str | None,
    time_scale: float,
) -> float:
    """Single entry hard gate for test-only time compression."""
    if only_phase not in (None, "chats", "relay"):
        raise ValueError(f"unsupported only_phase: {only_phase}")
    try:
        ts = float(time_scale)
    except Exception as exc:
        raise ValueError(f"invalid time_scale: {time_scale}") from exc
    if not (ts > 0):
        raise ValueError(f"invalid time_scale: {time_scale}")
    bot_list = [str(x) for x in (bots or [])]
    chat_ids = {str(x).strip() for x in (only_chats or []) if str(x).strip()}
    if ts != 1.0 and (bot_list != ["测试员"] or not chat_ids):
        raise ValueError("time_scale is test-only: requires --bots 测试员 and explicit non-empty --only-chats")
    return ts


def _resolve_wake_sender_home(
    orca_bin: str,
    *,
    env: dict[str, str],
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> tuple[str, str]:
    """Resolve the utility bot's live Home chat session id as the real wake sender."""
    try:
        rc, out, err = cmd_runner(
            [orca_bin, "bot", "chats", "--bot", _UTILITY_BOT_NAME, "--json"],
            timeout=20,
            env=env,
        )
    except Exception as exc:
        return "", f"resolve sender home exception: {exc}"
    if rc != 0 or not (out or "").strip():
        return "", f"resolve sender home rc={rc}: {(err or out).strip()[:200]}"
    try:
        parsed = json.loads(out)
    except Exception as exc:
        return "", f"resolve sender home invalid json: {exc}"
    if isinstance(parsed, dict) and parsed.get("ok") is False:
        return "", f"resolve sender home ok=false: {out.strip()[:200]}"
    chats = (parsed.get("result") or {}).get("chats") if isinstance(parsed, dict) else None
    if not isinstance(chats, list):
        chats = parsed.get("chats") if isinstance(parsed, dict) else []
    for ch in chats or []:
        if isinstance(ch, dict) and ch.get("home") is True and not ch.get("closed"):
            cid = str(ch.get("id") or "").strip()
            if cid:
                return cid, ""
    return "", f"no live Home chat for sender bot {_UTILITY_BOT_NAME}"


def _orphan_wake_body(task_ids: list[str], task_runs: list[dict[str, Any]] | None) -> str:
    run_by_id = {
        str(row.get("id") or "").strip(): str(row.get("runId") or "").strip()
        for row in (task_runs or [])
        if isinstance(row, dict) and str(row.get("id") or "").strip()
    }
    lines = ["[自动清理] 本对话存在遗留阻塞 task，请源会话核实后自行处理："]
    for tid in task_ids:
        run_id = run_by_id.get(tid, "")
        lines.append(f"- task {tid}" + (f" (run {run_id})" if run_id else ""))
    lines.extend([
        "处理方式：请使用本对话自身的合法 coordinator 执行 "
        "`orca orchestration task-update --id <task_id> --run <run_id> --status failed --result cancelled --from <本会话合法句柄> --json`，",
        "完成后用合法 reply 回复本条消息销账（`orca orchestration reply --id <本条消息ID> --body '已处理' --json`）。",
        "若本会话无权处理，请如实回报，不要绕过权限；源会话处理完成后，下一轮清理会自然关闭本对话。",
    ])
    return "\n".join(lines)


def _mail_wake_body(messages: list[dict[str, Any]]) -> str:
    lines = ["[自动清理] 本对话存在未销账阻塞 mail，请收件会话核实后自行处理："]
    for msg in messages:
        if not isinstance(msg, dict): continue
        mid = str(msg.get("messageId") or "").strip()
        if not mid: continue
        sid = str(msg.get("sourceSessionId") or msg.get("sourceHandle") or "").strip()
        title = str(msg.get("sourceTitle") or "").strip()
        pipeline = ([f"源会话 {sid}"] if sid else []) + ([f"标题 {title}"] if title else [])
        lines.append(f"- 阻塞 messageId={mid}" + (f" ({'; '.join(pipeline)})" if pipeline else ""))
    lines.extend([
        "处理方式：请使用本会话自身的合法权限回复原消息销账：",
        "1. 原任务已完结/无须继续：`orca orchestration reply --id <msg_id> --body '任务已完结，补回执销账' --json`；",
        "2. 仍在等待外部依赖：回复原消息当前等待原因，例如 `orca orchestration reply --id <msg_id> --body '<当前等待原因>' --json`；",
        "3. 处理完毕后务必同时回复本唤醒消息销账（避免新僵尸锁）：`orca orchestration reply --id <本条消息ID> --body '已处理' --json`。",
        "若本会话无权处理，请如实回报，不要绕过权限；原消息销账后下一轮清理会自然回收本对话。",
    ])
    return "\n".join(lines)


def _mail_wake_target_gate(
    target_chat_id: str, target_bot_id: str, snapshot: dict[str, Any] | None, *,
    allowed_chat_ids: set[str] | None, bot_chats_map: dict[str, list[dict[str, Any]]],
    sender_home_chat_id: str, working_ids: set[str], targeted_ids: set[str],
    now_ms: int, time_scale: float,
) -> tuple[str, str, str]:
    """Return (action, reason, target_bot_name); empty action means target is admissible."""
    tid, bid = str(target_chat_id or "").strip(), str(target_bot_id or "").strip()
    if not tid: return "skip_unsafe_target", "target_session_missing", ""
    if allowed_chat_ids is not None and tid not in allowed_chat_ids: return "skip_unsafe_target", "target_out_of_scope", ""
    if not isinstance(snapshot, dict): return "skip_unsafe_target", "snapshot_unavailable", ""
    active = snapshot.get("activeBotIds") if isinstance(snapshot.get("activeBotIds"), dict) else {}
    paused = {str(x).strip() for x in (snapshot.get("pausedBotIds") or []) if str(x).strip()}
    if not bid or bid not in active: return "skip_unsafe_target", "target_bot_unknown_or_inactive", ""
    if bid in paused: return "skip_unsafe_target", "target_bot_paused", ""
    bot_name = str(active.get(bid) or "").strip()
    if not bot_name: return "skip_unsafe_target", "target_bot_name_missing", ""
    if not sender_home_chat_id: return "skip_unsafe_target", "sender_home_unavailable", bot_name
    if tid == sender_home_chat_id: return "skip_unsafe_target", "target_is_sender_home", bot_name
    chat, owner_bot, home_ids = None, "", set()
    for ob, ocs in (bot_chats_map or {}).items():
        for oc in ocs or []:
            if not isinstance(oc, dict): continue
            ocid = str(oc.get("id") or "").strip()
            if ocid == tid: chat, owner_bot = oc, ob
            if oc.get("home") is True and ocid: home_ids.add(ocid)
    if not isinstance(chat, dict): return "skip_unsafe_target", "target_chat_not_found", bot_name
    if owner_bot != bot_name: return "skip_unsafe_target", "target_bot_mismatch", bot_name
    if chat.get("closed") is True: return "skip_unsafe_target", "target_chat_closed", bot_name
    if chat.get("home") is True or tid in home_ids: return "skip_unsafe_target", "target_is_home", bot_name
    tlow = tid.lower()
    if tid in (targeted_ids or set()): return "wait_recipient_idle", "target_automation_target", bot_name
    if tlow in {str(x).strip().lower() for x in (working_ids or set())}: return "wait_recipient_idle", "target_working", bot_name
    if sum(int(x.get("n") or 0) for x in (snapshot.get("activeDc") or []) if isinstance(x, dict) and str(x.get("c") or "").strip().lower() == tlow) > 0: return "wait_recipient_idle", "target_active_dc", bot_name
    if tlow in {str(k or "").strip().lower() for k in (snapshot.get("openTurnSessions") or {})}: return "wait_recipient_idle", "target_open_turn", bot_name
    if any(isinstance(ctx, dict) and str(ctx.get("status") or "").strip() in ("pending", "dispatched") and str(ctx.get("assignee_orca_session_id") or "").strip().lower() == tlow for ctx in (snapshot.get("contexts") or {}).values()): return "wait_recipient_idle", "target_active_worker", bot_name
    raw = chat.get("lastActivityAt")
    if not isinstance(raw, (int, float)) or isinstance(raw, bool) or raw <= 0: return "skip_unsafe_target", "target_metadata_invalid", bot_name
    age_ms = int(now_ms) - int(raw)
    ts = float(time_scale) if time_scale and time_scale > 0 else 1.0
    if age_ms < int(MAIL_SETTLE_GRACE_H * 3600000 * ts): return "wait_recipient_idle", "target_idle_under_2h", bot_name
    return "", "", bot_name


def send_orphan_self_clean_wake(
    orca_bin: str,
    bot: str,
    chat_id: str,
    task_ids: list[str],
    task_runs: list[dict[str, Any]] | None,
    *,
    subject: str | None = None,
    body: str | None = None,
    env: dict[str, str],
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
    sender_cache: dict[str, str] | None = None,
) -> tuple[bool, dict[str, str]]:
    """Send one native Orca self-clean wake to the original chat; never impersonates target identity."""
    sender_chat = ""
    sender_err = ""
    if isinstance(sender_cache, dict):
        sender_chat = str(sender_cache.get("chatId") or "")
        sender_err = str(sender_cache.get("error") or "")
    if not sender_chat and not sender_err:
        sender_chat, sender_err = _resolve_wake_sender_home(orca_bin, env=env, cmd_runner=cmd_runner)
        if isinstance(sender_cache, dict):
            sender_cache["chatId"] = sender_chat
            sender_cache["error"] = sender_err
    if not sender_chat:
        return False, {"error": sender_err or "sender home unavailable"}
    sender = f"orca_session_id:{sender_chat}"
    if sender_chat == chat_id:
        return False, {"error": "sender home equals target chat", "sender": sender}
    # A chat session is identified only by the Orca session ID its own environment sends;
    # the native CLI carries that as ORCA_AGENT_SESSION_ID (explicit --from chat handles are rejected).
    wake_env = dict(env)
    for key in (
        "ORCA_TERMINAL_HANDLE",
        "ORCA_SESSION_ID",
        "ORCA_CHAT_ID",
        "ORCA_AGENT_PANE",
        "ORCA_PANE_KEY",
        "ORCA_AGENT_LAUNCH_TOKEN",
        "ORCA_STRUCTURED_SESSION",
    ):
        wake_env.pop(key, None)
    wake_env["ORCA_AGENT_SESSION_ID"] = sender_chat
    if body is None:
        body = _orphan_wake_body(task_ids, task_runs)
    if subject is None:
        subject = "[自动清理] 遗留 task 待源会话自清"
    try:
        rc, out, err = cmd_runner(
            [orca_bin, "orchestration", "send",
             "--to", f"bot:{bot}",
             "--chat", chat_id,
             "--type", "handoff",
             "--subject", subject,
             "--body", body,
             "--json"],
            timeout=30,
            env=wake_env,
        )
    except Exception as exc:
        return False, {"error": f"send exception: {exc}", "sender": sender}
    if rc != 0:
        return False, {"error": f"send rc={rc}: {(err or out).strip()[:200]}", "sender": sender}
    try:
        parsed = json.loads(out) if out and out.strip() else None
    except Exception as exc:
        return False, {"error": f"send invalid json: {exc}", "sender": sender}
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        return False, {"error": f"send rejected: {(out or err).strip()[:200]}", "sender": sender}
    result = parsed.get("result") if isinstance(parsed.get("result"), dict) else {}
    message_obj = result.get("message") if isinstance(result.get("message"), dict) else {}
    mid = str(
        result.get("messageId")
        or result.get("message_id")
        or message_obj.get("id")
        or ""
    ).strip()
    if not mid:
        return False, {"error": f"send missing messageId: {(out or err).strip()[:200]}", "sender": sender}
    return True, {"messageId": mid, "sender": sender}


def _home_has_unanswered_user_turn(jsonl_path: str) -> bool:
    """Fail-closed: returns True unless last non-sidechain turn is a terminal assistant end_turn without tool_use."""
    if not jsonl_path or not os.path.isfile(jsonl_path): return True
    try:
        with open(jsonl_path, "rb") as fh:
            fh.seek(max(0, os.path.getsize(jsonl_path) - 524288))
            lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return True
    for raw in reversed(lines):
        if not raw.strip(): continue
        try: obj = json.loads(raw)
        except Exception: continue
        if not isinstance(obj, dict) or obj.get("isSidechain"): continue
        if obj.get("type") == "assistant":
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            content = msg.get("content")
            has_tool_use = isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content)
            return not (msg.get("stop_reason") == "end_turn" and not has_tool_use)
        if obj.get("type") == "user": return True
    return True


def _extract_needs_human_sessions(wt_res: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for wt in wt_res.get("worktrees") or []:
        if not isinstance(wt, dict): continue
        for ag in wt.get("agents") or []:
            if not isinstance(ag, dict): continue
            sid = str(ag.get("orcaSessionId") or "").strip()
            states = {str(ag.get("state") or "").lower(), str((ag.get("activity") or {}).get("status") or "").lower(), str((ag.get("mainAgent") or {}).get("state") or "").lower()}
            if sid and (states & {"blocked", "waiting"}):
                out.add(sid)
    return out


def _send_home_pointer_status(orca_bin: str, new_home_id: str, card_path: str, *, env: dict[str, str], cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default, tail_text: str = "") -> tuple[bool, str]:
    body = f"[自动换新交接卡] 上一轮 Home 已自动换新，交接卡落盘于 `{card_path}`，按需 Read 接续。"
    if tail_text:
        body += f"\n\n{tail_text}"
    rc, out, err = cmd_runner([orca_bin, "orchestration", "send", "--from", "orca:background-tasks", "--to", f"orca_session_id:{new_home_id}", "--type", "status", "--subject", "[自动换新] 上一轮 Home 交接卡已落盘", "--body", body, "--json"], timeout=30, env=env)
    if rc != 0: return False, f"rc={rc}: {(err or out).strip()[:200]}"
    try:
        parsed = json.loads(out) if out and out.strip() else {}
        if isinstance(parsed, dict) and parsed.get("ok") is False: return False, f"ok=false: {out.strip()[:200]}"
    except Exception: pass
    return True, out.strip()[:200]


def _load_handoff_card_module(script_path: str = HANDOFF_CARD_SCRIPT):
    try:
        spec = importlib.util.spec_from_file_location("_cron_handoff_card", script_path)
        if spec is None or spec.loader is None: return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception: return None


def _is_home_carryover_only(script_path: str, jsonl_path: str) -> bool:
    mod = _load_handoff_card_module(script_path)
    fn = getattr(mod, "is_home_carryover_only", None) if mod is not None else None
    return bool(fn(jsonl_path)) if callable(fn) else False


def _write_subchat_card(card_path: str, path: str, cid: str, size: int, mtime_ns: int) -> None:
    mod = _load_handoff_card_module()
    body = mod.render_card(mod.parse_transcript(Path(path)), Path(path), scene="rollover", goal_override="", max_lines=40)
    lines = [f"<!-- jsonl:{path} | sz:{size} | mt:{mtime_ns} -->", body.rstrip("\n")]
    scratch = os.path.join(CHAT_SCRATCH, hashlib.sha256(cid.encode()).hexdigest()[:32])
    if os.path.isdir(scratch): lines.append(f"- **Scratch 目录**：{scratch}")
    os.makedirs(os.path.dirname(card_path), exist_ok=True)
    mod._atomic_write(card_path, ("\n".join(lines) + "\n").encode("utf-8"))


def _snapshot_gate_maps(snapshot: dict[str, Any] | None):
    snap = snapshot if isinstance(snapshot, dict) else {}
    r2c, launch_dirs = snap.get("runToCoord") or {}, snap.get("launchDirs") or {}
    unread: dict[str, int] = {}
    for row in snap.get("unread") or []:
        if isinstance(row, dict) and (sid := _handle_to_sid(str(row.get("th") or ""), r2c)): unread[sid] = unread.get(sid, 0) + int(row.get("n") or 0)
    active_dc = {str(r.get("c") or "").lower(): int(r.get("n") or 0) for r in (snap.get("activeDc") or []) if r.get("c")}
    return r2c, launch_dirs, snap.get("openTurnSessions") or {}, unread, active_dc


def _chat_meta_stats(bot: str, chat: dict[str, Any], resolver: Callable[[str, str], dict[str, Any] | None], now_ms: int) -> tuple[str, int, int, int] | None:
    cid = str(chat.get("id") or "").strip()
    try: meta = resolver(bot, cid) if cid else None
    except Exception: meta = None
    if not isinstance(meta, dict): return None
    path, size = str(meta.get("path") or ""), meta.get("sizeBytes")
    if size is None and path and os.path.isfile(path):
        try: size = os.path.getsize(path)
        except OSError: size = None
    if not isinstance(size, (int, float)) or isinstance(size, bool): return None
    compacts = int(meta.get("compacts") if meta.get("compacts") is not None else (_count_jsonl_compacts(path) if path else 0))
    act = chat.get("lastActivityAt")
    idles = [max(0, int(now_ms) - int(act))] if isinstance(act, (int, float)) and not isinstance(act, bool) and act > 0 else []
    if path and os.path.isfile(path):
        try: idles.append(max(0, int(now_ms - os.path.getmtime(path) * 1000.0)))
        except OSError: pass
    return path, int(size), compacts, min(idles) if idles else 0

# Item487 Req4: Home 换新前未读异步结论检测 + 兜底事项 (fail-closed)
_HOME_SYSTEM_PREFIXES = ("[Orca:", "[Orca rules update]", "[Your memory", "[Your MEMORY.md", "[Your SOUL.md", "[The skills from", "[Since your last message:", "[自动换新", "This session is being continued", "Base directory for this skill:")
_HOME_NO_REPLY_RE = re.compile(r"^[`*_]*NO_REPLY[`*_.!。\s]*$", re.IGNORECASE)
_SYSTEM_FROM_HANDLES_FALLBACK = frozenset({
    "orca:items", "orca:background-tasks", "chat-bridge", "ci-watcher", "orca:side-chat",
    "cron-health-patrol", "cron-cleanup-gate", "cron-effectiveness-audit", "cron-canary-gate", "cron-daily-stage1",
})


def _load_protocols_module():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("ORCA_PROTOCOLS_PATH"),
        os.path.join(os.path.dirname(os.path.dirname(here)), "shared-rules", "common", "protocols.py"),
        os.path.expanduser("~/.orca/bots/shared-rules/common/protocols.py"),
    ]
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        try:
            spec = importlib.util.spec_from_file_location("_item616_cleanup_protocols", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, "parse_headers") and hasattr(mod, "SYSTEM_FROM_HANDLES"):
                return mod
        except Exception:
            continue
    return None


def _has_rollover_relay(*texts: Any) -> bool:
    mod = _load_protocols_module()
    if mod is None:
        return False
    for text in texts:
        try:
            if mod.parse_headers(str(text or "")).get("rollover_relays"):
                return True
        except Exception:
            continue
    return False


def _system_from_handles() -> frozenset[str]:
    mod = _load_protocols_module()
    vals = getattr(mod, "SYSTEM_FROM_HANDLES", None) if mod is not None else None
    return frozenset(vals) if vals else _SYSTEM_FROM_HANDLES_FALLBACK


def classify_orchestration_message(from_handle: Any, msg_type: Any, record: Any) -> tuple[str, str, str]:
    """Classify an orchestration message strictly from explicit structured fields."""
    fh = str(from_handle or "").strip().lower()
    typ = str(msg_type or "").strip().lower()
    if fh == "chat-bridge":
        kinds = _record_asker_kinds(record)
        if "owner" in kinds:
            return "owner", "", "chat-bridge"
        if kinds & {"bot", "external_bot"}:
            return "async", "cross_bot", "chat-bridge:bot"
        return "other", "", "chat-bridge:unknown"
    if fh in _system_from_handles():
        return "system", "", fh[:160]
    if fh.startswith("structworker_"):
        trig = "worker_done" if typ == "worker_done" else "worker_completion"
        return "async", trig, fh[:160]
    if fh.startswith("dispatch:"):
        return "async", "worker_dispatch", fh[:160]
    if fh.startswith("orca_session_id:"):
        return "async", "cross_bot", fh[:160]
    if fh.startswith("orca:"):
        return "system", "", fh[:160]
    if fh:
        return "async", "cross_bot", fh[:160]
    return "other", "", ""


def _load_home_orchestration_messages_by_ids(
    message_ids: set[str], orch_db_path: str | None
) -> dict[str, dict[str, Any]] | None:
    """Read exact primary-key orchestration rows for journal-attributed messageIds."""
    db_path = orch_db_path or ORCHESTRATION_DB
    if not db_path or not os.path.isfile(db_path):
        return None
    ids = sorted({str(x).strip() for x in (message_ids or set()) if isinstance(x, str) and str(x).strip()})
    try:
        con = _open_orca_sqlite_ro(db_path)
        try:
            msg_cols = _orchestration_table_columns(con, "messages")
            req_cols = _orchestration_table_columns(con, "bot_requests")
            if any(c not in msg_cols for c in ("id", "from_handle", "type")):
                return None
            if any(c not in req_cols for c in ("message_id", "record")):
                return None
            if not ids:
                con.execute("SELECT id FROM messages LIMIT 0").fetchall()
                return {}
            out: dict[str, dict[str, Any]] = {}
            for i in range(0, len(ids), 400):
                batch = ids[i:i + 400]
                ph = ",".join("?" * len(batch))
                rows = con.execute(
                    f"SELECT m.id, m.from_handle, m.type, br.record "
                    f"FROM messages m LEFT JOIN bot_requests br ON br.message_id = m.id "
                    f"WHERE m.id IN ({ph})",
                    tuple(batch),
                ).fetchall()
                for mid, from_handle, msg_type, record in rows:
                    out[str(mid)] = {
                        "id": str(mid),
                        "from_handle": from_handle,
                        "type": msg_type,
                        "record": record,
                    }
            return out
        finally:
            con.close()
    except Exception:
        return None


def _load_home_journal_turn_bodies(chat_id: str, session_db_path: str | None) -> dict[str, Any]:
    """Read exact user-message bodies mapped to journal turn ids (native sqlite3 mode=ro)."""
    db_path = session_db_path or AGENT_SESSION_DB
    if not chat_id or not db_path or not os.path.isfile(db_path):
        raise RuntimeError(f"session_db_missing: {db_path}")
    try:
        con = _open_orca_sqlite_ro(db_path)
        try:
            actual_cols = _orchestration_table_columns(con, "journal_items")
            required = (
                "session_id", "hidden", "kind", "message_role", "sequence", "sequence_index",
                "ordinal", "payload_json", "item_id", "turn_id", "provider_turn_id",
            )
            missing = [c for c in required if c not in actual_cols]
            if missing:
                raise RuntimeError(
                    f"journal_schema_conflict: missing_columns={missing} actual_columns={actual_cols}"
                )
            msg_rows = con.execute(
                "SELECT item_id, sequence, sequence_index, ordinal, turn_id, provider_turn_id, payload_json "
                "FROM journal_items WHERE session_id = ? AND hidden = 0 AND kind = 'message' "
                "AND message_role = 'user' ORDER BY sequence, sequence_index, ordinal",
                (chat_id,),
            ).fetchall()
            turn_rows = con.execute(
                "SELECT item_id, sequence, sequence_index, ordinal, turn_id, provider_turn_id "
                "FROM journal_items WHERE session_id = ? AND hidden = 0 AND kind = 'turn' "
                "ORDER BY sequence, sequence_index, ordinal",
                (chat_id,),
            ).fetchall()
        finally:
            con.close()
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"journal_query_failed: {type(exc).__name__}: {exc}") from exc

    def _seq_int(v: Any) -> int:
        try:
            return int(v or 0)
        except Exception:
            return 0

    events: list[tuple[tuple[int, int, int, int, str], str, Any, str]] = []
    for item_id, seq, seq_idx, ordinal, turn_id, provider_turn_id, payload_json in msg_rows:
        body: Any = None
        try:
            parsed = json.loads(payload_json)
            if isinstance(parsed, dict):
                body = parsed.get("body")
        except Exception:
            body = None
        key = (_seq_int(seq), _seq_int(seq_idx), _seq_int(ordinal), 0, str(item_id or ""))
        events.append((key, "message", (body, turn_id, provider_turn_id), str(item_id or "")))
    for item_id, seq, seq_idx, ordinal, turn_id, provider_turn_id in turn_rows:
        key = (_seq_int(seq), _seq_int(seq_idx), _seq_int(ordinal), 1, str(item_id or ""))
        events.append((key, "turn", (turn_id, provider_turn_id), str(item_id or "")))
    events.sort(key=lambda e: e[0])

    by_turn_id: dict[str, Any] = {}
    pending_body: Any = None
    pending_present = False
    for _key, ev_type, data, item_id in events:
        if ev_type == "message":
            body, own_tid, own_ptid = data
            pending_body, pending_present = body, True
            for candidate in (item_id, own_tid, own_ptid):
                cid_key = str(candidate or "").strip()
                if cid_key:
                    by_turn_id.setdefault(cid_key, body)
        elif ev_type == "turn" and pending_present:
            tid, ptid = data
            for candidate in (tid, ptid):
                cid_key = str(candidate or "").strip()
                if cid_key:
                    by_turn_id.setdefault(cid_key, pending_body)
            pending_present = False
    return by_turn_id


def _journal_orchestration_message_ids(body: Any) -> list[str]:
    if not isinstance(body, dict):
        return []
    fr = body.get("from")
    if not isinstance(fr, dict):
        return []
    orch = fr.get("orchestration")
    if not isinstance(orch, dict):
        return []
    msgs = orch.get("messages")
    if not isinstance(msgs, list):
        return []
    out: list[str] = []
    for msg in msgs:
        if isinstance(msg, dict):
            mid = msg.get("messageId")
            if isinstance(mid, str) and mid.strip():
                out.append(mid.strip())
    return out


def _classify_home_journal_body(
    body: Any, orch_by_id: dict[str, dict[str, Any]]
) -> tuple[str, str, str]:
    """Attribute one journal user message strictly from typedBy or exact messageId join."""
    if not isinstance(body, dict):
        return "unknown", "", "journal:invalid"
    if "typedBy" in body and body.get("typedBy") is not None:
        return "owner", "", "journal:typedBy"
    fr = body.get("from")
    if isinstance(fr, dict):
        orch = fr.get("orchestration")
        if isinstance(orch, dict):
            msgs = orch.get("messages")
            if isinstance(msgs, list) and msgs:
                classes: list[tuple[str, str, str]] = []
                for msg in msgs:
                    if not isinstance(msg, dict):
                        return "unknown", "", "journal:orchestration_invalid"
                    mid = msg.get("messageId")
                    if not isinstance(mid, str) or not mid.strip():
                        return "unknown", "", "journal:orchestration_missing_id"
                    rec = orch_by_id.get(mid.strip())
                    if rec is None:
                        return "unknown", "", "journal:orchestration_unmatched"
                    classes.append(classify_orchestration_message(
                        rec.get("from_handle"), rec.get("type"), rec.get("record")
                    ))
                if classes and all(c == classes[0] for c in classes):
                    return classes[0]
                return "unknown", "", "journal:orchestration_mixed"
    return "unknown", "", "journal:unknown"


def _detect_unread_async_home_conclusions(
    jsonl_path: str, bot: str, chat_id: str, items_db_path: str,
    orch_db_path: str | None = None, session_db_path: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "error": "", "bot": bot, "chatId": chat_id, "jsonlPath": jsonl_path, "conclusions": [], "unlinked": [], "activeHomeItems": [], "activeDispatchRefs": [], "hit": False}
    mod = _load_handoff_card_module()
    if mod is None:
        out["error"] = "jsonl_unreadable: extract_handoff_card module unavailable"; return out
    orch_db = orch_db_path or ORCHESTRATION_DB
    if not orch_db or not os.path.isfile(orch_db):
        out["error"] = "orchestration_db_unreadable: missing or query failed"
        return out
    try:
        journal_turn_bodies = _load_home_journal_turn_bodies(chat_id, session_db_path)
    except Exception as exc:
        out["error"] = f"session_db_unreadable: {exc}"
        return out
    orch_ids: set[str] = set()
    for body in journal_turn_bodies.values():
        orch_ids.update(_journal_orchestration_message_ids(body))
    orch_by_id = _load_home_orchestration_messages_by_ids(orch_ids, orch_db)
    if orch_by_id is None:
        out["error"] = "orchestration_db_unreadable: missing or query failed"
        return out
    turns: list[dict[str, Any]] = []
    try:
        with open(jsonl_path, "r", encoding="utf-8", errors="replace") as fh:
            for lineno, raw in enumerate(fh, 1):
                line = raw.strip()
                if not line: continue
                try: obj = json.loads(line)
                except Exception: continue
                if not isinstance(obj, dict) or obj.get("isSidechain") or obj.get("type") not in ("user", "assistant"): continue
                msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                content = msg.get("content")
                text = "\n".join(str(t) for t in mod._text_blocks(content) if t).strip()
                if obj.get("type") == "user":
                    if obj.get("toolUseResult") or not text: continue
                    if obj.get("isMeta"): kind, trig, src = "system", "", ""
                    else:
                        body = mod._strip_system_reminders(text)
                        body = mod._strip_orca_preambles(body) if body else ""
                        raw_first = text.splitlines()[0].strip() if text else ""
                        first = body.splitlines()[0].strip() if body else ""
                        if not body or raw_first.startswith(_HOME_SYSTEM_PREFIXES) or first.startswith(_HOME_SYSTEM_PREFIXES):
                            kind, trig, src = "system", "", ""
                        else:
                            turn_uuid = str(obj.get("uuid") or "").strip()
                            journal_body = journal_turn_bodies.get(turn_uuid) if turn_uuid else None
                            if journal_body is None:
                                kind, trig, src = "unknown", "", "journal:no_exact_turn"
                            else:
                                kind, trig, src = _classify_home_journal_body(journal_body, orch_by_id)
                    turns.append({"line": lineno, "kind": kind, "trigger": trig, "source": src, "text": text, "assistant_texts": []})
                else:
                    if not turns or not text: continue
                    has_tool_use = isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in content)
                    stop = str(msg.get("stop_reason") or "")
                    if stop == "end_turn" or (not stop and not has_tool_use): turns[-1]["assistant_texts"].append({"line": lineno, "text": text})
    except Exception as exc:
        out["error"] = f"jsonl_unreadable: {type(exc).__name__}: {exc}"; return out
    last_owner = max((i for i, t in enumerate(turns) if t["kind"] == "owner"), default=-1)
    conclusions: list[dict[str, Any]] = []
    for turn in turns[last_owner + 1:]:
        if turn["kind"] != "async" or not turn["assistant_texts"]: continue
        reply_text = "\n".join(str(r.get("text") or "") for r in turn["assistant_texts"]).strip()
        if not reply_text or _HOME_NO_REPLY_RE.match(reply_text): continue
        filtered = [ln.strip() for ln in reply_text.splitlines() if ln.strip() and not ln.strip().startswith(("[自动换新]", "[自动换新交接卡]"))]
        joined = "\n".join(filtered).strip()
        if not joined or (joined.startswith("## 上一轮 Home 最后 3 句") and ("<!-- home-tail-carryover -->" in joined or len(filtered) <= 10)): continue
        summ = re.sub(r"^[#>*\-\s]+", "", re.sub(r"\s+", " ", joined)).strip()
        m = re.search(r"[。！？!?]|\.(?:\s|$)", summ)
        if m: summ = summ[:m.end()].strip()
        summ = summ[:160].strip()
        if not summ: continue
        ids: set[str] = set()
        for t in (turn["text"], reply_text):
            for mm in re.finditer(r"dispatch:\s*([A-Za-z0-9_.:-]+)", t, re.IGNORECASE):
                val = mm.group(1).strip().rstrip(".,;:)]}>\"'").lower()
                if val: ids.add(val)
            ids.update(mm.group(1).lower() for mm in re.finditer(r"\b(ctx_[0-9a-f]{6,})\b", t, re.IGNORECASE))
        conclusions.append({"trigger": turn["trigger"], "source": turn["source"], "summary": summ, "line": turn["line"], "dispatchIds": sorted(ids), "linked": False})
    try:
        if not items_db_path or not os.path.isfile(items_db_path): raise FileNotFoundError(f"bot-items.sqlite not found: {items_db_path}")
        con = _open_orca_sqlite_ro(items_db_path)
        try:
            active_items = [int(r[0]) for r in con.execute("SELECT number FROM items WHERE lower(chat_id)=lower(?) AND status IN ('planned','working','waiting','needs_you') ORDER BY number", (str(chat_id or ""),)).fetchall() if r and r[0] is not None]
            refs: set[str] = set()
            for row in con.execute("SELECT l.ref FROM item_links l JOIN items i ON i.uid=l.item_uid WHERE i.status IN ('planned','working','waiting','needs_you') AND l.kind='dispatch'").fetchall():
                ref = str(row[0] or "").strip().lower()
                if ref.startswith("dispatch:"): ref = ref.split(":", 1)[1].strip()
                if ref: refs.add(ref)
        finally: con.close()
    except Exception as exc:
        out["error"] = f"items_db_unreadable: {type(exc).__name__}: {exc}"; out["conclusions"] = conclusions; return out
    out.update(ok=True, activeHomeItems=active_items, activeDispatchRefs=sorted(refs), conclusions=conclusions)
    for c in conclusions:
        ids = {str(x).strip().lower() for x in (c.get("dispatchIds") or []) if str(x).strip()}
        c["linked"] = bool(ids & refs)
    unlinked = [] if active_items else [c for c in conclusions if not c.get("linked")]
    out["unlinked"] = unlinked; out["hit"] = bool(unlinked)
    return out

def _create_home_unread_fallback_item(orca_bin: str, bot: str, chat_id: str, jsonl_path: str, conclusions: list[dict[str, Any]], *, items_db_path: str, env: dict[str, str], cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default) -> tuple[bool, int | None, str]:
    topic = ""
    for c in conclusions or []:
        if not isinstance(c, dict): continue
        summary = re.sub(r"\s+", " ", str(c.get("summary") or "")).strip()
        if summary: topic = summary[:40].strip() or "未读异步结论"; break
        src = str(c.get("source") or "").strip()
        if src: topic = src[:40]; break
    topic = topic or "未读异步结论"
    prefix = "[Home未读结论兜底] "; title = (prefix + topic)[:120].strip()
    lines = ["Home 换新前检测到未读异步结论，且无关联活跃事项；自动创建兜底事项供 Owner 复核。", ""]
    for idx, c in enumerate(conclusions or [], 1):
        if not isinstance(c, dict): continue
        ids = ", ".join(str(x) for x in (c.get("dispatchIds") or []) if str(x).strip())
        lines.append(f"{idx}. 触发来源: {str(c.get('trigger') or '') or 'async'} | {str(c.get('source') or '') or 'unknown'}")
        lines.append(f"   结论摘要: {str(c.get('summary') or '')}")
        if ids: lines.append(f"   Dispatch: {ids}")
    lines.extend(["", f"旧 Home JSONL: {jsonl_path}", f"Home chat_id: {chat_id}"])
    description = "\n".join(lines).strip()[:8000]
    try:
        if not items_db_path or not os.path.isfile(items_db_path): raise FileNotFoundError(f"bot-items.sqlite not found: {items_db_path}")
        con = _open_orca_sqlite_ro(items_db_path)
        try:
            rows = con.execute("SELECT number, title FROM items WHERE lower(chat_id)=lower(?) AND status IN ('planned','working','waiting','needs_you') AND title LIKE '[Home未读结论兜底]%' ORDER BY number", (str(chat_id or ""),)).fetchall()
        finally: con.close()
    except Exception as exc:
        return False, None, f"idempotency_db_error: {type(exc).__name__}: {exc}"
    key = re.sub(r"\s+", " ", topic).strip().lower()[:32]
    for row in rows:
        if not row: continue
        num, existing_title = row[0], str(row[1] or "")
        existing_key = re.sub(r"\s+", " ", existing_title[len(prefix):] if existing_title.startswith(prefix) else existing_title).strip().lower()[:32]
        if existing_title == title or (existing_key and existing_key == key):
            try: num_int = int(num)
            except Exception: num_int = None
            if num_int is not None: return True, num_int, "reused"
    item_env = dict(env or {}); item_env["ORCA_AGENT_SESSION_ID"] = chat_id
    item_env.pop("ORCA_TERMINAL_HANDLE", None); item_env.pop("ORCA_STRUCTURED_SESSION", None)
    rc, out, err = cmd_runner([orca_bin, "bot", "item", "add", "--title", title, "--done-means", "Owner 已阅或处置该 Home 异步结论", "--description", description, "--json"], timeout=30, env=item_env)
    if rc != 0: return False, None, f"item_add_rc={rc}: {(err or out).strip()[:240]}"
    try: res = parse_orca_json_output(rc, out, err, f"bot item add({bot})")
    except Exception as exc: return False, None, f"item_add_parse: {exc}"
    item = res.get("item") if isinstance(res.get("item"), dict) else {}
    num = item.get("number") if item else res.get("number")
    if num is None: num = res.get("itemNumber")
    try: num_int = int(num)
    except Exception: num_int = None
    if num_int is None or num_int <= 0: return False, None, f"item_add_missing_number: {json.dumps(res, ensure_ascii=False)[:240]}"
    chat_obj = item.get("chat") if isinstance(item.get("chat"), dict) else {}
    returned_chat = str(chat_obj.get("id") or "").strip()
    if returned_chat and returned_chat.lower() != str(chat_id or "").strip().lower(): return False, None, f"item_add_chat_mismatch: expected={chat_id} got={returned_chat}"
    return True, num_int, "created"

def plan_and_execute_home_auto_resets(
    bots: list[str], bot_chats_map: dict[str, list[dict[str, Any]]], *,
    now_ms: int, live: bool, orca_bin: str, send_env: dict[str, str], working_ids: set[str],
    self_session_id: str, snapshot: dict[str, Any] | None,
    needs_human_ids: set[str] | None = None,
    session_meta_resolver: Callable[[str, str], dict[str, Any] | None] | None = None,
    session_db_path: str | None = None,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
    items_db_path: str | None = None,
    orch_db_path: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Auto-rollover idle over-limit Bot Home chats (>=4MB or >=1 compact, idle >=15m)."""
    resolver, results, errors = session_meta_resolver or _default_session_meta_resolver(session_db_path), [], []
    r2c, launch_dirs, open_turn_sids, unread_by_sid, active_dc_by_sid = _snapshot_gate_maps(snapshot)
    nh_ids = {s.lower() for s in (needs_human_ids or set())}
    stamp = dt.datetime.fromtimestamp(now_ms / 1000.0, tz=CST).strftime("%Y%m%d-%H%M%S")

    for bot in bots:
        home = next((c for c in (bot_chats_map.get(bot) or []) if isinstance(c, dict) and c.get("home") is True and not c.get("closed")), None)
        if not home: continue
        cid = str(home.get("id") or "").strip()
        if not cid or cid == self_session_id or home.get("self") is True: continue
        stats = _chat_meta_stats(bot, home, resolver, now_ms)
        if stats is None: continue
        path, size_bytes, compacts, idle_ms = stats
        if size_bytes < HOME_AUTO_RESET_BYTES and compacts < HOME_AUTO_RESET_COMPACTS: continue
        cid_l = cid.lower()
        entry: dict[str, Any] = {"bot": bot, "chatId": cid, "sizeMB": round(size_bytes / (1024.0 * 1024.0), 2), "compacts": compacts, "idleMin": round(idle_ms / 60000.0, 1), "jsonlPath": path, "status": "candidate"}
        home_state = str(home.get("state") or home.get("status") or "").lower()
        if snapshot is None: entry["status"] = "skipped:db_unavailable"
        elif idle_ms < HOME_AUTO_RESET_IDLE_MS: entry["status"] = "skipped:idle_lt_15m"
        elif cid in working_ids or active_dc_by_sid.get(cid_l, 0) > 0: entry["status"] = "skipped:running_workers"
        elif cid_l in nh_ids or home_state in ("blocked", "waiting") or cid_l in open_turn_sids: entry["status"] = "skipped:needs_human_or_open_turn"
        elif unread_by_sid.get(cid_l, 0) > 0: entry["status"] = "skipped:unread_mail"
        elif _home_has_unanswered_user_turn(path): entry["status"] = "skipped:unanswered_user_turn"
        elif size_bytes < HOME_AUTO_RESET_BYTES and _is_home_carryover_only(HANDOFF_CARD_SCRIPT, path): entry["status"] = "skipped:carryover_only"; _tel("home_auto_reset_skip_carryover_only")
        elif not live:
            resolved_items_db = items_db_path or os.environ.get("ORCA_BOT_ITEMS_DB") or os.path.expanduser("~/.orca/bot-items.sqlite")
            unread = _detect_unread_async_home_conclusions(path, bot, cid, resolved_items_db, orch_db_path=orch_db_path, session_db_path=session_db_path)
            if not unread.get("ok"):
                entry["status"] = "blocked:unread_conclusion_fallback_failed"; entry["unreadDetectionError"] = str(unread.get("error") or ""); errors.append(f"home_auto_reset({bot}): unread_conclusion_detection_failed: {unread.get('error')}")
            elif unread.get("hit"):
                entry["unreadConclusions"] = [{k: c.get(k) for k in ("trigger", "source", "summary", "line", "dispatchIds")} for c in (unread.get("unlinked") or []) if isinstance(c, dict)]
                entry["status"] = "would_create_fallback_item_then_reset"; results.append(entry); continue
            else: entry["status"] = "would_reset"
        else:
            resolved_items_db = items_db_path or os.environ.get("ORCA_BOT_ITEMS_DB") or os.path.expanduser("~/.orca/bot-items.sqlite")
            unread = _detect_unread_async_home_conclusions(path, bot, cid, resolved_items_db, orch_db_path=orch_db_path, session_db_path=session_db_path)
            if not unread.get("ok"):
                entry["status"] = "blocked:unread_conclusion_fallback_failed"; entry["unreadDetectionError"] = str(unread.get("error") or ""); errors.append(f"home_auto_reset({bot}): unread_conclusion_detection_failed: {unread.get('error')}"); results.append(entry); continue
            if unread.get("hit"):
                unlinked = unread.get("unlinked") or []
                entry["unreadConclusions"] = [{k: c.get(k) for k in ("trigger", "source", "summary", "line", "dispatchIds")} for c in unlinked if isinstance(c, dict)]
                ok_fb, fb_num, fb_detail = _create_home_unread_fallback_item(orca_bin, bot, cid, path, unlinked, items_db_path=resolved_items_db, env=send_env, cmd_runner=cmd_runner)
                if not ok_fb or fb_num is None:
                    entry["status"] = "blocked:unread_conclusion_fallback_failed"; entry["fallbackError"] = fb_detail; errors.append(f"home_auto_reset({bot}): fallback_item_failed: {fb_detail}"); results.append(entry); continue
                entry["fallbackItemNumber"] = fb_num
                if fb_detail == "reused": entry["fallbackItemReused"] = True
                _tel("home_unread_conclusion_fallback_item", bot=bot, chatId=cid, item=fb_num, reused=(fb_detail == "reused"))
            bot_dir = str(launch_dirs.get(cid_l) or "")
            if not bot_dir or not os.path.isfile(HANDOFF_CARD_SCRIPT):
                entry["status"] = "failed:missing_bot_dir_or_extractor"; errors.append(f"home_auto_reset({bot}): missing bot_dir/extractor"); results.append(entry); continue
            rc_c, out_c, err_c = cmd_runner([sys.executable, HANDOFF_CARD_SCRIPT, "--jsonl", path, "--scene", "rollover", "--bot-dir", bot_dir], timeout=30, env=send_env)
            if rc_c != 0 or not (out_c or "").strip():
                entry["status"] = "failed:extract_handoff_card"; errors.append(f"home_auto_reset({bot}): extract rc={rc_c} {(err_c or out_c).strip()[:160]}"); results.append(entry); continue
            tail_text = ""
            try:
                tail_path = os.path.join(bot_dir, "memory", "last-home-tail.md")
                if os.path.isfile(tail_path) and 0 < os.path.getsize(tail_path) <= 4096:
                    with open(tail_path, encoding="utf-8", errors="replace") as fh: tail_lines = fh.read().splitlines()
                    first = tail_lines[0].strip() if tail_lines else ""
                    m = re.match(r"<!--\s*old_jsonl:\s*(.*?)\s*\|.*-->", first)
                    old_ref = m.group(1).strip() if m else ""
                    if old_ref and path and (os.path.realpath(old_ref) == os.path.realpath(path) or os.path.basename(old_ref) == os.path.basename(path)):
                        tail_text = "\n".join(tail_lines[1:]).strip()
            except Exception:
                tail_text = ""
            card_path = os.path.join(bot_dir, "memory", "handoff-cards", f"home-rollover-{stamp}.md")
            try:
                os.makedirs(os.path.dirname(card_path), exist_ok=True)
                with open(card_path, "w", encoding="utf-8") as fh: fh.write(out_c)
            except OSError as exc:
                entry["status"] = "failed:write_card"; errors.append(f"home_auto_reset({bot}): write_card {exc}"); results.append(entry); continue
            entry["cardPath"] = card_path
            rc_n, out_n, err_n = cmd_runner([orca_bin, "bot", "new-chat", "--bot", bot, "--json"], timeout=30, env=send_env)
            if rc_n != 0:
                entry["status"] = "failed:new_chat"; errors.append(f"home_auto_reset({bot}): new-chat rc={rc_n} {(err_n or out_n).strip()[:160]}"); results.append(entry); continue
            new_home_id, new_ok_err = "", ""
            try:
                res_n = parse_orca_json_output(rc_n, out_n, err_n, f"bot new-chat({bot})")
                if isinstance(res_n, dict) and res_n.get("ok") is False:
                    new_ok_err = f"ok=false: {json.dumps(res_n, ensure_ascii=False)[:160]}"
                elif isinstance(res_n, dict):
                    new_home_id = str(res_n.get("chatId") or res_n.get("id") or res_n.get("sessionId") or "").strip()
            except Exception as exc:
                new_ok_err = str(exc)[:160]
            if new_ok_err:
                entry["status"] = "failed:new_chat_rejected"; errors.append(f"home_auto_reset({bot}): {new_ok_err}"); results.append(entry); continue
            if not new_home_id or new_home_id == cid:
                rc_l, out_l, err_l = cmd_runner([orca_bin, "bot", "chats", "--bot", bot, "--json"], timeout=20, env=send_env)
                try:
                    nh = next((c for c in (parse_orca_json_output(rc_l, out_l, err_l, f"bot chats({bot})").get("chats") or []) if isinstance(c, dict) and c.get("home") is True and str(c.get("id") or "") != cid), None)
                    if nh: new_home_id = str(nh.get("id") or "").strip()
                except Exception: pass
            if not new_home_id or new_home_id == cid:
                entry["status"] = "failed:new_chat_unconfirmed"; errors.append(f"home_auto_reset({bot}): new home chat id unconfirmed"); results.append(entry); continue
            entry["newChatId"] = new_home_id
            ok_p, detail_p = _send_home_pointer_status(orca_bin, new_home_id, card_path, env=send_env, cmd_runner=cmd_runner, tail_text=tail_text)
            entry["pointerSent"] = ok_p
            if not ok_p: errors.append(f"home_auto_reset({bot}): pointer_send {detail_p}")
            entry["status"] = "reset_ok"; _tel("home_auto_new_chat")
        results.append(entry)
    return results, errors


WORKER_TERMINAL_STATES = {"succeeded", "failed", "stopped", "abandoned"}; WORKER_STRIP_ENV = ("ORCA_AGENT_SESSION_ID", "ORCA_TERMINAL_HANDLE", "ORCA_CHAT_ID", "ORCA_STRUCTURED_SESSION")
def _ts_ms(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool): return int(value) if value > 0 else None
    s = str(value or "").strip()
    if re.fullmatch(r"\d{10,}", s): return int(s) if int(s) > 0 else None
    try: stamp = dt.datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00")); return int((stamp if stamp.tzinfo else stamp.replace(tzinfo=dt.timezone.utc)).timestamp() * 1000) or None
    except Exception: return None
def _relay_candidates(snapshot: dict[str, Any] | None, now_ms: int, allowed_chat_ids: set[str] | None = None, bots: list[str] | None = None) -> list[dict[str, Any]]:
    snap = snapshot if isinstance(snapshot, dict) else {}
    r2c = {str(k).strip().lower(): str(v).strip().lower() for k, v in (snap.get("runToCoord") or {}).items()}
    names = snap.get("activeBotIds") if isinstance(snap.get("activeBotIds"), dict) else {}
    g_open = {str(k).strip().lower() for k in (snap.get("globalOpenSessions") or {})}
    allowed = {str(x).strip().lower() for x in (allowed_chat_ids or []) if str(x).strip()} if allowed_chat_ids is not None else None
    bfilter = {str(x).strip() for x in (bots or []) if str(x).strip()}
    out: list[dict[str, Any]] = []
    for row in snap.get("relayMsgs") or []:
        if not isinstance(row, dict): continue
        subj, body = str(row.get("subj") or ""), str(row.get("body") or "")
        old, new = _handle_to_sid(str(row.get("fh") or ""), r2c), _handle_to_sid(str(row.get("th") or ""), r2c)
        bot = str(names.get(str(row.get("tbi") or "").strip()) or row.get("bname") or "").strip()
        created = _ts_ms(row.get("ct"))
        if not old or not new or old == new or old not in g_open: continue
        if created is None or int(now_ms) - created > RELAY_SCAN_WINDOW_MS: continue
        if not _has_rollover_relay(subj, body): continue
        if (allowed is not None and old not in allowed) or (bfilter and bot not in bfilter): continue
        out.append({"bot": bot, "message_id": str(row.get("mid") or ""), "old_sid": old, "new_sid": new,
                    "subject": subj, "created_at": row.get("ct"), "sequence": int(row.get("seq") or 0),
                    "relay_created_ms": created, "gate_passed": False, "status": "held", "reason": ""})
    seen, dedup = set(), []
    for c in sorted(out, key=lambda c: (c["relay_created_ms"], c["sequence"]), reverse=True):
        if c["old_sid"] not in seen: seen.add(c["old_sid"]); dedup.append(c)
    return dedup
def _relay_journal_human_max(adb: str, sid: str, required: bool) -> tuple[bool, int]:
    try:
        rows = _sqlite_rows(adb, "SELECT payload_json FROM journal_items WHERE hidden=0 AND kind='message' AND message_role='user' AND session_id IN (?, ?) ORDER BY sequence, sequence_index, ordinal", (sid, sid.upper()))
    except Exception: return False, 0
    hi = 0
    for (pj,) in rows:
        try: obj = json.loads(pj)
        except Exception: return False, 0
        if not isinstance(obj, dict): return False, 0
        if _journal_message_kind(obj.get("body")) != "human": continue
        ts = obj.get("observedAt")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or int(ts) <= 0:
            if required: return False, 0
            continue
        hi = max(hi, int(ts))
    return True, hi
def _relay_eval(candidates, *, chats_by_bot, snapshot, working_ids, needs_human_ids, targeted_auto_chat_ids,
                now_ms, time_scale=1.0, session_db_path=None, self_session_id=""):
    chats_by_bot = chats_by_bot or {}
    snap = snapshot if isinstance(snapshot, dict) else {}
    snap_ok = isinstance(snapshot, dict) and snapshot.get("ok") is not False and not any(str(e).startswith("relay_msgs:") for e in (snapshot.get("errors") or [])) and all(k in snapshot for k in ("globalOpenSessions", "openReqs", "openTasks", "activeDc", "runToCoord"))
    g_open = {str(k).strip().lower() for k in (snap.get("globalOpenSessions") or {})}
    open_mids = {str(q.get("mid") or "").strip() for q in (snap.get("openReqs") or []) if isinstance(q, dict)}
    open_tasks = {str(t.get("c") or "").strip().lower() for t in (snap.get("openTasks") or []) if isinstance(t, dict)}
    _, _, ot, unread, active_dc = _snapshot_gate_maps(snap)
    open_turns = {str(k).strip().lower() for k in ot}
    working, needs, targeted = ({str(x).strip().lower() for x in (s or set())} for s in (working_ids, needs_human_ids, targeted_auto_chat_ids))
    self_lower, adb = str(self_session_id or "").strip().lower(), session_db_path or AGENT_SESSION_DB
    grace_ms = int(RELAY_CLOSE_GRACE_MS * time_scale)
    entries = [c for c in (candidates or []) if isinstance(c, dict)]
    for e in entries:
        bot, old, new, mid = str(e.get("bot") or e.get("bot_name") or "").strip(), str(e.get("old_sid") or "").strip().lower(), str(e.get("new_sid") or "").strip().lower(), str(e.get("message_id") or "").strip()
        chats = chats_by_bot.get(bot) or []
        oldc = next((x for x in chats if isinstance(x, dict) and str(x.get("id") or "").strip().lower() == old), None)
        newc = next((x for x in chats if isinstance(x, dict) and str(x.get("id") or "").strip().lower() == new), None)
        oi = oldc or {}; last_act = oi.get("lastActivityAt")
        last_ok = isinstance(last_act, (int, float)) and not isinstance(last_act, bool) and last_act > 0
        created_ms = _ts_ms(e.get("created_at"))
        cat = str(classify_zombie_blocker(old, snap).get("category") or "unknown") if snap_ok and oldc is not None else "unknown"
        reason = next((r for bad, r in (
            (not old or not new or old == new, "invalid_relay_relation"), (not mid, "invalid_relay_message"),
            (bot not in chats_by_bot, "bot_chats_unavailable"), (not snap_ok, "snapshot_unavailable"),
            (oldc is None, "old_chat_not_found"), (oi.get("closed") is True, "old_chat_closed"),
            (new not in g_open, "new_sid_not_open"), (newc is None, "new_chat_not_found"),
            ((newc or {}).get("closed") is True, "new_chat_closed"), (mid in open_mids, "open_bot_request_unsettled"),
            (cat != "clear", "old_blocker_" + cat), (old in open_turns, "old_open_turn"),
            (int(unread.get(old) or 0) != 0, "old_unread"), (created_ms is None, "invalid_relay_ts"),
            (not last_ok, "invalid_old_activity_ts"),
            (created_ms is not None and last_ok and int(now_ms) - max(created_ms, int(last_act)) < grace_ms, "grace_under_5m"),
        ) if bad), "")
        if reason: e.update(status="held", reason=reason); continue
        ok_old, t_old = _relay_journal_human_max(adb, old, True)
        ok_new, t_new = _relay_journal_human_max(adb, new, False)
        if not ok_old or not ok_new: e.update(status="held", reason="journal_ts_unavailable"); continue
        if t_old > created_ms and not (t_new > t_old): e.update(status="held", reason="owner_spoke_after_relay"); continue
        reason = next((r for bad, r in (
            (oi.get("home") is True or str(oi.get("title") or "").strip().lower() == "home", "old_is_home"),
            (is_long_wait_archive_chat(oi.get("title")), "old_is_archive_chat"),
            (oi.get("self") is True or (self_lower and old == self_lower), "old_is_self"),
            (old in working, "old_working"), (int(active_dc.get(old) or 0) != 0, "old_active_dc"),
            (old in open_tasks, "old_open_tasks"), (old in needs, "old_needs_human"), (old in targeted, "old_targeted_automation"),
        ) if bad), "")
        if reason: e.update(status="held", reason=reason); continue
        e.update(gate_passed=True, status="close_pending", reason="")
    return entries
def _relay_finish(entries, close_by_bot, live, summary, cand_count):
    closed_raw, refused_rows = parse_close_results({str(b): {"closeResults": rs or []} for b, rs in (close_by_bot or {}).items()})
    closed_ids = {str(x).strip().lower() for x in closed_raw}
    refused = {str(k).strip().lower(): str(v.get("reason") or "unknown") for k, v in refused_rows.items()}
    failed_bots = {str(b) for b, rs in (close_by_bot or {}).items() for r in (rs or []) if isinstance(r, dict) and not r.get("ok")}
    for e in entries or []:
        if not isinstance(e, dict): continue
        if e.get("gate_passed"):
            cid, bot = str(e.get("old_sid") or "").lower(), str(e.get("bot") or "")
            if not live: e.update(status="would_close", reason="")
            elif cid in closed_ids: e.update(status="closed", reason="")
            elif cid in refused: e.update(status="held", reason="close_refused:" + refused[cid])
            elif bot in failed_bots: e.update(status="held", reason="close_failed")
            else: e.update(status="held", reason="close_result_missing")
        _tel("relay_auto_close", bot=str(e.get("bot") or ""), oldSid=str(e.get("old_sid") or ""), newSid=str(e.get("new_sid") or ""), messageId=str(e.get("message_id") or ""), status=str(e.get("status") or ""), reason=str(e.get("reason") or ""))
    close_results = [r for rs in (close_by_bot or {}).values() for r in (rs or []) if isinstance(r, dict)]
    summary["relayAutoClose"] = {"candidates": cand_count, "evaluated": entries or [], "closeResults": close_results}
    return summary
def _relay_hold_all(cands, summary, reason):
    return _relay_finish([{**c, "status": "held", "reason": reason} for c in cands if isinstance(c, dict)], {}, False, summary, len(cands))
def _probe_workspace(workspace: Any, worktree_paths: dict[str, str], env: dict[str, str]) -> str:
    ws = str(workspace or ""); path = worktree_paths.get(ws) or (ws.split("::", 1)[1] if "::" in ws else "")
    if not ws or (not ws.startswith("folder:") and (not path or not os.path.exists(path))): return "missing_path"
    if ws.startswith("folder:"): return "non_git"
    gitenv = dict(env, GIT_OPTIONAL_LOCKS="0"); rc, out, _ = run_cmd_default(["git", "--no-optional-locks", "-C", path, "rev-parse", "--is-inside-work-tree"], timeout=10, env=gitenv)
    if rc != 0 or out.strip().lower() != "true": return "non_git"
    rc, out, _ = run_cmd_default(["git", "--no-optional-locks", "-C", path, "status", "--porcelain=v1", "--untracked-files=normal"], timeout=10, env=gitenv); return "dirty" if rc != 0 or out.strip() else "clean"


def cleanup_idle_workers_once(orca_bin: str, *, live: bool, env: dict[str, str], snapshot: dict[str, Any] | None, bot_chat_ids: set[str], automation_ids: set[str], now_ms: int, cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "mode": "live" if live else "dry-run", "total_candidates": 0, "reason_counts": {}, "reap_planned": [], "deferred_max_reap": [], "decisions": [], "actions": [], "errors": []}
    if not isinstance(snapshot, dict) or snapshot.get("ok") is False: out["errors"].append("blocker_snapshot_unavailable"); return out
    try:
        workers = []
        for state in ("reclaimable", "retained"):
            cursor = None
            for _ in range(20):
                res = parse_orca_json_output(*cmd_runner([orca_bin, "orchestration", "worker-list", "--terminal-state", state, "--limit", "100", "--json"] + (["--cursor", cursor] if cursor else []), timeout=60, env=env), "worker-list:" + state)
                if not isinstance(res.get("workers"), list) or (res.get("scope") or {}).get("source") != "all": raise RuntimeError("worker-list:%s bad rows or scope" % state)
                workers.extend(res["workers"]); cursor = res.get("nextCursor")
                if not cursor: break
            else: raise RuntimeError("worker-list:%s pages exceeded" % state)
        for row in workers:
            if isinstance(row, dict) and row.get("liveness") == "live" and row.get("state") in WORKER_TERMINAL_STATES and str(row.get("terminal") or "").strip():
                did = str(row.get("dispatchId") or "").strip()
                if not did: raise RuntimeError("worker-list row missing dispatchId")
                row["show"] = parse_orca_json_output(*cmd_runner([orca_bin, "orchestration", "worker-show", "--dispatch", did, "--json"], timeout=60, env=env), "worker-show:" + did)
        wt_res = parse_orca_json_output(*cmd_runner([orca_bin, "worktree", "ps", "--json", "--limit", "100000"], timeout=45, env=env), "worktree ps"); wts = wt_res.get("worktrees")
        if not isinstance(wts, list) or wt_res.get("truncated") is True or (isinstance(wt_res.get("totalCount"), int) and wt_res["totalCount"] > len(wts)): raise RuntimeError("worktree ps invalid or truncated")
        wt_paths = {str(w.get("worktreeId")): str(w.get("path") or "") for w in wts if isinstance(w, dict) and w.get("worktreeId")}; working_sessions = extract_worktree_sessions(wt_res)[0]
    except Exception as exc: out["errors"].append(str(exc)); return out
    resources, contexts, sessions = snapshot.get("resources") or {}, snapshot.get("contexts") or {}, snapshot.get("sessions") or {}
    open_tasks = {str(t.get("id")) for t in (snapshot.get("openTasks") or []) if isinstance(t, dict) and t.get("id")}; open_items = {str(x) for x in (snapshot.get("itemChatIds") or [])}
    active_sessions = {str(c.get("assignee_orca_session_id") or "").strip().lower() for c in contexts.values() if isinstance(c, dict) and c.get("status") in ("pending", "dispatched") and c.get("assignee_orca_session_id")}
    handles = {str(x.get("th") or "") for x in (snapshot.get("unread") or []) if isinstance(x, dict)} | {str(q.get(k) or "") for q in (snapshot.get("openReqs") or []) if isinstance(q, dict) for k in ("rf", "mt")}; handles.discard(""); open_turn = snapshot.get("openTurnSessions") or {}
    decisions = []
    for row in workers:
        if not isinstance(row, dict): continue
        show = row.get("show"); merged = dict(row) | (show if isinstance(show, dict) else {})
        did = str(merged.get("dispatchId") or row.get("dispatchId") or ""); ctx = contexts.get(did) or {}; sid = str(ctx.get("assignee_orca_session_id") or "").strip(); rec = sessions.get(sid) or sessions.get(sid.lower()) or {}; res = resources.get(did); state, liveness = merged.get("state"), merged.get("liveness"); ws = merged.get("workspace") or row.get("workspace")
        reason = next((code for cond, code in (
            (not isinstance(show, dict) and state not in WORKER_TERMINAL_STATES, "protected:not_settled"), (isinstance(show, dict) and (state not in WORKER_TERMINAL_STATES or show.get("stage") != "settled"), "protected:not_settled"), (liveness != "live", "skip:not_live"), (not isinstance(show, dict) and not str(merged.get("terminal") or "").strip(), "skip:missing_terminal"), (not isinstance(show, dict), "protected:show_missing"),
            (merged.get("activity") == "working", "protected:activity_working"), (isinstance(show, dict) and bool(show.get("handedOnTo")), "protected:handed_on"), (merged.get("taskId") and str(merged.get("taskId")) in open_tasks, "protected:open_task"), (not sid, "protected:unknown_session"), (sid.lower() in active_sessions, "protected:session_reused_active"), (sid in working_sessions, "protected:worktree_working"), (sid.lower() in open_turn, "protected:open_turn"),
            (str(merged.get("waitingOnHuman")).lower() in ("true", "yes"), "protected:waiting_on_human"), (not isinstance(res, dict) or res.get("ownership_state") != "owned", "protected:not_owned"), (isinstance(res, dict) and res.get("retained_reason") == "user_kept", "protected:user_kept"), (sid in bot_chat_ids, "protected:bot_chat"), (sid in open_items, "protected:open_item_chat"), (sid in automation_ids, "protected:active_automation"), (("dispatch:" + did) in handles or ("orca_session_id:" + sid) in handles, "protected:unread_or_open_request"),
        ) if cond), None)
        idle_min = workspace_check = None
        if reason is None:
            stamps = [s for s in [_ts_ms(rec.get("at"))] + [_ts_ms(ctx.get(k)) for k in ("completed_at", "progress_updated_at", "last_heartbeat_at")] if s]
            if not stamps: reason = "protected:unknown_idle_time"
            else:
                idle_min = round(min((now_ms - s) / 60000.0 for s in stamps), 2); auto_ms = _ts_ms(merged.get("autoReleaseAt") or row.get("autoReleaseAt") or (res or {}).get("auto_release_at")); ts = str(merged.get("terminalState") or "")
                reason = "reap:idle_settled" if ts == "retained" and (res or {}).get("retained_reason") == "user_requested" and idle_min >= 30.0 else ("reap:reclaimable_overdue" if ts == "reclaimable" and auto_ms is not None and now_ms >= auto_ms + 300000 and idle_min >= 2.0 else "skip:recent_idle")
                workspace_check = _probe_workspace(ws, wt_paths, env) if reason.startswith("reap:") else None
                if reason.startswith("reap:") and workspace_check not in ("non_git", "missing_path", "clean"): reason = "protected:dirty_worktree"
        decisions.append({"dispatchId": did, "taskId": merged.get("taskId"), "terminalState": merged.get("terminalState"), "reason": reason, "idle_minutes": idle_min, "workspace_check": workspace_check})
    reasons = {code: sum(1 for x in decisions if x["reason"] == code) for code in {x["reason"] for x in decisions}}; reaps = [x for x in decisions if x["reason"].startswith("reap:")]
    out.update({"decisions": decisions, "total_candidates": len(decisions), "reason_counts": reasons, "reap_planned": reaps[:20], "deferred_max_reap": reaps[20:]})
    for cand in out["reap_planned"] if live else []:
        rc, stdout, stderr = cmd_runner([orca_bin, "orchestration", "worker-release", "--dispatch", cand["dispatchId"], "--json"], timeout=60, env=env)
        try: doc = json.loads(stdout) if stdout.strip() else {}
        except Exception: doc = {}
        body = (doc.get("result") if isinstance(doc, dict) and isinstance(doc.get("result"), dict) else (doc if isinstance(doc, dict) else {})) or {}; st = str(body.get("state") or "").strip(); status = "released" if rc == 0 and st in ("released", "already_released", "retained") else ("retained" if st == "release_pending" else "error")
        out["actions"].append({"dispatchId": cand["dispatchId"], "status": status, "detail": str(body.get("reason") or "")})
        if status == "error": out["errors"].append("release_failed:%s:rc=%d %s" % (cand["dispatchId"], rc, (stderr or stdout).strip()[:120]))
    out["ok"] = not out["errors"]; return out


def write_bot_chats_snapshot(path: str, bots: list[str], chats: list[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(bots, list) or not bots or not all(isinstance(b, str) and b.strip() for b in bots):
        raise ValueError("snapshot bots must be a non-empty string list")
    if not isinstance(chats, list) or not chats or not all(isinstance(c, dict) and isinstance(c.get("id"), str) and c["id"] for c in chats):
        raise ValueError("snapshot chats must be non-empty objects with non-empty string id")
    if not any(c.get("home") is True for c in chats):
        raise ValueError("snapshot chats must include at least one home chat")
    bots = [b.strip() for b in bots]
    payload = {"ok": True, "result": {"bots": bots, "chats": chats}}
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".bot-chats-snapshot.", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        try:
            dir_fd = os.open(parent, os.O_RDONLY)
            try: os.fsync(dir_fd)
            finally: os.close(dir_fd)
        except OSError:
            pass
    except Exception:
        try: os.unlink(tmp_path)
        except OSError: pass
        raise
    return {"path": path, "bots": len(bots), "chats": len(chats), "homeChats": sum(1 for c in chats if c.get("home") is True)}


def export_bot_chats_snapshot_once(*, live: bool, bot_chats_all: dict[str, Any] | None, bot_chats_err: str, summary: dict[str, Any]) -> None:
    if not live:
        return
    snapshot_path = os.environ.get("ORCA_BOT_CHATS_SNAPSHOT") or DEFAULT_BOT_CHATS_SNAPSHOT
    if isinstance(bot_chats_all, dict):
        try:
            summary["botChatsSnapshot"] = {"ok": True, **write_bot_chats_snapshot(snapshot_path, bot_chats_all.get("bots") or [], bot_chats_all.get("chats") or [])}
        except Exception as exc:
            summary["botChatsSnapshot"] = {"ok": False, "path": snapshot_path, "error": str(exc)}
            summary.setdefault("warnings", []).append(f"bot_chats_snapshot: {exc}")
    else:
        summary["botChatsSnapshot"] = {"ok": False, "path": snapshot_path, "reason": bot_chats_err or "bot_chats_all_unavailable"}
        summary.setdefault("warnings", []).append("bot_chats_snapshot: skipped: " + str(bot_chats_err or "bot_chats_all_unavailable"))


def collect_all_bot_chats(orca_bin: str, env: dict[str, str], cmd_runner: Callable[..., tuple[int, str, str]]) -> dict[str, Any]:
    res = parse_orca_json_output(*cmd_runner([orca_bin, "bot", "list", "--json"], timeout=30, env=env), "bot list"); bots = res.get("bots")
    if not isinstance(bots, list) or not bots or res.get("unreachable"): raise RuntimeError("bot list invalid or unreachable")
    chat_map: dict[str, dict[str, Any]] = {}; home_ids: set[str] = set(); closed_ids: set[str] = set()
    bot_names: list[str] = []; chats_out: list[dict[str, Any]] = []; seen_chat_ids: set[str] = set()
    for bot in bots:
        name = str(bot.get("name") or "").strip() if isinstance(bot, dict) else ""
        if not name: continue
        chats = parse_orca_json_output(*cmd_runner([orca_bin, "bot", "chats", "--all", "--bot", name, "--json"], timeout=30, env=env), "bot chats --all:" + name).get("chats")
        if not isinstance(chats, list): raise RuntimeError("bot chats --all missing list: " + name)
        bot_names.append(name)
        for chat in chats:
            if isinstance(chat, dict) and chat.get("id"):
                cid = str(chat["id"]); chat_map[cid] = chat
                if cid not in seen_chat_ids:
                    seen_chat_ids.add(cid); chats_out.append(chat)
                home_ids.update([cid] if chat.get("home") is True else []); closed_ids.update([cid] if chat.get("home") is not True and chat.get("closed") is True else [])
    return {"chat_map": chat_map, "home_ids": home_ids, "closed_ids": closed_ids, "bots": bot_names, "chats": chats_out}
CHAT_SCRATCH = os.path.realpath(os.path.join(ORCA_ROOT, "chat-scratch")); SCRATCH_NAME_RE = re.compile(r"^[0-9a-f]{32}$")
def _scan_scratch_tree(path: str, root_dev: int) -> tuple[bool, int, int]:
    try:
        st = os.lstat(path); max_mt = int(st.st_mtime * 1000); total = 0; stack = [path]
        while stack:
            with os.scandir(stack.pop()) as it:
                for ent in it:
                    est = ent.stat(follow_symlinks=False)
                    if ent.is_symlink() or est.st_dev != root_dev: return False, max_mt, total
                    max_mt = max(max_mt, int(est.st_mtime * 1000))
                    if ent.is_dir(follow_symlinks=False): stack.append(ent.path)
                    elif ent.is_file(follow_symlinks=False): total += int(est.st_size)
        return True, max_mt, total
    except OSError: return False, 0, 0
def cleanup_chat_scratch_once(*, live: bool, snapshot: dict[str, Any] | None, bot_chats: dict[str, Any] | None, bot_chats_error: str = "", scratch_days: float = 7.0, now_ms: int, working_ids: set[str], person_ids: set[str], needs_human_ids: set[str], automation_ids: set[str]) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "mode": "live" if live else "dry-run", "root": CHAT_SCRATCH, "thresholdDays": float(scratch_days), "scanned": 0, "planned_count": 0, "planned_bytes": 0, "planned": [], "deleted": [], "deferred_count": 0, "reason_counts": {}, "errors": [], "warnings": []}
    if bot_chats_error or not isinstance(bot_chats, dict) or not isinstance(bot_chats.get("chat_map"), dict): out["errors"].append("skip:bot_chats_all:" + str(bot_chats_error or "unavailable")); return out
    need = ("sessions", "contexts", "resources", "openTurnSessions", "globalOpenSessions", "openReqs", "unread", "openTasks", "itemChatIds", "itemLinks", "textHashes", "actorChatIds")
    if not isinstance(snapshot, dict) or snapshot.get("ok") is not True or any(k not in snapshot for k in need): out["errors"].append("skip:snapshot_incomplete"); return out
    raw_root = os.path.join(ORCA_ROOT, "chat-scratch")
    if os.path.islink(raw_root) or not os.path.isdir(CHAT_SCRATCH): out["reason_counts"]["protected:root_symlink" if os.path.islink(raw_root) else "protected:root_missing"] = 1; out["warnings"].append("skip:chat_scratch_root"); out["ok"] = True; return out
    try:
        root_dev = os.lstat(CHAT_SCRATCH).st_dev; entries = list(os.scandir(CHAT_SCRATCH))
    except OSError as exc: out["warnings"].append("skip:root_scan:" + str(exc)); out["ok"] = True; return out
    sessions, contexts, resources = snapshot.get("sessions") or {}, snapshot.get("contexts") or {}, snapshot.get("resources") or {}
    chat_map = bot_chats["chat_map"]; home_ids = set(bot_chats.get("home_ids") or []); closed_ids = set(bot_chats.get("closed_ids") or [])
    terminal = {"completed", "failed", "canceled", "timed_out", "circuit_broken"}; by_assignee: dict[str, list[dict[str, Any]]] = {}
    for ctx in contexts.values():
        if isinstance(ctx, dict) and ctx.get("assignee_orca_session_id"): by_assignee.setdefault(str(ctx["assignee_orca_session_id"]), []).append(ctx)
    active_workers = {sid for sid, rows in by_assignee.items() if any(str(r.get("status") or "") not in terminal for r in rows)}
    for did, res in resources.items():
        if isinstance(res, dict) and (res.get("ownership_state") != "released" or res.get("release_state") != "released"):
            ctx = contexts.get(did) or {}; sid = str(ctx.get("assignee_orca_session_id") or "") if isinstance(ctx, dict) else ""
            if sid: active_workers.add(sid)
    open_task_ids = {str(t.get("id") or "") for t in (snapshot.get("openTasks") or []) if isinstance(t, dict) and t.get("id")}
    open_task_protected = {str(t.get("c") or t.get("coordinator_orca_session_id") or "").lower() for t in (snapshot.get("openTasks") or []) if isinstance(t, dict) and (t.get("c") or t.get("coordinator_orca_session_id"))} | {str(ctx.get("assignee_orca_session_id") or "").lower() for ctx in contexts.values() if isinstance(ctx, dict) and str(ctx.get("task_id") or ctx.get("taskId") or "") in open_task_ids and ctx.get("assignee_orca_session_id")}
    item_protected = {str(x) for x in (snapshot.get("itemChatIds") or [])}
    for link in snapshot.get("itemLinks") or []:
        if not isinstance(link, dict): continue
        kind, ref = str(link.get("k") or ""), str(link.get("ref") or "")
        if not ref: continue
        if kind == "dispatch":
            ctx = contexts.get(ref) or {}
            if isinstance(ctx, dict): item_protected.update(str(ctx.get(k)) for k in ("assignee_orca_session_id", "creator_orca_session_id") if ctx.get(k))
        elif kind in ("assignee", "creator", "automation"): item_protected.add(ref)
    hash_lists: dict[str, list[str]] = {}
    for sid in sessions: hash_lists.setdefault(hashlib.sha256(str(sid).encode()).hexdigest()[:32], []).append(sid)
    hash_to_sid = {h: v[0] for h, v in hash_lists.items() if len(v) == 1}
    item_protected.update(hash_to_sid[h] for h in (snapshot.get("textHashes") or []) if h in hash_to_sid); item_protected.update(str(x) for x in (snapshot.get("actorChatIds") or []))
    open_chat_ids = {cid for cid, c in chat_map.items() if isinstance(c, dict) and c.get("home") is not True and c.get("closed") is not True}
    bot_dirs = [os.path.join(HOME, ".orca", "bots") + os.sep, os.path.join(ORCA_ROOT, "bots") + os.sep]
    open_turn = {str(x).lower() for x in (snapshot.get("openTurnSessions") or {})}; open_glob = {str(x).lower() for x in (snapshot.get("globalOpenSessions") or {})}
    work_protect = {str(x).lower() for x in (set(working_ids) | set(person_ids) | set(needs_human_ids))}; auto_protect = {str(x).lower() for x in set(automation_ids)}; handles = {str(x.get("th") or "").lower() for x in (snapshot.get("unread") or []) if isinstance(x, dict)} | {str(q.get(k) or "").lower() for q in (snapshot.get("openReqs") or []) if isinstance(q, dict) for k in ("rf", "mt")}; handles.discard("")
    eligible: list[dict[str, Any]] = []
    def bump(code: str) -> None: out["reason_counts"][code] = out["reason_counts"].get(code, 0) + 1
    for entry in sorted(entries, key=lambda e: e.name):
        out["scanned"] += 1; name = entry.name
        if entry.is_symlink(): bump("protected:symlink_or_mount"); continue
        if not SCRATCH_NAME_RE.match(name): bump("skip:invalid_name"); continue
        if not entry.is_dir(follow_symlinks=False): bump("skip:not_dir"); continue
        if os.path.dirname(os.path.realpath(entry.path)) != CHAT_SCRATCH: bump("protected:symlink_or_mount"); continue
        ok_scan, max_mt, total_bytes = _scan_scratch_tree(entry.path, root_dev)
        if not ok_scan: bump("protected:symlink_or_mount"); continue
        sids = hash_lists.get(name) or []
        if not sids: bump("skip:unmapped"); continue
        if len(sids) != 1: bump("skip:ambiguous_mapping"); continue
        sid = sids[0]; rec = sessions.get(sid) if isinstance(sessions.get(sid), dict) else {}; chat = chat_map.get(sid) if isinstance(chat_map.get(sid), dict) else None
        if chat is not None: cat = "bot_home" if chat.get("home") is True else ("bot_sub_closed" if chat.get("closed") is True or sid in closed_ids else "bot_sub_open")
        else:
            ld = str(rec.get("launchDir") or ""); cat = "bot_chat_unlisted" if rec.get("hasBotCtx") or any(ld.startswith(b) for b in bot_dirs if b) else (("worker_review" if "[review" in str(rec.get("conv") or "").lower() else "worker_dispatch") if sid in by_assignee else "other_no_dispatch")
        if cat == "bot_home" or sid in home_ids or chat is not None and chat.get("home") is True: bump("protected:home"); continue
        if cat == "bot_sub_open" or sid in open_chat_ids: bump("protected:open_chat"); continue
        if sid.lower() in open_task_protected: bump("protected:open_task"); continue
        if cat not in ("bot_sub_closed", "worker_dispatch", "worker_review"): bump("skip:category_" + cat); continue
        sl = sid.lower()
        if rec.get("state") == "open" or rec.get("leaseLive") is True or sl in open_turn or sl in open_glob: bump("protected:open_chat"); continue
        if sid in active_workers or (cat.startswith("worker_") and not all(str(r.get("status") or "") in terminal for r in by_assignee.get(sid, []))): bump("protected:active_worker"); continue
        if sid in item_protected or ("orca_session_id:" + sl) in handles or any(("dispatch:" + str(r.get("id") or "").lower()) in handles for r in by_assignee.get(sid, [])): bump("protected:open_item" if sid in item_protected else "protected:unread_or_open_request"); continue
        if sl in work_protect: bump("protected:working_session"); continue
        if sl in auto_protect: bump("protected:active_automation"); continue
        vals = [v for v in (_ts_ms(rec.get("chatStateAt")), _ts_ms(rec.get("at")), _ts_ms(chat.get("lastActivityAt") if chat else None)) if v]; act = max(vals) if vals else _ts_ms(rec.get("createdAt"))
        if act is None: bump("skip:missing_activity"); continue
        if (now_ms - max_mt) <= scratch_days * 86400000.0: bump("skip:threshold_dir_mtime"); continue
        if (now_ms - act) <= scratch_days * 86400000.0: bump("skip:threshold_session_activity"); continue
        eligible.append({"hash": name, "sessionId": sid, "category": cat, "bytes": total_bytes, "maxMtime": max_mt, "lastActivity": act})
    out.update({"planned": eligible, "planned_count": len(eligible), "planned_bytes": sum(int(x["bytes"]) for x in eligible), "deferred_count": max(0, len(eligible) - 50)})
    out["category_counts"] = {c: sum(1 for x in eligible if x["category"] == c) for c in {x["category"] for x in eligible}}
    if live:
        for item in eligible[:50]:
            path = os.path.join(CHAT_SCRATCH, item["hash"])
            try:
                if os.path.islink(path) or os.path.dirname(os.path.realpath(path)) != CHAT_SCRATCH: raise RuntimeError("unsafe_path")
                shutil.rmtree(path); out["deleted"].append(item)
            except Exception as exc: out["errors"].append("delete_failed:%s:%s" % (item["hash"], exc))
    out["ok"] = not out["errors"]; return out


def scan_overlimit_subchats(
    bots: list[str], bot_chats_map: dict[str, list[dict[str, Any]]], *,
    now_ms: int, live: bool, snapshot: dict[str, Any] | None,
    working_ids: set[str], needs_human_ids: set[str], person_ids: set[str] | None = None, automation_ids: set[str] | None = None,
    human_participated_chat_ids: set[str] | None = None,
    owner_entries: Any = None, session_meta_resolver: Callable[[str, str], dict[str, Any] | None] | None = None, session_db_path: str | None = None,
    closed_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Stage 1: 0-Token pre-dump + bucketed telemetry for idle over-limit subchats; never closes chats."""
    resolver, results = session_meta_resolver or _default_session_meta_resolver(session_db_path), []
    snap = snapshot if isinstance(snapshot, dict) else {}
    r2c, launch_dirs, open_turn, unread_by_sid, active_dc = _snapshot_gate_maps(snapshot)
    open_req_sids = {sid for q in (snap.get("openReqs") or []) if isinstance(q, dict) for k in ("rf", "mf", "mt") if (sid := _handle_to_sid(str(q.get(k) or ""), r2c))}
    item_chat_ids = {str(x).lower() for x in (snap.get("itemChatIds") or [])}
    w_ids, nh_ids = {str(s).lower() for s in working_ids or set()}, {str(s).lower() for s in needs_human_ids or set()}
    closed_l = {str(s).strip().lower() for s in (closed_ids or ()) if str(s).strip()}
    for bot in bots:
        chats = bot_chats_map.get(bot) or []
        bot_person_ids = _merge_open_owner_person_ids(bot, chats, person_ids or set(), owner_entries)
        for chat in chats:
            if not isinstance(chat, dict) or chat.get("home") is True or chat.get("closed"): continue
            cid = str(chat.get("id") or "").strip()
            cid_l = cid.lower()
            if cid_l in closed_l: continue
            stats = _chat_meta_stats(bot, chat, resolver, now_ms)
            if stats is None: continue
            path, size_bytes, compacts, idle_ms = stats
            if (size_bytes < OVERLIMIT_SUBCHAT_BYTES and compacts < OVERLIMIT_SUBCHAT_COMPACTS) or idle_ms < OVERLIMIT_SUBCHAT_IDLE_MS: continue
            bucket = "owner_participated" if is_owner_participated_chat(bot, chat, bot_person_ids, automation_ids or set(), human_participated_chat_ids) else ("open_item_idle" if cid_l in item_chat_ids else "active_subchat")
            entry: dict[str, Any] = {"bot": bot, "chatId": cid[:8], "bucket": bucket, "sizeMB": round(size_bytes / 1048576.0, 2), "compacts": compacts, "idleMin": round(idle_ms / 60000.0, 1)}
            state = str(chat.get("state") or chat.get("status") or "").lower()
            gates = [
                (not isinstance(snapshot, dict) or snapshot.get("ok") is False, "skipped:db_unavailable"),
                (cid_l in w_ids or active_dc.get(cid_l, 0) > 0, "skipped:running_workers"),
                (cid_l in nh_ids or state in ("blocked", "waiting") or cid_l in open_turn, "skipped:needs_human_or_open_turn"),
                (unread_by_sid.get(cid_l, 0) > 0, "skipped:unread_mail"),
                (cid_l in open_req_sids, "skipped:open_requests"),
                (not live, "would_dump"),
            ]
            status = next((s for cond, s in gates if cond), "")
            if not status:
                bot_dir = str(launch_dirs.get(cid_l) or "")
                card_path = os.path.join(bot_dir, "memory", "handoff-cards", f"subchat-{cid_l[:8]}.md")
                if not bot_dir or not os.path.isdir(bot_dir) or not path or not os.path.isfile(path):
                    status = "skipped:missing_bot_dir_or_transcript"
                else:
                    try:
                        st = os.stat(path)
                        prev = None
                        try:
                            with open(card_path, encoding="utf-8", errors="replace") as fh:
                                m = re.match(r"^<!--\s*jsonl:(.*?)\s*\|\s*sz:(\d+)\s*\|\s*mt:(\d+)\s*-->$", fh.readline().strip())
                            if m: prev = (m.group(1), int(m.group(2)), int(m.group(3)))
                        except OSError: pass
                        if prev == (path, st.st_size, st.st_mtime_ns):
                            status = "up_to_date"
                        else:
                            _write_subchat_card(card_path, path, cid, st.st_size, st.st_mtime_ns)
                            entry["cardPath"] = card_path
                            status = "dumped"
                    except Exception:
                        status = "skipped:write_failed"
            entry["status"] = status
            results.append(entry)
            _tel("overlimit_subchat", bucket=bucket, bot=bot, chatId=entry["chatId"], sizeMB=entry["sizeMB"], compacts=compacts, idleMin=entry["idleMin"], status=status)
    return results


def _long_wait_archive_target(bot: str, chats: list[dict[str, Any]], mapping: dict[str, Any] | None) -> str:
    mapped = str((mapping or {}).get(bot) or "").strip()
    if mapped:
        return mapped
    matches = [
        str(c.get("id") or "").strip() for c in chats or []
        if isinstance(c, dict) and c.get("home") is not True and is_long_wait_archive_chat(c.get("title")) and str(c.get("id") or "").strip()
    ]
    return matches[0] if len(matches) == 1 else ""


def _reassign_chat_open_items(
    orca_bin: str, bot: str, old_chat_id: str, target_chat_id: str, items: list[dict[str, Any]],
    reason: str, *, dry_run: bool, env: dict[str, str], open_chats: set[str] | None = None,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> dict[str, Any]:
    """Migrate items directly bound to old_chat_id to target_chat_id; fail-closed on first error."""
    out: dict[str, Any] = {"ok": False, "reassigned": 0, "planned": 0, "error": ""}
    child_env = {k: v for k, v in env.items() if k not in ("ORCA_AGENT_SESSION_SPAWN_TOKEN", "ORCA_BOT_TOOLS_TOKEN", "ORCA_STRUCTURED_SESSION")}
    child_env["ORCA_AGENT_SESSION_ID"] = target_chat_id
    try:
        if not dry_run and target_chat_id.strip().lower() not in (open_chats or set()):
            rc, stdout, stderr = cmd_runner([orca_bin, "bot", "chats", "open", target_chat_id, "--bot", bot, "--json"], timeout=30, env=child_env)
            parse_orca_json_output(rc, stdout, stderr, "bot chats open")
            if open_chats is not None: open_chats.add(target_chat_id.strip().lower())
        for it in items or []:
            num, ver = (it.get("number"), it.get("version")) if isinstance(it, dict) else (None, None)
            if isinstance(num, bool) or num is None or not str(num).strip(): raise ValueError(f"invalid_item_number: {it!r}")
            if isinstance(ver, bool) or ver is None or not str(ver).strip(): raise ValueError(f"invalid_item_version: #{num}")
            if dry_run:
                it["chat"] = {**(it.get("chat") or {}), "id": target_chat_id}; out["planned"] += 1; continue
            rc, stdout, stderr = cmd_runner([orca_bin, "bot", "item", "reassign", str(num), "--to", f"bot:{bot}", "--chat", target_chat_id, "--expected-version", str(ver), "--note", reason, "--json"], timeout=30, env=child_env)
            res = parse_orca_json_output(rc, stdout, stderr, f"item reassign #{num}")
            it["chat"] = {**(it.get("chat") or {}), "id": target_chat_id}; it["version"] = ((res.get("item") or {}).get("version") if isinstance(res.get("item"), dict) else None) or (int(ver) + 1 if str(ver).isdigit() else ver)
            out["reassigned"] += 1
    except Exception as exc:
        out["error"] = str(exc)
        _tel("long_wait_reassign_failed", bot=str(bot or ""), old_chat_id=str(old_chat_id or ""), target_chat_id=str(target_chat_id or ""), error=str(exc)[:200])
        return out
    out["ok"] = True
    return out


def execute_cleanup(
    *,
    bots: list[str],
    live: bool,
    scratch_days: float = 7.0,
    now_ms: int | None = None,
    env: dict[str, str] | None = None,
    state_file: str | None = None,
    stage2_registry_file: str | None = None,
    broadcast_state_file: str | None = None,
    session_db_path: str | None = None,
    profile_db_path: str | None = None,
    orch_db_path: str | None = None,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
    session_meta_resolver: Callable[[str, str], dict[str, Any] | None] | None = None,
    only_chats: set[str] | None = None,
    only_phase: str | None = None,
    time_scale: float = 1.0,
) -> dict[str, Any]:
    allowed_chat_ids = {str(x).strip() for x in (only_chats or []) if str(x).strip()} if only_chats is not None else None
    ts = validate_time_scale(bots=bots, only_chats=only_chats, only_phase=only_phase, time_scale=time_scale)
    chats_only = only_phase == "chats" or allowed_chat_ids is not None
    orphan_grace_h = ORPHAN_WAKE_GRACE_H * ts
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
        "zombieDiagnostics": [],
        "zombieSettled": 0,
        "zombieWakesSent": 0,
        "zombieWakesFailed": 0,
        "homeAutoResets": [],
        "overlimitSubchats": [],
        "relayAutoClose": {"candidates": 0, "evaluated": [], "closeResults": []},
    }
    relay_only = only_phase == "relay"
    relay_cands: list[dict[str, Any]] = []
    if relay_only:
        blocker_snapshot = load_orchestration_blocker_snapshot(
            orch_db_path=orch_db_path, session_db_path=session_db_path, profile_db_path=profile_db_path,
            relay_scan_only=True,
        )
        if not isinstance(blocker_snapshot, dict) or blocker_snapshot.get("ok") is False or any(str(e).startswith("relay_msgs:") for e in (blocker_snapshot.get("errors") or [])):
            summary.update(ok=False, errors=summary["errors"] + ["relay_scan: snapshot unavailable"],
                           relayAutoClose={"candidates": 0, "evaluated": [], "closeResults": [], "error": "snapshot_unavailable"})
            return summary
        relay_cands = _relay_candidates(blocker_snapshot, now_ts_ms, allowed_chat_ids, bots)
        if not relay_cands:
            summary["relayFastExit"] = True; return summary
        bots = sorted({str(c.get("bot") or "").strip() for c in relay_cands if str(c.get("bot") or "").strip()})
        summary["totalCandidates"] = len(relay_cands)

    # 1. Fetch worktree ps --since 24h --json (fail-safe: abort cleanup if failed)
    rc, out, err = cmd_runner(
        [orca_bin, "worktree", "ps", "--since", "24h", "--json"],
        timeout=45,
        env=run_env,
    )
    try:
        wt_res = parse_orca_json_output(rc, out, err, "orca worktree ps")
        working_ids, person_ids, automation_ids = extract_worktree_sessions(wt_res)
        needs_human_ids = _extract_needs_human_sessions(wt_res)
    except Exception as exc:
        summary["ok"] = False
        summary["errors"].append(f"worktree_ps: {exc}")
        return _relay_hold_all(relay_cands, summary, "worktree_ps_failed") if relay_only else summary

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
        return _relay_hold_all(relay_cands, summary, "automations_list_failed") if relay_only else summary
    enabled_auto_sessions: set[str] = set(targeted_auto_chat_ids) | set(automation_ids)
    for auto in automations_for_cleanup or []:
        if isinstance(auto, dict) and auto.get("enabled") is True:
            enabled_auto_sessions |= extract_automation_session_ids(auto)

    # 3. Collect chats & items for all bots first (fail-safe per bot & global open item numbers)
    bot_chats_map: dict[str, list[dict[str, Any]]] = {}
    all_bot_chats_map: dict[str, list[dict[str, Any]]] = {}
    bot_items_map: dict[str, list[dict[str, Any]]] = {}
    failed_bots: set[str] = set()
    all_open_item_numbers: set[int] = set()

    for b in bots:
        rc1, out1, err1 = cmd_runner(
            [orca_bin, "bot", "chats", "--bot", b, "--json"], timeout=30, env=run_env
        )
        try:
            chats_res = parse_orca_json_output(rc1, out1, err1, f"bot chats({b})")
            chats_list = chats_res.get("chats")
            if not isinstance(chats_list, list):
                raise RuntimeError(f"bot({b}) returned non-list chats")
            items_list: list[Any] = []
            cursor, seen_cursors = "", set()
            while True:
                item_cmd = [orca_bin, "bot", "item", "list", "--bot", b, "--json"] + (["--cursor", cursor] if cursor else [])
                rc2, out2, err2 = cmd_runner(item_cmd, timeout=30, env=run_env)
                items_res = parse_orca_json_output(rc2, out2, err2, f"bot item list({b})")
                page = items_res.get("items")
                if not isinstance(page, list):
                    raise RuntimeError(f"bot({b}) returned non-list items")
                items_list.extend(page)
                cursor = str(items_res.get("nextCursor") or "").strip()
                if not cursor:
                    break
                if cursor in seen_cursors:
                    raise RuntimeError(f"bot({b}) item list repeated cursor")
                seen_cursors.add(cursor)
            all_bot_chats_map[b] = chats_list
            bot_chats_map[b] = chats_list
            bot_items_map[b] = items_list
            if allowed_chat_ids is not None:
                bot_chats_map[b] = [
                    c for c in chats_list
                    if isinstance(c, dict) and str(c.get("id") or "").strip() in allowed_chat_ids
                ]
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
        if relay_only: return _relay_hold_all(relay_cands, summary, "bot_chats_failed")
        summary["errors"].append("fail_safe_abort: owner-bot item list unavailable"); return summary

    self_sid = str(run_env.get("ORCA_AGENT_SESSION_ID") or "")

    # Load cleanup state before Step 4 so persisted Owner facts protect chats from closing.
    state_obj: dict[str, Any] = {
        "version": 1, "refused_chats": {}, "owner_participated_chats": {}, "orphan_task_wakes": {}, "mail_settle_wakes": {}
    }
    state_warn = ""
    if state_file:
        state_obj, state_warn = load_cleanup_state(state_file)
        if state_warn:
            summary["warnings"].append(state_warn)
    prev_owner_entries = state_obj.get("owner_participated_chats")
    next_wakes: dict[str, dict[str, Any]] = {
        str(cid): dict(entry)
        for cid, entry in (state_obj.get("orphan_task_wakes") or {}).items()
        if isinstance(entry, dict)
    }
    next_mail: dict[str, dict[str, Any]] = {
        str(cid): dict(entry)
        for cid, entry in (state_obj.get("mail_settle_wakes") or {}).items()
        if isinstance(entry, dict)
    }
    wake_sender_cache: dict[str, Any] = {}

    try:
        with open(broadcast_state_file if broadcast_state_file is not None else resolve_broadcast_state_file(), "r", encoding="utf-8") as fh:
            b_state = json.load(fh)
        b_state = b_state if isinstance(b_state, dict) else {}
    except Exception:
        b_state = {}
    b_state_chat_id = str(b_state.get("chatId") or "").strip()
    b_state_created_ms = int(b_state["createdAtMs"]) if _is_positive_number(b_state.get("createdAtMs")) else 0
    broadcast_meta, broadcast_fail_closed = load_broadcast_chat_metadata(bot_chats_map, session_db_path=session_db_path, profile_db_path=profile_db_path)
    bot_initiated_chat_ids, human_participated_chat_ids = load_chat_journal_participation(
        [c for cs in bot_chats_map.values() for c in (cs or []) if isinstance(c, dict)],
        session_db_path=session_db_path,
    )
    human_participated_chat_ids |= load_orchestration_chat_participation(
        [c for cs in bot_chats_map.values() for c in (cs or []) if isinstance(c, dict)],
        orch_db_path=orch_db_path,
    )
    bot_status_only_chat_ids: set[str] = set()
    try:
        bot_status_only_chat_ids = load_bot_status_only_chat_ids(
            [c for cs in bot_chats_map.values() for c in (cs or []) if isinstance(c, dict)],
            orch_db_path=orch_db_path,
            human_participated_chat_ids=human_participated_chat_ids,
        )
    except Exception as exc:
        summary["warnings"].append(f"bot_status_only_chats: {exc}")

    # 4. Classify, settle replyable zombies, cancel orphan fenced tasks, and close in batches of <=100
    blocker_snapshot = load_orchestration_blocker_snapshot(
        orch_db_path=orch_db_path, session_db_path=session_db_path, profile_db_path=profile_db_path
    )
    relay_ok = isinstance(blocker_snapshot, dict) and blocker_snapshot.get("ok") is not False and not any(str(e).startswith("relay_msgs:") for e in (blocker_snapshot.get("errors") or []))
    if relay_only and not relay_ok:
        summary["ok"] = False; summary["errors"].append("relay: snapshot unavailable")
    if only_phase is None and relay_ok:
        relay_cands = _relay_candidates(blocker_snapshot, now_ts_ms, allowed_chat_ids, bots)
    elif only_phase is None:
        summary["relayAutoClose"].update(error="snapshot_unavailable")
    relay_entries = _relay_eval(
        relay_cands, chats_by_bot=all_bot_chats_map, snapshot=blocker_snapshot,
        working_ids=working_ids, needs_human_ids=needs_human_ids, targeted_auto_chat_ids=targeted_auto_chat_ids,
        now_ms=now_ts_ms, time_scale=ts, session_db_path=session_db_path, self_session_id=self_sid) if relay_cands and (relay_ok or relay_only) else []
    relay_old = {e["old_sid"] for e in relay_entries if e.get("gate_passed")}
    open_chat_ids_by_bot: dict[str, set[str]] = {
        b: {str(c.get("id") or "").strip().lower() for c in (cs or []) if isinstance(c, dict) and not c.get("closed")}
        for b, cs in all_bot_chats_map.items()
    }
    relay_targets = {e["old_sid"]: e["new_sid"] for e in relay_entries if e.get("gate_passed")}
    for e in relay_entries:
        if not e.get("gate_passed"):
            continue
        b, old_sid, new_sid = str(e.get("bot") or ""), str(e.get("old_sid") or ""), str(e.get("new_sid") or "")
        target, seen = new_sid, {old_sid}
        while target in relay_targets and target not in seen:
            seen.add(target); target = relay_targets[target]
        if target in seen:
            e.update(gate_passed=False, status="held", reason="relay_target_cycle"); relay_targets.pop(old_sid, None); continue
        cid_items = [it for it in (bot_items_map.get(b) or []) if isinstance(it, dict) and is_open_item(it) and str((it.get("chat") or {}).get("id") or "").strip().lower() == old_sid.lower()]
        if not cid_items:
            continue
        mig = _reassign_chat_open_items(
            orca_bin, b, old_sid, target, cid_items, "relay_auto_close",
            dry_run=not live, env=run_env, open_chats=open_chat_ids_by_bot.get(b), cmd_runner=cmd_runner,
        )
        e["itemMigration"] = mig
        if not mig.get("ok"):
            e.update(gate_passed=False, status="held", reason="relay_item_migration_failed: " + str(mig.get("error") or "failed")[:120]); relay_targets.pop(old_sid, None)
            summary["ok"] = False
            summary["errors"].append(f"relay_item_reassign({b}:{old_sid[:8]}): {mig.get('error') or 'failed'}")
    archive_map = state_obj.get("archive_chat_ids") or _CFG.get("archive_chat_ids") or {}
    if not isinstance(archive_map, dict): archive_map = {}
    archive_blocked_ids: set[str] = {str(x).strip().lower() for x in (set(working_ids) | set(needs_human_ids)) if str(x).strip()}
    if isinstance(blocker_snapshot, dict):
        archive_blocked_ids |= {str(x.get("c") or "").strip().lower() for x in (blocker_snapshot.get("activeDc") or []) if isinstance(x, dict) and str(x.get("c") or "").strip()}
        archive_blocked_ids |= {str(x.get("c") or "").strip().lower() for x in (blocker_snapshot.get("openTasks") or []) if isinstance(x, dict) and str(x.get("c") or "").strip()}
        for _, _, _, _, fsid, tsid, conv_sid, _ in _iter_open_req_facts(blocker_snapshot): archive_blocked_ids.update(s for s in (fsid, tsid, conv_sid) if s)
    archive_blocked_ids |= {str(x).strip().lower() for x in enabled_auto_sessions if str(x).strip()}
    archive_gate_ok = isinstance(blocker_snapshot, dict) and blocker_snapshot.get("ok") is not False and isinstance(blocker_snapshot.get("openReqs"), list)
    zombie_diagnostics: list[dict[str, Any]] = []
    pending_mail: list[dict[str, Any]] = []
    seen_diag_ids: set[str] = set()
    for b in bots:
        if b in failed_bots:
            continue
        if relay_only:
            plan = {"bot": b, "totalOpen": len(bot_chats_map[b]), "protected": [], "kept": [], "candidates": []}
        else:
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
                human_participated_chat_ids=human_participated_chat_ids,
                bot_status_only_chat_ids=bot_status_only_chat_ids,
                long_wait_archive_blocked_ids=archive_blocked_ids,
                long_wait_archive_gate_ok=archive_gate_ok,
                time_scale=ts,
            )
        for key in ("candidates", "protected"):
            plan[key] = [x for x in plan[key] if str(x.get("id") or "").lower() not in relay_old]
        close_ids: list[str] = [e["old_sid"] for e in relay_entries if e["gate_passed"] and e["bot"] == b]
        for cand in plan["candidates"]:
            cid = str(cand.get("id") or "").strip()
            age_h = float(cand.get("ageHours") or 0.0)
            blk = classify_zombie_blocker(cid, blocker_snapshot)
            cat = blk["category"]
            if cat == "orphan_blocked_task_fenced":
                seen_diag_ids.add(cid)
                task_ids = sorted({str(t).strip() for t in (blk.get("taskIds") or []) if str(t).strip()})
                diag = {
                    "bot": b, "id": cid, "ageHours": age_h, "title": cand.get("title", ""),
                    "category": cat, "activeDc": blk["activeDc"], "taskIds": task_ids,
                }
                prior = next_wakes.get(cid)
                if int(blk.get("activeDc") or 0) != 0 or not task_ids:
                    diag["action"] = "skip_retry"
                elif isinstance(prior, dict) and (prior.get("messageId") or prior.get("status") in ("sent", "failed")):
                    if prior.get("status") == "sent":
                        diag["action"] = "already_woken"
                        if prior.get("messageId"):
                            diag["messageId"] = str(prior.get("messageId"))
                    else:
                        diag["action"] = "wake_failed_previously"
                        if prior.get("error"):
                            diag["errors"] = [str(prior.get("error"))]
                elif age_h < orphan_grace_h:
                    diag["action"] = "wait_2h"
                elif not live:
                    diag["action"] = "would-wake"
                else:
                    ok_w, wake_info = send_orphan_self_clean_wake(
                        orca_bin, b, cid, task_ids, blk.get("taskRuns") or [],
                        env=send_env, cmd_runner=cmd_runner, sender_cache=wake_sender_cache,
                    )
                    if ok_w:
                        mid = str(wake_info.get("messageId") or "").strip()
                        next_wakes[cid] = {
                            "bot": b, "taskIds": task_ids, "status": "sent",
                            "messageId": mid, "sender": str(wake_info.get("sender") or ""),
                            "sentAt": now_ts_ms,
                        }
                        summary["zombieWakesSent"] += 1
                        diag["action"] = "woken"
                        diag["messageId"] = mid
                        diag["sender"] = str(wake_info.get("sender") or "")
                    else:
                        err_msg = str(wake_info.get("error") or "wake send failed")
                        next_wakes[cid] = {
                            "bot": b, "taskIds": task_ids, "status": "failed",
                            "attemptedAt": now_ts_ms, "error": err_msg,
                        }
                        summary["zombieWakesFailed"] += 1
                        diag["action"] = "wake_failed"
                        diag["errors"] = [err_msg]
                        summary["ok"] = False
                        summary["errors"].append(f"zombie_wake({b}:{cid[:8]}): {err_msg}")
                zombie_diagnostics.append(diag)
                continue
            if cat in ("outbound_closed_recipient_fenced", "inbound_closed_sender_fenced"):
                seen_diag_ids.add(cid)
                fenced_closed = blk.get("fencedClosedReqs") or []
                inbound_closed = blk.get("inboundClosedSenderReqs") or []
                notes = ([MAIL_FENCED_CLOSED_NOTE] if fenced_closed else []) + ([INBOUND_FENCED_CLOSED_NOTE] if inbound_closed else [])
                zombie_diagnostics.append({"bot": b, "id": cid, "ageHours": age_h, "title": cand.get("title", ""), "category": cat, "action": "skip_fenced_closed_sender" if cat == "inbound_closed_sender_fenced" else "skip_fenced_closed_recipient", "fencedClosedReqs": fenced_closed, "inboundClosedSenderReqs": inbound_closed, "outboundOpenReqs": blk.get("outboundOpenReqs") or [], "taskIds": blk.get("taskIds") or [], "note": "；".join(notes)})
                continue
            if cat in ("inbound_open_request_unreplied", "outbound_waiting_open_recipient"):
                seen_diag_ids.add(cid)
                diag = {"bot": b, "id": cid, "ageHours": age_h, "title": cand.get("title", ""), "category": cat, "activeDc": blk["activeDc"], "inboundOpenReqs": blk.get("inboundOpenReqs") or [], "outboundOpenReqs": blk.get("outboundOpenReqs") or [], "fencedClosedReqs": blk.get("fencedClosedReqs") or [], "inboundClosedSenderReqs": blk.get("inboundClosedSenderReqs") or [], "replyableMsgIds": blk.get("replyableMsgIds") or [], "taskIds": blk.get("taskIds") or []}
                notes = ([MAIL_FENCED_CLOSED_NOTE] if diag["fencedClosedReqs"] else []) + ([INBOUND_FENCED_CLOSED_NOTE] if diag["inboundClosedSenderReqs"] else [])
                if notes: diag["note"] = "；".join(notes)
                pending_mail.append({"bot": b, "id": cid, "blk": blk, "age_h": age_h, "diag": diag})
                continue
            if cat in ("virtual_handle_terminal_not_found", "decommissioned_bot_recipient"):
                seen_diag_ids.add(cid)
                vd = {
                    "bot": b, "id": cid, "ageHours": age_h, "title": cand.get("title", ""),
                    "category": cat, "action": "skip_retry",
                    "virtualReqs": blk["virtualReqs"], "taskIds": blk["taskIds"],
                    "decommissionedReqs": blk.get("decommissionedReqs") or [],
                    "outboundOpenReqs": blk["outboundOpenReqs"], "replyableMsgIds": blk["replyableMsgIds"],
                    "inboundOpenReqs": blk.get("inboundOpenReqs") or [],
                    "fencedClosedReqs": blk.get("fencedClosedReqs") or [],
                    "inboundClosedSenderReqs": blk.get("inboundClosedSenderReqs") or [],
                }
                notes = ([MAIL_FENCED_CLOSED_NOTE] if vd["fencedClosedReqs"] else []) + ([INBOUND_FENCED_CLOSED_NOTE] if vd["inboundClosedSenderReqs"] else [])
                if notes: vd["note"] = "；".join(notes)
                zombie_diagnostics.append(vd)
                continue
            if cat == "active_worker":
                seen_diag_ids.add(cid)
                zombie_diagnostics.append({
                    "bot": b, "id": cid, "ageHours": age_h, "title": cand.get("title", ""),
                    "category": cat, "action": "skip_active_worker", "activeDc": blk["activeDc"],
                })
                continue
            if cat != "clear":
                seen_diag_ids.add(cid)
                zombie_diagnostics.append({
                    "bot": b, "id": cid, "ageHours": age_h, "title": cand.get("title", ""),
                    "category": cat, "action": "skip_blocker", "activeDc": blk["activeDc"],
                })
                continue
            if cand.get("rule") == "rule4_long_wait_archive_1h":
                target = _long_wait_archive_target(b, all_bot_chats_map.get(b) or [], archive_map)
                if not target or target.lower() == cid.lower():
                    summary["warnings"].append(f"long_wait_archive_skip({b}:{cid[:8]}): archive_chat_missing")
                    continue
                cid_items = [it for it in (bot_items_map.get(b) or []) if isinstance(it, dict) and is_open_item(it) and str((it.get("chat") or {}).get("id") or "").strip() == cid]
                if not cid_items:
                    summary["warnings"].append(f"long_wait_archive_skip({b}:{cid[:8]}): no_bound_items")
                    continue
                mig = _reassign_chat_open_items(
                    orca_bin, b, cid, target, cid_items, "long_wait_archive_1h",
                    dry_run=not live, env=run_env, open_chats=open_chat_ids_by_bot.get(b), cmd_runner=cmd_runner,
                )
                cand["archiveChatId"] = target
                cand["archiveReassign"] = mig
                if not mig.get("ok"):
                    summary["ok"] = False
                    summary["errors"].append(f"long_wait_archive_reassign({b}:{cid[:8]}): {mig.get('error') or 'failed'}")
                    continue
            close_ids.append(cid)

        summary["totalCandidates"] += len(plan["candidates"])

        close_results: list[dict[str, Any]] = []
        if live and close_ids:
            close_results = close_chats_batched(
                orca_bin, b, close_ids, env=run_env, cmd_runner=cmd_runner
            )
            summary["totalClosedBatches"] += len(close_results)
            for cr in close_results:
                if not cr["ok"]:
                    summary["ok"] = False
                    summary["errors"].append(f"close({b}): {cr['error']}")

        plan["closeResults"] = close_results
        summary["bots"][b] = plan

    if relay_only or relay_entries:
        close_by_bot = {b: (info.get("closeResults") or []) for b, info in summary["bots"].items() if isinstance(info, dict) and "error" not in info}
        _relay_finish(relay_entries, close_by_bot, live, summary, len(relay_cands))
        if relay_only:
            return summary
        summary["totalCandidates"] += sum(1 for e in relay_entries if e.get("gate_passed"))
    # 4a2. Unified single-shot mail self-clean wake (inbound unreplied / outbound waiting open)
    if pending_mail:
        sender_home, serr = str(wake_sender_cache.get("chatId") or ""), str(wake_sender_cache.get("error") or "")
        if not sender_home and not serr:
            sender_home, serr = _resolve_wake_sender_home(orca_bin, env=send_env, cmd_runner=cmd_runner)
        wake_sender_cache.update(chatId=sender_home, error=serr)
        mail_grace_h, groups = MAIL_SETTLE_GRACE_H * ts, {}
        control_mids = {str(e.get("messageId") or "").strip(): str(e.get("targetChatId") or cid_s).strip()
                        for m in (next_wakes, next_mail) for cid_s, e in m.items()
                        if isinstance(e, dict) and e.get("status") == "sent" and str(e.get("messageId") or "").strip()}
        for pm in pending_mail:
            diag, blk, cid = pm["diag"], pm["blk"], pm["id"]
            if float(pm["age_h"] or 0.0) < mail_grace_h:
                diag["action"] = "wait_2h"; continue
            inb = diag["category"] == "inbound_open_request_unreplied"
            reqs = [r for r in ((blk.get("inboundOpenReqs") if inb else blk.get("outboundOpenReqs")) or []) if isinstance(r, dict) and str(r.get("messageId") or "").strip()]
            own_mid = ""
            if reqs:
                kept_reqs = []
                for req in reqs:
                    rmid = str(req.get("messageId") or "").strip()
                    rtgt = cid if inb else str(req.get("toSessionId") or "").strip()
                    if rtgt and control_mids.get(rmid) == rtgt:
                        own_mid = own_mid or rmid
                    else:
                        kept_reqs.append(req)
                reqs = kept_reqs
            if not reqs:
                if own_mid:
                    diag.update(action="already_woken", messageId=own_mid)
                else:
                    diag.update(action="skip_unsafe_target", blockedReason="no_open_mail_req")
                continue
            for req in reqs:
                mid, treq = str(req.get("messageId") or "").strip(), cid if inb else str(req.get("toSessionId") or "").strip()
                msg = {"messageId": mid, "direction": "inbound" if inb else "outbound",
                       "sourceSessionId": str(req.get("fromSessionId") or req.get("fromHandle") or "").strip() if inb else cid,
                       "sourceTitle": str(req.get("fromTitle") or "").strip() if inb else str(diag.get("title") or "").strip(),
                       "sourceHandle": str(req.get("fromHandle") if inb else req.get("toHandle") or "").strip()}
                gkey = treq or f"__missing__:{cid}:{mid}"
                g = groups.get(gkey)
                if g is None: g = groups[gkey] = {"targetChatId": treq, "targetBotIds": set(), "messages": [], "messageIds": set(), "sources": [], "pending": []}
                if req.get("toBotId"): g["targetBotIds"].add(str(req["toBotId"]).strip())
                if mid not in g["messageIds"]: g["messageIds"].add(mid); g["messages"].append(msg)
                if not any((x.get("bot"), x.get("chatId")) == (pm["bot"], cid) for x in g["sources"]): g["sources"].append({"bot": pm["bot"], "chatId": cid, "title": str(diag.get("title") or "")})
                if not any(x is pm for x in g["pending"]): g["pending"].append(pm)
        for g in groups.values():
            target = str(g.get("targetChatId") or "").strip()
            bids, msg_ids = sorted(g["targetBotIds"]), sorted(g["messageIds"])
            bid = bids[0] if len(bids) == 1 else ""
            res: dict[str, Any] = {"targetChatId": target, "targetBot": "", "targetBotId": bid, "msgIds": msg_ids, "action": ""}
            prior = next_mail.get(target) if target else None
            if isinstance(prior, dict) and prior.get("status") in ("sent", "failed"):
                res["targetBot"] = str(prior.get("targetBot") or "")
                if prior["status"] == "sent":
                    res["action"] = "already_woken"
                    if prior.get("messageId"): res.update(messageId=str(prior["messageId"]), sender=str(prior.get("sender") or ""))
                else:
                    res["action"] = "wake_failed_previously"
                    if prior.get("error"): res["errors"] = [str(prior.get("error"))]
            elif len(bids) > 1:
                res.update(action="skip_unsafe_target", blockedReason="target_bot_conflict")
            else:
                action, reason, tname = _mail_wake_target_gate(target, bid, blocker_snapshot, allowed_chat_ids=allowed_chat_ids, bot_chats_map=all_bot_chats_map, sender_home_chat_id=sender_home, working_ids=working_ids, targeted_ids=targeted_auto_chat_ids, now_ms=now_ts_ms, time_scale=ts)
                res["targetBot"] = tname
                if action: res.update(action=action, blockedReason=reason)
                elif not live: res["action"] = "would-wake"
                else:
                    ok_w, wi = send_orphan_self_clean_wake(orca_bin, tname, target, [], [], subject="[自动清理] 未销账 mail 待收件方自清", body=_mail_wake_body(g["messages"]), env=send_env, cmd_runner=cmd_runner, sender_cache=wake_sender_cache)
                    base = {"targetChatId": target, "targetBot": tname, "targetBotId": bid, "msgIds": msg_ids, "sources": g["sources"]}
                    if ok_w:
                        mid, sender = str(wi.get("messageId") or "").strip(), str(wi.get("sender") or "")
                        next_mail[target] = {**base, "status": "sent", "messageId": mid, "sender": sender, "sentAt": now_ts_ms}
                        summary["zombieWakesSent"] += 1; res.update(action="woken", messageId=mid, sender=sender)
                    else:
                        emsg = str(wi.get("error") or "wake send failed")
                        next_mail[target] = {**base, "status": "failed", "attemptedAt": now_ts_ms, "error": emsg}
                        summary["zombieWakesFailed"] += 1; summary["ok"] = False
                        summary["errors"].append(f"mail_settle_wake({tname}:{target[:8]}): {emsg}")
                        res.update(action="wake_failed", errors=[emsg])
            for pm in g["pending"]: pm["diag"].setdefault("targetResults", []).append(dict(res))
        rank = ["wake_failed", "woken", "would-wake", "already_woken", "wake_failed_previously", "wait_recipient_idle", "skip_unsafe_target", "wait_2h"]
        for pm in pending_mail:
            diag, trs = pm["diag"], pm["diag"].pop("targetResults", []) or []
            if not trs:
                diag.setdefault("action", "wait_2h"); zombie_diagnostics.append(diag); continue
            primary = min(trs, key=lambda r: rank.index(r["action"]) if r.get("action") in rank else len(rank))
            diag["action"] = str(primary.get("action") or "skip_unsafe_target")
            for key in ("targetChatId", "targetBot", "targetBotId", "msgIds", "messageId", "sender", "blockedReason", "errors"):
                if primary.get(key) not in (None, "", []): diag[key] = primary[key]
            if len(trs) > 1: diag["targetResults"] = trs
            zombie_diagnostics.append(diag)

    # 4b. Refused admission + diagnostic coverage for previously refused still-open chats
    parsed_close = parse_close_results(summary["bots"])
    next_refused = reconcile_refused_chats(
        state_obj,
        summary["bots"],
        bot_chats_map,
        failed_bots,
        now_ts_ms,
        parsed_close=parsed_close,
        blocker_snapshot=blocker_snapshot,
    )
    next_owner = reconcile_owner_participated_chats(
        state_obj, summary["bots"], bot_chats_map, failed_bots, parsed_close[0]
    )
    next_wakes = reconcile_orphan_task_wakes(
        {"orphan_task_wakes": next_wakes},
        summary["bots"],
        bot_chats_map,
        failed_bots,
        parsed_close[0],
        blocker_snapshot=blocker_snapshot,
    )
    next_mail = reconcile_orphan_task_wakes(
        {"mail_settle_wakes": next_mail},
        summary["bots"],
        bot_chats_map,
        failed_bots,
        parsed_close[0],
        blocker_snapshot=blocker_snapshot,
        state_key="mail_settle_wakes",
    )
    if allowed_chat_ids is not None:
        for state_key, dest in (
            ("refused_chats", next_refused),
            ("owner_participated_chats", next_owner),
            ("orphan_task_wakes", next_wakes),
            ("mail_settle_wakes", next_mail),
        ):
            prev = state_obj.get(state_key)
            if isinstance(prev, dict):
                for cid, entry in prev.items():
                    cid_s = str(cid or "").strip()
                    if cid_s and cid_s not in allowed_chat_ids and isinstance(entry, dict):
                        dest.setdefault(cid_s, dict(entry))
    state_obj["owner_participated_chats"] = next_owner
    state_obj["orphan_task_wakes"] = next_wakes
    state_obj["mail_settle_wakes"] = next_mail
    refused_admission = summarize_refused_view(next_refused, now_ts_ms)
    summary["refusedZombies"] = refused_admission["zombies"]
    summary["refusedZombieCount"] = len(refused_admission["zombies"])
    for b, info in summary["bots"].items():
        if isinstance(info, dict) and "error" not in info:
            info["refusedZombies"] = refused_admission["byBot"].get(b, [])
    chat_by_id = {str(c.get("id") or ""): c for cs in bot_chats_map.values() for c in cs if isinstance(c, dict)}
    for rcid, rentry in next_refused.items():
        if allowed_chat_ids is not None and rcid not in allowed_chat_ids:
            continue
        if rcid in seen_diag_ids or not isinstance(rentry, dict):
            continue
        blk = classify_zombie_blocker(rcid, blocker_snapshot)
        if blk["category"] not in ("clear", "unknown"):
            rc_chat = chat_by_id.get(rcid) or {}
            ra = rc_chat.get("lastActivityAt")
            age_h = round(max(0, now_ts_ms - int(ra)) / 3600000.0, 2) if isinstance(ra, (int, float)) and not isinstance(ra, bool) and ra > 0 else None
            tracked_diag: dict[str, Any] = {
                "bot": str(rentry.get("bot") or ""), "id": rcid, "ageHours": age_h,
                "title": str(rentry.get("title") or ""), "category": blk["category"],
                "action": "tracked_refused", "virtualReqs": blk["virtualReqs"],
                "taskIds": blk["taskIds"],
                "inboundOpenReqs": blk.get("inboundOpenReqs") or [],
                "outboundOpenReqs": blk["outboundOpenReqs"],
                "fencedClosedReqs": blk.get("fencedClosedReqs") or [],
                "inboundClosedSenderReqs": blk.get("inboundClosedSenderReqs") or [],
                "replyableMsgIds": blk["replyableMsgIds"],
            }
            if blk["category"] in ("outbound_closed_recipient_fenced", "inbound_closed_sender_fenced"):
                tracked_diag["action"] = "skip_fenced_closed_sender" if blk["category"] == "inbound_closed_sender_fenced" else "skip_fenced_closed_recipient"
            notes = ([MAIL_FENCED_CLOSED_NOTE] if tracked_diag["fencedClosedReqs"] else []) + ([INBOUND_FENCED_CLOSED_NOTE] if tracked_diag["inboundClosedSenderReqs"] else [])
            if notes: tracked_diag["note"] = "；".join(notes)
            zombie_diagnostics.append(tracked_diag)
    summary["zombieDiagnostics"] = zombie_diagnostics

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
    if not chats_only:
        # 4c. Idle over-limit Home auto new-chat (>=4MB or >=1 compact, idle >=15m, safe gates)
        home_now_ms = int(time.time() * 1000) if now_ms is None else now_ts_ms
        home_resets, home_errs = plan_and_execute_home_auto_resets(
            [b for b in bots if b not in failed_bots],
            bot_chats_map,
            now_ms=home_now_ms,
            live=live,
            orca_bin=orca_bin,
            send_env=send_env,
            working_ids=working_ids,
            self_session_id=self_sid,
            snapshot=blocker_snapshot,
            needs_human_ids=needs_human_ids,
            session_meta_resolver=session_meta_resolver,
            session_db_path=session_db_path,
            orch_db_path=orch_db_path,
            cmd_runner=cmd_runner,
        )
        summary["homeAutoResets"] = home_resets
        for herr in home_errs:
            summary["ok"] = False
            summary["errors"].append(herr)

        # 4c2. Over-limit subchat 0-Token pre-dump + bucketed telemetry (never closes chats)
        summary["overlimitSubchats"] = scan_overlimit_subchats(
            [b for b in bots if b not in failed_bots], bot_chats_map,
            now_ms=now_ts_ms, live=live, snapshot=blocker_snapshot,
            working_ids=working_ids, needs_human_ids=needs_human_ids,
            person_ids=person_ids, automation_ids=automation_ids,
            human_participated_chat_ids=human_participated_chat_ids,
            owner_entries=state_obj.get("owner_participated_chats"),
            session_meta_resolver=session_meta_resolver, session_db_path=session_db_path, closed_ids=parsed_close[0],
        )

        # 4d. Idle worker safe release (retained/user_requested >=30m; overdue reclaimable >=2m; fail-closed gates)
        worker_env = {k: v for k, v in run_env.items() if k not in WORKER_STRIP_ENV}
        bot_chats_all, bot_chats_err = None, ""
        if not failed_bots and isinstance(blocker_snapshot, dict) and blocker_snapshot.get("ok") is True:
            try: bot_chats_all = collect_all_bot_chats(orca_bin, worker_env, cmd_runner)
            except Exception as exc: bot_chats_err = "bot_chats_all: " + str(exc)
        else: bot_chats_err = "bot_chats_all_skipped: failed_bots or snapshot incomplete"
        export_bot_chats_snapshot_once(live=live, bot_chats_all=bot_chats_all, bot_chats_err=bot_chats_err, summary=summary)
        summary["workerReap"] = cleanup_idle_workers_once(orca_bin, live=live, env=worker_env, snapshot=blocker_snapshot, bot_chat_ids=(set(bot_chats_all["chat_map"]) | set(bot_chats_all.get("home_ids") or [])) if isinstance(bot_chats_all, dict) else (set(chat_by_id) | {cid for cid, c in chat_by_id.items() if c.get("home") is True}), automation_ids=enabled_auto_sessions, now_ms=now_ts_ms, cmd_runner=cmd_runner)
        for werr in summary["workerReap"]["errors"]: summary["ok"] = False; summary["errors"].append(f"worker_reap: {werr}")
        # 4e. Cleanup direct chat-scratch subdirectories (positive whitelist + dual threshold; dry-run by default)
        summary["chatScratch"] = cleanup_chat_scratch_once(live=live, snapshot=blocker_snapshot, bot_chats=bot_chats_all, bot_chats_error=bot_chats_err, scratch_days=scratch_days, now_ms=now_ts_ms, working_ids=working_ids, person_ids=person_ids, needs_human_ids=needs_human_ids, automation_ids=enabled_auto_sessions)
        for cerr in summary["chatScratch"]["errors"]: summary["ok"] = False; summary["errors"].append(f"chat_scratch: {cerr}")
        for cwarn in summary["chatScratch"]["warnings"]: summary["warnings"].append(f"chat_scratch: {cwarn}")

        # 5. Clean up expired disabled --once automations (hard whitelist + grace + active-run gates)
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

    # 6. Persist refused-chat first_refused_at tracking, Owner facts, and last automation audit (live only)
    if live and state_file:
        state_obj["refused_chats"] = next_refused
        state_obj["owner_participated_chats"] = next_owner
        state_obj["orphan_task_wakes"] = next_wakes
        state_obj["mail_settle_wakes"] = next_mail
        state_obj["version"] = 1
        state_obj["updated_at"] = now_str
        state_obj.pop("long_session_reminders", None)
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
    for r in (summary.get("relayAutoClose") or {}).get("evaluated") or []:
        meta = f"{r.get('bot')}:{str(r.get('old_sid') or '')[:8]} new={str(r.get('new_sid') or '')[:8]} msg={r.get('message_id', '')}"
        tag = {"closed": "RELAY_CLOSE", "would_close": "RELAY_CLOSE(would_close)"}.get(r.get("status"), f"RELAY_HOLD({r.get('reason') or 'unknown'})")
        parts.append(f"      {tag} {meta}")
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
    z_diags = summary.get("zombieDiagnostics") or []
    if z_diags:
        by_cat: dict[str, int] = {}
        for zd in z_diags:
            cat = str(zd.get("category") or "unknown")
            by_cat[cat] = by_cat.get(cat, 0) + 1
        cat_str = " ".join(f"{k}={v}" for k, v in sorted(by_cat.items()))
        parts.append(
            f"  - zombie_diagnostics: total={len(z_diags)} settled={summary.get('zombieSettled', 0)} "
            f"wakes_sent={summary.get('zombieWakesSent', 0)} wakes_failed={summary.get('zombieWakesFailed', 0)} {cat_str}"
        )
        for zd in z_diags:
            extra_bits = []
            if zd.get("targetChatId"): extra_bits.append("target=" + str(zd["targetChatId"]))
            if zd.get("targetBot"): extra_bits.append("targetBot=" + str(zd["targetBot"]))
            if zd.get("msgIds"): extra_bits.append("msgIds=" + ",".join(str(x) for x in zd["msgIds"]))
            if zd.get("messageId"):
                extra_bits.append("msg=" + str(zd["messageId"]))
            if zd.get("sender"):
                extra_bits.append("sender=" + str(zd["sender"]))
            if zd.get("fencedClosedReqs"):
                extra_bits.append("fenced=" + ",".join(f"{x.get('messageId')}->{x.get('toSessionId') or x.get('toHandle') or ''}" for x in zd["fencedClosedReqs"] if isinstance(x, dict)))
            if zd.get("inboundClosedSenderReqs"):
                extra_bits.append("inboundClosed=" + ",".join(f"{x.get('messageId')}->{x.get('fromSessionId') or x.get('fromHandle') or ''}" for x in zd["inboundClosedSenderReqs"] if isinstance(x, dict)))
            if zd.get("replyableMsgIds"):
                extra_bits.append("msgs=" + ",".join(zd["replyableMsgIds"]))
            if zd.get("virtualReqs"):
                extra_bits.append("virtual=" + ",".join(f"{x['messageId']}({x['fromHandle']})" for x in zd["virtualReqs"]))
            if zd.get("taskIds"):
                extra_bits.append("tasks=" + ",".join(zd["taskIds"]))
            if zd.get("blockedReason"): extra_bits.append("blocked=" + str(zd["blockedReason"]))
            if zd.get("note"): extra_bits.append("note=" + str(zd["note"]))
            if zd.get("errors"):
                extra_bits.append("errors=" + " | ".join(str(e) for e in zd["errors"]))
            parts.append(
                f"      ZOMBIE [{zd.get('category')}:{zd.get('action')}] {zd.get('bot')}:{str(zd.get('id') or '')[:8]} "
                f"({zd.get('ageHours')}h) {' '.join(extra_bits)}"
            )
    home_resets = summary.get("homeAutoResets") or []
    if home_resets:
        parts.append(f"  - home_auto_resets: count={len(home_resets)}")
        for hr in home_resets:
            extra_h = f" new={str(hr.get('newChatId') or '')[:8]} card={hr.get('cardPath', '')}" if hr.get("newChatId") else ""
            parts.append(
                f"      HOME_RESET [{hr.get('status')}] bot={hr.get('bot')} chat={str(hr.get('chatId') or '')[:8]} "
                f"size={float(hr.get('sizeMB') or 0):.2f}MB compacts={hr.get('compacts')} idle={hr.get('idleMin')}m{extra_h}"
            )
    if isinstance(summary.get("workerReap"), dict): wr = summary["workerReap"]; parts.append(f"  - worker_reap: mode={wr.get('mode')} ok={wr.get('ok')} candidates={wr.get('total_candidates')} planned={len(wr.get('reap_planned') or [])} deferred={len(wr.get('deferred_max_reap') or [])} reasons={json.dumps(wr.get('reason_counts') or {}, ensure_ascii=False, sort_keys=True)}")
    if "overlimitSubchats" in summary:
        over_rows = summary.get("overlimitSubchats") or []
        parts.append(f"  - overlimit_subchats: count={len(over_rows)}")
        for row in over_rows:
            parts.append(f"      SUBCHAT [{row.get('bucket')}:{row.get('status')}] bot={row.get('bot')} chat={row.get('chatId')} size={float(row.get('sizeMB') or 0):.2f}MB compacts={row.get('compacts')} idle={row.get('idleMin')}m")
    if isinstance(summary.get("chatScratch"), dict): cs = summary["chatScratch"]; parts.append(f"  - chat_scratch: mode={cs.get('mode')} ok={cs.get('ok')} scanned={cs.get('scanned')} planned={cs.get('planned_count')} bytes={cs.get('planned_bytes')} deleted={len(cs.get('deleted') or [])} deferred={cs.get('deferred_count')} reasons={json.dumps(cs.get('reason_counts') or {}, ensure_ascii=False, sort_keys=True)}")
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


def _tel(action: str, code: int = 0, **extra) -> None:
    try:
        ts = dt.datetime.now().astimezone().isoformat(timespec="seconds"); p = os.environ.get("OPS_TELEMETRY_PATH") or os.path.expanduser("~/.orca/state/ops_telemetry.jsonl"); os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        rec = {"ts": ts, "component": "cron_cleanup_chats", "action": action, "bytes_saved": 0, "exit": int(code)}
        rec.update(extra)
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps(rec, ensure_ascii=False) + "\n")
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
    parser.add_argument("--scratch-days", type=float, default=7.0, help="Days threshold for chat-scratch cleanup (default 7.0)")
    parser.add_argument("--only-chats", nargs="+", default=None, help="Isolation: restrict scanned/acted chats to these chat IDs")
    parser.add_argument("--only-phase", choices=["chats", "relay"], default=None, help="Isolation: run only the chats or relay cleanup phase")
    parser.add_argument("--time-scale", type=float, default=1.0, help="Test-only time threshold scale (requires --bots 测试员 and explicit non-empty --only-chats)")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    args = parser.parse_args()
    if not (args.scratch_days > 0): parser.error("--scratch-days must be > 0")
    try:
        validate_time_scale(
            bots=args.bots,
            only_chats=args.only_chats,
            only_phase=args.only_phase,
            time_scale=args.time_scale,
        )
    except ValueError as exc:
        parser.error(str(exc))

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
                scratch_days=args.scratch_days,
                env=env,
                state_file=args.state_file,
                stage2_registry_file=args.stage2_registry_file,
                broadcast_state_file=args.broadcast_state_file,
                only_chats=set(args.only_chats) if args.only_chats else None,
                only_phase=args.only_phase,
                time_scale=args.time_scale,
            )
        except Exception as exc:
            now_str = dt.datetime.now(tz=CST).strftime("%Y-%m-%d %H:%M:%S")
            msg = f"[{now_str}] [cron_cleanup_chats] mode={'live' if live else 'dry-run'} ok=False fatal: {exc}\n"
            sys.stdout.write(msg)
            if live:
                write_log_if_needed(msg, args.log_file)
            _tel("error", 1)
            return 1
        if summary.get("relayFastExit"):
            if args.json:
                sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
            return 0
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
