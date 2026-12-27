#!/usr/bin/env python3
"""Zero-token local cron replacement for Daily Review Stage 1.



What it does (live):
  1. Runs collect_daily_facts.py --out memory/archive/daily-facts-YYYY-MM-DD.md
     and refuses to send anything if collection fails / output is missing or empty.
  2. Appends a Stage 1 appendix with:
       - detect_stalled_loops.py daily summary
       - ~/.orca-relay/health.json status
       - today's newly added/updated memory/archive/*review* absolute paths
     Missing or broken inputs are recorded explicitly (never disguised as normal).
  3. Sends ONE handoff to planner and ONE to lead in parallel (--chat new),
     subject "YYYY-MM-DD 每日复盘事实征集 [Stage1]".
  4. Logs one concise line to memory/archive/cron-stage1.log (0 Token).

Safety:
  - --dry-run is the default; --dry-run / --live are mutually exclusive.
  - Non-blocking flock re-entrancy guard.
  - Cron-safe PATH, ORCA_CLI_COMMAND, and Orca/Claude session env scrubbing.
  - Explicit --from cron-daily-stage1 on every outbound handoff.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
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
_CFG = _PROFILE.get("stage1") if isinstance(_PROFILE.get("stage1"), dict) else {}
_BOTS_MAP = _PROFILE.get("bots") if isinstance(_PROFILE.get("bots"), dict) else {}

HOME = str(_PROFILE.get("home") or os.path.expanduser("~"))
ORCA_ROOT = os.environ.get("ORCA_ROOT") or str(_PROFILE.get("orca_root") or os.path.join(HOME, ".orca"))
UTILITY_BOT_DIR = os.environ.get("ORCA_UTILITY_BOT_DIR") or str(_PROFILE.get("utility_bot_dir") or os.path.join(ORCA_ROOT, "bots", "utility"))
DEFAULT_LOG_FILE = os.environ.get(
    "ORCA_STAGE1_LOG",
    str(_CFG.get("log_file") or os.path.join(UTILITY_BOT_DIR, "memory", "archive", "cron-stage1.log")),
)
DEFAULT_LOCK_FILE = "/tmp/orca-cron-daily-stage1.lock"
ARCHIVE_DIR = os.environ.get("ORCA_ARCHIVE_DIR") or str(_CFG.get("archive_dir") or os.path.join(UTILITY_BOT_DIR, "memory", "archive"))
COLLECT_SCRIPT = os.environ.get(
    "COLLECT_DAILY_FACTS_SCRIPT",
    str(_CFG.get("collect_script") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "collect_daily_facts.py")),
)
STALL_SCRIPT = os.environ.get(
    "STALL_DETECTOR_SCRIPT",
    str(_CFG.get("stall_script") or os.path.join(ORCA_ROOT, "bots", "patrol", "scripts", "detect_stalled_loops.py")),
)
RELAY_HEALTH_PATH = os.environ.get(
    "RELAY_HEALTH_PATH",
    str(_CFG.get("relay_health_path") or os.path.join(HOME, ".orca-relay", "health.json")),
)
ORCA_FROM_HANDLE = "cron-daily-stage1"
_TARGET_ROLES = _CFG.get("target_roles") if isinstance(_CFG.get("target_roles"), list) else ["planner", "lead"]
TARGET_BOTS = tuple(str(_BOTS_MAP.get(role) or role) for role in _TARGET_ROLES)
UTILITY_BOT = str(_BOTS_MAP.get("utility") or "utility")
# (bot label, bot home dir) scanned for memory/archive/*review* docs
if isinstance(_CFG.get("bot_dirs"), list) and _CFG.get("bot_dirs"):
    BOT_DIRS = tuple((str(row[0]), str(row[1])) for row in _CFG["bot_dirs"] if isinstance(row, (list, tuple)) and len(row) >= 2)
else:
    BOT_DIRS = (
        ("planner", os.environ.get("ORCA_PLANNER_BOT_DIR", os.path.join(ORCA_ROOT, "bots", "planner"))),
        ("lead", os.environ.get("ORCA_LEAD_BOT_DIR", os.path.join(ORCA_ROOT, "bots", "lead"))),
        ("utility", os.environ.get("ORCA_UTILITY_BOT_DIR", os.path.join(ORCA_ROOT, "bots", "utility"))),
    )

COLLECT_TIMEOUT_S = 300
STALL_TIMEOUT_S = 120
SEND_TIMEOUT_S = 30
EFFECTIVENESS_TIMEOUT_S = 30
MAX_FINDINGS_IN_APPENDIX = 20
_EFFECTIVENESS_CFG = _PROFILE.get("effectiveness_audit") if isinstance(_PROFILE.get("effectiveness_audit"), dict) else {}
EFFECTIVENESS_AUDIT_SCRIPT = os.environ.get(
    "EFFECTIVENESS_AUDIT_SCRIPT",
    str(
        _EFFECTIVENESS_CFG.get("script_path")
        or os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit_cron_effectiveness.py")
    ),
)

CST = dt.timezone(dt.timedelta(hours=8))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

SAFE_PATH_DIRS = [
    os.path.join(ORCA_ROOT, "cli", "bin"),
    os.path.join(HOME, ".local", "bin"),
    os.path.join(HOME, ".local", "lib", "node", "bin"),
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
]


def build_cron_env(strip_session_id: bool = True) -> dict[str, str]:
    """Cron-safe environment, mirroring cron_canary_gate.py conventions."""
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


def parse_stalled_summary(rc: int, stdout: str, stderr: str) -> dict[str, Any]:
    """Parse detect_stalled_loops.py JSON into a status-bearing summary."""
    out: dict[str, Any] = {
        "status": "ok",
        "ok": False,
        "scannedWaitingItems": None,
        "findingCount": None,
        "findings": [],
        "errors": [],
        "detail": "",
    }
    if rc != 0:
        out["status"] = "error"
        out["detail"] = f"rc={rc}: {(stderr or stdout).strip()[:400] or '(empty output)'}"
        return out
    if not stdout or not stdout.strip():
        out["status"] = "error"
        out["detail"] = "empty stdout"
        return out
    try:
        data = json.loads(stdout)
    except Exception as exc:
        out["status"] = "error"
        out["detail"] = f"invalid JSON: {exc}"
        return out
    if not isinstance(data, dict):
        out["status"] = "error"
        out["detail"] = f"unexpected JSON type: {type(data).__name__}"
        return out
    findings = data.get("findings")
    if not isinstance(findings, list):
        findings = []
    out["ok"] = bool(data.get("ok", False))
    out["status"] = "ok" if out["ok"] else "error"
    out["scannedWaitingItems"] = data.get("scannedWaitingItems")
    out["findingCount"] = data.get("findingCount", len(findings))
    out["findings"] = [f for f in findings if isinstance(f, dict)]
    errs = data.get("errors")
    out["errors"] = errs if isinstance(errs, list) else ([] if errs is None else [str(errs)])
    if not out["ok"]:
        out["detail"] = f"report ok=false errors={len(out['errors'])}"
    return out


def collect_stalled_summary(
    env: dict[str, str],
    *,
    stall_script: str = STALL_SCRIPT,
    timeout: int = STALL_TIMEOUT_S,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> dict[str, Any]:
    if not os.path.isfile(stall_script):
        return {
            "status": "error",
            "ok": False,
            "scannedWaitingItems": None,
            "findingCount": None,
            "findings": [],
            "errors": [],
            "detail": f"script not found: {stall_script}",
        }
    cmd = [sys.executable or "/usr/bin/python3", stall_script]
    rc, out, err = cmd_runner(cmd, timeout=timeout, env=env)
    return parse_stalled_summary(rc, out, err)


def collect_relay_health(
    path: str = RELAY_HEALTH_PATH,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Read ~/.orca-relay/health.json without pretending missing/corrupt is ok."""
    now = now_ts if now_ts is not None else dt.datetime.now(tz=dt.timezone.utc).timestamp()
    out: dict[str, Any] = {
        "status": "ok",
        "path": path,
        "updated_at": None,
        "age_seconds": None,
        "bridge_phase": None,
        "heartbeat_at": None,
        "tunnel_state": None,
        "tunnel_alive": None,
        "channels": {},
        "detail": "",
    }
    if not os.path.exists(path):
        out["status"] = "missing"
        out["detail"] = "health.json not found"
        return out
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        out["status"] = "corrupt"
        out["detail"] = f"unreadable/invalid JSON: {exc}"
        return out
    if not isinstance(data, dict):
        out["status"] = "corrupt"
        out["detail"] = f"unexpected JSON type: {type(data).__name__}"
        return out
    out["updated_at"] = data.get("updated_at")
    ts = data.get("updated_at_ts")
    if isinstance(ts, (int, float)):
        out["age_seconds"] = round(now - float(ts), 1)
    bridge = data.get("bridge") if isinstance(data.get("bridge"), dict) else {}
    out["bridge_phase"] = bridge.get("phase")
    out["heartbeat_at"] = bridge.get("heartbeat_at")
    tunnel = data.get("tunnel") if isinstance(data.get("tunnel"), dict) else {}
    out["tunnel_state"] = tunnel.get("state")
    out["tunnel_alive"] = tunnel.get("alive")
    channels = data.get("channels") if isinstance(data.get("channels"), dict) else {}
    ch_summary: dict[str, Any] = {}
    for name, info in channels.items():
        if not isinstance(info, dict):
            ch_summary[str(name)] = {"raw": str(info)[:120]}
            continue
        l2h = info.get("local_to_hub") if isinstance(info.get("local_to_hub"), dict) else {}
        h2p = info.get("hub_to_peer") if isinstance(info.get("hub_to_peer"), dict) else {}
        ch_summary[str(name)] = {
            "local_to_hub_status": l2h.get("status"),
            "hub_to_peer_status": h2p.get("status"),
            "hub_to_peer_unacked": h2p.get("unacked_count"),
        }
    out["channels"] = ch_summary
    return out


