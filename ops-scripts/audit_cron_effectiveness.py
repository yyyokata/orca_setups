#!/usr/bin/env python3
"""Zero-token hourly effectiveness audit + stable-graduation observer.

Turns cron quality evaluation from "run success (ok=True)" into real
effectiveness: recall / miss rate / escaped samples / mis-kill checks.

Managed scripts and their probes:
  - cron_cleanup_chats       : live stale sub-chat false negatives + recall + mis-kill check
  - ci_watch                 : stale watches, log errors, escaped CI polling automations
  - cron_canary_gate         : schedule freshness, ok/errors, live stalled/spend unreported anomalies
  - cron_health_patrol       : 24h ok rate, wake vs silent-skip, errors, missed schedule slots
  - cron_patrol_gate         : per-kind 24h ok rate, dispatch vs skip, errors, missed slots
  - claude_hooks             : per-tool Read/Bash oversized (>threshold) real recall + Top 5 escapes
  - cron_daily_stage1        : latest daily facts, receipt completeness, collection failures
  - cron_sync_setups         : drift check (untracked/missing) + rollback/push failure scan

State machine (per script, state file default ~/.orca/state/cron-effectiveness-state.json):
  - observing: hourly full probe; consecutive_pass_hours and observed_live_runs grow on PASS.
  - graduated: hourly probe skipped (only sha256 verified, zero overhead); daily review keeps
    sampling it. Any source sha256 change re-enters observing with counters reset.
  - Graduation defaults: hourly scripts >=24 consecutive PASS hours AND >=2 observed live
    runs; daily scripts >=3 observed live runs. Manual --observe / --graduate overrides.

Alerting (live only):
  - All observing scripts PASS and no new graduation -> write ledger log only, silent exit.
  - Any observing WARN/FAIL or new graduation -> handoff to the utility bot with a 2h
    per-alert-signature cooldown. Dry-run is side-effect free.

Default mode is --dry-run (read-only); --live enables state/log writes and handoffs.
All machine-specific paths and bot names come from ~/.orca/local-profile.json
(override ORCA_LOCAL_PROFILE); the public copy stays byte-identical and generic.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

CST = dt.timezone(dt.timedelta(hours=8))
SOURCE_TAG = "cron-effectiveness-audit"
ORCA_FROM_HANDLE = "cron-effectiveness-audit"
STATE_VERSION = 1
DEFAULT_ALERT_COOLDOWN_HOURS = 2.0
DEFAULT_CLEANUP_IDLE_HOURS = 6.0
DEFAULT_HOOK_WINDOW_HOURS = 1.0
DEFAULT_HOOK_THRESHOLD_BYTES = 16384
DEFAULT_HOOK_WARN_PCT = 5.0
DEFAULT_HOOK_FAIL_PCT = 20.0
DEFAULT_CI_STALE_HOURS = 2.0
DEFAULT_CI_LOG_STALE_MINUTES = 30.0
DEFAULT_CANARY_WINDOWS = [10, 14, 18, 22]
DEFAULT_CANARY_GRACE_MINUTES = 30.0
DEFAULT_CANARY_MAX_USD = 15.0
DEFAULT_CANARY_LIVE_COMPARE_MAX_AGE_MINUTES = 60.0
STAGNANT_ROUNDING_TOLERANCE_H = 0.05
STALLED_THRESHOLD_RULE_DEFAULTS_H = {
    "stagnant_untagged_waiting": 2.0,
    "stagnant_planned": 2.0,
    "zombie_in_progress": 2.0,
}
STALE_UPSTREAM_DEFAULT_THRESHOLD_H = 4.0
EXTERNAL_APPROVAL_SLA_DEFAULT_THRESHOLD_H = 0.0
# Workday window in Asia/Shanghai: Mon-Fri [10:00, 22:00).
WORKDAY_START_HOUR = 10
WORKDAY_END_HOUR = 22
DEFAULT_HISTORY_LIMIT = 48
DEFAULT_MAX_ALERT_SAMPLES = 12
REFUSED_ZOMBIE_MS = 24 * 60 * 60 * 1000
CLEANUP_ACTIVE_WINDOW_HOURS = 5.0 / 60.0
CLEANUP_FAST_COLLAB_HOURS = 0.25
CLEANUP_FAST_NOTIFY_HOURS = 0.5
CLEANUP_ROUND_ANCHOR_MAX_AGE_SEC = 5400.0

CLOSED_ITEM_STATUSES = {"done", "cancelled", "canceled", "closed"}
WORKING_STATES = {"working", "running", "busy", "active"}
RUN_SUFFIX_RE = re.compile(r"^(?P<base>.+?)\s+run\s+(?P<num>\d+)\s*$", re.IGNORECASE)
HOURLY_BROADCAST_RE = re.compile(r"^\d{2}:00\s+\S+")
ONE_SHOT_OR_SHELL_RUN_RE = re.compile(
    r"(?:SLA|\bDEV\b|复检|复查|回查|回读|检查点|触发壳|单次|一次性|播报|\b(?:Item|MR|PR|Issue)\s*[:#!]?\s*\d+\b)",
    re.IGNORECASE,
)
TIER_TAG_RE = re.compile(r"\[(?:tier|review):[^\]]+\]", re.IGNORECASE)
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
OWNER_PROSE_HINTS = ("我", "你", "一下", "么", "吗", "？", "?", "吧", "说来", "好奇", "刚才", "咱们")
LONG_SESSION_REMINDER_PREFIX = "[长会话轻提醒]"
CLOSE_LINE_RE = re.compile(r"^\s+CLOSE\s+\[([^\]]+)\]\s+(\S+)\s+\(([^)]*)\)\s*(.*)$")
REFUSED_SUMMARY_RE = re.compile(r"^\s*REFUSED_SUMMARY:\s*\[x(\d+)\]\s*(.*)$")
PARENT_SESSION_RE = re.compile(r"structured-agent-session-([0-9a-f-]{36})", re.IGNORECASE)
TS_LINE_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s*(.*)$")
FIELD_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)=([^\s]+)")
TRANSCRIPT_TS_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')
DAILY_FACTS_RE = re.compile(r"^daily-facts-(\d{4}-\d{2}-\d{2})\.md$")
USD_RE = re.compile(r"\$\s*([0-9]+(?:\.[0-9]+)?)")
SYNC_LOG_TAG_PREFIXES = ("[cron-sync-setups]", "[cron_sync_setups]")
SYNC_DRY_RUN_RE = re.compile(r"(?:\[dry-run\]|mode=dry-run)", re.IGNORECASE)
SYNC_LOCK_SKIP_RE = re.compile(r"another instance holds", re.IGNORECASE)
SYNC_RUN_RE = re.compile(
    r"(?:pushed \S+ to origin/main|no changes detected|manual-review handoff sent|"
    r"FAILED at |ok=False reason=|sync produced no actual git diff|"
    r"push verification failed|failed to send manual-review handoff|"
    r"cannot (?:open|acquire) lock)",
    re.IGNORECASE,
)
SYNC_FAILURE_RE = re.compile(
    r"(?:rollback|回滚|推送失败|校验失败|FAILED at|push[^\n]*(?:fail|mismatch|失败)|"
    r"ERROR:|ok=False|drift_check_failed|failed to send|cannot (?:open|acquire) lock)",
    re.IGNORECASE,
)
CI_POLL_CMD_RE = re.compile(r"ci_watch(?:\.py)?\s+poll\b|ci[-_]watch[^\n]*--once\b", re.IGNORECASE)
CI_POLL_NAME_RE = re.compile(r"ci[-_]?watch|CI\s*观察|CI\s*轮询", re.IGNORECASE)
CI_POLL_NEGATION_RE = re.compile(r"(?:不是|非)\s*CI\s*轮询", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _str(value: Any, default: str = "") -> str:
    return str(value) if value not in (None, "") else default


def _parse_bool(value: Any) -> bool:
    return str(value).strip().lower() in ("true", "1", "yes", "y")


def _parse_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _now_iso(ts: float | None = None) -> str:
    val = ts if ts is not None else time.time()
    return dt.datetime.fromtimestamp(val, tz=CST).strftime("%Y-%m-%d %H:%M:%S")


def _parse_cst_ts(text: str) -> float | None:
    try:
        return dt.datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST).timestamp()
    except (TypeError, ValueError):
        return None


def parse_iso_ts(value: Any) -> float | None:
    if not value:
        return None
    text = str(value).strip()
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = dt.datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=CST)
        return parsed.timestamp()
    except ValueError:
        return _parse_cst_ts(text[:19])


def parse_fields(text: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in FIELD_RE.finditer(text or "")}


_SHARED_CI_WATCH_CACHE: dict[str, Any] = {}


def _load_shared_ci_watch_module() -> Any:
    cached = sys.modules.get("ci_watch")
    if cached is not None and callable(getattr(cached, "parse_mergeability_blocking", None)):
        return cached
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("ORCA_SHARED_RULES_CI_WATCH", ""),
        os.path.join(here, "ci_watch.py"),
        os.path.normpath(os.path.join(here, "..", "..", "shared-rules", "ci_watch.py")),
        os.path.expanduser("~/.orca/bots/shared-rules/ci_watch.py"),
    ]
    for path in candidates:
        if not path or not os.path.isfile(path):
            continue
        if path in _SHARED_CI_WATCH_CACHE:
            return _SHARED_CI_WATCH_CACHE[path]
        try:
            spec = importlib.util.spec_from_file_location("_audit_shared_ci_watch", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if callable(getattr(mod, "parse_mergeability_blocking", None)):
                _SHARED_CI_WATCH_CACHE[path] = mod
                return mod
        except Exception:
            continue
    raise RuntimeError("shared CI mergeability parser unavailable")


def _status_version_sig(status_data: dict[str, Any]) -> str:
    if not isinstance(status_data, dict):
        return ""
    try:
        analysis = _load_shared_ci_watch_module().analyze_status(status_data)
        return str(analysis.get("fingerprint") or "").strip()
    except Exception:
        return ""


def parse_log_entries(path: str) -> list[dict[str, Any]]:
    """Parse `[YYYY-MM-DD HH:MM:SS] ...` log entries (continuation lines attached)."""
    if not path or not os.path.isfile(path):
        return []
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.rstrip("\n")
                m = TS_LINE_RE.match(line)
                if m:
                    ts = _parse_cst_ts(m.group(1))
                    if ts is None:
                        continue
                    current = {"ts": ts, "ts_str": m.group(1), "head": m.group(2), "lines": [line]}
                    entries.append(current)
                elif current is not None:
                    current["lines"].append(line)
    except OSError:
        return []
    return entries


def run_cmd_default(
    cmd: list[str], timeout: int = 60, env: dict[str, str] | None = None
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [str(c) for c in cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:  # noqa: BLE001 - structured failure
        return -1, "", str(exc)


class ProbeError(RuntimeError):
    pass


def run_orca_json(
    runner: Callable[..., tuple[int, str, str]],
    env: dict[str, str] | None,
    orca_bin: str,
    args: list[str],
    label: str,
    timeout: int = 45,
) -> dict[str, Any]:
    rc, out, err = runner([orca_bin, *args], timeout=timeout, env=env)
    if rc != 0:
        raise ProbeError(f"{label} rc={rc}: {(err or out).strip()[:240]}")
    if not out or not out.strip():
        raise ProbeError(f"{label} returned empty stdout")
    try:
        data = json.loads(out)
    except Exception as exc:  # noqa: BLE001
        raise ProbeError(f"{label} returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("ok") is not True:
        raise ProbeError(f"{label} returned non-ok payload")
    result = data.get("result")
    if not isinstance(result, dict):
        raise ProbeError(f"{label} missing result object")
    return result


# ---------------------------------------------------------------------------
# Profile / runtime configuration
# ---------------------------------------------------------------------------


def profile_path() -> Path:
    raw = os.environ.get("ORCA_LOCAL_PROFILE")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".orca" / "local-profile.json"


def load_profile() -> dict[str, Any]:
    path = profile_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _resolve_bot_dir(profile: dict[str, Any], role: str, orca_root: str) -> str:
    bots = _dict(profile.get("bots"))
    target = str(bots.get(role) or role)
    for section in ("stage1", "collect"):
        for row in _list(_dict(profile.get(section)).get("bot_dirs")):
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                if str(row[0]) in (target, role):
                    return os.path.expanduser(str(row[1]))
    return os.path.join(orca_root, "bots", role)


def _expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(str(path)))


def resolve_runtime(
    profile: dict[str, Any], args: argparse.Namespace | None = None
) -> dict[str, Any]:
    audit_cfg = _dict(profile.get("effectiveness_audit"))
    home = _str(profile.get("home"), os.path.expanduser("~"))
    orca_root = _expand(_str(os.environ.get("ORCA_ROOT"), _str(profile.get("orca_root"), os.path.join(home, ".orca"))))
    utility_bot_dir = _expand(
        _str(
            os.environ.get("ORCA_UTILITY_BOT_DIR"),
            _str(profile.get("utility_bot_dir"), os.path.join(orca_root, "bots", "utility")),
        )
    )
    planner_bot_dir = _resolve_bot_dir(profile, "planner", orca_root)
    bots_map = _dict(profile.get("bots"))
    utility_bot = _str(bots_map.get("utility"), "utility")
    archive_dir = _expand(
        _str(
            audit_cfg.get("archive_dir"),
            _str(
                _dict(profile.get("stage1")).get("archive_dir"),
                _str(_dict(profile.get("collect")).get("archive_dir"), os.path.join(utility_bot_dir, "memory", "archive")),
            ),
        )
    )
    claude_projects_dir = _expand(
        _str(
            audit_cfg.get("claude_projects_dir"),
            _str(_dict(profile.get("collect")).get("claude_projects_dir"), os.path.join(home, ".claude", "projects")),
        )
    )
    hooks_dir = _expand(_str(audit_cfg.get("hooks_dir"), os.path.join(home, ".claude", "hooks")))
    shared_rules_dir = _expand(
        _str(
            audit_cfg.get("shared_rules_dir"),
            _str(_dict(profile.get("collect")).get("shared_rules_dir"), os.path.join(orca_root, "bots", "shared-rules")),
        )
    )
    cleanup_cfg = _dict(profile.get("cleanup"))
    canary_cfg = _dict(profile.get("canary"))
    stage1_cfg = _dict(profile.get("stage1"))
    ci_cfg = _dict(profile.get("ci_watch"))
    sync_cfg = _dict(profile.get("sync_setups"))
    calibrate_cfg = _dict(profile.get("calibrate"))

    state_raw = (
        getattr(args, "state_file", None)
        or os.environ.get("ORCA_EFFECTIVENESS_STATE")
        or audit_cfg.get("state_file")
        or os.path.join(orca_root, "state", "cron-effectiveness-state.json")
    )
    log_raw = (
        getattr(args, "log_file", None)
        or os.environ.get("ORCA_EFFECTIVENESS_LOG")
        or audit_cfg.get("log_file")
        or os.path.join(archive_dir, "cron-effectiveness.log")
    )
    lock_raw = (
        getattr(args, "lock_file", None)
        or os.environ.get("ORCA_EFFECTIVENESS_LOCK")
        or audit_cfg.get("lock_file")
        or "/tmp/orca-cron-effectiveness-audit.lock"
    )
    state_file = _expand(_str(state_raw))
    log_file = _expand(_str(log_raw))
    lock_file = _expand(_str(lock_raw))

    orca_bin = _str(audit_cfg.get("orca_bin"), "")
    if not orca_bin:
        candidate = os.path.join(orca_root, "cli", "bin", "orca")
        orca_bin = candidate if os.path.exists(candidate) else (shutil.which("orca") or "orca")

    cleanup_bots = [str(x) for x in (_list(cleanup_cfg.get("default_bots")) or list(bots_map.values()) or ["utility", "planner", "lead"]) if x]
    patrol_logs = _dict(audit_cfg.get("patrol_logs"))
    script_overrides = _dict(audit_cfg.get("scripts"))
    graduation_cfg = _dict(audit_cfg.get("graduation_policies"))
    stage1_archive = _expand(_str(stage1_cfg.get("archive_dir"), archive_dir))
    sync_repo = _expand(_str(sync_cfg.get("repo"), "")) if sync_cfg.get("repo") else ""

    def _policy_for(kind: str) -> dict[str, Any]:
        if kind == "daily":
            policy = {"min_pass_hours": 0, "min_live_runs": 3}
        else:
            policy = {"min_pass_hours": 24, "min_live_runs": 2}
        policy.update(_dict(graduation_cfg.get(kind)))
        return policy

    def _apply_override(base: dict[str, Any]) -> dict[str, Any] | None:
        key = base["key"]
        ov = _dict(script_overrides.get(key))
        if ov.get("enabled") is False:
            return None
        paths = list(base["paths"])
        if ov.get("paths"):
            paths = [_expand(p) for p in _list(ov.get("paths")) if p]
        elif ov.get("path"):
            paths = [_expand(ov["path"])]
        dep_paths: list[str] = []
        if base["probe"] == "ci_watch":
            pdir = _expand(
                _str(ci_cfg.get("provider_plugins_dir"), os.path.join(orca_root, "local-providers"))
            )
            if os.path.isdir(pdir):
                try:
                    for fn in sorted(os.listdir(pdir)):
                        if fn.startswith("ci_watch_") and fn.endswith(".py"):
                            dep_paths.append(os.path.join(pdir, fn))
                except OSError:
                    pass
            for p in _list(ci_cfg.get("watch_deps")):
                if p:
                    dep_paths.append(_expand(str(p)))
        elif base["probe"] in ("patrol_health", "patrol_gate") and paths:
            dep_dir = os.path.dirname(paths[0])
            dep_names = (
                ["patrol_common.py"]
                if base["probe"] == "patrol_health"
                else ["patrol_common.py", "trigger_stage2.py"]
            )
            for fn in dep_names:
                dep_paths.append(os.path.join(dep_dir, fn))
        elif base["probe"] == "daily_stage1":
            dep_paths.append(
                _expand(
                    _str(
                        stage1_cfg.get("collect_script"),
                        os.path.join(utility_bot_dir, "scripts", "collect_daily_facts.py"),
                    )
                )
            )
        elif base["probe"] == "canary":
            dep_paths.append(
                _expand(
                    _str(
                        canary_cfg.get("calibrate_script"),
                        os.path.join(utility_bot_dir, "scripts", "calibrate_canary.py"),
                    )
                )
            )
            stall_raw = _str(
                canary_cfg.get("stall_script"),
                _str(audit_cfg.get("stall_script"), ""),
            )
            if stall_raw:
                dep_paths.append(_expand(stall_raw))
        for dep in dep_paths:
            if dep and os.path.isfile(dep) and dep not in paths:
                paths.append(dep)
        name = _str(ov.get("name"), base["name"])
        if not ov.get("name") and ov.get("path") and base["probe"] == "patrol_gate":
            name = Path(paths[0]).stem
        log_file_spec = ov.get("log_file") or base.get("log_file")
        if not ov.get("log_file") and base["probe"] in ("patrol_health", "patrol_gate"):
            log_file_spec = patrol_logs.get(name) or patrol_logs.get(key) or log_file_spec
        state_file_spec = ov.get("state_file") or base.get("state_file")
        policy = _policy_for(base["kind"])
        policy.update(_dict(ov.get("policy")))
        schedule = ov.get("schedule") if ov.get("schedule") is not None else base.get("schedule")
        spec = dict(base)
        spec.update(
            {
                "name": name,
                "paths": paths,
                "log_file": _expand(log_file_spec) if log_file_spec else "",
                "state_file": _expand(state_file_spec) if state_file_spec else "",
                "policy": policy,
                "schedule": schedule,
            }
        )
        return spec

    base_specs = [
        {
            "key": "cron_cleanup_chats",
            "name": "cron_cleanup_chats",
            "probe": "cleanup",
            "kind": "hourly",
            "paths": [os.path.join(utility_bot_dir, "scripts", "cron_cleanup_chats.py")],
            "log_file": _str(cleanup_cfg.get("log_file"), os.path.join(archive_dir, "cron-cleanup.log")),
            "state_file": "",
        },
        {
            "key": "ci_watch",
            "name": "ci_watch",
            "probe": "ci_watch",
            "kind": "hourly",
            "paths": [os.path.join(shared_rules_dir, "ci_watch.py")],
            "log_file": _str(ci_cfg.get("log_file"), os.path.join(orca_root, "state", "ci-watch.log")),
            "state_file": _str(ci_cfg.get("state_file"), os.path.join(orca_root, "state", "ci-watch.json")),
        },
        {
            "key": "cron_canary_gate",
            "name": "cron_canary_gate",
            "probe": "canary",
            "kind": "hourly",
            "paths": [os.path.join(utility_bot_dir, "scripts", "cron_canary_gate.py")],
            "log_file": _str(canary_cfg.get("log_file"), os.path.join(archive_dir, "cron-canary.log")),
            "state_file": "",
        },
        {
            "key": "cron_health_patrol",
            "name": "cron_health_patrol",
            "probe": "patrol_health",
            "kind": "hourly",
            "paths": [os.path.join(planner_bot_dir, "patrol", "scripts", "cron_health_patrol.py")],
            "log_file": os.path.join(planner_bot_dir, "patrol", "cron-health.log"),
            "state_file": "",
        },
        {
            "key": "cron_patrol_gate",
            "name": "cron_patrol_gate",
            "probe": "patrol_gate",
            "kind": "hourly",
            "paths": [os.path.join(planner_bot_dir, "patrol", "scripts", "cron_patrol_gate.py")],
            "log_file": os.path.join(planner_bot_dir, "patrol", "cron-patrol.log"),
            "state_file": "",
        },
        {
            "key": "claude_hooks",
            "name": "claude_hooks",
            "probe": "hooks",
            "kind": "hourly",
            "paths": [
                os.path.join(hooks_dir, "pre_read_guard.py"),
                os.path.join(hooks_dir, "pre_bash_guard.py"),
            ],
            "log_file": "",
            "state_file": "",
        },
        {
            "key": "cron_daily_stage1",
            "name": "cron_daily_stage1",
            "probe": "daily_stage1",
            "kind": "daily",
            "paths": [os.path.join(utility_bot_dir, "scripts", "cron_daily_stage1.py")],
            "log_file": _str(stage1_cfg.get("log_file"), os.path.join(archive_dir, "cron-stage1.log")),
            "state_file": "",
        },
        {
            "key": "cron_sync_setups",
            "name": "cron_sync_setups",
            "probe": "sync_setups",
            "kind": "daily",
            "paths": [os.path.join(utility_bot_dir, "scripts", "cron_sync_setups.py")],
            "log_file": _str(audit_cfg.get("sync_log_file"), os.path.join(archive_dir, "cron-sync-setups.log")),
            "state_file": "",
        },
    ]
    specs: list[dict[str, Any]] = []
    for base in base_specs:
        spec = _apply_override(base)
        if spec is not None:
            if spec["probe"] == "daily_stage1":
                spec["archive_dir"] = stage1_archive
            specs.append(spec)

    stage1_target_roles = _list(stage1_cfg.get("target_roles"))
    if stage1_target_roles:
        stage1_receipt_bots = [
            str(bots_map.get(str(role)) or role) for role in stage1_target_roles if str(role)
        ]
    else:
        stage1_receipt_bots = [
            str(bots_map.get(role) or role) for role in ("planner", "lead")
        ]
    stage1_schedule = _dict(audit_cfg.get("stage1_schedule"))
    sync_script = os.path.join(sync_repo, "scripts", "sync-from-local.py") if sync_repo else ""
    sync_config = _str(sync_cfg.get("config"), "sync.config.local.json")
    if sync_repo and sync_config and not os.path.isabs(sync_config):
        sync_config = os.path.join(sync_repo, sync_config)

    settings: dict[str, Any] = {
        "home": home,
        "orca_root": orca_root,
        "utility_bot_dir": utility_bot_dir,
        "planner_bot_dir": planner_bot_dir,
        "archive_dir": archive_dir,
        "claude_projects_dir": claude_projects_dir,
        "hooks_dir": hooks_dir,
        "shared_rules_dir": shared_rules_dir,
        "utility_bot": utility_bot,
        "alert_target": f"bot:{utility_bot}",
        "orca_bin": orca_bin,
        "cleanup_bots": cleanup_bots,
        "cleanup_cfg": cleanup_cfg,
        "cleanup_state_file": _expand(
            _str(
                os.environ.get("ORCA_CLEANUP_STATE"),
                _str(cleanup_cfg.get("state_file"), os.path.join(orca_root, "state", "cron-cleanup-state.json")),
            )
        ),
        "cleanup_idle_hours": _parse_float(
            getattr(args, "cleanup_idle_hours", None) if args is not None else None,
            _parse_float(audit_cfg.get("cleanup_idle_hours"), DEFAULT_CLEANUP_IDLE_HOURS),
        ),
        "hook_window_hours": _parse_float(
            getattr(args, "window_hours", None) if args is not None else None,
            _parse_float(audit_cfg.get("hook_window_hours"), DEFAULT_HOOK_WINDOW_HOURS),
        ),
        "hook_threshold_bytes": _parse_int(
            getattr(args, "hook_threshold_bytes", None) if args is not None else None,
            _parse_int(audit_cfg.get("hook_output_threshold_bytes"), DEFAULT_HOOK_THRESHOLD_BYTES),
        ),
        "hook_warn_pct": _parse_float(audit_cfg.get("hook_escape_rate_warn_pct"), DEFAULT_HOOK_WARN_PCT),
        "hook_fail_pct": _parse_float(audit_cfg.get("hook_escape_rate_fail_pct"), DEFAULT_HOOK_FAIL_PCT),
        "ci_watch_stale_hours": _parse_float(audit_cfg.get("ci_watch_stale_hours"), DEFAULT_CI_STALE_HOURS),
        "ci_watch_log_stale_minutes": _parse_float(
            audit_cfg.get("ci_watch_log_stale_minutes"), DEFAULT_CI_LOG_STALE_MINUTES
        ),
        "ci_watch_provider": _str(ci_cfg.get("default_provider"), "github"),
        "ci_watch_provider_plugins_dir": _expand(
            _str(ci_cfg.get("provider_plugins_dir"), os.path.join(orca_root, "local-providers"))
        ),
        "ci_watch_extra_env": {
            str(k): str(v) for k, v in _dict(ci_cfg.get("extra_env")).items()
        },
        "ci_watch_removed_sample_limit": max(
            0, _parse_int(audit_cfg.get("ci_watch_removed_sample_limit"), 3)
        ),
        "canary_windows": [int(x) for x in (_list(audit_cfg.get("canary_windows")) or DEFAULT_CANARY_WINDOWS)],
        "canary_grace_minutes": _parse_float(
            audit_cfg.get("canary_grace_minutes"), DEFAULT_CANARY_GRACE_MINUTES
        ),
        "canary_window_hours": _parse_float(audit_cfg.get("canary_window_hours"), 4.0),
        "canary_max_usd": _parse_float(
            audit_cfg.get("canary_max_usd"),
            _parse_float(canary_cfg.get("max_usd"), DEFAULT_CANARY_MAX_USD),
        ),
        "canary_live_compare_max_age_minutes": max(
            0.0,
            _parse_float(
                audit_cfg.get("canary_live_compare_max_age_minutes"),
                DEFAULT_CANARY_LIVE_COMPARE_MAX_AGE_MINUTES,
            ),
        ),
        "canary_magpie": _str(
            audit_cfg.get("magpie_cli"),
            _str(canary_cfg.get("magpie"), _str(calibrate_cfg.get("magpie"), "magpie")),
        ),
        "canary_stall_script": _expand(
            _str(
                canary_cfg.get("stall_script"),
                _str(audit_cfg.get("stall_script"), ""),
            )
        )
        if (canary_cfg.get("stall_script") or audit_cfg.get("stall_script"))
        else "",
        "canary_primary_pool_match": _str(canary_cfg.get("primary_pool_match"), "primary-pool"),
        "patrol_schedules": _dict(audit_cfg.get("patrol_schedules")),
        "stage1_receipt_bots": stage1_receipt_bots,
        "stage1_schedule_hour": _parse_int(stage1_schedule.get("hour"), 23),
        "stage1_schedule_minute": _parse_int(stage1_schedule.get("minute"), 20),
        "stage1_grace_minutes": _parse_float(stage1_schedule.get("grace_minutes"), 30.0),
        "sync_repo": sync_repo,
        "sync_config": sync_config,
        "sync_script": sync_script,
        "alert_cooldown_hours": _parse_float(
            audit_cfg.get("alert_cooldown_hours"), DEFAULT_ALERT_COOLDOWN_HOURS
        ),
        "max_alert_samples": _parse_int(audit_cfg.get("max_alert_samples"), DEFAULT_MAX_ALERT_SAMPLES),
        "state_file": state_file,
        "log_file": log_file,
        "lock_file": lock_file,
    }
    return {"settings": settings, "scripts": specs, "profile": profile}


def build_cron_env(runtime: dict[str, Any]) -> dict[str, str]:
    settings = runtime["settings"]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("ORCA_") and not k.startswith("CLAUDE_CODE_")
    }
    env.setdefault("HOME", settings["home"])
    env.setdefault("TZ", "Asia/Shanghai")
    env["PYTHONIOENCODING"] = "utf-8"
    safe_dirs = [
        os.path.join(settings["orca_root"], "cli", "bin"),
        os.path.join(settings["home"], ".local", "bin"),
        os.path.join(settings["home"], ".local", "lib", "node", "bin"),
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    merged: list[str] = []
    for d in safe_dirs + [p for p in env.get("PATH", "").split(":") if p]:
        if d not in merged:
            merged.append(d)
    env["PATH"] = ":".join(merged)
    for k, v in _dict(settings.get("ci_watch_extra_env")).items():
        env.setdefault(str(k), str(v))
    env["ORCA_CLI_COMMAND"] = settings["orca_bin"]
    return env


# ---------------------------------------------------------------------------
# Shared classification helpers (mirror the cleanup gate's public rules)
# ---------------------------------------------------------------------------


def _bot_prefix_re(settings: dict[str, Any]) -> re.Pattern[str]:
    cfg = settings["cleanup_cfg"]
    names = [str(x) for x in (_list(cfg.get("bot_prefix_names")) or ["utility", "planner", "lead", "worker", "your owner's agent"])]
    return re.compile(r"^(?:" + "|".join(re.escape(x) for x in names) + r")\s*:\s*", re.IGNORECASE)


def _notify_prefix_re(settings: dict[str, Any]) -> re.Pattern[str]:
    cfg = settings["cleanup_cfg"]
    names = [
        str(x)
        for x in (
            _list(cfg.get("notify_prefix_names"))
            or [settings["utility_bot"], "cron-health-patrol", "cron-canary-gate", "cron-cleanup-gate", "ci-watcher"]
        )
        if x
    ]
    return re.compile(
        r"^(?:(?:" + "|".join(re.escape(x) for x in names) + r")|cron-[a-z0-9_-]+)\s*:\s*",
        re.IGNORECASE,
    )


def _normalize_auto_base(name: str) -> str:
    return re.sub(r"\s+", " ", TIER_TAG_RE.sub("", name or "").strip())


def _periodic_group_key(title: str) -> tuple[str | None, int]:
    t = (title or "").strip()
    if HOURLY_BROADCAST_RE.match(t):
        return "__hourly_broadcast__", 0
    m = RUN_SUFFIX_RE.match(t)
    if m:
        return f"run:{_normalize_auto_base(m.group('base'))}", int(m.group("num"))
    return None, 0


def _normalize_text(text: str, settings: dict[str, Any]) -> str:
    s = _bot_prefix_re(settings).sub("", text or "")
    s = TIER_TAG_RE.sub("", s)
    return re.sub(r"\s+", "", s).lower()


def _extract_mr_numbers(text: str) -> set[str]:
    nums: set[str] = set()
    if not text:
        return nums
    for pat in (MR_BANG_RE, MR_WORD_RE, MR_URL_RE):
        for m in pat.finditer(text):
            nums.add(m.group(1))
    return nums


def _extract_item_numbers(text: str) -> set[int]:
    nums: set[int] = set()
    if not text:
        return nums
    for m in ITEM_REF_RE.finditer(text):
        try:
            nums.add(int(m.group(1)))
        except ValueError:
            continue
    return nums


def _is_open_item(item: dict[str, Any]) -> bool:
    return str(item.get("status") or "").strip().lower() not in CLOSED_ITEM_STATUSES


def _is_fast_notify_chat(title: str, settings: dict[str, Any]) -> bool:
    return bool(_notify_prefix_re(settings).match((title or "").strip()))


def _is_excluded_from_text_item_protection(title: str, settings: dict[str, Any]) -> bool:
    t = (title or "").strip()
    grp, _ = _periodic_group_key(t)
    if grp is not None:
        return True
    if _is_fast_notify_chat(t, settings):
        return True
    if t.lower().startswith("tmp-"):
        return True
    if any(kw in t for kw in BOT_SYNC_KEYWORDS):
        return True
    return False


def _is_owner_participated_chat(
    bot: str,
    chat: dict[str, Any],
    person_session_ids: set[str],
    automation_session_ids: set[str],
    settings: dict[str, Any],
) -> bool:
    cid = str(chat.get("id") or "")
    if cid in person_session_ids:
        return True
    cfg = settings["cleanup_cfg"]
    owner_bots = set(str(x) for x in (_list(cfg.get("owner_bots")) or ["utility", "planner"]))
    if bot not in owner_bots:
        return False
    title = str(chat.get("title") or "").strip()
    last_asked = str(chat.get("lastAsked") or "").strip()
    grp, _ = _periodic_group_key(title)
    if grp is not None:
        return False
    if _bot_prefix_re(settings).match(title) or _is_fast_notify_chat(title, settings):
        return False
    if title.lower().startswith("tmp-"):
        return False
    if any(kw in title for kw in BOT_SYNC_KEYWORDS):
        return False
    if cid in automation_session_ids:
        return False
    if (
        last_asked
        and not last_asked.startswith("──── From:")
        and not last_asked.startswith(LONG_SESSION_REMINDER_PREFIX)
    ):
        if not re.match(r"^(?:执行|每\s*\d+|初期|单次|跟进|检查|读取执行卡|\[tier:)", last_asked):
            return True
    if any(h in title for h in OWNER_PROSE_HINTS):
        return True
    return False


def _build_open_item_context(
    bot: str,
    items: list[dict[str, Any]],
    chats_by_id: dict[str, dict[str, Any]],
    settings: dict[str, Any],
) -> dict[str, Any]:
    direct_ids: set[str] = set()
    direct_chat_item_nums: dict[str, list[int]] = {}
    bot_open_numbers: set[int] = set()
    meta: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict) or not _is_open_item(it):
            continue
        num = it.get("number")
        if isinstance(num, int):
            bot_open_numbers.add(num)
        chat_obj = _dict(it.get("chat"))
        cid = str(chat_obj.get("id") or "").strip()
        is_home = str(chat_obj.get("kind") or "").lower() == "home"
        if cid:
            direct_ids.add(cid)
            if isinstance(num, int):
                direct_chat_item_nums.setdefault(cid, []).append(num)
        title = str(it.get("title") or "")
        norm_title = _normalize_text(title, settings)
        mrs = _extract_mr_numbers(title)
        for lk in _list(it.get("links")):
            if isinstance(lk, dict) and lk.get("kind") == "url":
                mrs |= _extract_mr_numbers(str(lk.get("ref") or ""))
        direct_chat = chats_by_id.get(cid)
        item_chat_act = int((direct_chat or {}).get("lastActivityAt") or 0) if isinstance((direct_chat or {}).get("lastActivityAt"), (int, float)) else 0
        meta.append(
            {
                "number": num,
                "chatId": cid,
                "isHome": is_home,
                "directChatOpen": direct_chat is not None,
                "chatLastActivityAt": item_chat_act,
                "title": title,
                "normTitle": norm_title,
                "mrs": mrs,
            }
        )
    return {
        "bot": bot,
        "directChatIds": direct_ids,
        "directChatToItemNums": direct_chat_item_nums,
        "botOpenNumbers": bot_open_numbers,
        "items": meta,
    }


def _fetch_item_show_snapshot(
    runner: Callable[..., tuple[int, str, str]],
    env: dict[str, str] | None,
    orca_bin: str,
    num: int,
    *,
    max_pages: int = 10,
) -> dict[str, Any]:
    if max_pages <= 0:
        return {"item": {}, "events": [], "complete": False}
    first = run_orca_json(
        runner, env, orca_bin, ["bot", "item", "show", str(num), "--json"], f"bot item show({num})"
    )
    item = _dict(first.get("item"))
    target_last_event_id = str(item.get("lastEventId") or "").strip()
    events: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_cursors: set[str] = set()

    def add_page(page_events: list[Any]) -> bool:
        for ev in page_events:
            if not isinstance(ev, dict):
                continue
            eid = str(ev.get("id") or "").strip()
            if eid:
                if eid in seen_ids:
                    continue
                seen_ids.add(eid)
            events.append(ev)
        return bool(target_last_event_id and target_last_event_id in seen_ids)

    page_events = _list(first.get("events"))
    complete = add_page(page_events)
    pages_fetched = 1
    while not complete and pages_fetched < max_pages:
        cursor = ""
        for ev in reversed(page_events):
            if isinstance(ev, dict):
                eid = str(ev.get("id") or "").strip()
                if eid:
                    cursor = eid
                    break
        if not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
        try:
            page = run_orca_json(
                runner,
                env,
                orca_bin,
                ["bot", "item", "show", str(num), "--after", cursor, "--json"],
                f"bot item show({num}) after {cursor}",
            )
        except Exception:  # noqa: BLE001
            break
        pages_fetched += 1
        page_events = _list(page.get("events"))
        if not page_events:
            complete = not target_last_event_id
            break
        complete = add_page(page_events)
    return {"item": item, "events": events, "complete": complete}


def _was_item_open_at(
    item_show_result: dict[str, Any], ts_ms: int, complete: bool = False
) -> bool | None:
    if not complete:
        return None
    events = _list(item_show_result.get("events"))
    valid: list[tuple[int, int, str, dict[str, Any]]] = []
    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "").strip().lower()
        at = ev.get("at")
        if (
            kind not in {"made", "status"}
            or not isinstance(at, int)
            or isinstance(at, bool)
            or at <= 0
        ):
            continue
        valid.append((at, idx, kind, ev))
    if not valid:
        created_at = _dict(item_show_result.get("item")).get("createdAt")
        if (
            isinstance(created_at, int)
            and not isinstance(created_at, bool)
            and created_at > 0
            and created_at > ts_ms
        ):
            return False
        return None
    valid.sort(key=lambda row: (row[0], row[1]))
    if valid[0][0] > ts_ms:
        return False
    final_state = ""
    for at, _, kind, ev in valid:
        if at > ts_ms:
            break
        data = _dict(ev.get("data"))
        if kind == "made":
            final_state = str(data.get("status") or "planned").strip().lower()
        else:
            final_state = str(data.get("to") or "").strip().lower()
    if final_state in {"done", "canceled", "cancelled"}:
        return False
    if final_state in {"planned", "working", "in_progress", "waiting", "needs_you"}:
        return True
    return None


def _match_open_item_reason(
    bot: str,
    chat: dict[str, Any],
    item_index: dict[str, Any],
    *,
    age_ms: int | None,
    settings: dict[str, Any],
) -> str | None:
    cid = str(chat.get("id") or "")
    if cid in item_index["directChatIds"]:
        return "open_item_direct_chat"
    title = str(chat.get("title") or "")
    if _is_excluded_from_text_item_protection(title, settings):
        return None
    last_asked = str(chat.get("lastAsked") or "")
    chat_act = int(chat.get("lastActivityAt") or 0) if isinstance(chat.get("lastActivityAt"), (int, float)) else 0
    norm_chat_title = _normalize_text(title, settings)
    is_stale = age_ms is not None and age_ms > 24 * 3600 * 1000
    chat_mrs = _extract_mr_numbers(title)
    ref_nums = _extract_item_numbers(title) | _extract_item_numbers(last_asked)
    for meta in item_index["items"]:
        it_num = meta["number"]
        it_norm = meta["normTitle"]
        missing_or_home = meta["isHome"] or (not meta["directChatOpen"])
        is_newer_rollover = (not is_stale) and (chat_act >= meta["chatLastActivityAt"])
        if len(it_norm) >= 10 and len(norm_chat_title) >= 10:
            if (missing_or_home or is_newer_rollover) and (
                it_norm in norm_chat_title or norm_chat_title in it_norm
            ):
                return f"open_item_title:#{it_num}"
        if is_stale:
            continue
        if isinstance(it_num, int) and it_num in ref_nums and missing_or_home:
            return f"open_item_ref:{it_num}"
        if missing_or_home or is_newer_rollover:
            if chat_mrs and (chat_mrs & meta["mrs"]):
                return f"open_item_mr:#{it_num}"
            prefix_len = min(10, len(it_norm))
            if prefix_len >= 6 and it_norm[:prefix_len] in norm_chat_title:
                if missing_or_home or not _bot_prefix_re(settings).match(title):
                    return f"open_item_rollover:#{it_num}"
    return None


def _extract_worktree_sessions(wt_result: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
    worktrees = wt_result.get("worktrees")
    if not isinstance(worktrees, list):
        raise ProbeError("worktree ps result missing worktrees list")
    working_ids: set[str] = set()
    person_ids: set[str] = set()
    automation_ids: set[str] = set()
    for wt in worktrees:
        if not isinstance(wt, dict):
            continue
        origin_chat_id = str(_dict(wt.get("botOwner")).get("originChatSessionId") or "").strip()
        wt_has_working_agent = False
        for ag in _list(wt.get("agents")):
            if not isinstance(ag, dict):
                continue
            sid = str(ag.get("orcaSessionId") or "").strip()
            state = str(ag.get("state") or "").lower()
            act_state = str(_dict(ag.get("activity")).get("status") or "").lower()
            main_state = str(_dict(ag.get("mainAgent")).get("state") or "").lower()
            is_working = state in WORKING_STATES or act_state in WORKING_STATES or main_state in WORKING_STATES
            if is_working:
                wt_has_working_agent = True
                if sid:
                    working_ids.add(sid)
                m_parent = PARENT_SESSION_RE.search(str(ag.get("parentPaneKey") or ""))
                if m_parent:
                    working_ids.add(m_parent.group(1))
            if not sid:
                continue
            blr = _dict(ag.get("botLatestRequest"))
            if blr:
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


def _extract_automations(
    auto_result: dict[str, Any],
) -> tuple[set[str], set[str], list[dict[str, Any]]]:
    automations = auto_result.get("automations")
    if not isinstance(automations, list):
        raise ProbeError("automations list result missing automations list")
    targeted: set[str] = set()
    recurring_bases: set[str] = set()
    for a in automations:
        if not isinstance(a, dict) or not a.get("enabled"):
            continue
        bot_obj = _dict(a.get("bot"))
        if bot_obj:
            runs_in = str(bot_obj.get("runsIn") or "")
            if runs_in.startswith("chat:"):
                cid = runs_in.split(":", 1)[1].strip()
                if cid:
                    targeted.add(cid)
            elif runs_in == "chat":
                chat_obj = _dict(bot_obj.get("chat"))
                cid = str(chat_obj.get("sessionId") or chat_obj.get("id") or "").strip()
                if cid:
                    targeted.add(cid)
        if not a.get("once"):
            base = _normalize_auto_base(str(a.get("name") or ""))
            if base:
                recurring_bases.add(base)
    return targeted, recurring_bases, [a for a in automations if isinstance(a, dict)]


def _is_active_recurring_base(base: str, recurring_bases: set[str]) -> bool:
    if ONE_SHOT_OR_SHELL_RUN_RE.search(base or ""):
        return False
    if base in recurring_bases:
        return True
    if base.endswith("…"):
        prefix = base[:-1].strip()
        if len(prefix) >= 8 and any(b.startswith(prefix) for b in recurring_bases):
            return True
    return False


def detect_ci_poll_automations(automations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return enabled recurring automations that still run banned CI --once polling."""
    found: list[dict[str, Any]] = []
    for a in automations:
        if not isinstance(a, dict) or not a.get("enabled") or a.get("once"):
            continue
        name = str(a.get("name") or "")
        prompt = str(a.get("prompt") or "")
        name_hit = bool(CI_POLL_NAME_RE.search(name))
        prompt_hit = bool(CI_POLL_CMD_RE.search(prompt))
        once_hit = "--once" in prompt and bool(re.search(r"ci[-_ ]?(?:watch|轮询|观察)", prompt, re.IGNORECASE))
        if not (name_hit or prompt_hit or once_hit):
            continue
        if CI_POLL_NEGATION_RE.search(prompt) and not prompt_hit:
            continue
        found.append(
            {
                "id": str(a.get("id") or ""),
                "name": name[:160],
                "reason": "enabled_recurring_ci_poll_automation",
                "rrule": str(a.get("rrule") or ""),
            }
        )
    return found


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------


