#!/usr/bin/env python3
"""Zero-token 4-hour canary calibration cron gate.


Features:
  - Explicit cron-safe PATH & ORCA_CLI_COMMAND setup
  - Non-blocking flock re-entrancy guard
  - Runs calibrate_canary.py
  - Evaluates the 4 canary alert categories:
      1) Rollback redlines: 4h cache hit <90% (calls >=50), or any (model, effort) error rate >3% (calls >=20)
      2) G1-G4 promotion thresholds reached (deduplicated against patrol: tags)
      3) primary-pool 4h spend > $15/4h
      4) Observation window expired (>= 2026-12-29 22:00 CST)
      5) A1 0-Token breaker (review_launch/a1_dpsk_prep telemetry, independent of
         observation-window expiry): 4h calls>=5 & fallback>20%, or >=2 same-day
         fallback timeouts with timeout>=90s
  - Sends ONE concise structured alert to utility Home ONLY when >=1 canary redline hits;
    otherwise logs silently to memory/archive/cron-canary.log and exits 0 (0 Token).
  - Keyed alerts (observation expiry + A1 breaker) are deduplicated only after a
    successful real send; failed sends leave state untouched so the next run retries.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import fcntl
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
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
_CFG = _PROFILE.get("canary") if isinstance(_PROFILE.get("canary"), dict) else {}
_BOTS_MAP = _PROFILE.get("bots") if isinstance(_PROFILE.get("bots"), dict) else {}

HOME = str(_PROFILE.get("home") or os.path.expanduser("~"))
ORCA_ROOT = os.environ.get("ORCA_ROOT") or str(_PROFILE.get("orca_root") or os.path.join(HOME, ".orca"))
UTILITY_BOT_DIR = os.environ.get("ORCA_UTILITY_BOT_DIR") or str(_PROFILE.get("utility_bot_dir") or os.path.join(ORCA_ROOT, "bots", "utility"))
DEFAULT_LOG_FILE = os.environ.get(
    "ORCA_CANARY_GATE_LOG",
    str(_CFG.get("log_file") or os.path.join(UTILITY_BOT_DIR, "memory", "archive", "cron-canary.log")),
)
DEFAULT_LOCK_FILE = "/tmp/orca-cron-canary-gate.lock"
CALIBRATE_SCRIPT = os.environ.get(
    "CALIBRATE_CANARY_SCRIPT",
    str(_CFG.get("calibrate_script") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibrate_canary.py")),
)
SOURCE_TAG = str(_CFG.get("source_tag") or "cron_canary_gate.py")
UTILITY_BOT = str(_BOTS_MAP.get("utility") or "utility")
UTILITY_ADDR = f"bot:{UTILITY_BOT}"
PRIMARY_POOL_MATCH = str(_CFG.get("primary_pool_match") or "primary-pool")
METRIC_KEY = str(_CFG.get("metric_key") or "primaryPoolUsd4h")
SPEND_CATEGORY = str(_CFG.get("spend_category") or "primary_pool_spend")
SPEND_LABEL = str(_CFG.get("spend_label") or "primary-pool")
LOG_METRIC_LABEL = str(_CFG.get("log_metric_label") or "primary_pool_4h")
CALIBRATE_ARGS = list(_CFG.get("calibrate_args") if isinstance(_CFG.get("calibrate_args"), list) else ["--verbose"])
ORCA_FROM_HANDLE = "cron-canary-gate"
BACKGROUND_SENDER = "orca:background-tasks"
ORCA_CALLER_IDENTITY_ENV_KEYS = frozenset({
    "ORCA_AGENT_SESSION_ID",
    "ORCA_SESSION_ID",
    "ORCA_TERMINAL_HANDLE",
    "ORCA_AGENT_PANE",
    "ORCA_PANE_KEY",
    "ORCA_AGENT_LAUNCH",
    "ORCA_AGENT_LAUNCH_TOKEN",
    "ORCA_AGENT_SESSION_TOOL_TOKEN",
    "ORCA_SHARED_TOOL_PROCESS_PROVIDER",
    "HERMES_SESSION_ID",
    "HERMES_SESSION_CHAT_ID",
    "ORCA_STRUCTURED_SESSION",
    "ORCA_BOT_TOOLS_TOKEN",
    "ORCA_CHAT_SCRATCH_DIR",
    "CLAUDECODE",
})
ORCA_CALLER_IDENTITY_ENV_PREFIXES = ("CLAUDE_CODE_",)
A1_COMPONENT = "review_launch"
A1_ACTION = "a1_dpsk_prep"
A1_MIN_CALLS = 5
A1_MAX_FALLBACK_RATIO = 0.20
A1_TIMEOUT_MIN_SEC = 90.0
A1_TIMEOUT90_MIN_COUNT = 2
A1_ELIGIBLE_STATUSES = frozenset({"ok", "shadow", "fallback"})

CST = dt.timezone(dt.timedelta(hours=8))


def _parse_obs_end(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    try:
        return dt.datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
    except ValueError:
        return None


OBS_END_CST = _parse_obs_end(_CFG.get("obs_end") or os.environ.get("CANARY_OBS_END"))



def _parse_window_hours(args: list[Any]) -> float:
    hours = 4.0
    for i, arg in enumerate(args):
        val: Any = None
        if arg == "--hours" and i + 1 < len(args):
            val = args[i + 1]
        elif isinstance(arg, str) and arg.startswith("--hours="):
            val = arg.split("=", 1)[1]
        if val is not None:
            try:
                parsed = float(val)
                if parsed > 0:
                    hours = parsed
            except (TypeError, ValueError):
                pass
    return hours


A1_WINDOW_HOURS = _parse_window_hours(CALIBRATE_ARGS)

CACHE_HIT_MIN_PCT = 90.0
CACHE_HIT_MIN_CALLS = 50
ERR_RATE_MAX_PCT = 3.0
ERR_RATE_MIN_CALLS = 20
PRIMARY_POOL_4H_MAX_USD = float(_CFG.get("max_usd") if _CFG.get("max_usd") is not None else 15.0)

# G1-G4 promotion thresholds per shared-rules/model-tier-table.md
G_THRESHOLDS = {
    "G1": {"min_total": 6, "min_arms": 1, "min_per_arm": 0},
    "G2": {"min_total": 10, "min_arms": 1, "min_per_arm": 0},
    "G3": {"min_total": 16, "min_arms": 2, "min_per_arm": 8},
    "G4": {"min_total": 6, "min_arms": 2, "min_per_arm": 1},
}


def _parse_graduated_buckets(raw: Any) -> frozenset[str]:
    items = raw.split(",") if isinstance(raw, str) else (raw if isinstance(raw, list) else ())
    return frozenset(b.strip().upper() for b in items if isinstance(b, str) and b.strip())

_ENV_GRADUATED = os.environ.get("CANARY_GRADUATED_BUCKETS")
GRADUATED_BUCKETS = _parse_graduated_buckets(_ENV_GRADUATED if _ENV_GRADUATED is not None else _CFG.get("graduated_buckets"))

SAFE_PATH_DIRS = [
    os.path.join(ORCA_ROOT, "cli", "bin"),
    os.path.join(HOME, ".local", "bin"),
    os.path.join(HOME, ".local", "lib", "node", "bin"),
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
]

NOW_HEADER_RE = re.compile(
    r"NOW=(?P<now>\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+WINDOW_4H_CALLS=(?P<calls>\d+)\s+HIT=(?P<hit>[0-9.]+)%"
)
MODEL_LINE_RE = re.compile(
    r"^-\s+(?P<model>\S+)\s+\[(?P<effort>[^\]]+)\]:\s+calls=(?P<calls>\d+)\s+err=(?P<err>\d+)\s+"
    r"sess=(?P<sess>\d+)\s+hit=(?P<hit>[0-9.]+)%\s+ttft_p50=(?P<ttft>[0-9.]+)s"
)
TAG_LINE_RE = re.compile(
    r"^-\s+(?P<prefix>patrol:)?\[tier:(?P<tier>[^|\]]+)\|bucket:(?P<bucket>[^|\]]+)\|m:(?P<arm>[^\]]+)\]:\s*(?P<count>\d+)"
)
MAGPIE_CSV_REQUIRED_COLUMNS = ("provider", "cost_usd")
MAGPIE_CSV_TIMEOUT_SEC = 20
MAGPIE_CSV_LAST = f"{A1_WINDOW_HOURS:g}h"


def _resolve_magpie_bin(env: dict[str, str]) -> str | None:
    candidates = [
        env.get("MAGPIE_CLI"),
        _CFG.get("magpie"),
        shutil.which("magpie", path=env.get("PATH")),
        shutil.which("magpie.com", path=env.get("PATH")),
    ]
    for cand in candidates:
        if isinstance(cand, str) and cand.strip():
            return cand.strip()
    return None


def parse_magpie_usage_csv(csv_text: str) -> dict[str, Any]:
    """Parse ``magpie usage --csv`` strictly by header/column names."""
    if not csv_text or not csv_text.strip():
        raise ValueError("magpie usage --csv returned empty output")
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff")))
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("magpie usage --csv returned empty output")
    columns = [c.strip() for c in header]
    if not columns or any(not c for c in columns):
        raise ValueError("magpie usage --csv returned malformed header")
    if len(set(columns)) != len(columns):
        raise ValueError("magpie usage --csv returned duplicate header columns")
    missing = [c for c in MAGPIE_CSV_REQUIRED_COLUMNS if c not in columns]
    if missing:
        raise ValueError(f"magpie usage --csv missing required columns: {','.join(missing)}")
    prov_idx = columns.index("provider")
    cost_idx = columns.index("cost_usd")
    rows = 0
    cost_rows = 0
    empty_cost_rows = 0
    matched_rows = 0
    total = 0.0
    for line_no, row in enumerate(reader, start=2):
        if not row or all(not c.strip() for c in row):
            continue
        if len(row) != len(columns):
            raise ValueError(f"magpie usage --csv malformed row {line_no}: expected {len(columns)} columns, got {len(row)}")
        rows += 1
        is_match = row[prov_idx].strip() == PRIMARY_POOL_MATCH
        if is_match:
            matched_rows += 1
        raw_cost = row[cost_idx].strip()
        if raw_cost == "":
            empty_cost_rows += 1
            continue
        try:
            cost = float(raw_cost)
        except ValueError:
            raise ValueError(f"magpie usage --csv invalid cost_usd at row {line_no}: {raw_cost!r}")
        if cost != cost or cost in (float("inf"), float("-inf")) or cost < 0:
            raise ValueError(f"magpie usage --csv invalid cost_usd at row {line_no}: {raw_cost!r}")
        cost_rows += 1
        if is_match:
            total += cost
    if rows == 0:
        raise ValueError("magpie usage --csv returned no data rows")
    return {
        "primaryUsd": round(total, 3),
        "rows": rows,
        "costRows": cost_rows,
        "emptyCostRows": empty_cost_rows,
        "matchedRows": matched_rows,
        "columns": columns,
    }


def run_cmd_default(
    cmd: list[str],
    timeout: int = 90,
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


def read_magpie_primary_usd(
    env: dict[str, str],
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> dict[str, Any]:
    """Read-only ``magpie usage --csv`` numeric aggregation (never edits quota/fees)."""
    magpie_bin = _resolve_magpie_bin(env)
    if not magpie_bin:
        raise RuntimeError("magpie CLI not found (MAGPIE_CLI/magpie/magpie.com)")
    cmd = [magpie_bin, "usage", "--csv", "--last", MAGPIE_CSV_LAST]
    rc, out, err = cmd_runner(cmd, timeout=MAGPIE_CSV_TIMEOUT_SEC, env=env)
    if rc != 0:
        raise RuntimeError(f"magpie usage --csv failed rc={rc}: {(err or out).strip()[:200]}")
    parsed = parse_magpie_usage_csv(out)
    parsed["command"] = cmd
    return parsed


def build_cron_env(strip_session_id: bool = True) -> dict[str, str]:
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
            if key in ORCA_CALLER_IDENTITY_ENV_KEYS or key.startswith(ORCA_CALLER_IDENTITY_ENV_PREFIXES):
                env.pop(key, None)
    return env


def get_orca_bin(env: dict[str, str]) -> str:
    return env.get("ORCA_CLI_COMMAND") or os.path.join(ORCA_ROOT, "cli", "bin", "orca")


def parse_canary_output(stdout: str) -> dict[str, Any]:
    """Parse structured text emitted by calibrate_canary.py."""
    if not stdout or not stdout.strip():
        raise RuntimeError("calibrate_canary.py returned empty stdout")

    parsed: dict[str, Any] = {
        "status": None,
        "now": None,
        "windowCalls": None,
        "overallHitPct": None,
        "rawAlerts": [],
        "models": [],
        "buckets": {},
        METRIC_KEY: None,
    }

    section = "header"

    # Deduplicate non-patrol vs patrol counts per (bucket, arm)
    bucket_arms: dict[str, dict[str, dict[str, int]]] = defaultdict(
        lambda: defaultdict(lambda: {"direct": 0, "patrol": 0})
    )

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("STATUS="):
            parsed["status"] = line.split("=", 1)[1].strip()
            continue
        m_now = NOW_HEADER_RE.match(line)
        if m_now:
            parsed["now"] = m_now.group("now")
            parsed["windowCalls"] = int(m_now.group("calls"))
            parsed["overallHitPct"] = float(m_now.group("hit"))
            continue

        if line == "ALERTS:":
            section = "alerts"
            continue
        if line == "BY_MODEL_EFFORT_4H:":
            section = "models"
            continue
        if line == "CANARY_TAGS:":
            section = "tags"
            continue
        if line == "MAGPIE_4H:":
            section = "magpie_4h"
            continue
        if line == "MAGPIE_QUOTAS:":
            section = "magpie_quotas"
            continue

        if not line:
            continue

        if section == "alerts" and line.startswith("- "):
            parsed["rawAlerts"].append(line[2:].strip())
        elif section == "models":
            mm = MODEL_LINE_RE.match(line)
            if mm:
                calls = int(mm.group("calls"))
                err = int(mm.group("err"))
                parsed["models"].append(
                    {
                        "model": mm.group("model"),
                        "effort": mm.group("effort"),
                        "calls": calls,
                        "err": err,
                        "errPct": round((err / calls * 100.0) if calls else 0.0, 2),
                        "sess": int(mm.group("sess")),
                        "hitPct": float(mm.group("hit")),
                        "ttftP50": float(mm.group("ttft")),
                    }
                )
        elif section == "tags":
            mt = TAG_LINE_RE.match(line)
            if mt:
                bucket = mt.group("bucket")
                arm = mt.group("arm")
                cnt = int(mt.group("count"))
                if bucket in G_THRESHOLDS:
                    key = "patrol" if mt.group("prefix") else "direct"
                    bucket_arms[bucket][arm][key] += cnt
        elif section in ("magpie_4h", "magpie_quotas"):
            # Human table text is ignored; spend is read from structured CSV instead.
            continue

    if parsed["status"] is None or parsed["windowCalls"] is None or parsed["overallHitPct"] is None:
        raise RuntimeError("calibrate_canary.py output missing required STATUS/NOW header")

    for bucket, arms in bucket_arms.items():
        dedup = {arm: max(counts["direct"], counts["patrol"]) for arm, counts in arms.items()}
        parsed["buckets"][bucket] = {
            "arms": dedup,
            "total": sum(dedup.values()),
        }

    return parsed


def _parse_telemetry_ts(raw: Any) -> dt.datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CST)
    return parsed.astimezone(CST)


def _a1_timeout_threshold_sec(rec: dict[str, Any]) -> float | None:
    reason = str(rec.get("reason") or "")
    match = re.search(r"timeout\s*>\s*([0-9]+(?:\.[0-9]+)?)\s*s", reason, re.I)
    if match:
        return float(match.group(1))
    if "timeout" in reason.lower():
        try:
            return float(rec.get("duration_sec"))
        except (TypeError, ValueError):
            return None
    return None


def evaluate_a1_breaker(
    now_cst: dt.datetime,
    *,
    telemetry_path: str | None = None,
) -> dict[str, Any]:
    """Evaluate A1 fallback breaker from review_launch/a1_dpsk_prep telemetry.

    Window semantics match calibrate_canary.py's 4h lookback (bounded at now):
    records with cutoff <= ts <= now. `skip` rows are gating decisions, not A1
    calls, so the fallback ratio denominator counts ok/shadow/fallback only.
    Same-day timeout>=90s counts fallback rows on now's CST calendar date.
    """
    now = now_cst if now_cst.tzinfo is not None else now_cst.replace(tzinfo=CST)
    now = now.astimezone(CST)
    path = telemetry_path or os.environ.get("OPS_TELEMETRY_PATH") or os.path.expanduser("~/.orca/state/ops_telemetry.jsonl")
    cutoff = now - dt.timedelta(hours=A1_WINDOW_HOURS)
    out: dict[str, Any] = {
        "present": os.path.isfile(path),
        "path": path,
        "windowHours": A1_WINDOW_HOURS,
        "windowStart": cutoff.isoformat(timespec="seconds"),
        "windowEnd": now.isoformat(timespec="seconds"),
        "day": now.strftime("%Y-%m-%d"),
        "windowCalls": 0,
        "windowFallback": 0,
        "fallbackRatio": 0.0,
        "windowStatuses": {"ok": 0, "shadow": 0, "fallback": 0},
        "windowFallbackEvents": [],
        "dayTimeout90": 0,
        "dayTimeout90Events": [],
        "parseErrors": 0,
    }
    if not out["present"]:
        return out
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    out["parseErrors"] += 1
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("component") != A1_COMPONENT or rec.get("action") != A1_ACTION:
                    continue
                ts = _parse_telemetry_ts(rec.get("ts"))
                if ts is None or ts > now:
                    continue
                status = str(rec.get("status") or "").strip().lower()
                if cutoff <= ts and status in A1_ELIGIBLE_STATUSES:
                    out["windowStatuses"][status] = out["windowStatuses"].get(status, 0) + 1
                    out["windowCalls"] += 1
                    if status == "fallback":
                        out["windowFallback"] += 1
                        out["windowFallbackEvents"].append({
                            "ts": ts.isoformat(timespec="seconds"),
                            "reason": str(rec.get("reason") or ""),
                            "duration_sec": rec.get("duration_sec"),
                        })
                if status == "fallback" and ts.strftime("%Y-%m-%d") == out["day"]:
                    timeout_sec = _a1_timeout_threshold_sec(rec)
                    if timeout_sec is not None and timeout_sec >= A1_TIMEOUT_MIN_SEC:
                        out["dayTimeout90"] += 1
                        out["dayTimeout90Events"].append({
                            "ts": ts.isoformat(timespec="seconds"),
                            "reason": str(rec.get("reason") or ""),
                            "duration_sec": rec.get("duration_sec"),
                            "timeout_sec": timeout_sec,
                        })
    except Exception as exc:
        out["error"] = str(exc)
        return out
    if out["windowCalls"]:
        out["fallbackRatio"] = out["windowFallback"] / out["windowCalls"]
    return out


def evaluate_a1_triggers(
    a1_metrics: dict[str, Any] | None,
    *,
    now_cst: dt.datetime,
) -> list[dict[str, str]]:
    if not isinstance(a1_metrics, dict):
        return []
    triggers: list[dict[str, str]] = []
    day = str(a1_metrics.get("day") or now_cst.strftime("%Y-%m-%d"))
    calls = int(a1_metrics.get("windowCalls") or 0)
    fallback = int(a1_metrics.get("windowFallback") or 0)
    ratio = float(a1_metrics.get("fallbackRatio") or 0.0)
    if calls >= A1_MIN_CALLS and ratio > A1_MAX_FALLBACK_RATIO:
        events = ", ".join(
            f"{e.get('ts')} {e.get('reason')}"
            for e in (a1_metrics.get("windowFallbackEvents") or [])
        )
        triggers.append({
            "category": "a1_fallback_ratio",
            "key": f"a1_fallback_ratio:{day}",
            "detail": (
                f"A1 fallback 率超红线：近{A1_WINDOW_HOURS:g}h calls={calls}，"
                f"fallback={fallback}（{ratio * 100:.1f}% > {A1_MAX_FALLBACK_RATIO * 100:.0f}%，"
                f"阈值 calls>={A1_MIN_CALLS}）"
                + (f"；事件：{events}" if events else "")
            ),
        })
    day_timeout90 = int(a1_metrics.get("dayTimeout90") or 0)
    if day_timeout90 >= A1_TIMEOUT90_MIN_COUNT:
        events = ", ".join(
            f"{e.get('ts')} {e.get('reason')}"
            for e in (a1_metrics.get("dayTimeout90Events") or [])
        )
        triggers.append({
            "category": "a1_timeout_90s",
            "key": f"a1_timeout_90s:{day}",
            "detail": (
                f"A1 当日 timeout>={A1_TIMEOUT_MIN_SEC:g}s 达 {day_timeout90} 次"
                f"（阈值 >={A1_TIMEOUT90_MIN_COUNT}，日期 {day}）"
                + (f"；事件：{events}" if events else "")
            ),
        })
    return triggers


def evaluate_canary_redlines(
    metrics: dict[str, Any],
    *,
    now_cst: dt.datetime,
    a1_metrics: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Evaluate the 4 canary alert categories + permanent A1 breaker triggers."""
    if now_cst.tzinfo is None:
        now_cst = now_cst.replace(tzinfo=CST)
    else:
        now_cst = now_cst.astimezone(CST)
    triggers: list[dict[str, str]] = []

    calls = int(metrics.get("windowCalls") or 0)
    hit_pct = float(metrics.get("overallHitPct") or 0.0)
    if calls >= CACHE_HIT_MIN_CALLS and hit_pct < CACHE_HIT_MIN_PCT:
        triggers.append(
            {
                "category": "rollback_cache_hit",
                "detail": f"近4h整体缓存命中率偏低：{hit_pct:.2f}%（红线 <{CACHE_HIT_MIN_PCT:.0f}%，calls={calls}）",
            }
        )

    for m in metrics.get("models") or []:
        m_calls = int(m.get("calls") or 0)
        m_err = int(m.get("err") or 0)
        if m_calls >= ERR_RATE_MIN_CALLS:
            err_pct = (m_err / m_calls) * 100.0
            if err_pct > ERR_RATE_MAX_PCT:
                triggers.append(
                    {
                        "category": "rollback_error_rate",
                        "detail": (
                            f"{m['model']} [{m['effort']}] 近4h失败率超红线："
                            f"{err_pct:.1f}% ({m_err}/{m_calls}，红线 >{ERR_RATE_MAX_PCT:.0f}%)"
                        ),
                    }
                )

    buckets = metrics.get("buckets") or {}
    for bucket, rule in G_THRESHOLDS.items():
        if bucket in GRADUATED_BUCKETS:
            continue
        info = buckets.get(bucket)
        if not info:
            continue
        arms: dict[str, int] = info.get("arms") or {}
        total = int(info.get("total") or 0)
        qualified_arms = [a for a, cnt in arms.items() if cnt >= rule["min_per_arm"]]
        if total >= rule["min_total"] and len(qualified_arms) >= rule["min_arms"]:
            arm_summary = ", ".join(f"{k}={v}" for k, v in sorted(arms.items()))
            triggers.append(
                {
                    "category": f"promotion_{bucket}",
                    "detail": (
                        f"灰度桶 {bucket} 已达晋级门槛（去重样本 total={total}，分臂：{arm_summary}），"
                        "可评估固化默认模型×effort 或跨模型替换。"
                    ),
                }
            )

    primary_usd = metrics.get(METRIC_KEY)
    if primary_usd is not None and float(primary_usd) > PRIMARY_POOL_4H_MAX_USD:
        triggers.append(
            {
                "category": SPEND_CATEGORY,
                "detail": f"{SPEND_LABEL} 近4h消耗异常：${float(primary_usd):.2f}（红线 >${PRIMARY_POOL_4H_MAX_USD:.0f}/4h）",
            }
        )

    if OBS_END_CST is not None and now_cst >= OBS_END_CST:
        triggers.append(
            {
                "category": "observation_window_ended",
                "key": f"observation_window_ended:{OBS_END_CST.strftime('%Y-%m-%d %H:%M:%S')}",
                "detail": (
                    f"72h 初期高频灰度观察期已届满（当前 {now_cst.strftime('%Y-%m-%d %H:%M CST')} "
                    f">= {OBS_END_CST.strftime('%Y-%m-%d %H:%M CST')}），建议停用每4小时校正并完全并入每日 23:30 KPI 日报。"
                ),
            }
        )

    triggers.extend(evaluate_a1_triggers(a1_metrics, now_cst=now_cst))
    return triggers


