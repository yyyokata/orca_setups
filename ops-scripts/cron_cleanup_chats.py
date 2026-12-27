#!/usr/bin/env python3
"""Zero-token 6-hour Orca sub-chat cleanup + stalled-loop scan cron gate.


Features:
  - Explicit cron-safe PATH & ORCA_CLI_COMMAND setup
  - Non-blocking flock re-entrancy guard
  - Runs detect_stalled_loops.py; alerts planner (--chat new --type handoff) when findingCount >= 1
    and automatically protects all chats referenced in findings
  - Enforces 5 hard protection redlines with strict fail-safe on CLI/JSON parse errors
  - Enforces cleanup rules (periodic/one-shot runs, bot notify/cron >=30m, collab/sync >=15m, idle >24h)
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
DEFAULT_STALLED_DEDUPE_FILE = "/tmp/orca-cron-stalled-dedupe.json"
STALLED_DEDUPE_WINDOW_S = 20 * 60
STALL_SCRIPT = os.environ.get(
    "STALL_DETECTOR_SCRIPT",
    str(_CFG.get("stall_script") or os.path.join(ORCA_ROOT, "bots", "patrol", "scripts", "detect_stalled_loops.py")),
)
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
CLOSE_BATCH_SIZE = 100

WORKING_STATES = {"working", "running", "busy", "active"}
CLOSED_ITEM_STATUSES = {"done", "cancelled", "canceled", "closed"}

RUN_SUFFIX_RE = re.compile(r"^(?P<base>.+?)\s+run\s+(?P<num>\d+)\s*$", re.IGNORECASE)
HOURLY_BROADCAST_RE = re.compile(r"^\d{2}:00\s+全队事务播报")
ONE_SHOT_OR_SHELL_RUN_RE = re.compile(
    r"(?:SLA|\bDEV\b|复检|复查|回查|回读|检查点|触发壳|单次|一次性|播报|\b(?:Item|MR|PR|Issue)\s*[:#!]?\s*\d+\b)",
    re.IGNORECASE,
)
TIER_TAG_RE = re.compile(r"\[(?:tier|review):[^\]]+\]", re.IGNORECASE)
_BOT_PREFIX_NAMES = [str(x) for x in (_CFG.get("bot_prefix_names") or ["utility", "planner", "lead", "worker", "your owner's agent"])]
BOT_PREFIX_RE = re.compile(r"^(?:" + "|".join(re.escape(x) for x in _BOT_PREFIX_NAMES) + r")\s*:\s*", re.IGNORECASE)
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
PLANNER_ADDR = f"bot:{PLANNER_BOT}"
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


def parse_stalled_output(rc: int, stdout: str, stderr: str) -> dict[str, Any]:
    if rc != 0:
        raise RuntimeError(
            f"detect_stalled_loops.py failed (rc={rc}): {(stderr or stdout).strip()[:300]}"
        )
    if not stdout or not stdout.strip():
        raise RuntimeError("detect_stalled_loops.py returned empty stdout")
    try:
        data = json.loads(stdout)
    except Exception as exc:
        raise RuntimeError(f"detect_stalled_loops.py invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise RuntimeError("detect_stalled_loops.py returned ok != true")
    findings = data.get("findings")
    if not isinstance(findings, list):
        raise RuntimeError("detect_stalled_loops.py missing findings list")
    return data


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


def periodic_group_key(title: str) -> tuple[str | None, int]:
    """Return (group_key, run_number) for periodic patrol/broadcast chats."""
    t = (title or "").strip()
    if HOURLY_BROADCAST_RE.match(t):
        return "__hourly_broadcast__", 0
    m = RUN_SUFFIX_RE.match(t)
    if m:
        base = normalize_auto_base(m.group("base"))
        return f"run:{base}", int(m.group("num"))
    return None, 0


def is_fast_notify_chat(title: str) -> bool:
    return bool(FAST_NOTIFY_PREFIX_RE.match((title or "").strip()))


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

    # Plain human message in lastAsked (not agent mail and not periodic/automation prompt)
    if last_asked and not last_asked.startswith("──── From:"):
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
    stalled_chat_ids: set[str],
    all_open_item_numbers: set[int],
    enabled_recurring_auto_bases: set[str] | None = None,
    self_session_id: str = "",
) -> dict[str, Any]:
    """Classify all non-closed chats of a bot into protected / kept / close candidates."""
    open_chats = [c for c in chats if isinstance(c, dict) and not c.get("closed")]
    chats_by_id = {str(c.get("id") or ""): c for c in open_chats if c.get("id")}
    item_index = build_open_item_index(bot, items, all_open_item_numbers, chats_by_id)

    # First pass: group periodic runs across ALL open chats of this bot
    periodic_groups: dict[str, list[tuple[int, int, str]]] = {}
    for c in open_chats:
        cid = str(c.get("id") or "")
        grp, run_num = periodic_group_key(str(c.get("title") or ""))
        if grp and cid:
            act = int(c.get("lastActivityAt") or 0) if isinstance(c.get("lastActivityAt"), (int, float)) else 0
            periodic_groups.setdefault(grp, []).append((act, run_num, cid))

    active_latest_periodic_ids: set[str] = set()
    inactive_or_oneshot_run_ids: set[str] = set()
    old_periodic_ids: set[str] = set()
    for grp, entries in periodic_groups.items():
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
        for _, _, old_cid in entries[1:]:
            old_periodic_ids.add(old_cid)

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
        # Redline 4: Stalled alert or open Item
        if cid in stalled_chat_ids:
            reasons.append("stalled_alert")
        item_reason = match_open_item_reason(bot, c, item_index, age_ms=age_ms)
        if item_reason:
            reasons.append(item_reason)
        # Redline 5: Owner participated
        if is_owner_participated_chat(bot, c, person_session_ids, automation_session_ids):
            reasons.append("owner_participated")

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
        if cid in old_periodic_ids:
            close_rule = "rule1_old_periodic_run"
        elif cid in inactive_or_oneshot_run_ids:
            if age_ms >= ONE_SHOT_RUN_IDLE_MS:
                close_rule = "rule1_inactive_or_oneshot_run_30m"
        elif cid not in active_latest_periodic_ids:
            if is_sync_or_tmp and age_ms >= BOT_COLLAB_IDLE_MS:
                close_rule = "rule2_bot_sync_or_tmp_15m"
            elif is_fast_notify:
                if age_ms >= FAST_NOTIFY_IDLE_MS:
                    close_rule = "rule2_bot_notify_or_cron_30m"
            elif bot in INTERNAL_COLLAB_BOTS and age_ms >= BOT_COLLAB_IDLE_MS:
                close_rule = "rule2_bot_internal_collab_15m"

        if close_rule is None and age_ms > GENERAL_IDLE_MS:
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


def format_stalled_alert_body(report: dict[str, Any], source_tag: str, now_str: str) -> str:
    findings = report.get("findings") or []
    lines = [
        f"来源：`{source_tag}`",
        f"扫描时间：{now_str}（Asia/Shanghai）",
        f"扫描 Waiting Item 数：{report.get('scannedWaitingItems', 0)}，命中异常数：{len(findings)}",
        "",
        f"以下为 0-Token 空转死锁 / 守护异常扫描命中的结构化明细，请{PLANNER_BOT}介入核查并解锁（本脚本严格只读，未改代码、未删任务，且已自动保护所有命中会话不予清理）：",
        "",
    ]
    for idx, f in enumerate(findings, 1):
        timers = f.get("activeTimers") or []
        timer_str = ", ".join(
            f"{t.get('id', '')[:8]}({t.get('name', '')})" if isinstance(t, dict) else str(t)
            for t in timers
        ) or "(none)"
        evidence_parts = []
        if f.get("reason"):
            evidence_parts.append(str(f["reason"]))
        if f.get("recentAutoLinks") is not None:
            evidence_parts.append(f"recentAutoLinks={f['recentAutoLinks']}")
        if f.get("recentStagnantComments") is not None:
            evidence_parts.append(f"recentStagnantComments={f['recentStagnantComments']}")
        if f.get("daemon"):
            evidence_parts.append(f"daemon={f['daemon']}")
        if f.get("channel"):
            evidence_parts.append(f"channel={f['channel']}")
        if f.get("pids"):
            evidence_parts.append(f"pids={f['pids']}")

        lines.extend(
            [
                f"### 命中 {idx}",
                f"- bot: `{f.get('bot')}`",
                f"- item: `{f.get('item')}`",
                f"- title: {f.get('title')}",
                f"- chatId: `{f.get('chatId') or ''}`",
                f"- rule: `{f.get('rule')}`",
                f"- activeTimers: {timer_str}",
                f"- waitText: {f.get('waitText') or '(none)'}",
                f"- 证据摘要: {'; '.join(evidence_parts) or '(none)'}",
                "",
            ]
        )
    return "\n".join(lines).strip() + "\n"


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
                "refusedByReason": refused_by_reason,
                "refusedChats": refused_chats,
                "ids": batch,
                "ok": ok,
                "error": "" if ok else (err or out).strip()[:300],
                "response": parsed,
            }
        )
    return results


def filter_new_stalled_findings(
    findings: list[dict[str, Any]],
    dedupe_file: str | None,
    now_s: float,
    record: bool,
) -> list[dict[str, Any]]:
    if not dedupe_file or not findings:
        return findings
    seen: dict[str, float] = {}
    try:
        if os.path.exists(dedupe_file):
            with open(dedupe_file, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict):
                seen = {k: float(v) for k, v in raw.items() if now_s - float(v) < STALLED_DEDUPE_WINDOW_S}
    except Exception:
        seen = {}
    fresh: list[dict[str, Any]] = []
    for f in findings:
        fp = f"{f.get('bot')}|{f.get('item')}|{f.get('rule')}|{str(f.get('waitText') or '')[:80]}"
        if fp not in seen:
            fresh.append(f)
            if record:
                seen[fp] = now_s
    if record and fresh:
        try:
            with open(dedupe_file, "w", encoding="utf-8") as fh:
                json.dump(seen, fh, ensure_ascii=False)
        except Exception:
            pass
    return fresh


def execute_cleanup(
    *,
    bots: list[str],
    live: bool,
    now_ms: int | None = None,
    env: dict[str, str] | None = None,
    dedupe_file: str | None = None,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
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
        "stalledFindings": 0,
        "stalledAlertSent": False,
        "stalledAlertDeduped": False,
        "stalledAlertPreview": None,
        "errors": [],
        "bots": {},
        "totalCandidates": 0,
        "totalClosedBatches": 0,
    }

    # 1. Run detect_stalled_loops.py (fail-safe: abort cleanup if scan fails)
    stalled_chat_ids: set[str] = set()
    stalled_report: dict[str, Any] | None = None
    rc, out, err = cmd_runner([sys.executable, STALL_SCRIPT], timeout=90, env=run_env)
    try:
        stalled_report = parse_stalled_output(rc, out, err)
        findings = stalled_report.get("findings") or []
        summary["stalledFindings"] = len(findings)
        for f in findings:
            if isinstance(f, dict) and f.get("chatId"):
                stalled_chat_ids.add(str(f["chatId"]).strip())
    except Exception as exc:
        summary["ok"] = False
        summary["errors"].append(f"stalled_scan: {exc}")
        return summary

    # 1b. Alert planner if findingCount >= 1 (with optional 20m identical-finding dedupe)
    if summary["stalledFindings"] >= 1 and stalled_report is not None:
        fresh_findings = filter_new_stalled_findings(
            list(stalled_report.get("findings") or []),
            dedupe_file,
            now_ts_ms / 1000.0,
            record=False,
        )
        if not fresh_findings:
            summary["stalledAlertDeduped"] = True
        else:
            report_to_send = dict(stalled_report)
            report_to_send["findings"] = fresh_findings
            alert_body = format_stalled_alert_body(report_to_send, SOURCE_TAG, now_str)
            summary["stalledAlertPreview"] = alert_body
            if live:
                sent, detail = send_handoff(
                    orca_bin,
                    PLANNER_ADDR,
                    "空转死锁告警（6h长期巡检）",
                    alert_body,
                    new_chat=True,
                    env=send_env,
                    cmd_runner=cmd_runner,
                )
                summary["stalledAlertSent"] = sent
                if sent:
                    filter_new_stalled_findings(
                        fresh_findings, dedupe_file, now_ts_ms / 1000.0, record=True
                    )
                else:
                    summary["ok"] = False
                    summary["errors"].append(f"stalled_alert_send: {detail}")

    # 2. Fetch worktree ps --since 24h --json (fail-safe: abort cleanup if failed)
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
    rc, out, err = cmd_runner([orca_bin, "automations", "list", "--json"], timeout=30, env=run_env)
    try:
        auto_res = parse_orca_json_output(rc, out, err, "orca automations list")
        targeted_auto_chat_ids = extract_targeted_automation_chats(auto_res)
        enabled_recurring_auto_bases = extract_enabled_recurring_automation_bases(auto_res)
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

    # 4. Classify and optionally close in batches of <=100
    for b in bots:
        if b in failed_bots:
            continue
        plan = classify_bot_chats(
            b,
            bot_chats_map[b],
            bot_items_map[b],
            now_ms=now_ts_ms,
            working_session_ids=working_ids,
            person_session_ids=person_ids,
            automation_session_ids=automation_ids,
            targeted_auto_chat_ids=targeted_auto_chat_ids,
            stalled_chat_ids=stalled_chat_ids,
            all_open_item_numbers=all_open_item_numbers,
            enabled_recurring_auto_bases=enabled_recurring_auto_bases,
            self_session_id=self_sid,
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

    return summary


def format_log_entry(summary: dict[str, Any], verbose: bool = False) -> str:
    parts = [
        f"[{summary['timestamp']}] [cron_cleanup_chats] mode={summary['mode']} ok={summary['ok']} "
        f"stalled={summary['stalledFindings']} alert_sent={summary['stalledAlertSent']} "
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
                shown = ", ".join(ids_list[:8]) + (f", +{len(ids_list) - 8}" if len(ids_list) > 8 else "")
                id_note = f" (ids: {shown})" if shown else ""
                parts.append(f"      REFUSED_SUMMARY: [x{cnt}] {reason}{id_note}")
        if verbose:
            for p in prot:
                parts.append(
                    f"      KEEP(PROT:{p['reason']}) {p['id'][:8]} ({p.get('ageHours', '?')}h) {p['title']}"
                )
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="Read-only preview (default)")
    mode_group.add_argument("--live", action="store_true", help="Execute closes and alerts")
    parser.add_argument("--bots", nargs="+", default=DEFAULT_BOTS)
    parser.add_argument("--log-file", default=DEFAULT_LOG_FILE)
    parser.add_argument("--lock-file", default=DEFAULT_LOCK_FILE)
    parser.add_argument("--verbose", action="store_true", help="Include protected chat breakdown")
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
        return 0

    try:
        summary = execute_cleanup(
            bots=args.bots, live=live, env=env, dedupe_file=DEFAULT_STALLED_DEDUPE_FILE
        )
        log_text = format_log_entry(summary, verbose=args.verbose or (not live))
        if args.json:
            sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stdout.write(log_text)
        if live:
            write_log_if_needed(log_text, args.log_file)
        return 0 if summary["ok"] else 1
    finally:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fp.close()


if __name__ == "__main__":
    sys.exit(main())