def _result(
    *,
    status: str,
    recall_pct: float | None,
    miss_count: int,
    samples: list[dict[str, Any]],
    effectiveness_metric: str,
    run_ok_rate: float,
    issue_codes: list[str],
    issues: list[str],
    live_runs_new: int = 0,
    last_log_ts: float | None = None,
    details: dict[str, Any] | None = None,
    alert_detail: str = "",
) -> dict[str, Any]:
    return {
        "status": status,
        "recall_pct": recall_pct,
        "miss_count": int(miss_count),
        "samples": samples,
        "effectiveness_metric": effectiveness_metric,
        "run_ok_rate": round(max(0.0, min(1.0, float(run_ok_rate))), 4),
        "issue_codes": sorted(set(issue_codes)),
        "issues": issues,
        "live_runs_new": int(live_runs_new),
        "last_log_ts": last_log_ts,
        "details": details or {},
        "alert_detail": alert_detail,
    }


def _probe_error_result(exc: Exception) -> dict[str, Any]:
    return _result(
        status="WARN",
        recall_pct=None,
        miss_count=0,
        samples=[{"type": "probe_error", "detail": str(exc)[:300]}],
        effectiveness_metric=f"probe error: {str(exc)[:160]}",
        run_ok_rate=0.0,
        issue_codes=["probe_error"],
        issues=[f"probe failed: {str(exc)[:240]}"],
    )