def format_canary_alert_body(
    metrics: dict[str, Any] | None,
    triggers: list[dict[str, str]],
    now_str: str,
    *,
    a1_metrics: dict[str, Any] | None = None,
) -> str:
    lines = [f"来源：`{SOURCE_TAG}` · 时间：{now_str} CST"]
    if isinstance(metrics, dict):
        primary_str = f"${metrics[METRIC_KEY]:.2f}" if metrics.get(METRIC_KEY) is not None else "N/A"
        lines.append(
            f"近 4h 概览：calls={metrics.get('windowCalls', 0)} · "
            f"cache_hit={float(metrics.get('overallHitPct') or 0.0):.2f}% · {SPEND_LABEL}={primary_str}"
        )
    else:
        lines.append("近 4h 概览：不可用（calibrate_canary 执行/解析失败，见错误日志）")
    lines.extend(["", "命中红线："])
    for t in triggers:
        lines.append(f"- [{t['category']}] {t['detail']}")

    if isinstance(metrics, dict):
        if metrics.get("models"):
            lines.append("")
            lines.append("近 4h 模型×effort Top 概览：")
            for m in metrics["models"][:6]:
                lines.append(
                    f"- {m['model']} [{m['effort']}]: calls={m['calls']} err={m['err']} "
                    f"({m['errPct']}%) hit={m['hitPct']}% ttft_p50={m['ttftP50']}s"
                )

        if metrics.get("buckets"):
            lines.append("")
            lines.append("灰度桶去重样本：")
            for b in sorted(metrics["buckets"]):
                info = metrics["buckets"][b]
                arm_str = ", ".join(f"{k}={v}" for k, v in sorted(info["arms"].items()))
                lines.append(f"- {b}: total={info['total']} ({arm_str})")

    if isinstance(a1_metrics, dict):
        lines.append("")
        lines.append(
            f"A1 0-Token 熔断观测（component={A1_COMPONENT} action={A1_ACTION}，"
            f"近 {a1_metrics.get('windowHours', A1_WINDOW_HOURS):g}h @ {a1_metrics.get('day', now_str[:10])}）："
        )
        if not a1_metrics.get("present"):
            lines.append(f"- telemetry 不存在或不可读：{a1_metrics.get('path', 'N/A')}")
        else:
            calls = int(a1_metrics.get("windowCalls") or 0)
            fallback = int(a1_metrics.get("windowFallback") or 0)
            ratio = float(a1_metrics.get("fallbackRatio") or 0.0)
            lines.append(
                f"- 近窗 calls={calls} fallback={fallback}（{ratio * 100:.1f}%），"
                f"阈值 calls>={A1_MIN_CALLS} 且 fallback>{A1_MAX_FALLBACK_RATIO * 100:.0f}%"
            )
            lines.append(
                f"- 当日 timeout>={A1_TIMEOUT_MIN_SEC:g}s：{int(a1_metrics.get('dayTimeout90') or 0)} 次"
                f"（阈值 >={A1_TIMEOUT90_MIN_COUNT}）"
            )
            if a1_metrics.get("error"):
                lines.append(f"- telemetry 读取异常：{a1_metrics['error']}")

    lines.append("")
    lines.append("本告警由 0-Token cron 门控脚本触发（严格只读，未修改任何配置/代码），请核查并向 Owner 简明汇报建议动作。")
    return "\n".join(lines).strip() + "\n"


