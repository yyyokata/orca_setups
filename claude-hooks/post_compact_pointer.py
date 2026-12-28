#!/usr/bin/env python3
"""SessionStart(compact) + UserPromptSubmit hook for transcript rollover enforcement.

Injects additionalContext:
  - Home Chat (compacts >= 1 or .jsonl >= 4MB): hard directive to finish the current
    turn, verify no active workers/open receipts, and immediately run `orca bot new-chat`.
  - Sub-chat / Worker (compacts >= 2 or .jsonl >= 15MB): strong convergence directive
    to produce a handoff card via `extract_handoff_card.py --jsonl ...` and hand off
    to a fresh `--chat new` or worker.
  - Otherwise on SessionStart(compact): lightweight compact pointer to the .jsonl path.

Pure Python stdlib, fail-open (exit 0 with `{}`).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time

HOME_SIZE_BYTES = 4 * 1024 * 1024
WORKER_SIZE_BYTES = 15 * 1024 * 1024
HOME_COMPACT_MIN = 1
WORKER_COMPACT_MIN = 2
HANDOFF_SCRIPT = "~/.orca/bots/shared-rules/extract_handoff_card.py"
COMPACT_NEEDLE = b'"compact_boundary"'


def _tel(action: str, detail: str = "") -> None:
    try:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        path = os.environ.get("OPS_TELEMETRY_PATH") or os.path.expanduser(
            "~/.orca/state/ops_telemetry.jsonl"
        )
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        rec = {
            "ts": ts[:-2] + ":" + ts[-2:],
            "component": "post_compact_pointer",
            "action": action,
            "bytes_saved": 0,
            "exit": 0,
        }
        if detail:
            rec["detail"] = detail
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _orca_root() -> str:
    return os.path.realpath(
        os.path.expanduser(os.environ.get("ORCA_ROOT") or "~/.orca")
    )


def _is_home_session() -> bool:
    """Identify Orca Bot Home chats precisely via agent-session-domain.db PK lookup."""
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
    if not sid:
        return False
    db_path = os.environ.get("ORCA_AGENT_SESSION_DB") or os.path.join(
        _orca_root(), "agent-session-domain.db"
    )
    if not db_path or not os.path.isfile(db_path):
        return False
    bots_prefix = os.path.join(_orca_root(), "bots") + os.sep
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        try:
            row = conn.execute(
                "SELECT json_extract(record_json, '$.conversationName'), "
                "json_extract(record_json, '$.launchDirectory') "
                "FROM agent_session_records WHERE session_id IN (?, ?) LIMIT 1",
                (sid, sid.lower()),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            return False
        conv_name, launch_dir = str(row[0] or ""), str(row[1] or "")
        if conv_name != "Home" or not launch_dir:
            return False
        return os.path.realpath(launch_dir).startswith(bots_prefix)
    except Exception:
        return False


def _transcript_stats(transcript_path: str, *, skip_scan_above: int | None = None) -> tuple[int, int]:
    """Return (size_bytes, compact_count) using lightweight /tmp stat cache to avoid hot-path rescans."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return 0, 0
    try:
        st = os.stat(transcript_path)
    except OSError:
        return 0, 0
    size_bytes = st.st_size
    cache_dir = "/tmp/claude-out"
    key = re.sub(r"[^a-zA-Z0-9_-]", "", os.path.basename(transcript_path))[:48] or "x"
    cache_path = os.path.join(cache_dir, f".pcp_compact_{key}.json")
    try:
        with open(cache_path, encoding="utf-8") as cf:
            c = json.load(cf)
        if c.get("p") == transcript_path and c.get("sz") == size_bytes and c.get("mt") == st.st_mtime_ns:
            return size_bytes, int(c.get("n") or 0)
    except Exception:
        pass
    if skip_scan_above is not None and size_bytes >= skip_scan_above:
        return size_bytes, 0
    compacts = 0
    try:
        with open(transcript_path, "rb") as fh:
            for line in fh:
                if COMPACT_NEEDLE in line and b'"subtype"' in line:
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(obj, dict) and obj.get("subtype") == "compact_boundary":
                        compacts += 1
        os.makedirs(cache_dir, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as cf:
            json.dump({"p": transcript_path, "sz": size_bytes, "mt": st.st_mtime_ns, "n": compacts}, cf)
    except OSError:
        pass
    return size_bytes, compacts


def _build_message(
    *,
    event: str,
    is_home: bool,
    transcript_path: str,
    size_bytes: int,
    compacts: int,
) -> tuple[str | None, str]:
    size_mb = size_bytes / (1024.0 * 1024.0)
    effective_compacts = max(compacts, 1) if event == "SessionStart" else compacts
    jsonl_arg = transcript_path or "<transcript.jsonl>"
    handoff_cmd = f"python3 {HANDOFF_SCRIPT} --jsonl {jsonl_arg} --scene rollover"

    if is_home and (effective_compacts >= HOME_COMPACT_MIN or size_bytes >= HOME_SIZE_BYTES):
        msg = (
            f"🚨 [强制执行·禁止口头拖延] Home 对话已超限（当前 {size_mb:.2f}MB / 压缩 {effective_compacts} 次，"
            "阈值 >=4MB 或 >=1 次压缩）。本轮回复完毕并核实无在途 Worker/未闭环回执后，必须**立刻执行**：\n"
            f"1) 若有在途事项未交割，先跑 `{handoff_cmd}` 将交接卡落盘；\n"
            "2) 立刻执行 `orca bot new-chat` 换新 Home 对话。\n"
            "严禁只口头回复“收到/稍后换/下轮换”而不执行 `orca bot new-chat`！"
        )
        return msg, f"home_hard:{size_mb:.1f}MB:c{effective_compacts}"

    if (not is_home) and (effective_compacts >= WORKER_COMPACT_MIN or size_bytes >= WORKER_SIZE_BYTES):
        msg = (
            f"⚠️ [强收敛交割指令] 当前子对话/Worker 上下文已严重膨胀（{size_mb:.2f}MB / 压缩 {effective_compacts} 次，"
            "阈值 >=15MB 或 >=2 次压缩）。请在本轮收敛当前子步骤，立即运行 "
            f"`{handoff_cmd}` 输出精简交接卡并交割至新 `--chat new` 或新 Worker，禁止继续在超长历史中追加探索！"
        )
        if event == "SessionStart" and transcript_path:
            msg = f"[post_compact_pointer] Compaction #{effective_compacts} (`{transcript_path}`).\n" + msg
        return msg, f"worker_converge:{size_mb:.1f}MB:c{effective_compacts}"

    if event == "SessionStart":
        parts = [f"[post_compact_pointer] 本会话已完成第 {effective_compacts} 次上下文自动压缩（{size_mb:.2f}MB）。"]
        if transcript_path:
            parts.append(
                f"原始完整历史记录保存在 `{transcript_path}`；"
                "若摘要缺失具体行号/参数/报错细节，请用 `rg -n` 按关键词定点检索该 `.jsonl`，避免整文件重读或凭记忆猜测。"
            )
        return "\n".join(parts), f"compact_pointer:c{effective_compacts}"

    return None, ""


def main() -> int:
    action = "pass"
    detail = ""
    event = ""
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            print("{}")
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            print("{}")
            return 0

        event = str(payload.get("hook_event_name") or "SessionStart").strip()
        if event not in ("SessionStart", "UserPromptSubmit"):
            print("{}")
            return 0
        if event == "SessionStart":
            source = payload.get("source")
            if source and source != "compact":
                print("{}")
                return 0

        transcript_path = str(payload.get("transcript_path") or "").strip()
        is_home = _is_home_session()
        skip_above = (0 if event == "SessionStart" else HOME_SIZE_BYTES) if is_home else (WORKER_SIZE_BYTES if event == "UserPromptSubmit" else None)
        size_bytes, compacts = _transcript_stats(transcript_path, skip_scan_above=skip_above)

        msg, detail = _build_message(
            event=event,
            is_home=is_home,
            transcript_path=transcript_path,
            size_bytes=size_bytes,
            compacts=compacts,
        )
        if not msg:
            print("{}")
            return 0

        out = {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": msg,
            }
        }
        print(json.dumps(out, ensure_ascii=False))
        action = "inject"
        return 0
    except Exception:
        print("{}")
        return 0
    finally:
        if event == "SessionStart" or action == "inject":
            _tel(action, detail)


if __name__ == "__main__":
    sys.exit(main())