def _load_cleanup_state_fields(
    path: str | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], str]:
    if not path:
        return {}, {}, ""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}, {}, ""
    except Exception as exc:  # noqa: BLE001
        return {}, {}, f"cleanup_state_corrupt: {str(exc)[:160]}"
    if not isinstance(data, dict):
        return {}, {}, "cleanup_state_corrupt: root is not an object"
    refused = data.get("refused_chats")
    if not isinstance(refused, dict):
        return {}, {}, "cleanup_state_corrupt: refused_chats is not an object"
    owners_raw = data.get("owner_participated_chats")
    if owners_raw is not None and not isinstance(owners_raw, dict):
        return {}, {}, "cleanup_state_corrupt: owner_participated_chats is not an object"
    out: dict[str, dict[str, Any]] = {}
    for cid, entry in refused.items():
        if isinstance(cid, str) and cid and isinstance(entry, dict):
            out[cid] = entry
    owners: dict[str, dict[str, Any]] = {}
    for cid, entry in (owners_raw or {}).items():
        if isinstance(cid, str) and cid and isinstance(entry, dict):
            owners[cid] = entry
    return out, owners, ""


def _load_cleanup_refused_state(path: str | None) -> tuple[dict[str, dict[str, Any]], str]:
    refused, _owners, error = _load_cleanup_state_fields(path)
    return refused, error


def _cleanup_state_health_precheck(settings: dict[str, Any], now_ts: float) -> tuple[bool, str]:
    refused_state, state_error = _load_cleanup_refused_state(settings.get("cleanup_state_file"))
    if state_error:
        return True, state_error
    now_ms = int(now_ts * 1000)
    cleanup_bots = {str(b) for b in settings.get("cleanup_bots", [])}
    for cid, entry in refused_state.items():
        if str(entry.get("bot") or "") not in cleanup_bots:
            continue
        first_refused = entry.get("first_refused_at")
        if (
            isinstance(first_refused, (int, float))
            and not isinstance(first_refused, bool)
            and first_refused > 0
            and now_ms - int(first_refused) > REFUSED_ZOMBIE_MS
        ):
            return True, f"refused>24h:{cid}"
    return False, ""


def _parse_refused_map(lines: list[str]) -> dict[str, str]:
    refused: dict[str, str] = {}
    for line in lines:
        mr = REFUSED_SUMMARY_RE.match(line)
        if not mr:
            continue
        reason = mr.group(2)
        ids_part = ""
        m_ids = re.search(r"\(ids:\s*([^)]*)\)", reason)
        if m_ids:
            ids_part = m_ids.group(1)
            reason = reason[: m_ids.start()].strip()
        for cid in ids_part.split(","):
            cid = cid.strip()
            if not cid or cid.startswith("+"):
                continue
            refused[cid[:8]] = reason[:160]
    return refused


def probe_cleanup(
    runtime: dict[str, Any],
    spec: dict[str, Any],
    settings: dict[str, Any],
    now_ts: float,
    since_ts: float,
    runner: Callable[..., tuple[int, str, str]],
    env: dict[str, str],
) -> dict[str, Any]:
    log_entries = [
        e for e in parse_log_entries(spec.get("log_file", "")) if e["head"].startswith("[cron_cleanup_chats]")
    ]
    now24 = now_ts - 86400
    recent_rounds = [e for e in log_entries if e["ts"] >= now24] or log_entries[-10:]
    ok_rounds = sum(1 for e in recent_rounds if _parse_bool(parse_fields(e["head"]).get("ok")))
    run_ok_rate = (ok_rounds / len(recent_rounds)) if recent_rounds else 0.0
    live_entries = [e for e in log_entries if "mode=live" in e["head"]]
    live_runs_new = sum(1 for e in live_entries if e["ts"] > since_ts) if since_ts else 0
    last_log_ts = max((e["ts"] for e in log_entries), default=None)

    complete_live_entries: list[dict[str, Any]] = []
    for entry in live_entries:
        fields = parse_fields(entry["head"])
        if "ok" in fields and "candidates" in fields:
            complete_live_entries.append(entry)
    last_round = complete_live_entries[-1] if complete_live_entries else None
    closed_total = 0
    refused_map: dict[str, str] = {}
    last_round_ok = False
    if last_round is not None:
        for line in last_round["lines"]:
            for m in re.finditer(r"\bclosed=(\d+)", line):
                closed_total += int(m.group(1))
        refused_map = _parse_refused_map(last_round["lines"])
        last_round_ok = _parse_bool(parse_fields(last_round["head"]).get("ok")) and not any(
            line.strip().startswith("ERROR:") for line in last_round["lines"]
        )

    orca_bin = settings["orca_bin"]
    try:
        wt_res = run_orca_json(runner, env, orca_bin, ["worktree", "ps", "--since", "24h", "--json"], "worktree ps")
        working_ids, person_ids, automation_ids = _extract_worktree_sessions(wt_res)
        auto_res = run_orca_json(runner, env, orca_bin, ["automations", "list", "--json"], "automations list")
        targeted_ids, recurring_bases, _ = _extract_automations(auto_res)
        bot_chats: dict[str, list[dict[str, Any]]] = {}
        bot_items: dict[str, list[dict[str, Any]]] = {}
        for bot in settings["cleanup_bots"]:
            chats_res = run_orca_json(
                runner, env, orca_bin, ["bot", "chats", "--bot", bot, "--json"], f"bot chats({bot})"
            )
            items_res = run_orca_json(
                runner, env, orca_bin, ["bot", "item", "list", "--bot", bot, "--json"], f"bot item list({bot})"
            )
            chats = chats_res.get("chats")
            items = items_res.get("items")
            if not isinstance(chats, list) or not isinstance(items, list):
                raise ProbeError(f"bot({bot}) returned non-list chats/items")
            bot_chats[bot] = chats
            bot_items[bot] = items
    except Exception as exc:  # noqa: BLE001
        res = _probe_error_result(exc)
        res["live_runs_new"] = live_runs_new
        res["last_log_ts"] = last_log_ts
        res["run_ok_rate"] = round(run_ok_rate, 4)
        return res

    now_dt = dt.datetime.fromtimestamp(now_ts, tz=CST)
    now_ms = int(now_ts * 1000)
    idle_hours = float(settings["cleanup_idle_hours"])
    cfg = settings["cleanup_cfg"]
    internal_bots = set(str(x) for x in (_list(cfg.get("internal_collab_bots")) or ["lead", "worker"]))
    home_ids: set[str] = set()
    all_direct_item_ids: set[str] = set()
    all_direct_item_nums: dict[str, set[int]] = {}
    residual_samples: list[dict[str, Any]] = []
    refused_samples: list[dict[str, Any]] = []
    zombie_samples: list[dict[str, Any]] = []
    refused_state, owner_participated_state, cleanup_state_error = _load_cleanup_state_fields(
        settings.get("cleanup_state_file")
    )
    protected_stale_count = 0
    total_open = 0
    total_open_items = 0
    last_round_ts = float(last_round["ts"]) if last_round is not None else None
    anchor_fresh = (
        last_round_ts is not None
        and 0 <= (now_ts - last_round_ts) <= CLEANUP_ROUND_ANCHOR_MAX_AGE_SEC
    )

    for bot in settings["cleanup_bots"]:
        chats = bot_chats[bot]
        items = bot_items[bot]
        open_chats = [c for c in chats if isinstance(c, dict) and not c.get("closed")]
        open_chat_ids = {
            str(c.get("id") or "").strip()
            for c in open_chats
            if str(c.get("id") or "").strip()
        }
        bot_person_ids = set(person_ids)
        for cid, entry in owner_participated_state.items():
            if isinstance(entry, dict) and str(entry.get("bot") or "") == bot and cid in open_chat_ids:
                bot_person_ids.add(cid)
        open_items = [it for it in items if isinstance(it, dict) and _is_open_item(it)]
        total_open += len(open_chats)
        total_open_items += len(open_items)
        chats_by_id = {str(c.get("id") or ""): c for c in open_chats if c.get("id")}
        for c in open_chats:
            if c.get("home") is True:
                cid = str(c.get("id") or "")
                if cid:
                    home_ids.add(cid)
        item_ctx = _build_open_item_context(bot, items, chats_by_id, settings)
        all_direct_item_ids |= item_ctx["directChatIds"]
        for cid, nums in item_ctx["directChatToItemNums"].items():
            all_direct_item_nums.setdefault(cid, set()).update(nums)

        periodic_groups: dict[str, list[tuple[int, int, str]]] = {}
        for c in open_chats:
            cid = str(c.get("id") or "")
            grp, run_num = _periodic_group_key(str(c.get("title") or ""))
            if grp and cid:
                raw_act = c.get("lastActivityAt")
                act = int(raw_act) if isinstance(raw_act, (int, float)) else 0
                periodic_groups.setdefault(grp, []).append((act, run_num, cid))
        active_latest_periodic: set[str] = set()
        old_periodic: set[str] = set()
        inactive_or_oneshot: set[str] = set()
        for grp, entries in periodic_groups.items():
            entries.sort(reverse=True)
            latest_cid = entries[0][2]
            if grp == "__hourly_broadcast__":
                active_latest_periodic.add(latest_cid)
            elif grp.startswith("run:"):
                base = grp.split(":", 1)[1]
                if _is_active_recurring_base(base, recurring_bases):
                    active_latest_periodic.add(latest_cid)
                else:
                    inactive_or_oneshot.add(latest_cid)
            else:
                active_latest_periodic.add(latest_cid)
            for _, _, old_cid in entries[1:]:
                old_periodic.add(old_cid)

        for c in open_chats:
            cid = str(c.get("id") or "").strip()
            title = str(c.get("title") or "")
            raw_act = c.get("lastActivityAt")
            if not cid or not isinstance(raw_act, (int, float)) or raw_act <= 0:
                continue
            if c.get("home") is True or c.get("self") is True:
                continue
            if cid in working_ids:
                continue
            if cid in item_ctx["directChatIds"]:
                continue
            age_ms = now_ms - int(raw_act)
            age_hours = age_ms / 3600000.0
            last_dt = dt.datetime.fromtimestamp(int(raw_act) / 1000.0, tz=CST)
            cross_day = last_dt.date() < now_dt.date()
            grp, _ = _periodic_group_key(title)
            is_run = bool(grp and grp.startswith("run:"))
            is_notify = _is_fast_notify_chat(title, settings)
            is_sync_or_tmp = title.lower().startswith("tmp-") or any(kw in title for kw in BOT_SYNC_KEYWORDS)
            rule_threshold_hours = 0.0
            if cid in old_periodic:
                rule_threshold_hours = CLEANUP_ACTIVE_WINDOW_HOURS
            elif cid in inactive_or_oneshot:
                rule_threshold_hours = CLEANUP_FAST_NOTIFY_HOURS
            elif is_sync_or_tmp:
                rule_threshold_hours = CLEANUP_FAST_COLLAB_HOURS
            elif is_notify:
                rule_threshold_hours = CLEANUP_FAST_NOTIFY_HOURS
            elif bot in internal_bots:
                rule_threshold_hours = CLEANUP_FAST_COLLAB_HOURS
            is_fast_rule = rule_threshold_hours > 0.0

            # Check policy redlines / intentional keep rules first (never count as cleanup misses).
            item_reason = _match_open_item_reason(bot, c, item_ctx, age_ms=age_ms, settings=settings)
            is_owner = _is_owner_participated_chat(bot, c, bot_person_ids, automation_ids, settings)
            is_auto_target = cid in targeted_ids
            is_latest_periodic = cid in active_latest_periodic
            if item_reason or is_owner or is_auto_target or is_latest_periodic:
                if age_hours > idle_hours or ((is_run or is_notify) and cross_day):
                    protected_stale_count += 1
                continue

            if is_fast_rule:
                meets_alert = age_hours > idle_hours or ((is_run or is_notify) and cross_day)
                if not meets_alert:
                    stale = False
                elif anchor_fresh:
                    age_at_last_round_hours = (float(last_round_ts) - int(raw_act) / 1000.0) / 3600.0
                    stale = age_at_last_round_hours >= rule_threshold_hours
                else:
                    stale = age_hours >= rule_threshold_hours
            else:
                # General non-protected chat on owner bots follows the 24h idle rule.
                if last_round_ts is not None and age_hours > 24.0:
                    age_at_last_round_hours = (
                        float(last_round_ts) - int(raw_act) / 1000.0
                    ) / 3600.0
                    if age_at_last_round_hours > 24.0:
                        stale = True
                    elif not anchor_fresh:
                        stale = age_hours > max(24.0 + idle_hours, idle_hours)
                    else:
                        stale = False
                else:
                    stale = age_hours > max(24.0 + idle_hours, idle_hours)
            if not stale:
                continue

            log_refused_reason = refused_map.get(cid[:8])
            state_entry = refused_state.get(cid)
            state_matches = (
                isinstance(state_entry, dict) and state_entry.get("bot") == bot
            )
            if state_matches:
                reason = (
                    log_refused_reason
                    if log_refused_reason is not None
                    else str(state_entry.get("reason") or "")
                )
                first_refused = state_entry.get("first_refused_at")
                if (
                    isinstance(first_refused, (int, float))
                    and not isinstance(first_refused, bool)
                    and first_refused > 0
                    and now_ms - int(first_refused) > REFUSED_ZOMBIE_MS
                ):
                    zombie_samples.append(
                        {
                            "type": "refused_zombie_24h",
                            "bot": bot,
                            "chat_id": cid,
                            "idle_hours": round(age_hours, 2),
                            "refused_hours": round((now_ms - int(first_refused)) / 3600000.0, 2),
                            "first_refused_at": int(first_refused),
                            "title": title[:160],
                            "reason": reason,
                        }
                    )
                    continue
                refused_samples.append(
                    {
                        "type": "orca_refused",
                        "bot": bot,
                        "chat_id": cid,
                        "idle_hours": round(age_hours, 2),
                        "title": title[:160],
                        "reason": reason,
                    }
                )
                continue
            if log_refused_reason is not None:
                refused_samples.append(
                    {
                        "type": "orca_refused",
                        "bot": bot,
                        "chat_id": cid,
                        "idle_hours": round(age_hours, 2),
                        "title": title[:160],
                        "reason": log_refused_reason,
                    }
                )
                continue

            residual_samples.append(
                {
                    "type": "stale_residual",
                    "bot": bot,
                    "chat_id": cid,
                    "idle_hours": round(age_hours, 2),
                    "title": title[:160],
                    "suspected_protection": "no_known_protection",
                }
            )
    residual_samples.sort(key=lambda s: -float(s.get("idle_hours") or 0))
    refused_samples.sort(key=lambda s: -float(s.get("idle_hours") or 0))
    zombie_samples.sort(key=lambda s: (-float(s.get("refused_hours") or 0), str(s.get("chat_id") or "")))
    stale_count = len(residual_samples)
    refused_stale_count = len(refused_samples) + len(zombie_samples)

    # Mis-kill check across recent live rounds: closed records matching Home or open-item chats.
    item_show_cache: dict[int, dict[str, Any] | None] = {}
    miskill_samples: list[dict[str, Any]] = []
    seen_miskill: set[tuple[str, str]] = set()
    for rnd in (complete_live_entries or live_entries)[-5:]:
        round_refused_ids = set(_parse_refused_map(rnd["lines"]))
        for line in rnd["lines"]:
            mc = CLOSE_LINE_RE.match(line)
            if not mc:
                continue
            short_id = mc.group(2).strip()
            if short_id[:8] in round_refused_ids:
                continue
            title = mc.group(4).strip()
            reason = ""
            if title.strip().lower() == "home":
                reason = "closed_home_title"
            elif any(h.startswith(short_id) for h in home_ids):
                reason = "closed_home_chat"
            elif any(d.startswith(short_id) for d in all_direct_item_ids):
                direct_cids = [d for d in all_direct_item_ids if d.startswith(short_id)]
                item_nums: set[int] = set()
                for cid in direct_cids:
                    item_nums.update(all_direct_item_nums.get(cid, ()))
                rnd_ts = rnd.get("ts")
                if (
                    item_nums
                    and isinstance(rnd_ts, (int, float))
                    and not isinstance(rnd_ts, bool)
                    and rnd_ts > 0
                ):
                    close_ts_ms = int(rnd_ts * 1000)
                    all_closed = True
                    for num in item_nums:
                        if num not in item_show_cache:
                            try:
                                item_show_cache[num] = _fetch_item_show_snapshot(
                                    runner, env, orca_bin, num
                                )
                            except Exception:  # noqa: BLE001
                                item_show_cache[num] = None
                        snapshot = item_show_cache[num] or {}
                        if (
                            _was_item_open_at(
                                snapshot, close_ts_ms, complete=bool(snapshot.get("complete"))
                            )
                            is not False
                        ):
                            all_closed = False
                            break
                    if all_closed:
                        continue
                reason = "closed_open_item_chat"
            if reason and (short_id, reason) not in seen_miskill:
                seen_miskill.add((short_id, reason))
                miskill_samples.append(
                    {
                        "type": "mis_kill",
                        "round_ts": rnd["ts_str"],
                        "chat_id_prefix": short_id,
                        "title": title[:160],
                        "reason": reason,
                    }
                )

    if closed_total == 0 and stale_count == 0:
        recall_pct = 100.0
    else:
        recall_pct = round(100.0 * closed_total / (closed_total + stale_count), 1)

    issue_codes: list[str] = []
    issues: list[str] = []
    if not log_entries:
        issue_codes.append("log_missing")
        issues.append("cleanup log missing or has no parseable rounds")
    if cleanup_state_error:
        issue_codes.append("cleanup_state_error")
        issues.append(f"cleanup refused state unreadable: {cleanup_state_error}")
    if miskill_samples:
        issue_codes.append("mis_kill")
        issues.append(f"mis-kill risk: {len(miskill_samples)} recent closed record(s) match Home or open-item chats")
    if stale_count > 0:
        issue_codes.append("stale_residual")
        issues.append(f"{stale_count} stale residual chat(s) not cleaned (recall {recall_pct:.1f}%)")
    if zombie_samples:
        issue_codes.append("refused_zombie_24h")
        issues.append(
            f"{len(zombie_samples)} refused chat(s) remain open for >24h (zombie close deadlock)"
        )
    if last_round is not None and not last_round_ok:
        issue_codes.append("last_round_not_ok")
        issues.append("latest cleanup round ok=False or contains errors")

    if miskill_samples:
        status = "FAIL"
    elif issue_codes:
        status = "WARN"
    else:
        status = "PASS"

    metric = (
        f"recall={recall_pct:.1f}% (closed={closed_total}, stale={stale_count}, "
        f"refused={refused_stale_count}, zombies={len(zombie_samples)}, "
        f"protected={protected_stale_count}, mis_kill={len(miskill_samples)})"
    )
    alert_detail = ""
    if zombie_samples:
        alert_detail = "zombies:" + ",".join(sorted(str(s["chat_id"]) for s in zombie_samples))
    return _result(
        status=status,
        recall_pct=recall_pct,
        miss_count=stale_count + len(miskill_samples),
        samples=miskill_samples + residual_samples + zombie_samples,
        effectiveness_metric=metric,
        run_ok_rate=run_ok_rate,
        issue_codes=issue_codes,
        issues=issues,
        live_runs_new=live_runs_new,
        last_log_ts=last_log_ts,
        alert_detail=alert_detail,
        details={
            "closed": closed_total,
            "stale_residual": stale_count,
            "refused_stale": refused_stale_count,
            "refused_zombie_24h": len(zombie_samples),
            "refused_zombies": len(zombie_samples),
            "protected": protected_stale_count,
            "protected_stale": protected_stale_count,
            "mis_kill": len(miskill_samples),
            "total_open_chats": total_open,
            "total_open_items": total_open_items,
            "last_round_ok": last_round_ok,
            "last_round_ts": last_round["ts_str"] if last_round else None,
            "refused_count": len(refused_map),
            "cleanup_state_error": cleanup_state_error,
            "internal_bots": sorted(internal_bots),
        },
    )