def collect_effectiveness_status(
    env: dict[str, str],
    *,
    audit_script: str = EFFECTIVENESS_AUDIT_SCRIPT,
    timeout: int = EFFECTIVENESS_TIMEOUT_S,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> dict[str, Any]:
    """Read-only summary of audit_cron_effectiveness.py --status --json.

    Never raises and never affects the Stage 1 main flow.
    """
    try:
        if not audit_script or not os.path.isfile(audit_script):
            return {
                "status": "unavailable",
                "detail": f"audit script not found: {audit_script}",
                "summary": {},
                "scripts": [],
            }
        cmd = [
            sys.executable or "/usr/bin/python3",
            audit_script,
            "--status",
            "--json",
        ]
        rc, out, err = cmd_runner(cmd, timeout=timeout, env=env)
        if rc != 0:
            return {
                "status": "unavailable",
                "detail": f"rc={rc}: {(err or out).strip()[:240] or '(no output)'}",
                "summary": {},
                "scripts": [],
            }
        try:
            data = json.loads(out)
        except Exception as exc:
            return {
                "status": "unavailable",
                "detail": f"invalid JSON: {exc}",
                "summary": {},
                "scripts": [],
            }
        if not isinstance(data, dict) or not isinstance(data.get("scripts"), list):
            return {
                "status": "unavailable",
                "detail": "status JSON missing scripts list",
                "summary": {},
                "scripts": [],
            }
        return {
            "status": "ok",
            "generated_at": data.get("generated_at"),
            "summary": data.get("summary") if isinstance(data.get("summary"), dict) else {},
            "scripts": data["scripts"],
        }
    except Exception as exc:  # noqa: BLE001 - summary must never break Stage 1
        return {
            "status": "unavailable",
            "detail": str(exc)[:240],
            "summary": {},
            "scripts": [],
        }


def list_today_review_docs(
    date_str: str,
    *,
    bot_dirs: tuple[tuple[str, str], ...] = BOT_DIRS,
) -> list[dict[str, Any]]:
    """List today's (CST) newly added/updated memory/archive/*review* files."""
    day_start = dt.datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=CST)
    start_ts = day_start.timestamp()
    end_ts = start_ts + 86400
    docs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for label, bot_dir in bot_dirs:
        archive = os.path.join(bot_dir, "memory", "archive")
        if not os.path.isdir(archive):
            continue
        try:
            names = os.listdir(archive)
        except OSError:
            continue
        for name in names:
            if "review" not in name.lower():
                continue
            full = os.path.join(archive, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not os.path.isfile(full) or os.path.islink(full):
                continue
            if not (start_ts <= st.st_mtime < end_ts):
                continue
            abs_path = os.path.abspath(full)
            if abs_path in seen:
                continue
            seen.add(abs_path)
            docs.append(
                {
                    "path": abs_path,
                    "bot": label,
                    "size": st.st_size,
                    "mtime": dt.datetime.fromtimestamp(st.st_mtime, tz=CST).strftime(
                        "%Y-%m-%d %H:%M:%S %Z"
                    ),
                }
            )
    docs.sort(key=lambda d: d["path"])
    return docs


def format_appendix(
    date_str: str,
    stalled: dict[str, Any],
    relay: dict[str, Any],
    review_docs: list[dict[str, Any]],
    *,
    generated_at: str,
    effectiveness: dict[str, Any] | None = None,
) -> str:
    lines: list[str] = []
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append("## 10. Stage1 cron 附加摘要（cron_daily_stage1.py）")
    lines.append("")
    lines.append(f"- 生成时间：{generated_at} (Asia/Shanghai)")
    lines.append("- 数据来源：detect_stalled_loops.py / ~/.orca-relay/health.json / memory/archive/*review* 当日扫描")
    lines.append("")
    lines.append("### 10.1 detect_stalled_loops.py 当日摘要")
    lines.append("")
    st = stalled.get("status")
    if st == "ok":
        lines.append(
            f"- 状态：ok；scannedWaitingItems={stalled.get('scannedWaitingItems')} "
            f"findingCount={stalled.get('findingCount')} errors={len(stalled.get('errors') or [])}"
        )
        findings = stalled.get("findings") or []
        if findings:
            lines.append(f"- 发现明细（共 {len(findings)} 条，最多展示 {MAX_FINDINGS_IN_APPENDIX} 条）：")
            for idx, f in enumerate(findings[:MAX_FINDINGS_IN_APPENDIX], 1):
                lines.append(
                    f"  {idx}. bot={f.get('bot')} item={f.get('item')} rule={f.get('rule')} "
                    f"title={str(f.get('title') or '')[:120]} reason={str(f.get('reason') or '')[:200]}"
                )
            if len(findings) > MAX_FINDINGS_IN_APPENDIX:
                lines.append(f"  ... 其余 {len(findings) - MAX_FINDINGS_IN_APPENDIX} 条见 detect_stalled_loops.py 原始输出")
        else:
            lines.append("- 未发现卡死/空转告警。")
        if stalled.get("errors"):
            lines.append(f"- 扫描器 errors：{stalled.get('errors')}")
    else:
        lines.append(f"- 状态：**FAILED（{st}）**；{stalled.get('detail') or 'unknown error'}")
        lines.append("- 注意：卡死/空转扫描异常，本事实包不包含有效的当日卡死摘要，请人工核查。")
    lines.append("")
    lines.append("### 10.2 ~/.orca-relay/health.json 状态")
    lines.append("")
    rst = relay.get("status")
    if rst == "ok":
        age = relay.get("age_seconds")
        age_s = f"{age}s" if age is not None else "N/A"
        lines.append(
            f"- 状态：ok；updated_at={relay.get('updated_at')} 距今={age_s}；"
            f"bridge.phase={relay.get('bridge_phase')} heartbeat_at={relay.get('heartbeat_at')}"
        )
        lines.append(
            f"- tunnel.state={relay.get('tunnel_state')} tunnel.alive={relay.get('tunnel_alive')}"
        )
        channels = relay.get("channels") or {}
        if channels:
            for name, info in sorted(channels.items()):
                lines.append(
                    f"- channel `{name}`: local_to_hub={info.get('local_to_hub_status')} "
                    f"hub_to_peer={info.get('hub_to_peer_status')} unacked={info.get('hub_to_peer_unacked')}"
                )
        else:
            lines.append("- channels：无记录")
    else:
        lines.append(f"- 状态：**{str(rst).upper()}**（{relay.get('path')}）；{relay.get('detail') or 'unavailable'}")
        lines.append("- 注意：中继健康状态缺失或损坏，请人工核查。")
    lines.append("")
    lines.append("### 10.3 当日新增/更新 memory/archive/*review* 文件清单（完整绝对路径）")
    lines.append("")
    if review_docs:
        for d in review_docs:
            lines.append(f"- `{d['path']}`（{d['bot']}，{d['size']} B，mtime {d['mtime']}）")
    else:
        lines.append(f"- 当日（{date_str}）未检出新增/更新的 review 文档。")
    lines.append("")
    lines.append("### 10.4 脚本效果审查状态（audit_cron_effectiveness.py --status）")
    lines.append("")
    eff = effectiveness if isinstance(effectiveness, dict) else {"status": "unavailable", "detail": "not collected"}
    if eff.get("status") == "ok":
        es = eff.get("summary") if isinstance(eff.get("summary"), dict) else {}
        avg_recall = es.get("avg_recall_pct_24h")
        avg_recall_s = f"{avg_recall:.1f}%" if isinstance(avg_recall, (int, float)) else "N/A"
        lines.append(
            f"- 状态：ok；observing={es.get('observing')} graduated={es.get('graduated')} "
            f"PASS={es.get('pass')} WARN={es.get('warn')} FAIL={es.get('fail')} "
            f"24h 平均效果命中率 recall={avg_recall_s} miss_total={es.get('miss_total_24h')}"
        )
        for row in eff.get("scripts") or []:
            if not isinstance(row, dict):
                continue
            trend = row.get("trend_24h") if isinstance(row.get("trend_24h"), dict) else {}
            rec = trend.get("avg_recall_pct")
            rec_s = f"{rec:.1f}%" if isinstance(rec, (int, float)) else "N/A"
            lines.append(
                f"  - {row.get('name')}: state={row.get('state')} last={row.get('last_status')} "
                f"24h_recall={rec_s} miss_total={trend.get('miss_total', 0)} "
                f"miss_trend={trend.get('miss_trend', 'no_data')} "
                f"pass_hours={row.get('consecutive_pass_hours')} live_runs={row.get('observed_live_runs')}"
            )
    else:
        lines.append(f"- 状态：**UNAVAILABLE**；{eff.get('detail') or 'unknown error'}")
        lines.append("- 注意：效果审查摘要不可用，不影响 Stage 1 主流程。")
    lines.append("")
    return "\n".join(lines)


def append_text(path: str, text: str) -> None:
    prefix = ""
    try:
        if os.path.getsize(path) > 0:
            with open(path, "rb") as f:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    prefix = "\n"
    except OSError:
        prefix = ""
    with open(path, "a", encoding="utf-8") as f:
        f.write(prefix + text)


def reply_path_for(date_str: str, bot: str) -> str:
    return os.path.join(ARCHIVE_DIR, f"stage1-reply-{date_str}-{bot}.md")


def build_handoff_body(
    bot: str,
    date_str: str,
    facts_path: str,
    reply_path: str,
) -> str:
    return (
        f"{bot}，你好：\n\n"
        f"请参与 {date_str} 每日复盘 Stage 1 事实征集（本地 0-Token cron 于 23:20 触发）。\n\n"
        f"事实包（已生成，请完整读取关键结论，不要只看开头）：\n"
        f"{facts_path}\n\n"
        "硬性要求：\n"
        "1. 必须实际调用工具核对当日真实 Item、返工、逃逸、事故与流程失误（至少查阅当日 Item 列表/关键记录/事实包证据），"
        "严禁 0 工具重复事实卡或空泛套话，也不要只报喜不报忧。\n"
        "2. 请在 23:29 前把 ≤15 行自省回复直接写入以下文件：\n"
        f"   {reply_path}\n"
        f"   （{'、'.join(TARGET_BOTS)}各自只写自己的文件；不要发邮件回复，不要额外唤醒{UTILITY_BOT}；写完即可关闭本征集子对话。）\n"
        "3. 回复至少覆盖：① 当日有效交付 vs 返工/逃逸/流程失误（含真实 Item 证据）；"
        "② 模型强度与 Output 体感；③ 排队卡点/对话噪音/文档膨胀来源；④ 明日最值得落地的 1~2 项改进。\n\n"
        f"主题：{date_str} 每日复盘事实征集 [Stage1]\n"
    )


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
    fd, tmp_path = tempfile.mkstemp(prefix="orca_cron_stage1_", suffix=".md")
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
        rc, out, err = cmd_runner(cmd, timeout=SEND_TIMEOUT_S, env=env)
        if rc != 0:
            return False, f"rc={rc}: {(err or out).strip()[:300]}"
        parsed = None
        try:
            parsed = json.loads(out) if out and out.strip() else None
        except Exception:
            parsed = None
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            return False, f"ok=false: {json.dumps(parsed, ensure_ascii=False)[:300]}"
        return True, out.strip()[:300]
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def execute_stage1(
    *,
    live: bool,
    env: dict[str, str],
    date_str: str | None = None,
    now_cst: dt.datetime | None = None,
    archive_dir: str = ARCHIVE_DIR,
    collect_script: str = COLLECT_SCRIPT,
    stall_script: str = STALL_SCRIPT,
    relay_health_path: str = RELAY_HEALTH_PATH,
    bot_dirs: tuple[tuple[str, str], ...] = BOT_DIRS,
    effectiveness_script: str = EFFECTIVENESS_AUDIT_SCRIPT,
    cmd_runner: Callable[..., tuple[int, str, str]] = run_cmd_default,
) -> dict[str, Any]:
    now = now_cst or dt.datetime.now(tz=CST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=CST)
    now_cst = now.astimezone(CST)
    date_str = date_str or now_cst.strftime("%Y-%m-%d")
    if not DATE_RE.match(date_str):
        raise ValueError(f"invalid date_str: {date_str!r}")
    timestamp = now_cst.strftime("%Y-%m-%d %H:%M:%S")
    facts_path = os.path.join(archive_dir, f"daily-facts-{date_str}.md")
    orca_bin = get_orca_bin(env)

    summary: dict[str, Any] = {
        "timestamp": timestamp,
        "mode": "live" if live else "dry-run",
        "date": date_str,
        "ok": True,
        "sendCount": 0,
        "factsPath": facts_path,
        "collectStatus": "skipped_dry_run" if not live else "pending",
        "factsExistsBefore": os.path.isfile(facts_path),
        "stalled": {"status": "skipped_dry_run"} if not live else None,
        "relay": None,
        "effectiveness": {"status": "skipped_dry_run"} if not live else None,
        "reviewDocs": [],
        "sends": [],
        "warnings": [],
        "errors": [],
    }

    relay = collect_relay_health(relay_health_path, now_ts=now_cst.timestamp())
    review_docs = list_today_review_docs(date_str, bot_dirs=bot_dirs)
    summary["relay"] = relay
    summary["reviewDocs"] = review_docs

    if not live:
        summary["plannedRecipients"] = [
            {
                "to": f"bot:{bot}",
                "type": "handoff",
                "chat": "new",
                "subject": f"{date_str} 每日复盘事实征集 [Stage1]",
                "replyPath": reply_path_for(date_str, bot),
            }
            for bot in TARGET_BOTS
        ]
        return summary

    if not os.path.isfile(collect_script):
        summary["collectStatus"] = "failed"
        summary["ok"] = False
        summary["errors"].append(f"collect_failed: script not found: {collect_script}")
        return summary

    # 1) collect_daily_facts.py --out <facts_path>
    os.makedirs(archive_dir, exist_ok=True)
    collect_cmd = [
        sys.executable or "/usr/bin/python3",
        collect_script,
        "--date",
        date_str,
        "--out",
        facts_path,
    ]
    rc, out, err = cmd_runner(collect_cmd, timeout=COLLECT_TIMEOUT_S, env=env)
    if rc != 0:
        summary["collectStatus"] = "failed"
        summary["ok"] = False
        summary["errors"].append(
            f"collect_failed: rc={rc}: {(err or out).strip()[:400] or '(no output)'}"
        )
        return summary
    if not os.path.isfile(facts_path) or os.path.getsize(facts_path) <= 0:
        summary["collectStatus"] = "failed"
        summary["ok"] = False
        summary["errors"].append(
            f"collect_failed: output missing or empty: {facts_path} (rc=0 stdout={out.strip()[:200]})"
        )
        return summary
    summary["collectStatus"] = "ok"

    # 2) stalled summary + appendix
    stalled = collect_stalled_summary(
        env, stall_script=stall_script, cmd_runner=cmd_runner
    )
    summary["stalled"] = stalled
    if stalled.get("status") != "ok":
        summary["warnings"].append(f"stalled_scan_failed: {stalled.get('detail')}")
    if relay.get("status") != "ok":
        summary["warnings"].append(f"relay_health_{relay.get('status')}: {relay.get('detail')}")

    effectiveness = collect_effectiveness_status(
        env, audit_script=effectiveness_script, cmd_runner=cmd_runner
    )
    summary["effectiveness"] = effectiveness

    appendix = format_appendix(
        date_str,
        stalled,
        relay,
        review_docs,
        generated_at=timestamp,
        effectiveness=effectiveness,
    )
    try:
        append_text(facts_path, appendix)
    except Exception as exc:
        summary["ok"] = False
        summary["errors"].append(f"appendix_write_failed: {exc}")
        return summary

    # 3) parallel handoffs to planner / lead
    subject = f"{date_str} 每日复盘事实征集 [Stage1]"

    def _send_one(bot: str) -> dict[str, Any]:
        rpath = reply_path_for(date_str, bot)
        body = build_handoff_body(bot, date_str, facts_path, rpath)
        ok, detail = send_handoff(
            orca_bin,
            f"bot:{bot}",
            subject,
            body,
            new_chat=True,
            env=env,
            cmd_runner=cmd_runner,
        )
        return {
            "bot": bot,
            "to": f"bot:{bot}",
            "ok": ok,
            "detail": detail,
            "replyPath": rpath,
        }

    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(TARGET_BOTS)) as pool:
        futures = [pool.submit(_send_one, bot) for bot in TARGET_BOTS]
        for fut in futures:
            try:
                results.append(fut.result())
            except Exception as exc:
                results.append(
                    {
                        "bot": "unknown",
                        "to": "unknown",
                        "ok": False,
                        "detail": f"send worker exception: {exc}",
                        "replyPath": "",
                    }
                )
    summary["sends"] = results
    summary["sendCount"] = sum(1 for r in results if r.get("ok"))
    for r in results:
        if not r.get("ok"):
            summary["ok"] = False
            summary["errors"].append(f"handoff_failed[{r.get('bot')}]: {r.get('detail')}")
    if summary["sendCount"] != len(TARGET_BOTS):
        summary["ok"] = False
    return summary