def _validate_send_receipt(rc: int, out: str, err: str) -> tuple[bool, str]:
    if rc != 0:
        return False, f"rc={rc}: {(err or out).strip()[:300]}"
    try:
        parsed = json.loads(out) if out and out.strip() else None
    except Exception:
        return False, f"invalid JSON output: {(out or '').strip()[:200]}"
    if not isinstance(parsed, dict):
        return False, f"missing JSON object output: {(out or '').strip()[:200]}"
    if parsed.get("ok") is not True:
        err_obj = parsed.get("error")
        if isinstance(err_obj, dict):
            err_msg = f"{err_obj.get('code') or ''}: {err_obj.get('message') or ''}".strip(": ")
        else:
            err_msg = str(err_obj or parsed)
        return False, f"not ok: {err_msg[:300]}"
    result = parsed.get("result")
    if not isinstance(result, dict):
        return False, "missing result object"
    message_id = result.get("messageId")
    if not isinstance(message_id, str) or not message_id.strip():
        return False, "missing result.messageId"
    return True, f"messageId={message_id.strip()}"


def send_handoff(
    orca_bin: str,
    to_addr: str,
    subject: str,
    body: str,
    *,
    new_chat: bool = True,
    env: dict[str, str],
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> tuple[bool, str]:
    """Send a wake-capable red-line handoff via external-cron background sender."""
    tagged_subject = subject if subject.startswith(f"[{ORCA_FROM_HANDLE}]") else f"[{ORCA_FROM_HANDLE}] {subject}"
    fd, tmp_path = tempfile.mkstemp(prefix="orca_canary_alert_", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        cmd = [
            orca_bin, "orchestration", "send",
            "--from", BACKGROUND_SENDER,
            "--to", to_addr,
            "--type", "handoff",
            "--subject", tagged_subject,
            "--body-file", tmp_path,
            "--json",
        ]
        if new_chat:
            cmd.extend(["--chat", "new"])
        rc, out, err = cmd_runner(cmd, timeout=30, env=env)
        return _validate_send_receipt(rc, out, err)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def get_state_path() -> str:
    env_path = os.environ.get("ORCA_CANARY_GATE_STATE")
    if env_path:
        return env_path
    cfg_path = _CFG.get("state_file")
    if cfg_path:
        return str(cfg_path)
    return os.path.join(ORCA_ROOT, "state", "cron_canary_gate_state.json")


def _load_gate_state(path: str) -> dict[str, Any]:
    try:
        if not os.path.exists(path):
            return {"version": 1, "sent": {}}
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        sent = data.get("sent") if isinstance(data, dict) else None
        return {"version": 1, "sent": dict(sent) if isinstance(sent, dict) else {}}
    except Exception:
        return {"version": 1, "sent": {}}


def _write_gate_state(path: str, sent: dict[str, Any]) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".cron_canary_gate_state_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "sent": sent}, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_path, path)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass


def execute_canary_gate(
    *,
    live: bool,
    now_cst: dt.datetime | None = None,
    env: dict[str, str] | None = None,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> dict[str, Any]:
    run_env = env if env is not None else build_cron_env(strip_session_id=True)
    orca_bin = get_orca_bin(run_env)
    now_dt = now_cst if now_cst is not None else dt.datetime.now(tz=CST)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=CST)
    now_dt = now_dt.astimezone(CST)
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    state_path = get_state_path()

    summary: dict[str, Any] = {
        "ok": True,
        "mode": "live" if live else "dry-run",
        "timestamp": now_str,
        "source": SOURCE_TAG,
        "canaryTriggers": [],
        "a1Triggers": [],
        "pendingTriggers": [],
        "suppressedTriggerKeys": [],
        "a1Metrics": None,
        "statePath": state_path,
        "stateUpdated": False,
        "canaryAlertSent": False,
        "canaryAlertPreview": None,
        "metrics": None,
        "errors": [],
    }

    # Evaluate the permanent A1 breaker first; it must still run after obs window expiry
    # and even if calibrate_canary fails.
    a1_metrics = evaluate_a1_breaker(now_dt)
    summary["a1Metrics"] = a1_metrics

    rc_c, out_c, err_c = cmd_runner([sys.executable, CALIBRATE_SCRIPT, *CALIBRATE_ARGS], timeout=90, env=run_env)
    metrics: dict[str, Any] | None = None
    if rc_c != 0:
        summary["ok"] = False
        summary["errors"].append(
            f"calibrate_canary failed (rc={rc_c}): {(err_c or out_c).strip()[:300]}"
        )
    else:
        try:
            metrics = parse_canary_output(out_c)
            summary["metrics"] = metrics
        except Exception as exc:
            summary["ok"] = False
            summary["errors"].append(f"parse_canary: {exc}")
        if metrics is not None:
            try:
                magpie_info = read_magpie_primary_usd(run_env, cmd_runner)
                metrics[METRIC_KEY] = magpie_info["primaryUsd"]
                metrics["magpieCsv"] = {
                    "rows": magpie_info["rows"],
                    "costRows": magpie_info["costRows"],
                    "emptyCostRows": magpie_info["emptyCostRows"],
                    "matchedRows": magpie_info["matchedRows"],
                }
            except Exception as exc:
                summary["ok"] = False
                summary["errors"].append(f"magpie_csv: {exc}")

    trigger_metrics = metrics if metrics is not None else {"windowCalls": 0, "overallHitPct": 0.0, "models": [], "buckets": {}}
    triggers = evaluate_canary_redlines(trigger_metrics, now_cst=now_dt, a1_metrics=a1_metrics)
    summary["canaryTriggers"] = triggers
    summary["a1Triggers"] = [t for t in triggers if str(t.get("category") or "").startswith("a1_")]

    state = _load_gate_state(state_path)
    sent_state = state["sent"]
    pending: list[dict[str, str]] = []
    suppressed: list[str] = []
    for t in triggers:
        key = t.get("key")
        if key and key in sent_state:
            suppressed.append(key)
        else:
            pending.append(t)
    summary["pendingTriggers"] = pending
    summary["suppressedTriggerKeys"] = suppressed

    if pending:
        alert_body = format_canary_alert_body(metrics, pending, now_str, a1_metrics=a1_metrics)
        summary["canaryAlertPreview"] = alert_body
        if live:
            sent_ok, detail = send_handoff(
                orca_bin,
                UTILITY_ADDR,
                "4h 灰度校正 / A1 熔断命中红线告警",
                alert_body,
                new_chat=True,
                env=run_env,
                cmd_runner=cmd_runner,
            )
            summary["canaryAlertSent"] = sent_ok
            if sent_ok:
                summary["canaryAlertDetail"] = detail
                keys = [t["key"] for t in pending if t.get("key")]
                if keys:
                    try:
                        for key in keys:
                            sent_state[key] = now_dt.isoformat(timespec="seconds")
                        _write_gate_state(state_path, sent_state)
                        summary["stateUpdated"] = True
                    except Exception as exc:
                        summary["ok"] = False
                        summary["errors"].append(f"dedup_state_write: {exc}")
            else:
                summary["ok"] = False
                summary["errors"].append(f"canary_alert_send: {detail}")

    return summary


def format_log_entry(summary: dict[str, Any]) -> str:
    m = summary.get("metrics") or {}
    primary = m.get(METRIC_KEY)
    primary_s = f"${primary:.3f}" if primary is not None else "N/A"
    bucket_s = (
        ", ".join(
            f"{b}={info['total']}"
            for b, info in sorted((m.get("buckets") or {}).items())
        )
        or "none"
    )
    a1 = summary.get("a1Metrics") or {}
    a1_ratio = float(a1.get("fallbackRatio") or 0.0)
    lines = [
        f"[{summary['timestamp']}] [cron_canary_gate] mode={summary['mode']} ok={summary['ok']} "
        f"calls={m.get('windowCalls', 'N/A')} hit={m.get('overallHitPct', 'N/A')}% "
        f"{LOG_METRIC_LABEL}={primary_s} buckets=({bucket_s}) "
        f"a1_calls={a1.get('windowCalls', 'N/A')} a1_fallback={a1.get('windowFallback', 'N/A')} "
        f"a1_ratio={a1_ratio * 100:.1f}% a1_timeout90={a1.get('dayTimeout90', 'N/A')} "
        f"triggers={len(summary.get('canaryTriggers') or [])} "
        f"pending={len(summary.get('pendingTriggers') or [])} "
        f"suppressed={len(summary.get('suppressedTriggerKeys') or [])} "
        f"canary_alert_sent={summary['canaryAlertSent']} state_updated={summary.get('stateUpdated', False)}"
    ]
    for t in summary.get("canaryTriggers") or []:
        lines.append(f"  TRIGGER [{t['category']}]: {t['detail']}")
    for key in summary.get("suppressedTriggerKeys") or []:
        lines.append(f"  SUPPRESSED (already delivered): {key}")
    for e in summary.get("errors") or []:
        lines.append(f"  ERROR: {e}")
    return "\n".join(lines) + "\n"


def write_log_if_needed(text: str, log_file: str) -> None:
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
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
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps({"ts": ts, "component": "cron_canary_gate", "action": action, "bytes_saved": 0, "exit": int(code)}, ensure_ascii=False) + "\n")
    except Exception: pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="Read-only preview (default)")
    mode_group.add_argument("--live", action="store_true", help="Execute alerts if redlines hit")
    parser.add_argument("--log-file", default=DEFAULT_LOG_FILE)
    parser.add_argument("--lock-file", default=DEFAULT_LOCK_FILE)
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    args = parser.parse_args()

    live = bool(args.live)
    env = build_cron_env(strip_session_id=True)

    os.makedirs(os.path.dirname(args.lock_file) or "/tmp", exist_ok=True)
    lock_fp = open(args.lock_file, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        now_str = dt.datetime.now(tz=CST).strftime("%Y-%m-%d %H:%M:%S")
        msg = f"[{now_str}] [cron_canary_gate] skipped: another instance holds {args.lock_file}\n"
        sys.stdout.write(msg)
        if live:
            write_log_if_needed(msg, args.log_file)
        _tel("skip", 0)
        return 0

    try:
        try:
            summary = execute_canary_gate(live=live, env=env)
        except Exception as exc:
            now_str = dt.datetime.now(tz=CST).strftime("%Y-%m-%d %H:%M:%S")
            msg = f"[{now_str}] [cron_canary_gate] mode={'live' if live else 'dry-run'} ok=False fatal: {exc}\n"
            sys.stdout.write(msg)
            if live:
                write_log_if_needed(msg, args.log_file)
            _tel("error", 1)
            return 1
        log_text = format_log_entry(summary)
        if args.json:
            sys.stdout.write(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        else:
            sys.stdout.write(log_text)
        if live:
            write_log_if_needed(log_text, args.log_file)
        code = 0 if summary["ok"] else 1
        if not live:
            action = "dry_run"
        elif not summary["ok"]:
            action = "error"
        elif summary.get("canaryAlertSent"):
            action = "alert"
        else:
            action = "ok"
        _tel(action, code)
        return code
    finally:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fp.close()


if __name__ == "__main__":
    sys.exit(main())