def _load_local_ci_watch_provider(settings: dict[str, Any]) -> tuple[Any | None, str]:
    name = str(settings.get("ci_watch_provider") or "").strip().lower()
    if not name or name in {"github", "cli"}:
        return None, "non-local provider"
    plugins_dir = str(settings.get("ci_watch_provider_plugins_dir") or "")
    if not plugins_dir or not os.path.isdir(plugins_dir):
        return None, "provider plugin directory unavailable"
    try:
        filenames = sorted(
            fn for fn in os.listdir(plugins_dir)
            if fn.startswith("ci_watch_") and fn.endswith(".py")
        )
    except OSError:
        return None, "provider plugin directory unreadable"
    for filename in filenames:
        path = os.path.join(plugins_dir, filename)
        try:
            mod_name = f"_audit_ci_watch_plugin_{re.sub(r'[^A-Za-z0-9_]', '_', filename[:-3])}"
            spec = importlib.util.spec_from_file_location(mod_name, path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
        except Exception:  # noqa: BLE001
            continue
        providers = getattr(mod, "PROVIDERS", None)
        if not isinstance(providers, dict):
            continue
        cls = providers.get(name)
        if not callable(cls):
            continue
        try:
            provider = cls({})
        except TypeError:
            try:
                provider = cls()
            except Exception:  # noqa: BLE001
                continue
        except Exception:  # noqa: BLE001
            continue
        if hasattr(provider, "fetch_status"):
            return provider, ""
    return None, f"provider '{name}' not found in local plugins"


def _parse_recent_removed_watches(
    recent_entries: list[dict[str, Any]],
    state_data: dict[str, Any],
    limit: int,
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for rec in _list(state_data.get("recent_removed")):
        if not isinstance(rec, dict):
            continue
        key = str(rec.get("key") or "")
        repo = str(rec.get("repo") or "")
        mr = str(rec.get("mr") or "")
        if not repo or not mr:
            if "#" not in key:
                continue
            repo, mr = key.rsplit("#", 1)
        records.append(
            {
                "key": key or f"{repo}#{mr}",
                "repo": repo,
                "mr": mr,
                "event": str(rec.get("event") or ""),
                "ts": str(rec.get("ts") or ""),
                "sha": str(rec.get("sha") or "").strip().lower(),
                "cause": str(rec.get("cause") or "").strip().lower(),
                "run_sig": str(rec.get("run_sig") or "").strip(),
                "extra_runs": str(rec.get("extra_runs") or "").strip(),
            }
        )
    for entry in reversed(recent_entries):
        for line in entry.get("lines") or []:
            m = re.match(r"^\s*-\s+([^\s:]+#\d+):\s*(.*)$", line)
            if not m:
                continue
            key, rest = m.group(1), m.group(2)
            fields = parse_fields(rest)
            if not _parse_bool(fields.get("remove")):
                continue
            repo, mr = key.rsplit("#", 1)
            records.append(
                {
                    "key": key,
                    "repo": repo,
                    "mr": mr,
                    "event": str(fields.get("event") or ""),
                    "ts": entry.get("ts_str", ""),
                    "sha": str(fields.get("sha") or "").strip().lower(),
                    "cause": str(fields.get("cause") or "").strip().lower(),
                    "run_sig": str(fields.get("run_sig") or "").strip(),
                    "extra_runs": str(fields.get("extra_runs") or "").strip(),
                }
            )
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for rec in records:
        sig = (rec["key"], rec["event"])
        if sig in seen:
            continue
        seen.add(sig)
        out.append(rec)
        if len(out) >= max(0, limit):
            break
    return out


def _removed_mr_truth(data: dict[str, Any]) -> dict[str, Any]:
    parser = _load_shared_ci_watch_module().parse_mergeability_blocking
    raw_merge = data.get("mergeability")
    if isinstance(raw_merge, dict) and raw_merge:
        merge_truth = parser(raw_merge)
    else:
        gates = data.get("failed_gates") if isinstance(data.get("failed_gates"), list) else []
        merge_failed = data.get("merge_failed_checks")
        if not isinstance(merge_failed, list):
            merge_failed = data.get("failed_checks") if isinstance(data.get("failed_checks"), list) else []
        merge_input: dict[str, Any] = {
            "failed_gates": gates,
            "failed_checks": merge_failed,
        }
        if isinstance(data.get("blocking_ci_failed"), bool):
            merge_input["blocking_ci_failed"] = data["blocking_ci_failed"]
        if isinstance(data.get("merge_checks_pending"), bool):
            merge_input["merge_checks_pending"] = data["merge_checks_pending"]
        merge_truth = parser(merge_input)
    blocking = bool(merge_truth.get("blocking_ci_failed"))
    explicit_failed = bool(data.get("failed_required"))
    running = False
    for item in data.get("checks") if isinstance(data.get("checks"), list) else []:
        if not isinstance(item, dict):
            continue
        req = item.get("required")
        if req is False:
            continue
        status = str(item.get("status") or "").strip().lower()
        conclusion = str(item.get("conclusion") or "").strip().lower()
        if status in {"queued", "queuing", "in_progress", "pending", "running", "waiting", "created", "blocking", "requested"}:
            running = True
            continue
        if req is True and conclusion != "warning":
            if conclusion in {"failed", "failure", "cancelled", "canceled", "timed_out", "timeout", "action_required", "error", "startup_failure", "stale"}:
                explicit_failed = True
            elif conclusion and conclusion not in {"success", "succeeded", "passed", "neutral", "skipped"}:
                explicit_failed = True
    mr = data.get("merge_request") if isinstance(data.get("merge_request"), dict) else {}
    return {
        "blocking_failed": blocking or explicit_failed,
        "explicit_failed": explicit_failed,
        "conflict": data.get("conflict") is True,
        "running": running,
        "mr_status": str(mr.get("status") or "").strip().lower(),
        "head_sha": str(mr.get("head_sha") or data.get("head_sha") or "").strip().lower(),
    }


def probe_ci_watch(
    runtime: dict[str, Any],
    spec: dict[str, Any],
    settings: dict[str, Any],
    now_ts: float,
    since_ts: float,
    runner: Callable[..., tuple[int, str, str]],
    env: dict[str, str],
) -> dict[str, Any]:
    issue_codes: list[str] = []
    issues: list[str] = []
    samples: list[dict[str, Any]] = []

    watches: dict[str, Any] = {}
    state_data: dict[str, Any] = {}
    state_exists = bool(spec.get("state_file")) and os.path.isfile(spec["state_file"])
    if state_exists:
        try:
            data = json.loads(Path(spec["state_file"]).read_text(encoding="utf-8"))
            if isinstance(data, dict):
                state_data = data
            if isinstance(data, dict) and isinstance(data.get("watches"), dict):
                watches = data["watches"]
            else:
                issue_codes.append("state_invalid")
                issues.append("ci-watch state file missing watches object")
                samples.append({"type": "state_invalid", "path": spec["state_file"]})
        except Exception as exc:  # noqa: BLE001
            issue_codes.append("state_invalid")
            issues.append(f"ci-watch state unreadable: {exc}")
            samples.append({"type": "state_invalid", "path": spec["state_file"], "detail": str(exc)[:200]})
    else:
        issue_codes.append("state_missing")
        issues.append("ci-watch state file missing")
        samples.append({"type": "state_missing", "path": spec.get("state_file", "")})

    stale_watches: list[dict[str, Any]] = []
    stale_hours = float(settings["ci_watch_stale_hours"])
    running_re = re.compile(r"running|pending|queued|in_progress|in progress", re.IGNORECASE)
    for key, watch in watches.items():
        if not isinstance(watch, dict):
            continue
        summary = str(watch.get("last_status_summary") or "")
        if summary and not running_re.search(summary):
            continue
        ref_ts = (
            parse_iso_ts(watch.get("last_change_at"))
            or parse_iso_ts(watch.get("last_polled_at"))
            or parse_iso_ts(watch.get("created_at"))
        )
        if ref_ts is None:
            continue
        age_hours = (now_ts - ref_ts) / 3600.0
        alerted = bool(watch.get("error_alerted"))
        if age_hours > stale_hours and not alerted:
            item = {
                "type": "stale_watch",
                "watch": str(key),
                "age_hours": round(age_hours, 2),
                "last_status_summary": summary[:160],
                "last_change_at": str(watch.get("last_change_at") or ""),
                "consecutive_errors": _parse_int(watch.get("consecutive_errors")),
            }
            stale_watches.append(item)
            samples.append(item)

    log_entries = parse_log_entries(spec.get("log_file", ""))
    log_entries = [e for e in log_entries if "ci_watch" in e["head"]]
    recent = [e for e in log_entries if e["ts"] >= now_ts - 86400] or log_entries[-24:]
    error_entries: list[dict[str, Any]] = []
    errors_total = 0
    ok_count = 0
    for e in recent:
        fields = parse_fields(e["head"])
        errs = _parse_int(fields.get("errors"))
        errors_total += errs
        if errs > 0:
            error_entries.append(
                {
                    "type": "log_error",
                    "ts": e["ts_str"],
                    "errors": errs,
                    "line": e["head"][:200],
                }
            )
            samples.append(error_entries[-1])
        else:
            ok_count += 1
    run_ok_rate = (ok_count / len(recent)) if recent else 0.0
    latest_log_ts = max((e["ts"] for e in log_entries), default=None)
    live_entries = [e for e in log_entries if "mode=live" in e["head"]]
    live_runs_new = sum(1 for e in live_entries if e["ts"] > since_ts) if since_ts else 0
    if not log_entries:
        issue_codes.append("log_missing")
        issues.append("ci-watch log missing or empty")
        samples.append({"type": "log_missing", "path": spec.get("log_file", "")})
    elif latest_log_ts is not None and (now_ts - latest_log_ts) > float(settings["ci_watch_log_stale_minutes"]) * 60:
        issue_codes.append("log_stale")
        issues.append(
            f"ci-watch poll log stale for {round((now_ts - latest_log_ts) / 60.0, 1)}m"
        )
        samples.append(
            {
                "type": "log_stale",
                "last_log_ts": _now_iso(latest_log_ts),
                "age_minutes": round((now_ts - latest_log_ts) / 60.0, 1),
            }
        )

    escape_automations: list[dict[str, Any]] = []
    try:
        auto_res = run_orca_json(
            runner, env, settings["orca_bin"], ["automations", "list", "--json"], "automations list"
        )
        _, _, automations = _extract_automations(auto_res)
        escape_automations = detect_ci_poll_automations(automations)
        for item in escape_automations:
            samples.append({"type": "escape_automation", **item})
    except Exception as exc:  # noqa: BLE001
        issue_codes.append("probe_error")
        issues.append(f"cannot inspect enabled automations: {str(exc)[:200]}")
        samples.append({"type": "probe_error", "detail": str(exc)[:240]})

    if stale_watches:
        issue_codes.append("stale_watch")
        issues.append(f"{len(stale_watches)} stale running watch(es) over {stale_hours:g}h without alert")
    if errors_total > 0 or error_entries:
        issue_codes.append("log_errors")
        issues.append(f"ci-watch log reports errors={errors_total} in {len(error_entries)} recent poll(s)")
    if escape_automations:
        issue_codes.append("escape_automation")
        issues.append(f"{len(escape_automations)} enabled recurring CI polling automation(s) escaped")

    removed_limit = max(0, _parse_int(settings.get("ci_watch_removed_sample_limit"), 3))
    removed_candidates = _parse_recent_removed_watches(recent, state_data, removed_limit)
    removed_sampled: list[dict[str, Any]] = []
    removed_mismatches: list[dict[str, Any]] = []
    removed_skipped: list[dict[str, Any]] = []
    removed_skip_reason = ""
    if removed_candidates:
        provider, skip_reason = _load_local_ci_watch_provider(settings)
        if provider is None:
            removed_skip_reason = skip_reason
            samples.append({"type": "removed_sample_skipped", "reason": skip_reason})
        else:
            started = time.monotonic()

            def _skip_record(rec: dict[str, Any], reason: str, detail: str = "") -> None:
                row = {
                    "type": "removed_sample_skipped",
                    "key": rec["key"],
                    "event": rec["event"],
                    "reason": reason,
                    "skip_reason": reason,
                }
                if detail:
                    row["detail"] = detail
                removed_skipped.append(row)
                samples.append(row)

            for rec in removed_candidates:
                if time.monotonic() - started > 60.0:
                    removed_skip_reason = "sample_time_budget_exceeded"
                    break
                removed_sha = str(rec.get("sha") or "").strip().lower()
                cause = str(rec.get("cause") or "").strip().lower()
                run_sig = str(rec.get("run_sig") or "").strip()
                if not removed_sha or not cause or not run_sig:
                    _skip_record(rec, "skipped_unverifiable", "missing removal sha/cause/run_sig evidence")
                    continue
                if cause in {"extra_run", "required_check"}:
                    _skip_record(rec, "skipped_non_mr_cause", f"cause={cause}")
                    continue
                if rec["event"] in {"ci_failed", "ci_passed_ready"} and cause != "mr_checks":
                    _skip_record(rec, "skipped_non_mr_cause", f"cause={cause}")
                    continue
                if rec["event"] == "conflict_detected" and cause != "conflict":
                    _skip_record(rec, "skipped_non_mr_cause", f"cause={cause}")
                    continue
                try:
                    status_data = provider.fetch_status(
                        rec["repo"], rec["mr"], env=env, cmd_runner=runner
                    )
                except Exception as exc:  # noqa: BLE001
                    samples.append(
                        {
                            "type": "removed_probe_error",
                            "key": rec["key"],
                            "event": rec["event"],
                            "detail": str(exc)[:200],
                        }
                    )
                    continue
                if not isinstance(status_data, dict):
                    _skip_record(rec, "skipped_unverifiable", "empty provider status")
                    continue
                truth = _removed_mr_truth(status_data)
                current_status = str(truth.get("mr_status") or "").strip().lower()
                current_sha = str(truth.get("head_sha") or "").strip().lower()
                if current_status and current_status != "open":
                    _skip_record(
                        rec, "skipped_lifecycle_changed", f"current mr_status={current_status}"
                    )
                    continue
                if not current_sha:
                    _skip_record(rec, "skipped_unverifiable", "missing current head_sha")
                    continue
                if not (
                    removed_sha.startswith(current_sha) or current_sha.startswith(removed_sha)
                ):
                    _skip_record(rec, "skipped_lifecycle_changed", "head_sha changed")
                    continue
                current_sig = _status_version_sig(status_data)
                if not current_sig:
                    _skip_record(rec, "skipped_unverifiable", "missing current version fingerprint")
                    continue
                if current_sig != run_sig:
                    _skip_record(
                        rec, "skipped_lifecycle_changed", "same-sha version fingerprint changed"
                    )
                    continue
                sampled_row = {
                    "key": rec["key"],
                    "event": rec["event"],
                    "removed_ts": rec.get("ts", ""),
                    "removed_sha": removed_sha,
                    "cause": cause,
                    "run_sig": run_sig,
                    **truth,
                }
                removed_sampled.append(sampled_row)
                mismatch_type = ""
                if rec["event"] == "ci_failed" and not truth["blocking_failed"]:
                    mismatch_type = "removed_false_failure"
                elif rec["event"] == "ci_passed_ready" and (
                    truth["blocking_failed"] or truth["conflict"] or truth["running"]
                ):
                    mismatch_type = "removed_false_ready"
                elif rec["event"] == "conflict_detected" and not truth["conflict"]:
                    mismatch_type = "removed_false_conflict"
                if mismatch_type:
                    item = {"type": mismatch_type, **sampled_row}
                    removed_mismatches.append(item)
                    samples.append(item)
    if removed_mismatches:
        issue_codes.append("removed_mr_mismatch")
        issues.append(
            f"{len(removed_mismatches)} recently removed MR(s) disagree with current mergeability/check truth"
        )

    total_watches = len(watches)
    escape_count = len(escape_automations)
    misses = len(stale_watches) + escape_count + len(removed_mismatches)
    denom = total_watches + escape_count + len(removed_sampled)
    if misses == 0:
        recall_pct = 100.0
    else:
        recall_pct = round(100.0 * (1.0 - misses / max(1, denom)), 1)

    if escape_automations:
        status = "FAIL"
    elif issue_codes:
        status = "WARN"
    else:
        status = "PASS"
    metric = (
        f"watches={total_watches}, stale={len(stale_watches)}, "
        f"log_errors={errors_total}, escape_automations={escape_count}, "
        f"removed_sampled={len(removed_sampled)}, removed_mismatch={len(removed_mismatches)}"
    )
    return _result(
        status=status,
        recall_pct=recall_pct,
        miss_count=misses + errors_total,
        samples=samples,
        effectiveness_metric=metric,
        run_ok_rate=run_ok_rate,
        issue_codes=issue_codes,
        issues=issues,
        live_runs_new=live_runs_new,
        last_log_ts=latest_log_ts,
        details={
            "watches": total_watches,
            "stale_watches": len(stale_watches),
            "log_errors": errors_total,
            "escape_automations": escape_count,
            "recent_polls": len(recent),
            "removed_candidates": len(removed_candidates),
            "removed_sampled": len(removed_sampled),
            "removed_mismatches": len(removed_mismatches),
            "removed_skipped": len(removed_skipped),
            "removed_skip_reasons": sorted({str(r.get("reason") or "") for r in removed_skipped if r.get("reason")}),
            "removed_skip_reason": removed_skip_reason,
        },
    )


def _scheduled_slots(
    windows: list[int], minute: int, now_ts: float, lookback_hours: float = 48.0
) -> list[float]:
    now_dt = dt.datetime.fromtimestamp(now_ts, tz=CST)
    start = now_dt - dt.timedelta(hours=lookback_hours)
    day = start.date()
    end_day = now_dt.date()
    slots: list[float] = []
    while day <= end_day:
        for hour in sorted(set(windows)):
            if 0 <= hour <= 23:
                slot = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=CST)
                if start <= slot <= now_dt + dt.timedelta(minutes=1):
                    slots.append(slot.timestamp())
        day += dt.timedelta(days=1)
    return sorted(slots)


def _evaluate_schedule(
    entries: list[dict[str, Any]],
    schedule: dict[str, Any],
    now_ts: float,
    *,
    kind_filter: str | None = None,
) -> dict[str, Any]:
    """Return covered/missed schedule slots for an hourly/daily window schedule."""
    earliest = min((e["ts"] for e in entries), default=None)
    if kind_filter is not None:
        entries = [e for e in entries if parse_fields(e["head"]).get("kind") == kind_filter]
    hours = [int(x) for x in (_list(schedule.get("hours")) or list(range(24)))]
    minute = _parse_int(schedule.get("minute"), 0)
    grace = _parse_float(schedule.get("grace_minutes"), 20.0) * 60.0
    interval_hours = _parse_float(schedule.get("interval_hours"), 1.0)
    slots = _scheduled_slots(hours, minute, now_ts)
    if not slots:
        return {"expected": 0, "covered": 0, "missed": [], "fresh": True}
    floor = (earliest - 300.0) if earliest is not None else (now_ts - 24 * 3600)
    expected: list[tuple[float, float]] = []
    for idx, slot in enumerate(slots):
        if slot > now_ts - grace:
            continue
        if slot < floor:
            continue
        next_slot = slots[idx + 1] if idx + 1 < len(slots) else slot + interval_hours * 3600.0
        expected.append((slot, next_slot))
    covered = 0
    missed: list[dict[str, Any]] = []
    for slot, next_slot in expected:
        if any(slot <= e["ts"] < next_slot for e in entries):
            covered += 1
        else:
            missed.append(
                {
                    "type": "missed_slot",
                    "slot": _now_iso(slot),
                    "expected_by": _now_iso(slot + grace),
                    **({"kind": kind_filter} if kind_filter else {}),
                }
            )
    fresh = bool(entries) and any(e["ts"] >= slots[-1] - 1.0 for e in entries if slots[-1] <= now_ts - grace) if slots else bool(entries)
    # Freshness specifically against the latest due slot.
    due_slots = [s for s in slots if s <= now_ts - grace]
    if due_slots:
        fresh = any(e["ts"] >= due_slots[-1] for e in entries)
    return {"expected": len(expected), "covered": covered, "missed": missed, "fresh": fresh}


def _parse_magpie_account_usd(stdout: str, primary_match: str) -> float | None:
    section = ""
    account_usd: float | None = None
    model_usd = 0.0
    saw_model = False
    match_low = primary_match.lower()
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        low = line.lower()
        if low == "accounts":
            section = "accounts"
            continue
        if low == "models":
            section = "models"
            continue
        if low in ("agents",) or low.startswith("sessions") or low.startswith("not through"):
            section = ""
            continue
        if section == "accounts" and low.startswith(match_low):
            m = USD_RE.search(line)
            if m:
                account_usd = (account_usd or 0.0) + float(m.group(1))
        elif section == "models" and low.startswith(match_low + "/"):
            m = USD_RE.search(line)
            if m:
                saw_model = True
                model_usd += float(m.group(1))
    if account_usd is not None:
        return round(account_usd, 3)
    if saw_model:
        return round(model_usd, 3)
    return None


_STALLED_THRESHOLD_RE = re.compile(r"阈值\s*([0-9]+(?:\.[0-9]+)?)h")
_OVER_THRESHOLD_RE = re.compile(r"超过\s*([0-9]+(?:\.[0-9]+)?)h")
_ISO_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?"
)