def format_log_entry(summary: dict[str, Any]) -> str:
    stalled = summary.get("stalled") or {}
    relay = summary.get("relay") or {}
    effectiveness = summary.get("effectiveness") or {}
    lines = [
        f"[{summary['timestamp']}] [cron_daily_stage1] mode={summary['mode']} ok={summary['ok']} "
        f"date={summary['date']} collect={summary['collectStatus']} "
        f"sendCount={summary['sendCount']} facts={summary['factsPath']} "
        f"stalled={stalled.get('status')}(findings={stalled.get('findingCount')}) "
        f"relay={relay.get('status')} effectiveness={effectiveness.get('status')} "
        f"reviewDocs={len(summary.get('reviewDocs') or [])} "
        f"warnings={len(summary.get('warnings') or [])} errors={len(summary.get('errors') or [])}"
    ]
    for r in summary.get("sends") or []:
        lines.append(
            f"  SEND to={r.get('to')} ok={r.get('ok')} reply={r.get('replyPath')} detail={str(r.get('detail') or '')[:160]}"
        )
    if summary["mode"] == "dry-run":
        for p in summary.get("plannedRecipients") or []:
            lines.append(
                f"  PLAN (dry-run, not sent) to={p['to']} type={p['type']} chat={p['chat']} subject={p['subject']}"
            )
    for w in summary.get("warnings") or []:
        lines.append(f"  WARNING: {w}")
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
    mode_group.add_argument("--live", action="store_true", help="Collect facts and send handoffs")
    parser.add_argument("--date", default=None, help="YYYY-MM-DD (default: today Asia/Shanghai)")
    parser.add_argument("--log-file", default=DEFAULT_LOG_FILE)
    parser.add_argument("--lock-file", default=DEFAULT_LOCK_FILE)
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    args = parser.parse_args()

    live = bool(args.live)
    if args.date and not DATE_RE.match(args.date):
        sys.stderr.write(f"invalid --date: {args.date!r}\n")
        return 2
    env = build_cron_env(strip_session_id=True)

    os.makedirs(os.path.dirname(args.lock_file) or "/tmp", exist_ok=True)
    lock_fp = open(args.lock_file, "a+", encoding="utf-8")
    try:
        fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        now_str = dt.datetime.now(tz=CST).strftime("%Y-%m-%d %H:%M:%S")
        msg = f"[{now_str}] [cron_daily_stage1] skipped: another instance holds {args.lock_file}\n"
        sys.stdout.write(msg)
        if live:
            write_log_if_needed(msg, args.log_file)
        return 0

    try:
        try:
            summary = execute_stage1(live=live, env=env, date_str=args.date)
        except Exception as exc:
            now_str = dt.datetime.now(tz=CST).strftime("%Y-%m-%d %H:%M:%S")
            msg = f"[{now_str}] [cron_daily_stage1] mode={'live' if live else 'dry-run'} ok=False fatal: {exc}\n"
            sys.stdout.write(msg)
            if live:
                write_log_if_needed(msg, args.log_file)
            return 1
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
