#!/usr/bin/env python3
"""Zero-token 4-hour canary calibration + stalled-loop scan cron gate.


Features:
  - Explicit cron-safe PATH & ORCA_CLI_COMMAND setup
  - Non-blocking flock re-entrancy guard
  - Runs calibrate_canary.py and detect_stalled_loops.py
  - Alerts planner (--chat new --type handoff) when findingCount >= 1
  - Evaluates the 4 canary alert categories:
      1) Rollback redlines: 4h cache hit <90% (calls >=50), or any (model, effort) error rate >3% (calls >=20)
      2) G1-G4 promotion thresholds reached (deduplicated against patrol: tags)
      3) primary-pool 4h spend > $15/4h
      4) Observation window expired (>= 2026-12-29 22:00 CST)
  - Sends ONE concise structured alert to utility Home ONLY when >=1 canary redline hits;
    otherwise logs silently to memory/archive/cron-canary.log and exits 0 (0 Token).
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
DEFAULT_STALLED_DEDUPE_FILE = "/tmp/orca-cron-stalled-dedupe.json"
STALLED_DEDUPE_WINDOW_S = 20 * 60
CALIBRATE_SCRIPT = os.environ.get(
    "CALIBRATE_CANARY_SCRIPT",
    str(_CFG.get("calibrate_script") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "calibrate_canary.py")),
)
STALL_SCRIPT = os.environ.get(
    "STALL_DETECTOR_SCRIPT",
    str(_CFG.get("stall_script") or os.path.join(ORCA_ROOT, "bots", "patrol", "scripts", "detect_stalled_loops.py")),
)
SOURCE_TAG = str(_CFG.get("source_tag") or "cron_canary_gate.py")
PLANNER_BOT = str(_BOTS_MAP.get("planner") or "planner")
UTILITY_BOT = str(_BOTS_MAP.get("utility") or "utility")
PLANNER_ADDR = f"bot:{PLANNER_BOT}"
UTILITY_ADDR = f"bot:{UTILITY_BOT}"
PRIMARY_POOL_MATCH = str(_CFG.get("primary_pool_match") or "primary-pool")
METRIC_KEY = str(_CFG.get("metric_key") or "primaryPoolUsd4h")
SPEND_CATEGORY = str(_CFG.get("spend_category") or "primary_pool_spend")
SPEND_LABEL = str(_CFG.get("spend_label") or "primary-pool")
LOG_METRIC_LABEL = str(_CFG.get("log_metric_label") or "primary_pool_4h")
CALIBRATE_ARGS = list(_CFG.get("calibrate_args") if isinstance(_CFG.get("calibrate_args"), list) else ["--verbose"])
ORCA_FROM_HANDLE = "cron-canary-gate"

CST = dt.timezone(dt.timedelta(hours=8))


def _parse_obs_end(raw: str | None) -> dt.datetime | None:
    if not raw:
        return None
    try:
        return dt.datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
    except ValueError:
        return None


OBS_END_CST = _parse_obs_end(_CFG.get("obs_end") or os.environ.get("CANARY_OBS_END"))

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
USD_RE = re.compile(r"≈?\$([0-9]+(?:\.[0-9]+)?)")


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
    if not isinstance(data.get("findings"), list):
        raise RuntimeError("detect_stalled_loops.py missing findings list")
    return data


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
    in_accounts = False
    in_models = False
    primary_account_usd: float | None = None
    primary_models_usd = 0.0
    saw_primary_model = False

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
            in_accounts = False
            in_models = False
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
        elif section == "magpie_4h":
            low = line.lower()
            if low == "accounts":
                in_accounts = True
                in_models = False
                continue
            if low == "models":
                in_models = True
                in_accounts = False
                continue
            if low in ("agents",) or low.startswith("sessions"):
                in_accounts = False
                in_models = False
                continue
            if in_accounts and low.startswith(PRIMARY_POOL_MATCH):
                mu = USD_RE.search(line)
                if mu:
                    primary_account_usd = (primary_account_usd or 0.0) + float(mu.group(1))
            elif in_models and low.startswith(PRIMARY_POOL_MATCH + "/"):
                mu = USD_RE.search(line)
                if mu:
                    saw_primary_model = True
                    primary_models_usd += float(mu.group(1))

    if parsed["status"] is None or parsed["windowCalls"] is None or parsed["overallHitPct"] is None:
        raise RuntimeError("calibrate_canary.py output missing required STATUS/NOW header")

    if primary_account_usd is not None:
        parsed[METRIC_KEY] = round(primary_account_usd, 3)
    elif saw_primary_model:
        parsed[METRIC_KEY] = round(primary_models_usd, 3)

    for bucket, arms in bucket_arms.items():
        dedup = {arm: max(counts["direct"], counts["patrol"]) for arm, counts in arms.items()}
        parsed["buckets"][bucket] = {
            "arms": dedup,
            "total": sum(dedup.values()),
        }

    return parsed


def evaluate_canary_redlines(
    metrics: dict[str, Any],
    *,
    now_cst: dt.datetime,
) -> list[dict[str, str]]:
    """Evaluate the 4 canary alert categories and return structured trigger list."""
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
                "detail": (
                    f"72h 初期高频灰度观察期已届满（当前 {now_cst.strftime('%Y-%m-%d %H:%M CST')} "
                    f">= {OBS_END_CST.strftime('%Y-%m-%d %H:%M CST')}），建议停用每4小时校正并完全并入每日 23:30 KPI 日报。"
                ),
            }
        )

    return triggers


def format_stalled_alert_body(report: dict[str, Any], source_tag: str, now_str: str) -> str:
    findings = report.get("findings") or []
    lines = [
        f"来源：`{source_tag}`",
        f"扫描时间：{now_str}（Asia/Shanghai）",
        f"扫描 Waiting Item 数：{report.get('scannedWaitingItems', 0)}，命中异常数：{len(findings)}",
        "",
        f"以下为 4h 灰度校正门控顺带检出的 0-Token 空转死锁 / 守护异常明细，请{PLANNER_BOT}介入核查并解锁（本脚本严格只读，未改代码、未删任务）：",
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


def format_canary_alert_body(
    metrics: dict[str, Any],
    triggers: list[dict[str, str]],
    stalled_count: int,
    now_str: str,
) -> str:
    primary_str = f"${metrics[METRIC_KEY]:.2f}" if metrics.get(METRIC_KEY) is not None else "N/A"
    lines = [
        f"来源：`{SOURCE_TAG}` · 时间：{now_str} CST",
        f"近 4h 概览：calls={metrics['windowCalls']} · cache_hit={metrics['overallHitPct']:.2f}% · {SPEND_LABEL}={primary_str} · 空转异常={stalled_count}",
        "",
        "命中红线：",
    ]
    for t in triggers:
        lines.append(f"- [{t['category']}] {t['detail']}")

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

    lines.append("")
    lines.append("本告警由 0-Token cron 门控脚本触发（严格只读，未修改任何配置/代码），请核查并向 Owner 简明汇报建议动作。")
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
    fd, tmp_path = tempfile.mkstemp(prefix="orca_canary_alert_", suffix=".md")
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


def execute_canary_gate(
    *,
    live: bool,
    now_cst: dt.datetime | None = None,
    env: dict[str, str] | None = None,
    dedupe_file: str | None = None,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> dict[str, Any]:
    run_env = env if env is not None else build_cron_env(strip_session_id=True)
    orca_bin = get_orca_bin(run_env)
    now_dt = now_cst if now_cst is not None else dt.datetime.now(tz=CST)
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    summary: dict[str, Any] = {
        "ok": True,
        "mode": "live" if live else "dry-run",
        "timestamp": now_str,
        "source": SOURCE_TAG,
        "stalledFindings": 0,
        "stalledAlertSent": False,
        "stalledAlertDeduped": False,
        "stalledAlertPreview": None,
        "canaryTriggers": [],
        "canaryAlertSent": False,
        "canaryAlertPreview": None,
        "metrics": None,
        "errors": [],
    }

    # 1. Run detect_stalled_loops.py
    rc_s, out_s, err_s = cmd_runner([sys.executable, STALL_SCRIPT], timeout=90, env=run_env)
    try:
        stalled_report = parse_stalled_output(rc_s, out_s, err_s)
        all_findings = list(stalled_report.get("findings") or [])
        summary["stalledFindings"] = len(all_findings)
        if summary["stalledFindings"] >= 1:
            fresh = filter_new_stalled_findings(
                all_findings, dedupe_file, now_dt.timestamp(), record=False
            )
            if not fresh:
                summary["stalledAlertDeduped"] = True
            else:
                report_to_send = dict(stalled_report)
                report_to_send["findings"] = fresh
                body = format_stalled_alert_body(report_to_send, SOURCE_TAG, now_str)
                summary["stalledAlertPreview"] = body
                if live:
                    sent, detail = send_handoff(
                        orca_bin,
                        PLANNER_ADDR,
                        "空转死锁告警（4h校正扫描）",
                        body,
                        new_chat=True,
                        env=run_env,
                        cmd_runner=cmd_runner,
                    )
                    summary["stalledAlertSent"] = sent
                    if sent:
                        filter_new_stalled_findings(
                            fresh, dedupe_file, now_dt.timestamp(), record=True
                        )
                    else:
                        summary["ok"] = False
                        summary["errors"].append(f"stalled_alert_send: {detail}")
    except Exception as exc:
        summary["ok"] = False
        summary["errors"].append(f"stalled_scan: {exc}")

    # 2. Run calibrate_canary.py
    rc_c, out_c, err_c = cmd_runner([sys.executable, CALIBRATE_SCRIPT, *CALIBRATE_ARGS], timeout=90, env=run_env)
    if rc_c != 0:
        summary["ok"] = False
        summary["errors"].append(
            f"calibrate_canary failed (rc={rc_c}): {(err_c or out_c).strip()[:300]}"
        )
        return summary

    try:
        metrics = parse_canary_output(out_c)
        summary["metrics"] = metrics
    except Exception as exc:
        summary["ok"] = False
        summary["errors"].append(f"parse_canary: {exc}")
        return summary

    # 3. Evaluate 4 canary alert categories
    triggers = evaluate_canary_redlines(metrics, now_cst=now_dt)
    summary["canaryTriggers"] = triggers

    if triggers:
        alert_body = format_canary_alert_body(
            metrics, triggers, summary["stalledFindings"], now_str
        )
        summary["canaryAlertPreview"] = alert_body
        if live:
            sent, detail = send_handoff(
                orca_bin,
                UTILITY_ADDR,
                "4h 灰度校正命中红线告警",
                alert_body,
                new_chat=False,
                env=run_env,
                cmd_runner=cmd_runner,
            )
            summary["canaryAlertSent"] = sent
            if not sent:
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
    lines = [
        f"[{summary['timestamp']}] [cron_canary_gate] mode={summary['mode']} ok={summary['ok']} "
        f"calls={m.get('windowCalls', 'N/A')} hit={m.get('overallHitPct', 'N/A')}% "
        f"{LOG_METRIC_LABEL}={primary_s} buckets=({bucket_s}) "
        f"triggers={len(summary.get('canaryTriggers') or [])} canary_alert_sent={summary['canaryAlertSent']} "
        f"stalled={summary['stalledFindings']} stalled_alert_sent={summary['stalledAlertSent']} "
        f"stalled_alert_deduped={summary['stalledAlertDeduped']}"
    ]
    for t in summary.get("canaryTriggers") or []:
        lines.append(f"  TRIGGER [{t['category']}]: {t['detail']}")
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
        return 0

    try:
        summary = execute_canary_gate(
            live=live, env=env, dedupe_file=DEFAULT_STALLED_DEDUPE_FILE
        )
        log_text = format_log_entry(summary)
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