def _nonneg_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or val < 0:
        return None
    return val


def _workday_hours_between(start_ts: float, end_ts: float) -> float:
    """Elapsed Mon-Fri [10:00, 22:00) CST hours, matching detect_stalled_loops."""
    start = dt.datetime.fromtimestamp(start_ts, tz=CST)
    end = dt.datetime.fromtimestamp(end_ts, tz=CST)
    if end <= start:
        return 0.0
    total_s = 0.0
    day = start.date()
    while day <= end.date():
        if day.weekday() < 5:
            day_start = dt.datetime(
                day.year, day.month, day.day, WORKDAY_START_HOUR, tzinfo=CST
            )
            day_end = day_start + dt.timedelta(hours=WORKDAY_END_HOUR - WORKDAY_START_HOUR)
            lo = max(start, day_start)
            hi = min(end, day_end)
            if hi > lo:
                total_s += (hi - lo).total_seconds()
        day += dt.timedelta(days=1)
    return total_s / 3600.0


def _stalled_finding_due_at_last_run(
    finding: dict[str, Any], last_ts: float, now_ts: float, compare_max_age_s: float
) -> bool:
    """Whether a live stall finding was already provable at the latest canary run."""
    age_s = max(0.0, now_ts - last_ts)
    age_h = age_s / 3600.0
    rule = str(finding.get("rule") or "")
    reason = str(finding.get("reason") or "")
    # detect_stalled_loops rounds stagnant_hours to 0.1h (max 0.05h error).
    stagnant_hours = _nonneg_float(finding.get("stagnant_hours"))

    if rule == "wait_tag_expired":
        for raw_ts in reversed(_ISO_TS_RE.findall(reason)):
            until_ts = parse_iso_ts(raw_ts)
            if until_ts is not None:
                return until_ts <= last_ts
        return age_s <= compare_max_age_s

    if rule == "external_approval_sla_exceeded":
        last_dt = dt.datetime.fromtimestamp(last_ts, tz=CST)
        if (
            last_dt.weekday() >= 5
            or last_dt.hour < WORKDAY_START_HOUR
            or last_dt.hour >= WORKDAY_END_HOUR
        ):
            return False
        threshold_match = _OVER_THRESHOLD_RE.search(reason)
        if threshold_match is not None:
            threshold_h = float(threshold_match.group(1))
        elif EXTERNAL_APPROVAL_SLA_DEFAULT_THRESHOLD_H <= 0:
            return False
        else:
            threshold_h = EXTERNAL_APPROVAL_SLA_DEFAULT_THRESHOLD_H
        delta_wd_h = _workday_hours_between(last_ts, now_ts)
        workday_hours = _nonneg_float(finding.get("workday_hours"))
        workday_since_update = _nonneg_float(finding.get("workday_since_update"))
        if workday_hours is not None and workday_since_update is not None:
            return (
                workday_hours - delta_wd_h > threshold_h + STAGNANT_ROUNDING_TOLERANCE_H
                and workday_since_update - delta_wd_h
                > threshold_h + STAGNANT_ROUNDING_TOLERANCE_H
            )
        present = [v for v in (workday_hours, workday_since_update) if v is not None]
        if any(
            v - delta_wd_h <= threshold_h + STAGNANT_ROUNDING_TOLERANCE_H
            for v in present
        ):
            return False
        return age_s <= compare_max_age_s

    if rule == "stale_waiting_on_ready_upstream":
        threshold_match = _OVER_THRESHOLD_RE.search(reason)
        threshold_h = (
            float(threshold_match.group(1))
            if threshold_match
            else STALE_UPSTREAM_DEFAULT_THRESHOLD_H
        )
        if stagnant_hours is not None:
            return (stagnant_hours - age_h) > threshold_h + STAGNANT_ROUNDING_TOLERANCE_H
        return age_s <= compare_max_age_s

    if rule in STALLED_THRESHOLD_RULE_DEFAULTS_H:
        threshold_match = _STALLED_THRESHOLD_RE.search(reason)
        threshold_h = (
            float(threshold_match.group(1))
            if threshold_match
            else STALLED_THRESHOLD_RULE_DEFAULTS_H[rule]
        )
        if stagnant_hours is not None:
            return (stagnant_hours - age_h) > threshold_h + STAGNANT_ROUNDING_TOLERANCE_H
        return age_s <= compare_max_age_s

    return age_s <= compare_max_age_s


def probe_canary(
    runtime: dict[str, Any],
    spec: dict[str, Any],
    settings: dict[str, Any],
    now_ts: float,
    since_ts: float,
    runner: Callable[..., tuple[int, str, str]],
    env: dict[str, str],
) -> dict[str, Any]:
    issue_codes: list[str] = []
    issues: list[str] = []
    samples: list[dict[str, Any]] = []
    log_entries = [
        e for e in parse_log_entries(spec.get("log_file", "")) if e["head"].startswith("[cron_canary_gate]")
    ]
    effective_entries = [e for e in log_entries if "mode=dry-run" not in e["head"]]
    recent = [e for e in effective_entries if e["ts"] >= now_ts - 86400] or effective_entries[-10:]
    ok_count = 0
    error_entries: list[dict[str, Any]] = []
    for e in recent:
        fields = parse_fields(e["head"])
        has_err = any(line.strip().startswith("ERROR:") for line in e["lines"])
        if _parse_bool(fields.get("ok")) and not has_err:
            ok_count += 1
        else:
            error_entries.append({"type": "log_error", "ts": e["ts_str"], "line": e["head"][:200]})
    run_ok_rate = (ok_count / len(recent)) if recent else 0.0
    latest_log_ts = max((e["ts"] for e in effective_entries), default=None)
    live_entries = [e for e in log_entries if "mode=live" in e["head"]]
    live_runs_new = sum(1 for e in live_entries if e["ts"] > since_ts) if since_ts else 0
    last = effective_entries[-1] if effective_entries else None
    last_fields = parse_fields(last["head"]) if last else {}

    consecutive_errors = 0
    for e in reversed(recent or effective_entries):
        fields = parse_fields(e["head"])
        has_err = any(line.strip().startswith("ERROR:") for line in e["lines"])
        if _parse_bool(fields.get("ok")) and not has_err:
            break
        consecutive_errors += 1

    if not effective_entries:
        issue_codes.append("log_missing")
        issues.append("canary log missing or has no non-dry-run entries")
        samples.append({"type": "log_missing", "path": spec.get("log_file", "")})

    schedule = {
        "hours": settings["canary_windows"],
        "minute": 0,
        "grace_minutes": settings["canary_grace_minutes"],
        "interval_hours": settings["canary_window_hours"],
    }
    sched = _evaluate_schedule(effective_entries, schedule, now_ts)
    for item in sched["missed"]:
        samples.append(item)
    if sched["missed"]:
        issue_codes.append("missed_run")
        issues.append(f"{len(sched['missed'])} scheduled canary window(s) missed")
    if effective_entries and not sched["fresh"]:
        issue_codes.append("missed_run")
        issues.append("latest scheduled canary window has no fresh run")

    latest_ok = bool(last and _parse_bool(last_fields.get("ok")) and not any(
        line.strip().startswith("ERROR:") for line in last["lines"]
    ))
    if effective_entries and not latest_ok:
        issue_codes.append("last_run_not_ok")
        issues.append("latest canary run ok=False or contains errors")
        samples.append({"type": "last_run_not_ok", "ts": last["ts_str"], "line": last["head"][:200]})
    if error_entries:
        for item in error_entries[:5]:
            samples.append(item)
    if consecutive_errors >= 2:
        issue_codes.append("consecutive_errors")
        issues.append(f"{consecutive_errors} consecutive canary runs failed")

    anomalies: list[dict[str, Any]] = []
    compare_max_age_s = (
        max(
            0.0,
            float(
                settings.get(
                    "canary_live_compare_max_age_minutes",
                    DEFAULT_CANARY_LIVE_COMPARE_MAX_AGE_MINUTES,
                )
            ),
        )
        * 60.0
    )
    last_log_age_s = max(0.0, now_ts - last["ts"]) if last else 0.0
    last_log_age_minutes = round(last_log_age_s / 60.0, 1) if last else None
    live_compare_fresh = bool(last is not None and last_log_age_s <= compare_max_age_s)
    latest_stalled = _parse_int(last_fields.get("stalled")) if last_fields else 0
    latest_stalled_alert = _parse_bool(last_fields.get("stalled_alert_sent")) if last_fields else False
    latest_stalled_deduped = (
        _parse_bool(last_fields.get("stalled_alert_deduped")) if last_fields else False
    )
    latest_stalled_handled = latest_stalled_alert or latest_stalled_deduped
    latest_triggers = _parse_int(last_fields.get("triggers")) if last_fields else 0
    latest_alert_sent = _parse_bool(last_fields.get("canary_alert_sent")) if last_fields else False
    latest_spend = None
    if last:
        m = re.search(r"=\$([0-9]+(?:\.[0-9]+)?)", last["head"])
        if m:
            latest_spend = float(m.group(1))

    stall_script = settings.get("canary_stall_script") or ""
    stalled_live: int | None = None
    stalled_findings: list[Any] = []
    live_probe_errors: list[str] = []
    if stall_script:
        if not os.path.isfile(stall_script):
            detail = f"stall detector missing: {stall_script}"
            live_probe_errors.append(detail)
            samples.append({"type": "live_stalled_probe_error", "detail": detail[:200]})
        else:
            try:
                rc, out, err = runner([sys.executable or "python3", stall_script], timeout=60, env=env)
            except Exception as exc:  # noqa: BLE001
                rc, out, err = -1, "", str(exc)
            if rc != 0 or not out.strip():
                detail = (err or out).strip()[:200] or f"rc={rc}"
                live_probe_errors.append(f"stall detector failed: {detail}")
                samples.append({"type": "live_stalled_probe_error", "detail": detail})
            else:
                try:
                    payload = json.loads(out)
                    if isinstance(payload, dict) and payload.get("ok") is True:
                        stalled_findings = _list(payload.get("findings"))
                        stalled_live = len(stalled_findings)
                    else:
                        detail = "stall detector returned ok!=true"
                        live_probe_errors.append(detail)
                        samples.append({"type": "live_stalled_probe_error", "detail": detail})
                except Exception as exc:  # noqa: BLE001
                    detail = f"invalid JSON: {exc}"
                    live_probe_errors.append(f"stall detector invalid JSON: {exc}")
                    samples.append({"type": "live_stalled_probe_error", "detail": detail})
    due_stalled = 0
    deferred_stalled = 0
    log_stalled_unhandled = bool(last and latest_stalled > 0 and not latest_stalled_handled)
    if log_stalled_unhandled:
        item = {
            "type": "unreported_stalled",
            "reason": "log_stalled_unhandled",
            "live_stalled": stalled_live,
            "last_log_stalled": latest_stalled,
            "last_log_alert_sent": latest_stalled_alert,
            "last_log_alert_deduped": latest_stalled_deduped,
            "last_log_age_minutes": last_log_age_minutes,
        }
        anomalies.append(item)
        samples.append(item)
    elif stalled_live is not None and stalled_live > 0:
        if not last:
            due_stalled = stalled_live
            item = {
                "type": "unreported_stalled",
                "reason": "no_last_log",
                "live_stalled": stalled_live,
                "due_stalled": due_stalled,
                "last_log_stalled": latest_stalled,
                "last_log_alert_sent": latest_stalled_alert,
                "last_log_alert_deduped": latest_stalled_deduped,
                "last_log_age_minutes": None,
            }
            anomalies.append(item)
            samples.append(item)
        elif latest_stalled > 0 and latest_stalled_handled:
            pass
        else:
            due_findings = [
                f
                for f in stalled_findings
                if isinstance(f, dict)
                and _stalled_finding_due_at_last_run(f, last["ts"], now_ts, compare_max_age_s)
            ]
            if last_log_age_s <= compare_max_age_s:
                due_findings.extend(f for f in stalled_findings if not isinstance(f, dict))
            due_stalled = len(due_findings)
            deferred_stalled = max(0, stalled_live - due_stalled)
            if due_stalled > 0:
                item = {
                    "type": "unreported_stalled",
                    "reason": "live_stalled_unreported",
                    "live_stalled": stalled_live,
                    "due_stalled": due_stalled,
                    "last_log_stalled": latest_stalled,
                    "last_log_alert_sent": latest_stalled_alert,
                    "last_log_alert_deduped": latest_stalled_deduped,
                    "last_log_age_minutes": last_log_age_minutes,
                }
                anomalies.append(item)
                samples.append(item)

    magpie_cli = settings.get("canary_magpie") or ""
    spend_live: float | None = None
    spend_probe_error = ""
    if magpie_cli:
        window_hours = settings["canary_window_hours"]
        try:
            rc, out, err = runner([magpie_cli, "usage", "--last", f"{window_hours:g}h"], timeout=30, env=env)
        except Exception as exc:  # noqa: BLE001
            rc, out, err = -1, "", str(exc)
        if rc != 0 or not out.strip():
            spend_probe_error = (err or out).strip()[:200] or f"rc={rc}"
            live_probe_errors.append(f"usage command failed: {spend_probe_error}")
            samples.append({"type": "spend_probe_error", "detail": spend_probe_error})
        else:
            spend_live = _parse_magpie_account_usd(out, settings["canary_primary_pool_match"])
            if spend_live is None:
                spend_probe_error = "primary account spend not found in usage output"
                live_probe_errors.append(f"usage parse failed: {spend_probe_error}")
                samples.append({"type": "spend_probe_error", "detail": spend_probe_error})
    max_usd = float(settings["canary_max_usd"])
    spend_reported = latest_triggers > 0 and latest_alert_sent
    deferred_spend_usd: float | None = None
    log_spend_unreported = bool(
        last and latest_spend is not None and latest_spend > max_usd and not spend_reported
    )
    if log_spend_unreported:
        item = {
            "type": "unreported_spend",
            "reason": "log_spend_unreported",
            "live_spend_usd": spend_live,
            "max_usd": max_usd,
            "last_log_spend_usd": latest_spend,
            "last_log_triggers": latest_triggers,
            "last_log_alert_sent": latest_alert_sent,
            "last_log_age_minutes": last_log_age_minutes,
        }
        anomalies.append(item)
        samples.append(item)
    elif spend_live is not None and spend_live > max_usd:
        if not last:
            item = {
                "type": "unreported_spend",
                "reason": "no_last_log",
                "live_spend_usd": spend_live,
                "max_usd": max_usd,
                "last_log_spend_usd": latest_spend,
                "last_log_triggers": latest_triggers,
                "last_log_alert_sent": latest_alert_sent,
                "last_log_age_minutes": None,
            }
            anomalies.append(item)
            samples.append(item)
        elif not spend_reported:
            if last_log_age_s <= compare_max_age_s:
                item = {
                    "type": "unreported_spend",
                    "reason": "live_spend_unreported",
                    "live_spend_usd": spend_live,
                    "max_usd": max_usd,
                    "last_log_spend_usd": latest_spend,
                    "last_log_triggers": latest_triggers,
                    "last_log_alert_sent": latest_alert_sent,
                    "last_log_age_minutes": last_log_age_minutes,
                }
                anomalies.append(item)
                samples.append(item)
            else:
                deferred_spend_usd = spend_live
    if anomalies:
        issue_codes.append("unreported_anomaly")
        issues.append(f"{len(anomalies)} live anomaly(ies) not reported by latest canary run")
    if live_probe_errors:
        issue_codes.append("live_probe_failed")
        issues.append(f"live canary probe failed: {'; '.join(live_probe_errors[:3])}")

    covered = sched["covered"]
    if sched["expected"] == 0 and sched["fresh"] and effective_entries:
        covered = 1
    missed_slots = len(sched["missed"]) + (1 if effective_entries and not sched["fresh"] else 0)
    miss_count = missed_slots + len(anomalies) + (1 if effective_entries and not latest_ok else 0)
    if live_probe_errors:
        recall_pct = None
    elif covered + miss_count == 0:
        recall_pct = 100.0 if effective_entries else 0.0
    else:
        recall_pct = round(100.0 * covered / (covered + miss_count), 1)

    if consecutive_errors >= 2:
        status = "FAIL"
    elif issue_codes:
        status = "WARN"
    else:
        status = "PASS"

    spend_s = f"${spend_live:.2f}" if spend_live is not None else "N/A"
    stalled_s = str(stalled_live) if stalled_live is not None else "N/A"
    metric = (
        f"ok_rate={run_ok_rate * 100:.0f}% missed_slots={missed_slots} anomalies={len(anomalies)} "
        f"live_spend={spend_s} (max ${settings['canary_max_usd']:.0f}) live_stalled={stalled_s}"
    )
    return _result(
        status=status,
        recall_pct=recall_pct,
        miss_count=miss_count,
        samples=samples,
        effectiveness_metric=metric,
        run_ok_rate=run_ok_rate,
        issue_codes=issue_codes,
        issues=issues,
        live_runs_new=live_runs_new,
        last_log_ts=latest_log_ts,
        details={
            "missed_slots": missed_slots,
            "anomalies": len(anomalies),
            "live_spend_usd": spend_live,
            "live_stalled": stalled_live,
            "latest_log_ts": last["ts_str"] if last else None,
            "consecutive_errors": consecutive_errors,
            "live_probe_errors": live_probe_errors,
            "due_stalled": due_stalled,
            "deferred_stalled": deferred_stalled,
            "last_log_age_minutes": last_log_age_minutes,
            "live_compare_fresh": live_compare_fresh,
            "deferred_spend_usd": deferred_spend_usd,
        },
    )


