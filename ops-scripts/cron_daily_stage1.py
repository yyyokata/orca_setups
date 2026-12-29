#!/usr/bin/env python3
"""Zero-token local cron for Daily Review Stage 1.

Live:
  1. Runs daily_topdown_report.mjs --date YYYY-MM-DD --out memory/archive/daily-facts-YYYY-MM-DD.md.
  2. Appends a lightweight ~/.orca-relay/health.json status appendix.
  3. Sends ONE handoff to planner and ONE to lead (--chat new), subject
     "YYYY-MM-DD 每日复盘事实征集 [Stage1]".
  4. Logs one concise line to memory/archive/cron-stage1.log (0 Token).
--dry-run is the default and read-only; non-blocking flock guard; fail-safe env.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any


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
RELAY_HEALTH_PATH = os.environ.get(
    "RELAY_HEALTH_PATH",
    str(_CFG.get("relay_health_path") or os.path.join(HOME, ".orca-relay", "health.json")),
)
NODE_BIN = os.environ.get("NODE_BIN") or shutil.which("node") or os.path.expanduser("~/.local/bin/node")
REPORT_SCRIPT = os.environ.get(
    "DAILY_TOPDOWN_REPORT_SCRIPT",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "daily_topdown_report.mjs"),
)
ORCA_FROM_HANDLE = "cron-daily-stage1"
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
_TARGET_ROLES = _CFG.get("target_roles") if isinstance(_CFG.get("target_roles"), list) else ["planner", "lead"]
TARGET_BOTS = tuple(str(_BOTS_MAP.get(role) or role) for role in _TARGET_ROLES)
UTILITY_BOT = str(_BOTS_MAP.get("utility") or "utility")
CST = dt.timezone(dt.timedelta(hours=8))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REPORT_TIMEOUT_S = 180
SEND_TIMEOUT_S = 30
SAFE_PATH_DIRS = [
    os.path.join(ORCA_ROOT, "cli", "bin"),
    os.path.join(HOME, ".local", "bin"),
    os.path.join(HOME, ".local", "lib", "node", "bin"),
    "/usr/local/bin", "/usr/bin", "/bin",
]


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


def run_cmd(cmd: list[str], timeout: int = 90, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return proc.returncode, proc.stdout, proc.stderr
    except Exception as exc:
        return -1, "", str(exc)


def collect_relay_health(path: str = RELAY_HEALTH_PATH, *, now_ts: float | None = None) -> dict[str, Any]:
    now = now_ts if now_ts is not None else dt.datetime.now(tz=dt.timezone.utc).timestamp()
    out: dict[str, Any] = {"status": "ok", "path": path, "detail": "", "updated_at": None, "age_seconds": None, "bridge_phase": None, "tunnel_state": None, "tunnel_alive": None, "channels": {}}
    if not os.path.exists(path):
        out.update(status="missing", detail="health.json not found")
        return out
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as exc:
        out.update(status="corrupt", detail=f"unreadable/invalid JSON: {exc}")
        return out
    if not isinstance(data, dict):
        out.update(status="corrupt", detail=f"unexpected JSON type: {type(data).__name__}")
        return out
    out["updated_at"] = data.get("updated_at")
    ts = data.get("updated_at_ts")
    if isinstance(ts, (int, float)):
        out["age_seconds"] = round(now - float(ts), 1)
    bridge = data.get("bridge") if isinstance(data.get("bridge"), dict) else {}
    tunnel = data.get("tunnel") if isinstance(data.get("tunnel"), dict) else {}
    out["bridge_phase"] = bridge.get("phase")
    out["tunnel_state"] = tunnel.get("state")
    out["tunnel_alive"] = tunnel.get("alive")
    channels = data.get("channels") if isinstance(data.get("channels"), dict) else {}
    for name, info in channels.items():
        if isinstance(info, dict):
            l2h = info.get("local_to_hub") if isinstance(info.get("local_to_hub"), dict) else {}
            h2p = info.get("hub_to_peer") if isinstance(info.get("hub_to_peer"), dict) else {}
            out["channels"][str(name)] = {"local_to_hub_status": l2h.get("status"), "hub_to_peer_status": h2p.get("status"), "hub_to_peer_unacked": h2p.get("unacked_count")}
    return out


def format_relay_appendix(relay: dict[str, Any], generated_at: str) -> str:
    lines = ["", "---", "", "## 附录：Relay 健康（cron_daily_stage1.py）", "", f"- 生成时间：{generated_at} (Asia/Shanghai)"]
    if relay.get("status") == "ok":
        age = relay.get("age_seconds")
        lines.append(f"- 状态：ok；updated_at={relay.get('updated_at')} 距今={f'{age}s' if age is not None else 'N/A'}；bridge.phase={relay.get('bridge_phase')}；tunnel.state={relay.get('tunnel_state')} alive={relay.get('tunnel_alive')}")
        channels = relay.get("channels") or {}
        if channels:
            for name, info in sorted(channels.items()):
                lines.append(f"- channel `{name}`: local_to_hub={info.get('local_to_hub_status')} hub_to_peer={info.get('hub_to_peer_status')} unacked={info.get('hub_to_peer_unacked')}")
        else:
            lines.append("- channels：无记录")
    else:
        lines.append(f"- 状态：**{str(relay.get('status')).upper()}**（{relay.get('path')}）；{relay.get('detail') or 'unavailable'}")
        lines.append("- 注意：中继健康状态缺失或损坏，请人工核查。")
    lines.append("")
    return "\n".join(lines)


def append_text(path: str, text: str) -> None:
    prefix = ""
    try:
        if os.path.getsize(path) > 0:
            with open(path, "rb") as fh:
                fh.seek(-1, os.SEEK_END)
                if fh.read(1) != b"\n":
                    prefix = "\n"
    except OSError:
        prefix = ""
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(prefix + text)


def reply_path_for(date_str: str, bot: str) -> str:
    return os.path.join(ARCHIVE_DIR, f"stage1-reply-{date_str}-{bot}.md")


def build_handoff_body(
    bot: str,
    date_str: str,
    facts_path: str,
    reply_path: str,
    *,
    report_ok: bool = True,
    report_error: str = "",
) -> str:
    if report_ok:
        facts_section = f"事实包（已生成，请完整读取关键结论，不要只看开头）：\n{facts_path}\n\n"
    else:
        reason = (report_error or "unknown error").strip()[:200]
        facts_section = (
            f"事实包（本次自动生成失败，不阻断自省征集；请直接调用工具核查当日真实 Item 与记录）：\n"
            f"原目标路径：{facts_path}\n失败摘要：{reason}\n\n"
        )
    return (
        f"{bot}，你好：\n\n"
        f"请参与 {date_str} 每日复盘 Stage 1 事实征集（本地 0-Token cron 于 23:20 触发）。\n\n"
        f"{facts_section}"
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


def validate_send_receipt(rc: int, out: str, err: str) -> tuple[bool, str]:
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


def send_handoff(orca_bin: str, to_addr: str, subject: str, body: str, *, new_chat: bool, env: dict[str, str]) -> tuple[bool, str]:
    tagged_subject = subject if subject.startswith(f"[{ORCA_FROM_HANDLE}]") else f"[{ORCA_FROM_HANDLE}] {subject}"
    fd, tmp_path = tempfile.mkstemp(prefix="orca_cron_stage1_", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body)
        cmd = [orca_bin, "orchestration", "send", "--from", BACKGROUND_SENDER, "--to", to_addr, "--type", "handoff", "--subject", tagged_subject, "--body-file", tmp_path, "--json"]
        if new_chat:
            cmd.extend(["--chat", "new"])
        rc, out, err = run_cmd(cmd, timeout=SEND_TIMEOUT_S, env=env)
        return validate_send_receipt(rc, out, err)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def validate_date_window(date_str: str, now_cst: dt.datetime) -> None:
    if not DATE_RE.match(date_str):
        raise ValueError(f"invalid date_str: {date_str!r}")
    target = dt.datetime.strptime(date_str, "%Y-%m-%d").date()
    today = now_cst.date()
    earliest = (now_cst - dt.timedelta(days=7)).date()
    if target > today:
        raise ValueError(f"date {date_str} is in the future (today={today})")
    if target < earliest:
        raise ValueError(f"date {date_str} is older than the 7-day queryable window (earliest={earliest})")


def execute_stage1(*, live: bool, env: dict[str, str], date_str: str | None = None, now_cst: dt.datetime | None = None,
                   archive_dir: str = ARCHIVE_DIR, relay_health_path: str = RELAY_HEALTH_PATH,
                   report_script: str = REPORT_SCRIPT) -> dict[str, Any]:
    now = now_cst or dt.datetime.now(tz=CST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=CST)
    now_cst = now.astimezone(CST)
    date_str = date_str or now_cst.strftime("%Y-%m-%d")
    validate_date_window(date_str, now_cst)
    timestamp = now_cst.strftime("%Y-%m-%d %H:%M:%S")
    facts_path = os.path.join(archive_dir, f"daily-facts-{date_str}.md")
    relay = collect_relay_health(relay_health_path, now_ts=now_cst.timestamp())
    summary: dict[str, Any] = {"timestamp": timestamp, "mode": "live" if live else "dry-run", "date": date_str, "ok": True,
                               "sendCount": 0, "factsPath": facts_path, "reportStatus": "skipped_dry_run" if not live else "pending",
                               "relay": relay, "sends": [], "warnings": [], "errors": []}
    if relay.get("status") != "ok":
        summary["warnings"].append(f"relay_health_{relay.get('status')}: {relay.get('detail')}")
    if not live:
        summary["plannedRecipients"] = [
            {"from": BACKGROUND_SENDER, "to": f"bot:{bot}", "type": "handoff", "chat": "new", "subject": f"{date_str} 每日复盘事实征集 [Stage1]", "replyPath": reply_path_for(date_str, bot)}
            for bot in TARGET_BOTS
        ]
        return summary
    os.makedirs(archive_dir, exist_ok=True)
    report_ok = False
    report_error = ""
    if not os.path.isfile(report_script):
        report_error = f"script not found: {report_script}"
        summary.update(ok=False, reportStatus="failed")
        summary["errors"].append(f"report_failed: {report_error}")
    else:
        rc, out, err = run_cmd([NODE_BIN, report_script, "--date", date_str, "--out", facts_path], timeout=REPORT_TIMEOUT_S, env=env)
        if rc != 0 or not os.path.isfile(facts_path) or os.path.getsize(facts_path) <= 0:
            report_error = f"rc={rc}: {(err or out).strip()[:400] or 'output missing or empty'}"
            summary.update(ok=False, reportStatus="failed")
            summary["errors"].append(f"report_failed: {report_error}")
        else:
            report_ok = True
            summary["reportStatus"] = "ok"
            try:
                append_text(facts_path, format_relay_appendix(relay, timestamp))
            except Exception as exc:
                summary.update(ok=False)
                summary["errors"].append(f"appendix_write_failed: {exc}")
    ledger_script = os.environ.get("IMPROVEMENT_LEDGER_SCRIPT") or os.path.join(ORCA_ROOT, "bots", "shared-rules", "improvement_ledger.py")
    ledger_json = os.environ.get("IMPROVEMENT_LEDGER_JSON") or os.path.join(ORCA_ROOT, "state", "improvement_ledger.json")
    if os.path.isfile(ledger_script) and os.path.isfile(ledger_json):
        rc_l, out_l, err_l = run_cmd([sys.executable, ledger_script, "render"], timeout=15, env=env)
        if rc_l != 0:
            summary["warnings"].append(f"improvement_ledger_render_failed: rc={rc_l}: {(err_l or out_l).strip()[:200]}")
    orca_bin = get_orca_bin(env)
    subject = f"{date_str} 每日复盘事实征集 [Stage1]"
    for bot in TARGET_BOTS:
        rpath = reply_path_for(date_str, bot)
        body = build_handoff_body(bot, date_str, facts_path, rpath, report_ok=report_ok, report_error=report_error)
        ok, detail = send_handoff(orca_bin, f"bot:{bot}", subject, body, new_chat=True, env=env)
        summary["sends"].append({"bot": bot, "to": f"bot:{bot}", "ok": ok, "detail": detail, "replyPath": rpath})
        if ok:
            summary["sendCount"] += 1
        else:
            summary["ok"] = False
            summary["errors"].append(f"handoff_failed[{bot}]: {detail}")
    if summary["sendCount"] != len(TARGET_BOTS):
        summary["ok"] = False
    return summary


def format_log_entry(summary: dict[str, Any]) -> str:
    relay = summary.get("relay") or {}
    lines = [
        f"[{summary['timestamp']}] [cron_daily_stage1] mode={summary['mode']} ok={summary['ok']} "
        f"date={summary['date']} report={summary['reportStatus']} sendCount={summary['sendCount']} "
        f"facts={summary['factsPath']} relay={relay.get('status')} "
        f"warnings={len(summary.get('warnings') or [])} errors={len(summary.get('errors') or [])}"
    ]
    for r in summary.get("sends") or []:
        lines.append(f"  SEND to={r.get('to')} ok={r.get('ok')} reply={r.get('replyPath')} detail={str(r.get('detail') or '')[:160]}")
    if summary["mode"] == "dry-run":
        for p in summary.get("plannedRecipients") or []:
            lines.append(f"  PLAN (dry-run, not sent) from={p.get('from', BACKGROUND_SENDER)} to={p['to']} type={p['type']} chat={p['chat']} subject={p['subject']}")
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
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(text)


def _tel(action: str, code: int = 0) -> None:
    try:
        ts = dt.datetime.now().astimezone().isoformat(timespec="seconds"); p = os.environ.get("OPS_TELEMETRY_PATH") or os.path.expanduser("~/.orca/state/ops_telemetry.jsonl"); os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps({"ts": ts, "component": "cron_daily_stage1", "action": action, "bytes_saved": 0, "exit": int(code)}, ensure_ascii=False) + "\n")
    except Exception: pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", action="store_true", help="Read-only preview (default)")
    mode_group.add_argument("--live", action="store_true", help="Generate facts and send handoffs")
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
        _tel("skip", 0)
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
        _tel("dry_run" if not live else ("ok" if summary["ok"] else "error"), code)
        return code
    finally:
        try:
            fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fp.close()


if __name__ == "__main__":
    sys.exit(main())