def probe_patrol(
    runtime: dict[str, Any],
    spec: dict[str, Any],
    settings: dict[str, Any],
    now_ts: float,
    since_ts: float,
    runner: Callable[..., tuple[int, str, str]],
    env: dict[str, str],
    *,
    gate: bool,
) -> dict[str, Any]:
    log_entries = parse_log_entries(spec.get("log_file", ""))
    recent = [e for e in log_entries if e["ts"] >= now_ts - 86400] or log_entries[-48:]
    ok_count = 0
    error_entries: list[dict[str, Any]] = []
    woke = 0
    skipped = 0
    for e in recent:
        fields = parse_fields(e["head"])
        ok = _parse_bool(fields.get("ok"))
        errs = _parse_int(fields.get("errors"))
        decision = str(fields.get("decision") or "")
        is_error = (not ok) or errs > 0 or decision.upper() == "ERROR"
        if is_error:
            error_entries.append(
                {"type": "log_error", "ts": e["ts_str"], "line": e["head"][:200], "kind": fields.get("kind")}
            )
        else:
            ok_count += 1
        if gate:
            if _parse_bool(fields.get("dispatched")) or decision == "DISPATCH_STAGE2":
                woke += 1
            if decision == "SKIP":
                skipped += 1
        else:
            if _parse_bool(fields.get("woke_llm")) or _parse_bool(fields.get("sent")):
                woke += 1
            else:
                skipped += 1
    run_ok_rate = (ok_count / len(recent)) if recent else 0.0
    latest_log_ts = max((e["ts"] for e in log_entries), default=None)
    live_entries = [e for e in log_entries if "mode=live" in e["head"]]
    live_runs_new = sum(1 for e in live_entries if e["ts"] > since_ts) if since_ts else 0
    consecutive_errors = 0
    for e in reversed(recent or log_entries):
        fields = parse_fields(e["head"])
        ok = _parse_bool(fields.get("ok"))
        errs = _parse_int(fields.get("errors"))
        decision = str(fields.get("decision") or "")
        if ok and errs == 0 and decision.upper() != "ERROR":
            break
        consecutive_errors += 1

    issue_codes: list[str] = []
    issues: list[str] = []
    samples: list[dict[str, Any]] = []
    missed_slots: list[dict[str, Any]] = []
    if not log_entries:
        issue_codes.append("log_missing")
        issues.append(f"{spec['name']} log missing or empty")
        samples.append({"type": "log_missing", "path": spec.get("log_file", "")})
    else:
        schedule_cfg = settings["patrol_schedules"].get(spec["name"]) or settings["patrol_schedules"].get(spec["key"])
        if isinstance(schedule_cfg, dict) and "hours" not in schedule_cfg and any(
            isinstance(v, dict) for v in schedule_cfg.values()
        ):
            for kind_name, kind_sched in schedule_cfg.items():
                if not isinstance(kind_sched, dict):
                    continue
                sched = _evaluate_schedule(log_entries, kind_sched, now_ts, kind_filter=str(kind_name))
                missed_slots.extend(sched["missed"])
        elif isinstance(schedule_cfg, dict):
            sched = _evaluate_schedule(log_entries, schedule_cfg, now_ts)
            missed_slots.extend(sched["missed"])
        else:
            latest_age_h = (now_ts - latest_log_ts) / 3600.0 if latest_log_ts else 999.0
            if latest_age_h > 2.0:
                issue_codes.append("log_stale")
                issues.append(f"no {spec['name']} log entry for {latest_age_h:.1f}h")
                samples.append({"type": "log_stale", "age_hours": round(latest_age_h, 2)})
        if missed_slots:
            issue_codes.append("missed_run")
            issues.append(f"{len(missed_slots)} scheduled patrol slot(s) missed")
            samples.extend(missed_slots)
        if error_entries:
            issue_codes.append("log_errors")
            issues.append(f"{len(error_entries)} recent patrol error(s)")
            samples.extend(error_entries[:5])
        if consecutive_errors >= 2:
            issue_codes.append("consecutive_errors")
            issues.append(f"{consecutive_errors} consecutive patrol errors")

    if not log_entries:
        covered = 0
        miss_count = 1
    else:
        schedule_cfg = settings["patrol_schedules"].get(spec["name"]) or settings["patrol_schedules"].get(spec["key"])
        covered = 0
        if isinstance(schedule_cfg, dict) and "hours" not in schedule_cfg and any(
            isinstance(v, dict) for v in schedule_cfg.values()
        ):
            for kind_name, kind_sched in schedule_cfg.items():
                if isinstance(kind_sched, dict):
                    covered += _evaluate_schedule(log_entries, kind_sched, now_ts, kind_filter=str(kind_name))["covered"]
        elif isinstance(schedule_cfg, dict):
            covered = _evaluate_schedule(log_entries, schedule_cfg, now_ts)["covered"]
        else:
            covered = 1 if not issue_codes else 0
        miss_count = len(missed_slots) + len(error_entries)
        if covered == 0 and miss_count == 0:
            covered = 1
    recall_pct = 100.0 if covered + miss_count == 0 else round(100.0 * covered / (covered + miss_count), 1)

    if consecutive_errors >= 2:
        status = "FAIL"
    elif issue_codes:
        status = "WARN"
    else:
        status = "PASS"

    metric = (
        f"ok_rate={run_ok_rate * 100:.0f}% woke={woke} skipped={skipped} "
        f"errors={len(error_entries)} missed_slots={len(missed_slots)}"
    )
    return _result(
        status=status,
        recall_pct=recall_pct,
        miss_count=miss_count,
        samples=samples,
        effectiveness_metric=metric,
        run_ok_rate=run_ok_rate,
        issue_codes=issue_codes,
        issues=issues,
        live_runs_new=live_runs_new,
        last_log_ts=latest_log_ts,
        details={
            "recent_runs": len(recent),
            "woke": woke,
            "skipped": skipped,
            "error_entries": len(error_entries),
            "missed_slots": len(missed_slots),
            "consecutive_errors": consecutive_errors,
        },
    )


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                if "text" in item:
                    parts.append(str(item.get("text") or ""))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


HOOK_EXIT_CODE_PREFIX_RE = re.compile(r"^Exit code \d+\r?\n")


def _normalize_hook_body(stripped: str) -> str:
    return HOOK_EXIT_CODE_PREFIX_RE.sub("", stripped, count=1)


def _hook_bucket_stats(denied: int, truncated: int, escaped: int) -> dict[str, Any]:
    caught = denied + truncated
    oversized = caught + escaped
    if oversized > 0:
        recall = round(100.0 * caught / oversized, 2)
        escape_rate = round(100.0 * escaped / oversized, 2)
    else:
        recall = 100.0
        escape_rate = 0.0
    return {
        "denied": denied,
        "truncated": truncated,
        "caught": caught,
        "escaped": escaped,
        "oversized_total": oversized,
        "recall_pct": recall,
        "escape_rate_pct": escape_rate,
    }


def _tool_feature(name: str, tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return str(tool_input)[:160]
    if "command" in tool_input:
        return str(tool_input.get("command") or "")[:160]
    if "file_path" in tool_input:
        return str(tool_input.get("file_path") or "")[:160]
    if "path" in tool_input:
        return str(tool_input.get("path") or "")[:160]
    if "pattern" in tool_input:
        return f"{tool_input.get('pattern')} @ {tool_input.get('path', '')}"[:160]
    return json.dumps(tool_input, ensure_ascii=False)[:160]


def scan_hook_transcripts(
    projects_dir: str,
    window_hours: float,
    threshold_bytes: int,
    now_ts: float,
    since_ts: float = 0.0,
) -> dict[str, Any]:
    cutoff = now_ts - max(0.01, window_hours) * 3600.0
    empty_read = {**_hook_bucket_stats(0, 0, 0), "dup_denied": 0}
    empty_bash = _hook_bucket_stats(0, 0, 0)
    result: dict[str, Any] = {
        "files_scanned": 0,
        "total_results": 0,
        "oversized_total": 0,
        "new_oversized_samples": 0,
        "last_oversized_ts": None,
        "escape_count": 0,
        "other_escape_count": 0,
        "escape_rate_pct": 0.0,
        "coverage_pct": 100.0,
        "read": empty_read,
        "bash": empty_bash,
        "tool_counts": {},
        "top_escapes": [],
        "projects_dir_exists": bool(projects_dir) and os.path.isdir(projects_dir),
    }
    if not result["projects_dir_exists"]:
        return result
    files: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(projects_dir):
        for filename in filenames:
            if not filename.endswith(".jsonl"):
                continue
            path = os.path.join(dirpath, filename)
            try:
                st = os.stat(path)
            except OSError:
                continue
            if st.st_mtime >= cutoff - 300.0:
                files.append(path)
    result["files_scanned"] = len(files)
    escapes: list[dict[str, Any]] = []
    tool_counts: dict[str, int] = {}
    read_denied = read_dup_denied = read_escaped = 0
    bash_denied = bash_truncated = bash_escaped = 0
    other_escaped = 0
    new_oversized = 0
    last_oversized_ts: float | None = None
    for path in files:
        tool_uses: dict[str, tuple[str, Any]] = {}
        try:
            with open(path, "rb") as fh:
                for raw in fh:
                    m_ts = TRANSCRIPT_TS_RE.search(raw)
                    if not m_ts:
                        continue
                    ts = parse_iso_ts(m_ts.group(1).decode("utf-8", errors="replace"))
                    if ts is None or ts < cutoff - 300.0:
                        continue
                    try:
                        record = json.loads(raw)
                    except Exception:  # noqa: BLE001
                        continue
                    msg = _dict(record.get("message"))
                    content = msg.get("content")
                    if not isinstance(content, list):
                        continue
                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        btype = block.get("type")
                        if btype == "tool_use":
                            tid = str(block.get("id") or "")
                            if tid:
                                tool_uses[tid] = (str(block.get("name") or "unknown"), block.get("input"))
                        elif btype == "tool_result":
                            if ts < cutoff:
                                continue
                            result["total_results"] += 1
                            tid = str(block.get("tool_use_id") or "")
                            name, tool_input = tool_uses.get(tid, ("unknown", {}))
                            text = _content_text(block.get("content"))
                            body = _normalize_hook_body(text.lstrip())
                            size = len(text.encode("utf-8"))
                            # Recover tool name from bounded, anchored hook markers when tool_use fell before lookback.
                            if name == "unknown" and size <= threshold_bytes:
                                if body.startswith(("PreToolUse:Read hook error: [pre_read_guard]", "[pre_read_guard]")):
                                    name = "Read"
                                elif body.startswith(
                                    ("PreToolUse:Bash hook error: [pre_bash_guard]", "[pre_bash_guard] exit=", "[pre_bash_guard] 拦截")
                                ):
                                    name = "Bash"
                            tool_counts[name] = tool_counts.get(name, 0) + 1
                            escaped_now = False
                            oversized_now = False
                            if name == "Read":
                                if size <= threshold_bytes and body.startswith(
                                    ("PreToolUse:Read hook error: [pre_read_guard]", "[pre_read_guard]")
                                ):
                                    if "拦截同会话重复读取" in body or "本会话已读取" in body:
                                        read_dup_denied += 1
                                    else:
                                        read_denied += 1
                                        oversized_now = True
                                elif size > threshold_bytes:
                                    read_escaped += 1
                                    escaped_now = True
                                    oversized_now = True
                            elif name == "Bash":
                                if size <= threshold_bytes and body.startswith(
                                    ("PreToolUse:Bash hook error: [pre_bash_guard]", "[pre_bash_guard] 拦截")
                                ):
                                    bash_denied += 1
                                    oversized_now = True
                                elif size <= threshold_bytes and body.startswith("[pre_bash_guard] exit="):
                                    bash_truncated += 1
                                    oversized_now = True
                                elif size > threshold_bytes:
                                    bash_escaped += 1
                                    escaped_now = True
                                    oversized_now = True
                            elif size > threshold_bytes:
                                other_escaped += 1
                                escaped_now = True
                                oversized_now = True
                            if oversized_now:
                                if last_oversized_ts is None or ts > last_oversized_ts:
                                    last_oversized_ts = ts
                                if ts > since_ts:
                                    new_oversized += 1
                            if escaped_now:
                                escapes.append(
                                    {
                                        "type": "hook_escape",
                                        "tool": name,
                                        "size_bytes": size,
                                        "feature": _tool_feature(name, tool_input),
                                        "session_file": os.path.basename(path),
                                    }
                                )
        except OSError:
            continue
    read_stats = {**_hook_bucket_stats(read_denied, 0, read_escaped), "dup_denied": read_dup_denied}
    bash_stats = _hook_bucket_stats(bash_denied, bash_truncated, bash_escaped)
    result["read"] = read_stats
    result["bash"] = bash_stats
    result["tool_counts"] = tool_counts
    result["oversized_total"] = read_stats["oversized_total"] + bash_stats["oversized_total"]
    result["new_oversized_samples"] = new_oversized
    result["last_oversized_ts"] = last_oversized_ts
    result["other_escape_count"] = other_escaped
    result["escape_count"] = read_escaped + bash_escaped + other_escaped
    rates: list[float] = [b["escape_rate_pct"] for b in (read_stats, bash_stats) if b["oversized_total"] > 0]
    if other_escaped > 0 and result["total_results"] > 0:
        rates.append(round(100.0 * other_escaped / result["total_results"], 2))
    if rates:
        worst_esc = max(rates)
        result["escape_rate_pct"] = worst_esc
        result["coverage_pct"] = round(100.0 - worst_esc, 2)
    escapes.sort(key=lambda x: -int(x.get("size_bytes") or 0))
    result["top_escapes"] = escapes[:5]
    return result


def probe_hooks(
    runtime: dict[str, Any],
    spec: dict[str, Any],
    settings: dict[str, Any],
    now_ts: float,
    since_ts: float,
    runner: Callable[..., tuple[int, str, str]],
    env: dict[str, str],
) -> dict[str, Any]:
    scan = scan_hook_transcripts(
        settings["claude_projects_dir"],
        settings["hook_window_hours"],
        settings["hook_threshold_bytes"],
        now_ts,
        since_ts=since_ts,
    )
    issue_codes: list[str] = []
    issues: list[str] = []
    samples = list(scan["top_escapes"])
    if not scan["projects_dir_exists"]:
        issue_codes.append("projects_dir_missing")
        issues.append("transcript projects directory missing")
        samples.append({"type": "projects_dir_missing", "path": settings["claude_projects_dir"]})
    total = scan["total_results"]
    escape_count = scan["escape_count"]
    warn_pct = float(settings["hook_warn_pct"])
    fail_pct = float(settings["hook_fail_pct"])
    read_stats = scan["read"]
    bash_stats = scan["bash"]
    severity = 0  # 0=PASS, 1=WARN, 2=FAIL
    for label, stats in (("Read", read_stats), ("Bash", bash_stats)):
        if stats["oversized_total"] <= 0:
            continue
        esc_rate = stats["escape_rate_pct"]
        if esc_rate > fail_pct:
            severity = max(severity, 2)
            issues.append(
                f"{label} oversized recall {stats['recall_pct']:.1f}% "
                f"(escapes={stats['escaped']}/{stats['oversized_total']}) below fail floor {100.0 - fail_pct:g}%"
            )
        elif esc_rate > warn_pct:
            severity = max(severity, 1)
            issues.append(
                f"{label} oversized recall {stats['recall_pct']:.1f}% "
                f"(escapes={stats['escaped']}/{stats['oversized_total']}) below warn floor {100.0 - warn_pct:g}%"
            )
    other_esc = scan["other_escape_count"]
    if other_esc > 0 and total > 0:
        other_rate = 100.0 * other_esc / total
        if other_rate > fail_pct:
            severity = max(severity, 2)
            issues.append(
                f"other-tool >{settings['hook_threshold_bytes']}B escape rate {other_rate:.1f}% "
                f"({other_esc}/{total}) exceeds fail threshold {fail_pct:g}%"
            )
        elif other_rate > warn_pct:
            severity = max(severity, 1)
            issues.append(
                f"other-tool >{settings['hook_threshold_bytes']}B escape rate {other_rate:.1f}% "
                f"({other_esc}/{total}) exceeds warn threshold {warn_pct:g}%"
            )
    if severity > 0:
        issue_codes.append("hook_escape_spike")
    if severity == 2:
        status = "FAIL"
    elif severity == 1 or issue_codes:
        status = "WARN"
    else:
        status = "PASS"
    metric = (
        f"read_recall={read_stats['recall_pct']:.1f}% "
        f"({read_stats['caught']}/{read_stats['oversized_total']}, esc={read_stats['escaped']}) "
        f"bash_recall={bash_stats['recall_pct']:.1f}% "
        f"({bash_stats['caught']}/{bash_stats['oversized_total']}, "
        f"deny={bash_stats['denied']} trunc={bash_stats['truncated']} esc={bash_stats['escaped']}) "
        f"[>{settings['hook_threshold_bytes']}B, other_esc={other_esc}, files={scan['files_scanned']}]"
    )
    return _result(
        status=status,
        recall_pct=scan["coverage_pct"],
        miss_count=escape_count,
        samples=samples,
        effectiveness_metric=metric,
        run_ok_rate=1.0,
        issue_codes=issue_codes,
        issues=issues,
        live_runs_new=1 if scan["new_oversized_samples"] > 0 else 0,
        last_log_ts=scan["last_oversized_ts"],
        details={
            "files_scanned": scan["files_scanned"],
            "total_results": total,
            "oversized_total": scan["oversized_total"],
            "escape_count": escape_count,
            "other_escape_count": other_esc,
            "escape_rate_pct": scan["escape_rate_pct"],
            "coverage_pct": scan["coverage_pct"],
            "read": read_stats,
            "bash": bash_stats,
            "top_escapes": scan["top_escapes"],
            "tool_counts": scan["tool_counts"],
        },
    )


def _latest_expected_date(now_ts: float, hour: int, minute: int, grace_minutes: float) -> str:
    now_dt = dt.datetime.fromtimestamp(now_ts, tz=CST)
    cutoff = now_dt - dt.timedelta(minutes=grace_minutes)
    candidate = dt.datetime(cutoff.year, cutoff.month, cutoff.day, hour, minute, tzinfo=CST)
    if candidate > cutoff:
        candidate -= dt.timedelta(days=1)
    return candidate.strftime("%Y-%m-%d")


def _expected_slot_ts(expected_date: str, hour: int, minute: int) -> float:
    year, month, day = (int(part) for part in expected_date.split("-"))
    return dt.datetime(year, month, day, hour, minute, tzinfo=CST).timestamp()


def probe_daily_stage1(
    runtime: dict[str, Any],
    spec: dict[str, Any],
    settings: dict[str, Any],
    now_ts: float,
    since_ts: float,
    runner: Callable[..., tuple[int, str, str]],
    env: dict[str, str],
) -> dict[str, Any]:
    archive_dir = spec.get("archive_dir") or settings["archive_dir"]
    facts_dates: list[str] = []
    if archive_dir and os.path.isdir(archive_dir):
        try:
            for name in os.listdir(archive_dir):
                m = DAILY_FACTS_RE.match(name)
                if m:
                    facts_dates.append(m.group(1))
        except OSError:
            facts_dates = []
    latest_date = max(facts_dates) if facts_dates else None
    sched_hour = settings["stage1_schedule_hour"]
    sched_minute = settings["stage1_schedule_minute"]
    expected_date = _latest_expected_date(
        now_ts,
        sched_hour,
        sched_minute,
        settings["stage1_grace_minutes"],
    )
    facts_fresh = bool(latest_date and latest_date >= expected_date)
    receipt_date = latest_date or expected_date
    receipt_bots = settings["stage1_receipt_bots"]
    present_receipts: list[str] = []
    missing_receipts: list[str] = []
    for bot in receipt_bots:
        path = os.path.join(archive_dir, f"stage1-reply-{receipt_date}-{bot}.md")
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            present_receipts.append(bot)
        else:
            missing_receipts.append(bot)

    log_entries = [
        e for e in parse_log_entries(spec.get("log_file", "")) if "cron_daily_stage1" in e["head"]
    ]
    script_mtimes: list[float] = []
    for p in spec.get("paths") or []:
        if p and os.path.isfile(p):
            try:
                script_mtimes.append(os.path.getmtime(p))
            except OSError:
                pass
    script_cutover_ts = min(script_mtimes) if script_mtimes else None
    expected_slot_ts = _expected_slot_ts(expected_date, sched_hour, sched_minute)
    awaiting_first_run = (
        not log_entries
        and script_cutover_ts is not None
        and script_cutover_ts > expected_slot_ts
    )

    if awaiting_first_run:
        metric = (
            f"facts={latest_date or 'none'} fresh={'yes' if facts_fresh else 'no'}, "
            f"awaiting first scheduled run (installed after {expected_date} {sched_hour:02d}:{sched_minute:02d})"
        )
        return _result(
            status="pending",
            recall_pct=100.0,
            miss_count=0,
            samples=[],
            effectiveness_metric=metric,
            run_ok_rate=1.0,
            issue_codes=[],
            issues=[],
            live_runs_new=0,
            last_log_ts=None,
            details={
                "latest_facts_date": latest_date,
                "expected_date": expected_date,
                "receipt_bots": receipt_bots,
                "present_receipts": present_receipts,
                "missing_receipts": missing_receipts,
                "collect_failures": 0,
                "log_entries": 0,
                "awaiting_first_run": True,
            },
        )
    recent = [e for e in log_entries if e["ts"] >= now_ts - 2 * 86400] or log_entries[-5:]
    failure_entries: list[dict[str, Any]] = []
    ok_count = 0
    for e in recent:
        fields = parse_fields(e["head"])
        has_err = any(line.strip().startswith("ERROR:") for line in e["lines"])
        if _parse_bool(fields.get("ok")) and fields.get("collect") == "ok" and not has_err:
            ok_count += 1
        else:
            failure_entries.append(
                {"type": "collect_failure", "ts": e["ts_str"], "line": e["head"][:200]}
            )
    run_ok_rate = (ok_count / len(recent)) if recent else 0.0
    latest_log_ts = max((e["ts"] for e in log_entries), default=None)
    live_entries = [e for e in log_entries if "mode=live" in e["head"]]
    live_runs_new = sum(1 for e in live_entries if e["ts"] > since_ts) if since_ts else 0
    log_ok = bool(recent) and not failure_entries

    issue_codes: list[str] = []
    issues: list[str] = []
    samples: list[dict[str, Any]] = []
    if not latest_date:
        issue_codes.append("facts_missing")
        issues.append("no daily-facts-YYYY-MM-DD.md found")
        samples.append({"type": "facts_missing", "archive_dir": archive_dir})
    elif not facts_fresh:
        issue_codes.append("facts_stale")
        issues.append(f"latest daily facts {latest_date} older than expected {expected_date}")
        samples.append(
            {"type": "facts_stale", "latest_date": latest_date, "expected_date": expected_date}
        )
    if missing_receipts:
        issue_codes.append("missing_receipt")
        issues.append(
            f"stage1 receipt completeness {len(present_receipts)}/{len(receipt_bots)} "
            f"(missing: {', '.join(missing_receipts)})"
        )
        for bot in missing_receipts:
            samples.append(
                {
                    "type": "missing_receipt",
                    "bot": bot,
                    "date": receipt_date,
                    "expected_path": os.path.join(archive_dir, f"stage1-reply-{receipt_date}-{bot}.md"),
                }
            )
    if failure_entries:
        issue_codes.append("collect_failure")
        issues.append(f"{len(failure_entries)} recent stage1 collection/run failure(s)")
        samples.extend(failure_entries[:5])
    if not log_entries:
        issue_codes.append("log_missing")
        issues.append("stage1 cron log missing or empty")
        samples.append({"type": "log_missing", "path": spec.get("log_file", "")})

    total_components = 2 + len(receipt_bots)
    passed_components = (1 if facts_fresh else 0) + len(present_receipts) + (1 if log_ok else 0)
    recall_pct = round(100.0 * passed_components / total_components, 1) if total_components else 100.0
    miss_count = total_components - passed_components

    if failure_entries:
        status = "FAIL"
    elif issue_codes:
        status = "WARN"
    else:
        status = "PASS"
    metric = (
        f"facts={latest_date or 'none'} fresh={'yes' if facts_fresh else 'no'}, "
        f"receipts={len(present_receipts)}/{len(receipt_bots)}, "
        f"collect_failures={len(failure_entries)}, log={'ok' if log_ok else ('failed' if failure_entries else 'missing')}"
    )
    return _result(
        status=status,
        recall_pct=recall_pct,
        miss_count=miss_count,
        samples=samples,
        effectiveness_metric=metric,
        run_ok_rate=run_ok_rate,
        issue_codes=issue_codes,
        issues=issues,
        live_runs_new=live_runs_new,
        last_log_ts=latest_log_ts,
        details={
            "latest_facts_date": latest_date,
            "expected_date": expected_date,
            "receipt_bots": receipt_bots,
            "present_receipts": present_receipts,
            "missing_receipts": missing_receipts,
            "collect_failures": len(failure_entries),
            "log_entries": len(log_entries),
        },
    )


def probe_sync_setups(
    runtime: dict[str, Any],
    spec: dict[str, Any],
    settings: dict[str, Any],
    now_ts: float,
    since_ts: float,
    runner: Callable[..., tuple[int, str, str]],
    env: dict[str, str],
) -> dict[str, Any]:
    issue_codes: list[str] = []
    issues: list[str] = []
    samples: list[dict[str, Any]] = []
    log_entries = [
        e
        for e in parse_log_entries(spec.get("log_file", ""))
        if e["head"].startswith(SYNC_LOG_TAG_PREFIXES)
    ]
    # Dry-run lines are not live log evidence; drop them for health/log presence.
    non_dry_entries = [e for e in log_entries if not SYNC_DRY_RUN_RE.search(e["head"])]
    # Primary outcome lines: one per live run (lock-contention skips are not runs).
    run_entries = [
        e
        for e in non_dry_entries
        if not SYNC_LOCK_SKIP_RE.search(e["head"])
        and ("mode=live" in e["head"] or SYNC_RUN_RE.search(e["head"]))
    ]
    recent_runs = [e for e in run_entries if e["ts"] >= now_ts - 86400] or run_entries[-5:]
    recent_logs = [e for e in non_dry_entries if e["ts"] >= now_ts - 86400] or non_dry_entries[-5:]
    failure_entries: list[dict[str, Any]] = []
    ok_count = 0
    for e in recent_runs:
        if not SYNC_FAILURE_RE.search("\n".join(e["lines"])):
            ok_count += 1
    # Failure scan covers effective live log lines (including rollback/alert follow-ups).
    for e in recent_logs:
        if SYNC_FAILURE_RE.search("\n".join(e["lines"])):
            failure_entries.append({"type": "sync_failure", "ts": e["ts_str"], "line": e["head"][:200]})
    run_ok_rate = (ok_count / len(recent_runs)) if recent_runs else 0.0
    latest_log_ts = max((e["ts"] for e in non_dry_entries), default=None)
    live_runs_new = sum(1 for e in run_entries if e["ts"] > since_ts) if since_ts else 0

    drift_checked = False
    untracked = 0
    missing = 0
    changed = 0
    probe_error = ""
    repo = settings.get("sync_repo") or ""
    sync_script = settings.get("sync_script") or ""
    if repo and sync_script and os.path.isfile(sync_script):
        cmd = [
            sys.executable or "python3",
            sync_script,
            "--config",
            settings.get("sync_config") or "sync.config.local.json",
            "--check-drift",
            "--json",
        ]
        rc, out, err = runner(cmd, timeout=120, env=env)
        if rc not in (0, 1):
            probe_error = f"drift check rc={rc}: {(err or out).strip()[:200]}"
        else:
            try:
                report = json.loads(out)
                summary = _dict(report.get("summary"))
                untracked = _parse_int(summary.get("untracked"))
                missing = _parse_int(summary.get("missing"))
                changed = _parse_int(summary.get("changed"))
                drift_checked = True
            except Exception as exc:  # noqa: BLE001
                probe_error = f"drift check invalid JSON: {exc}"
        if probe_error:
            samples.append({"type": "drift_probe_error", "detail": probe_error})
    else:
        samples.append({"type": "drift_probe_skipped", "detail": "sync repo/script not configured"})
        issue_codes.append("config_missing")
        issues.append("sync drift check config missing (sync repo or sync script not configured/found)")

    if probe_error:
        issue_codes.append("probe_error")
        issues.append(probe_error[:240])
    if untracked > 0:
        issue_codes.append("untracked")
        issues.append(f"sync drift reports {untracked} untracked file(s)")
        samples.append({"type": "untracked", "count": untracked})
    if missing > 0:
        issue_codes.append("missing")
        issues.append(f"sync drift reports {missing} missing source(s)")
        samples.append({"type": "missing", "count": missing})
    if failure_entries:
        issue_codes.append("rollback_or_push_failure")
        issues.append(f"{len(failure_entries)} rollback/push failure record(s) in sync log")
        samples.extend(failure_entries[:5])
    if not non_dry_entries:
        samples.append({"type": "log_missing", "path": spec.get("log_file", "")})

    if drift_checked:
        components = [untracked == 0, missing == 0, not failure_entries]
        recall_pct = round(100.0 * sum(1 for c in components if c) / len(components), 1)
        miss_count = untracked + missing + len(failure_entries)
    elif probe_error:
        recall_pct = 0.0
        miss_count = 1
    elif not repo or not sync_script or not os.path.isfile(sync_script):
        recall_pct = None
        miss_count = len(failure_entries) + 1
    else:
        recall_pct = 100.0
        miss_count = len(failure_entries)

    if failure_entries:
        status = "FAIL"
    elif issue_codes:
        status = "WARN"
    else:
        status = "PASS"
    metric = (
        f"untracked={untracked} missing={missing} changed={changed} "
        f"log_failures={len(failure_entries)} log={'present' if non_dry_entries else 'missing'}"
    )
    return _result(
        status=status,
        recall_pct=recall_pct,
        miss_count=miss_count,
        samples=samples,
        effectiveness_metric=metric,
        run_ok_rate=run_ok_rate,
        issue_codes=issue_codes,
        issues=issues,
        live_runs_new=live_runs_new,
        last_log_ts=latest_log_ts,
        details={
            "drift_checked": drift_checked,
            "untracked": untracked,
            "missing": missing,
            "changed": changed,
            "log_failures": len(failure_entries),
            "log_present": bool(non_dry_entries),
        },
    )


PROBES = {
    "cleanup": probe_cleanup,
    "ci_watch": probe_ci_watch,
    "canary": probe_canary,
    "patrol_health": lambda *a, **kw: probe_patrol(*a, gate=False, **kw),
    "patrol_gate": lambda *a, **kw: probe_patrol(*a, gate=True, **kw),
    "hooks": probe_hooks,
    "daily_stage1": probe_daily_stage1,
    "sync_setups": probe_sync_setups,
}


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def compute_script_sha256(paths: list[str]) -> str:
    if not paths:
        return ""
    h = hashlib.sha256()
    for path in paths:
        try:
            data = Path(path).read_bytes()
        except OSError:
            return ""
        h.update(os.path.basename(path).encode("utf-8"))
        h.update(b"\0")
        h.update(data)
    return h.hexdigest()


def load_state(path: str) -> dict[str, Any]:
    if not path or not os.path.isfile(path):
        return {"version": STATE_VERSION, "scripts": {}, "alert_cooldowns": {}, "events": []}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {"version": STATE_VERSION, "scripts": {}, "alert_cooldowns": {}, "events": []}
    if not isinstance(data, dict):
        return {"version": STATE_VERSION, "scripts": {}, "alert_cooldowns": {}, "events": []}
    data.setdefault("version", STATE_VERSION)
    if not isinstance(data.get("scripts"), dict):
        data["scripts"] = {}
    if not isinstance(data.get("alert_cooldowns"), dict):
        data["alert_cooldowns"] = {}
    if not isinstance(data.get("events"), list):
        data["events"] = []
    return data


def save_state_atomic(path: str, state: dict[str, Any]) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".cron-effectiveness-state-", suffix=".json", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2, sort_keys=False)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _new_script_state(spec: dict[str, Any], sha: str, now_ts: float) -> dict[str, Any]:
    return {
        "status": "observing",
        "file_sha256": sha,
        "consecutive_pass_hours": 0,
        "observed_live_runs": 0,
        "observing_since_ts": now_ts,
        "last_observed_log_ts": None,
        "last_audit_at": None,
        "last_status": None,
        "last_metrics": None,
        "graduated_at": None,
        "policy": dict(spec["policy"]),
        "history": [],
    }


def _append_history(st: dict[str, Any], result: dict[str, Any], now_ts: float, now_iso: str) -> None:
    history = _list(st.get("history"))
    history.append(
        {
            "ts_epoch": now_ts,
            "ts": now_iso,
            "status": result["status"],
            "recall_pct": result.get("recall_pct"),
            "miss_count": result.get("miss_count"),
            "run_ok_rate": result.get("run_ok_rate"),
            "effectiveness_metric": result.get("effectiveness_metric"),
        }
    )
    st["history"] = history[-DEFAULT_HISTORY_LIMIT:]


def _skipped_graduated_result(spec: dict[str, Any], st: dict[str, Any], sha: str) -> dict[str, Any]:
    last = _dict(st.get("last_metrics"))
    return {
        "name": spec["name"],
        "state": "graduated",
        "sha256": sha,
        "run_ok_rate": last.get("run_ok_rate", 1.0),
        "effectiveness_metric": "graduated: sha unchanged (hourly probe skipped)",
        "recall_pct": last.get("recall_pct"),
        "miss_count": last.get("miss_count", 0),
        "samples": [],
        "status": last.get("status", "PASS"),
        "skipped": True,
        "issue_codes": [],
        "issues": [],
        "live_runs_new": 0,
        "last_log_ts": None,
        "details": {"graduated_at": st.get("graduated_at")},
    }


def run_audit(
    runtime: dict[str, Any],
    *,
    live: bool,
    now_ts: float | None = None,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> dict[str, Any]:
    settings = runtime["settings"]
    now = now_ts if now_ts is not None else time.time()
    now_iso = _now_iso(now)
    env = build_cron_env(runtime)
    state = load_state(settings["state_file"])
    scripts_state = state["scripts"]
    events: list[dict[str, Any]] = []
    newly_graduated: list[str] = []
    probe_results: list[dict[str, Any]] = []
    state_changed = False

    for spec in runtime["scripts"]:
        name = spec["name"]
        sha = compute_script_sha256(spec["paths"])
        st = scripts_state.get(name)
        if st is None:
            st = _new_script_state(spec, sha, now)
            scripts_state[name] = st
            state_changed = True
            events.append({"ts": now_iso, "type": "observe_started", "script": name, "sha256": sha})
        else:
            old_sha = str(st.get("file_sha256") or "")
            if old_sha and sha and old_sha != sha:
                old_status = str(st.get("status") or "observing")
                st["status"] = "observing"
                st["file_sha256"] = sha
                st["consecutive_pass_hours"] = 0
                st["observed_live_runs"] = 0
                st["observing_since_ts"] = now
                st["graduated_at"] = None
                st["last_status"] = None
                st["last_metrics"] = None
                state_changed = True
                events.append(
                    {
                        "ts": now_iso,
                        "type": "sha_changed_observe",
                        "script": name,
                        "old_sha256": old_sha,
                        "new_sha256": sha,
                        "previous_status": old_status,
                    }
                )
            elif sha and old_sha != sha:
                st["file_sha256"] = sha
                state_changed = True
            if st.get("status") not in ("observing", "graduated"):
                st["status"] = "observing"
                st["observing_since_ts"] = now
                st["consecutive_pass_hours"] = 0
                st["observed_live_runs"] = 0
                state_changed = True
        st["policy"] = dict(spec["policy"])

        graduated_recheck = False
        if st.get("status") == "graduated":
            if spec.get("probe") == "cleanup":
                health_recheck, health_reason = _cleanup_state_health_precheck(settings, now)
                if health_recheck:
                    graduated_recheck = True
                    events.append(
                        {
                            "ts": now_iso,
                            "type": "cleanup_health_recheck",
                            "script": name,
                            "reason": health_reason,
                        }
                    )
                else:
                    probe_results.append(_skipped_graduated_result(spec, st, sha))
                    continue
            else:
                probe_results.append(_skipped_graduated_result(spec, st, sha))
                continue

        since_candidates = [
            float(x)
            for x in (st.get("last_observed_log_ts"), st.get("observing_since_ts"))
            if isinstance(x, (int, float))
        ]
        since_ts = max(since_candidates) if since_candidates else now
        probe_fn = PROBES.get(spec["probe"])
        if probe_fn is None:
            result = _probe_error_result(ProbeError(f"unknown probe: {spec['probe']}"))
        else:
            try:
                result = probe_fn(runtime, spec, settings, now, since_ts, cmd_runner, env)
            except Exception as exc:  # noqa: BLE001
                result = _probe_error_result(exc)
        result["name"] = name
        result["state"] = "observing"
        result["sha256"] = sha
        result.setdefault("skipped", False)
        live_runs_new = int(result.pop("live_runs_new", 0) or 0)
        last_log_ts = result.pop("last_log_ts", None)
        if isinstance(last_log_ts, (int, float)):
            prev_ts = st.get("last_observed_log_ts")
            st["last_observed_log_ts"] = max(float(prev_ts), float(last_log_ts)) if isinstance(prev_ts, (int, float)) else float(last_log_ts)
        st["last_audit_at"] = now_iso
        st["last_status"] = result["status"]
        st["last_metrics"] = {
            "status": result["status"],
            "recall_pct": result.get("recall_pct"),
            "miss_count": result.get("miss_count"),
            "run_ok_rate": result.get("run_ok_rate"),
            "effectiveness_metric": result.get("effectiveness_metric"),
            "issue_codes": result.get("issue_codes", []),
        }
        _append_history(st, result, now, now_iso)
        state_changed = True
        if graduated_recheck:
            if result["status"] == "PASS":
                st["status"] = "graduated"
                result["state"] = "graduated"
            else:
                st["status"] = "observing"
                st["observing_since_ts"] = now
                st["consecutive_pass_hours"] = 0
                st["observed_live_runs"] = 0
                st["graduated_at"] = None
                result["state"] = "observing"
            probe_results.append(result)
            continue
        if result["status"] == "PASS":
            st["consecutive_pass_hours"] = _parse_int(st.get("consecutive_pass_hours")) + 1
            st["observed_live_runs"] = _parse_int(st.get("observed_live_runs")) + max(0, live_runs_new)
            policy = spec["policy"]
            if (
                st["consecutive_pass_hours"] >= _parse_int(policy.get("min_pass_hours"))
                and st["observed_live_runs"] >= _parse_int(policy.get("min_live_runs"))
            ):
                st["status"] = "graduated"
                st["graduated_at"] = now_iso
                newly_graduated.append(name)
                result["state"] = "graduated"
                result["graduated_now"] = True
                events.append(
                    {
                        "ts": now_iso,
                        "type": "graduated",
                        "script": name,
                        "consecutive_pass_hours": st["consecutive_pass_hours"],
                        "observed_live_runs": st["observed_live_runs"],
                    }
                )
        else:
            st["consecutive_pass_hours"] = 0
            st["observed_live_runs"] = 0
        probe_results.append(result)

    issues = [
        r
        for r in probe_results
        if r.get("state") == "observing" and r.get("status") in ("WARN", "FAIL") and not r.get("skipped")
    ]
    alert_required = bool(issues or newly_graduated)
    alert_signature = ""
    alert_components: list[str] = []
    if alert_required:
        for r in sorted(issues, key=lambda x: x["name"]):
            codes = ",".join(r.get("issue_codes") or []) or "issue"
            detail = str(r.get("alert_detail") or "")
            alert_components.append(f"{r['name']}:{r['status']}:{codes}" + (f":{detail}" if detail else ""))
        for name in sorted(newly_graduated):
            alert_components.append(f"graduate:{name}")
        alert_signature = hashlib.sha256("|".join(alert_components).encode("utf-8")).hexdigest()[:16]

    cooldowns = state["alert_cooldowns"]
    cooldown_hours = float(settings["alert_cooldown_hours"])
    alert_sent = False
    alert_deduped = False
    alert_preview = ""
    alert_error = ""
    if alert_required:
        alert_preview = build_alert_body(runtime, probe_results, issues, newly_graduated, now_iso)
        last_sent = _parse_float(cooldowns.get(alert_signature), 0.0)
        if last_sent and (now - last_sent) < cooldown_hours * 3600.0:
            alert_deduped = True
        elif live:
            sent, detail = send_handoff(
                runtime,
                env,
                issues,
                newly_graduated,
                alert_preview,
                cmd_runner,
            )
            alert_sent = sent
            if sent:
                cooldowns[alert_signature] = now
                state_changed = True
                events.append(
                    {
                        "ts": now_iso,
                        "type": "alert_sent",
                        "signature": alert_signature,
                        "components": alert_components,
                    }
                )
            else:
                alert_error = detail
                events.append(
                    {
                        "ts": now_iso,
                        "type": "alert_send_failed",
                        "signature": alert_signature,
                        "detail": detail,
                    }
                )
        # prune stale cooldowns
        cutoff = now - 7 * 86400
        for sig in list(cooldowns.keys()):
            if _parse_float(cooldowns.get(sig), 0.0) < cutoff:
                cooldowns.pop(sig, None)

    state["version"] = STATE_VERSION
    state["updated_at"] = now_iso
    if events:
        state["events"] = (_list(state.get("events")) + events)[-100:]

    overall = "ALERT" if issues or newly_graduated else "OK"
    report = {
        "ok": True,
        "mode": "live" if live else "dry-run",
        "timestamp": now_iso,
        "overall": overall,
        "scripts": probe_results,
        "issues": [
            {"name": r["name"], "status": r["status"], "issues": r.get("issues", [])} for r in issues
        ],
        "newly_graduated": newly_graduated,
        "events": events,
        "alert_required": alert_required,
        "alert_signature": alert_signature,
        "alert_components": alert_components,
        "alert_sent": alert_sent,
        "alert_deduped": alert_deduped,
        "alert_error": alert_error,
        "alert_preview": alert_preview if alert_required else "",
        "state_changed": state_changed,
    }
    if live:
        report["log_text"] = format_log_entry(report, verbose=False)
        if state_changed:
            save_state_atomic(settings["state_file"], state)
        write_log_if_needed(report["log_text"], settings["log_file"])
    if alert_error:
        report["ok"] = False
    return report


def build_alert_body(
    runtime: dict[str, Any],
    results: list[dict[str, Any]],
    issues: list[dict[str, Any]],
    newly_graduated: list[str],
    now_iso: str,
) -> str:
    settings = runtime["settings"]
    max_samples = int(settings["max_alert_samples"])
    lines: list[str] = [
        f"脚本效果审查报告（0-Token 小时审查，{now_iso}）",
        "",
    ]
    if issues:
        lines.append(f"## 异常脚本（{len(issues)}）")
        for r in sorted(issues, key=lambda x: x["name"]):
            recall = r.get("recall_pct")
            recall_s = f"{recall:.1f}%" if isinstance(recall, (int, float)) else "N/A"
            run_ok = r.get("run_ok_rate")
            run_ok_s = f"{run_ok * 100:.0f}%" if isinstance(run_ok, (int, float)) else "N/A"
            lines.append(f"### {r['name']} — {r['status']}")
            lines.append(
                f"- 效果命中率 recall={recall_s}；漏网 miss={r.get('miss_count', 0)}；"
                f"运行成功率 run_ok_rate={run_ok_s}"
            )
            lines.append(f"- 指标：{r.get('effectiveness_metric', '')}")
            for issue in r.get("issues") or []:
                lines.append(f"- 问题：{issue}")
            samples = r.get("samples") or []
            for sample in samples[:max_samples]:
                lines.append(f"  - 样本：{json.dumps(sample, ensure_ascii=False)[:320]}")
            if len(samples) > max_samples:
                lines.append(f"  - ... 其余 {len(samples) - max_samples} 条样本见台账日志")
            lines.append(f"- 建议修复方向：{suggest_fix(r)}")
            lines.append("")
    if newly_graduated:
        lines.append(f"## 稳定毕业（{len(newly_graduated)}）")
        for name in newly_graduated:
            lines.append(
                f"- {name}: 已稳定毕业、撤除小时观察，转入每日复盘抽检"
                "（源码 sha256 变化或 --observe 可自动/手动重开观察）"
            )
        lines.append("")
    lines.append("本报告由 cron-effectiveness-audit 自动发送；无异常时每小时仅写台账、不唤醒模型。")
    return "\n".join(lines) + "\n"


def suggest_fix(result: dict[str, Any]) -> str:
    codes = set(result.get("issue_codes") or [])
    name = result.get("name", "")
    tips: list[str] = []
    if "stale_residual" in codes:
        tips.append("检查清理保护红线（owner/自动化/open item/refused 原因）是否过保护，并复测残留对话清理")
    if "refused_zombie_24h" in codes:
        tips.append("排查超 24h 仍被拒绝关闭的僵尸对话，处理其未读消息/未答复请求或运行中 worker 后再让清理回收")
    if "mis_kill" in codes:
        tips.append("立即核查清理误杀 Home 或直接挂未结案 Item 的对话，收紧清理条件")
    if "hook_escape_spike" in codes:
        tips.append("为 Top 大输出工具补/扩降噪 Hook（spool 或切片读取），优先处理样本中的命令/文件")
    if "stale_watch" in codes:
        tips.append("检查滞留 watch 的轮询状态与超时告警，必要时手动清理或重注册")
    if "escape_automation" in codes:
        tips.append("禁用仍启用中的常规 CI --once 轮询自动化，统一改走 ci_watch 守护")
    if "log_errors" in codes or "consecutive_errors" in codes:
        tips.append("排查对应 cron 日志报错并修复后观察连续通过")
    if "missed_run" in codes or "log_stale" in codes:
        tips.append("核查 crontab 调度/时区/锁占用，补跑漏掉窗口并确认日志新鲜")
    if "unreported_anomaly" in codes:
        tips.append("核对实时 stalled/支出红线是否应由最近一轮门控告警，必要时补报或调整窗口")
    if "facts_missing" in codes or "facts_stale" in codes or "missing_receipt" in codes:
        tips.append("核对 Stage 1 事实包与三 Bot 回执文件是否按时落盘，修复采集或征集链路")
    if "collect_failure" in codes:
        tips.append("查看 Stage 1 采集失败原因并重跑")
    if "untracked" in codes or "missing" in codes or "rollback_or_push_failure" in codes:
        tips.append("核对同步清单与同步日志，处理未登记/缺失文件或回滚失败原因")
    if "probe_error" in codes:
        tips.append(f"检查 {name} 探针依赖的 CLI/文件是否可用")
    if not tips:
        tips.append("查看台账日志样本并修复对应异常")
    return "；".join(tips)


def send_handoff(
    runtime: dict[str, Any],
    env: dict[str, str],
    issues: list[dict[str, Any]],
    newly_graduated: list[str],
    body: str,
    runner: Callable[..., tuple[int, str, str]],
) -> tuple[bool, str]:
    settings = runtime["settings"]
    if issues:
        names = ",".join(sorted(r["name"] for r in issues))
        subject = f"脚本效果审查告警：{names}"
    else:
        subject = f"脚本稳定毕业汇总：{','.join(sorted(newly_graduated))}"
    fd, tmp_path = tempfile.mkstemp(prefix="orca_cron_effectiveness_", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        cmd = [
            settings["orca_bin"],
            "orchestration",
            "send",
            "--from",
            ORCA_FROM_HANDLE,
            "--to",
            settings["alert_target"],
            "--chat",
            "new",
            "--type",
            "handoff",
            "--subject",
            subject,
            "--body-file",
            tmp_path,
            "--json",
        ]
        rc, out, err = runner(cmd, timeout=30, env=env)
        if rc != 0:
            return False, f"rc={rc}: {(err or out).strip()[:300]}"
        try:
            parsed = json.loads(out) if out and out.strip() else None
        except Exception:  # noqa: BLE001
            parsed = None
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            return False, f"ok=false: {json.dumps(parsed, ensure_ascii=False)[:300]}"
        return True, out.strip()[:300]
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Reporting / status / admin
# ---------------------------------------------------------------------------


def format_log_entry(report: dict[str, Any], *, verbose: bool = False) -> str:
    results = report.get("scripts") or []
    observing = [r for r in results if r.get("state") == "observing" and not r.get("skipped")]
    pass_n = sum(1 for r in observing if r["status"] == "PASS")
    warn_n = sum(1 for r in observing if r["status"] == "WARN")
    fail_n = sum(1 for r in observing if r["status"] == "FAIL")
    lines = [
        f"[{report['timestamp']}] [{SOURCE_TAG}] mode={report['mode']} overall={report['overall']} "
        f"observing={sum(1 for r in results if r.get('state') == 'observing')} "
        f"graduated={sum(1 for r in results if r.get('state') == 'graduated')} "
        f"pass={pass_n} warn={warn_n} fail={fail_n} "
        f"alerts_sent={1 if report.get('alert_sent') else 0} "
        f"alert_deduped={1 if report.get('alert_deduped') else 0} "
        f"alert_required={1 if report.get('alert_required') else 0}"
    ]
    for r in results:
        recall = r.get("recall_pct")
        recall_s = f"{recall:.1f}%" if isinstance(recall, (int, float)) else "N/A"
        run_ok = r.get("run_ok_rate")
        run_ok_s = f"{run_ok * 100:.0f}%" if isinstance(run_ok, (int, float)) else "N/A"
        skipped_s = " skipped=sha_unchanged" if r.get("skipped") else ""
        lines.append(
            f"  - {r['name']}: state={r.get('state')} status={r['status']}{skipped_s} "
            f"recall={recall_s} miss={r.get('miss_count', 0)} run_ok={run_ok_s} "
            f"metric={r.get('effectiveness_metric', '')}"
        )
        if verbose:
            for issue in r.get("issues") or []:
                lines.append(f"      ISSUE: {issue}")
            for sample in r.get("samples") or []:
                lines.append(f"      SAMPLE: {json.dumps(sample, ensure_ascii=False)[:400]}")
    for ev in report.get("events") or []:
        if ev.get("type") in ("graduated", "sha_changed_observe", "observe_started"):
            lines.append(f"  EVENT {ev.get('type')} script={ev.get('script')}")
    if report.get("alert_error"):
        lines.append(f"  ERROR: alert send failed: {report['alert_error']}")
    if report.get("mode") == "dry-run" and report.get("alert_required"):
        lines.append(f"  ALERT_PREVIEW_SIGNATURE: {report.get('alert_signature')}")
        if verbose and report.get("alert_preview"):
            for line in report["alert_preview"].splitlines():
                lines.append(f"  | {line}")
    return "\n".join(lines) + "\n"


def build_status_report(runtime: dict[str, Any], now_ts: float | None = None) -> dict[str, Any]:
    settings = runtime["settings"]
    now = now_ts if now_ts is not None else time.time()
    state = load_state(settings["state_file"])
    scripts_state = state["scripts"]
    rows: list[dict[str, Any]] = []
    for spec in runtime["scripts"]:
        name = spec["name"]
        st = _dict(scripts_state.get(name))
        sha = compute_script_sha256(spec["paths"])
        history = [h for h in _list(st.get("history")) if isinstance(h, dict)]
        recent = [
            h
            for h in history
            if isinstance(h.get("ts_epoch"), (int, float)) and float(h["ts_epoch"]) >= now - 86400
        ]
        recalls = [float(h["recall_pct"]) for h in recent if isinstance(h.get("recall_pct"), (int, float))]
        misses = [int(h.get("miss_count") or 0) for h in recent]
        pass_count = sum(1 for h in recent if h.get("status") == "PASS")
        trend = "no_data"
        if len(misses) >= 2:
            mid = len(misses) // 2
            first_avg = sum(misses[:mid]) / max(1, mid)
            second_avg = sum(misses[mid:]) / max(1, len(misses) - mid)
            if second_avg < first_avg - 0.5:
                trend = "improving"
            elif second_avg > first_avg + 0.5:
                trend = "worsening"
            else:
                trend = "stable"
        elif misses:
            trend = "stable"
        last_metrics = _dict(st.get("last_metrics"))
        rows.append(
            {
                "name": name,
                "state": st.get("status") or "observing",
                "sha256": sha or st.get("file_sha256") or "",
                "consecutive_pass_hours": _parse_int(st.get("consecutive_pass_hours")),
                "observed_live_runs": _parse_int(st.get("observed_live_runs")),
                "last_status": st.get("last_status"),
                "last_checked_at": st.get("last_audit_at"),
                "graduated_at": st.get("graduated_at"),
                "policy": spec["policy"],
                "trend_24h": {
                    "samples": len(recent),
                    "pass_rate": round(pass_count / len(recent), 4) if recent else None,
                    "avg_recall_pct": round(sum(recalls) / len(recalls), 1) if recalls else None,
                    "min_recall_pct": round(min(recalls), 1) if recalls else None,
                    "miss_total": sum(misses) if misses else 0,
                    "miss_latest": misses[-1] if misses else None,
                    "miss_trend": trend,
                    "last_effectiveness_metric": last_metrics.get("effectiveness_metric"),
                    "last_run_ok_rate": last_metrics.get("run_ok_rate"),
                    "last_status": last_metrics.get("status"),
                },
            }
        )
    observing = sum(1 for r in rows if r["state"] == "observing")
    graduated = sum(1 for r in rows if r["state"] == "graduated")
    all_recalls = [
        r["trend_24h"]["avg_recall_pct"]
        for r in rows
        if isinstance(r["trend_24h"]["avg_recall_pct"], (int, float))
    ]
    summary = {
        "total": len(rows),
        "observing": observing,
        "graduated": graduated,
        "pass": sum(1 for r in rows if r.get("last_status") == "PASS"),
        "warn": sum(1 for r in rows if r.get("last_status") == "WARN"),
        "fail": sum(1 for r in rows if r.get("last_status") == "FAIL"),
        "avg_recall_pct_24h": round(sum(all_recalls) / len(all_recalls), 1) if all_recalls else None,
        "miss_total_24h": sum(r["trend_24h"]["miss_total"] for r in rows),
    }
    return {
        "ok": True,
        "mode": "status",
        "generated_at": _now_iso(now),
        "state_file": settings["state_file"],
        "summary": summary,
        "scripts": rows,
    }


def format_status_text(report: dict[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        f"脚本效果观察状态（{report['generated_at']}）",
        f"- 总计 {summary['total']}：observing={summary['observing']} graduated={summary['graduated']} "
        f"PASS={summary['pass']} WARN={summary['warn']} FAIL={summary['fail']} "
        f"24h avg recall={summary['avg_recall_pct_24h']} miss_total={summary['miss_total_24h']}",
    ]
    for row in report["scripts"]:
        t = row["trend_24h"]
        recall_s = f"{t['avg_recall_pct']:.1f}%" if isinstance(t.get("avg_recall_pct"), (int, float)) else "N/A"
        lines.append(
            f"- {row['name']}: state={row['state']} last={row['last_status']} "
            f"pass_hours={row['consecutive_pass_hours']} live_runs={row['observed_live_runs']} "
            f"24h_recall={recall_s} miss_total={t['miss_total']} trend={t['miss_trend']} "
            f"metric={t.get('last_effectiveness_metric') or '-'}"
        )
    return "\n".join(lines) + "\n"


def handle_admin(
    runtime: dict[str, Any],
    *,
    observe: str | None,
    graduate: str | None,
    live: bool,
    now_ts: float | None = None,
) -> tuple[int, dict[str, Any]]:
    settings = runtime["settings"]
    now = now_ts if now_ts is not None else time.time()
    now_iso = _now_iso(now)
    by_name = {spec["name"]: spec for spec in runtime["scripts"]}
    target_name = observe or graduate
    if target_name not in by_name:
        return 2, {
            "ok": False,
            "error": f"unknown script: {target_name}",
            "scripts": sorted(by_name.keys()),
        }
    spec = by_name[target_name]
    state = load_state(settings["state_file"])
    st = _dict(state["scripts"].get(target_name))
    sha = compute_script_sha256(spec["paths"])
    if not st:
        st = _new_script_state(spec, sha, now)
    action = "observe" if observe else "graduate"
    if action == "observe":
        st["status"] = "observing"
        st["consecutive_pass_hours"] = 0
        st["observed_live_runs"] = 0
        st["observing_since_ts"] = now
        st["graduated_at"] = None
        st["last_status"] = None
        st["last_metrics"] = None
        event = {"ts": now_iso, "type": "manual_observe", "script": target_name}
    else:
        st["status"] = "graduated"
        st["graduated_at"] = now_iso
        event = {"ts": now_iso, "type": "manual_graduate", "script": target_name}
    st["file_sha256"] = sha or st.get("file_sha256") or ""
    st["policy"] = dict(spec["policy"])
    state["scripts"][target_name] = st
    state["version"] = STATE_VERSION
    state["updated_at"] = now_iso
    state["events"] = (_list(state.get("events")) + [event])[-100:]
    log_text = (
        f"[{now_iso}] [{SOURCE_TAG}] mode={'live' if live else 'dry-run'} admin={action} "
        f"script={target_name} status={st['status']} sha256={st['file_sha256'][:12]}\n"
    )
    if live:
        save_state_atomic(settings["state_file"], state)
        write_log_if_needed(log_text, settings["log_file"])
    return 0, {
        "ok": True,
        "mode": "live" if live else "dry-run",
        "action": action,
        "script": target_name,
        "state": st["status"],
        "sha256": st["file_sha256"],
        "log_text": log_text,
        "applied": bool(live),
    }


def write_log_if_needed(text: str, log_file: str) -> None:
    if not log_file:
        return
    os.makedirs(os.path.dirname(log_file) or ".", exist_ok=True)
    try:
        stdout_stat = os.fstat(sys.stdout.fileno())
        if os.path.exists(log_file):
            log_stat = os.stat(log_file)
            if (stdout_stat.st_dev, stdout_stat.st_ino) == (log_stat.st_dev, log_stat.st_ino):
                return
    except Exception:
        pass
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(text)


def _acquire_lock(lock_file: str):
    try:
        os.makedirs(os.path.dirname(lock_file) or "/tmp", exist_ok=True)
        handle = open(lock_file, "a+", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return None, f"cannot open lock {lock_file}: {exc}"
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return False, "locked"
    except Exception as exc:  # noqa: BLE001
        handle.close()
        return None, f"cannot acquire lock: {exc}"
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
    except Exception:
        pass
    return handle, ""


def _release_lock(handle) -> None:
    if not handle:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="Read-only preview (default)")
    mode_group.add_argument("--live", action="store_true", help="Write state/log and send handoff on issues")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    parser.add_argument("--verbose", action="store_true", help="Include issue/sample details in text output")
    parser.add_argument("--status", action="store_true", help="Read-only observation status summary")
    admin_group = parser.add_mutually_exclusive_group()
    admin_group.add_argument("--observe", metavar="SCRIPT", help="Manually re-open hourly observation for SCRIPT")
    admin_group.add_argument("--graduate", metavar="SCRIPT", help="Manually graduate SCRIPT (hourly probe off)")
    parser.add_argument("--window-hours", type=float, default=None, help="Hook transcript lookback window in hours")
    parser.add_argument("--hook-threshold-bytes", type=int, default=None, help="Hook large-output threshold bytes")
    parser.add_argument("--cleanup-idle-hours", type=float, default=None, help="Stale residual idle threshold hours")
    parser.add_argument("--state-file", default=None)
    parser.add_argument("--log-file", default=None)
    parser.add_argument("--lock-file", default=None)
    args = parser.parse_args(argv)
    live = bool(args.live)

    profile = load_profile()
    runtime = resolve_runtime(profile, args)
    settings = runtime["settings"]

    if args.status:
        if args.observe or args.graduate:
            sys.stderr.write("--status cannot be combined with --observe/--graduate\n")
            return 2
        report = build_status_report(runtime)
        if args.json:
            sys.stdout.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stdout.write(format_status_text(report))
        return 0

    if args.observe or args.graduate:
        lock_handle = None
        if live:
            lock_handle, lock_err = _acquire_lock(settings["lock_file"])
            if lock_handle is False:
                msg = f"[{_now_iso()}] [{SOURCE_TAG}] skipped: another instance holds {settings['lock_file']}\n"
                sys.stdout.write(msg)
                write_log_if_needed(msg, settings["log_file"])
                return 0
            if lock_handle is None:
                sys.stderr.write(f"{lock_err}\n")
                return 1
        try:
            rc, payload = handle_admin(
                runtime,
                observe=args.observe,
                graduate=args.graduate,
                live=live,
            )
        finally:
            _release_lock(lock_handle)
        if rc != 0:
            sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")
            return rc
        if args.json:
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stdout.write(payload["log_text"])
        return 0

    lock_handle = None
    if live:
        lock_handle, lock_err = _acquire_lock(settings["lock_file"])
        if lock_handle is False:
            msg = f"[{_now_iso()}] [{SOURCE_TAG}] skipped: another instance holds {settings['lock_file']}\n"
            sys.stdout.write(msg)
            write_log_if_needed(msg, settings["log_file"])
            return 0
        if lock_handle is None:
            sys.stderr.write(f"{lock_err}\n")
            return 1
    try:
        report = run_audit(runtime, live=live)
    finally:
        _release_lock(lock_handle)
    if args.json:
        printable = {k: v for k, v in report.items() if k != "log_text"}
        sys.stdout.write(json.dumps(printable, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(format_log_entry(report, verbose=args.verbose))
    return 0 if report.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
