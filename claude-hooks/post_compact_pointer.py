#!/usr/bin/env python3
"""SessionStart(compact) + UserPromptSubmit hook for transcript rollover enforcement.

Injects additionalContext:
  - Home Chat (compacts >= 1 or .jsonl >= 4MB): gentle reminder to finish the current
    turn and answer Owner normally; never run `orca bot new-chat` in the same turn as
    an Owner reply (idle >= 15m cron auto-rollover handles it safely, showing last 3 lines).
  - Sub-chat / Worker (compacts >= 2 or .jsonl >= 15MB): strong convergence directive
    to produce a handoff card via `extract_handoff_card.py --jsonl ...` and hand off
    to a fresh `--chat new` or worker.
  - Otherwise on SessionStart(compact): lightweight compact pointer to the .jsonl path.

Pure Python stdlib, fail-open (exit 0 with `{}`).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sqlite3
import stat
import sys
import time

HOME_SIZE_BYTES = 4 * 1024 * 1024
WORKER_SIZE_BYTES = 15 * 1024 * 1024
HOME_COMPACT_MIN = 1
WORKER_COMPACT_MIN = 2
HOME_TAIL_MARKER = "<!-- home-tail-carryover -->"
HANDOFF_SCRIPT = "~/.orca/bots/shared-rules/extract_handoff_card.py"
COMPACT_NEEDLE = b'"compact_boundary"'
SKILL_ROOT = "~/Workspace/performance/.claude/skills"
SKILL_RULES = (
    ("local-debug-helper", r"local-debug-helper|开发机起服|nova_serving_toolbox|构建\s*Snapshot"), ("serving-performance", r"serving-performance|实机压测|对称压测|(?<![A-Za-z0-9_-])ABBA(?![A-Za-z0-9_-])|(?<![A-Za-z0-9_])(?:GPU[467]|n017)(?![A-Za-z0-9_])"),
    ("metrics-guide", r"metrics-guide|指标前缀|线上指标|打点口径"), ("vendor-pilot-diff", r"pilot[\s_-]*diff|Pilot\s+job|test_platform|pass\s+rule|score\s+diff"),
    ("perf-platform-cli", r"(?<![A-Za-z0-9_-])perf-platform-cli(?![A-Za-z0-9_-])|(?<![A-Za-z0-9_])PilotBench(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])Perf\s+(?:Dataset|Task)(?![A-Za-z0-9_])"), ("snapshot-optimization-selector", r"snapshot-optimization|Snapshot\s*优化|Snapshot\s*开关|MLU\s+Snapshot\s+bitmap"),
    ("tune-component-a-serving", r"tune-component-a|component-a\s*调优|serving\s+tuning|maximum\s+stable\s+QPS|(?<![A-Za-z0-9_])infcli(?![A-Za-z0-9_])|(?<![A-Za-z0-9_])Pareto(?![A-Za-z0-9_])"),
)
SKILL_RES = [(n, re.compile(p, re.I)) for n, p in SKILL_RULES]; _perf-platformPERF_RE = re.compile(r"(?<![A-Za-z0-9_])perf-platformperf(?![A-Za-z0-9_])", re.I)
ALL_SKILLS = tuple(n for n, _ in SKILL_RULES); SKILL_REAL = {n: os.path.realpath(f"{SKILL_ROOT}/{n}/SKILL.md") for n in ALL_SKILLS}


def _tel(action: str, detail: str = "", **extra) -> None:
    try:
        if os.environ.get("ORCA_TELEMETRY_DISABLE") == "1":
            return
        path = os.environ.get("OPS_TELEMETRY_PATH")
        if not path:
            if (
                os.environ.get("PYTEST_CURRENT_TEST")
                or os.environ.get("UNITTEST")
                or os.environ.get("ORCA_TEST_MODE")
                or "pytest" in sys.modules
                or "unittest" in sys.modules
            ):
                return
            path = os.path.expanduser("~/.orca/state/ops_telemetry.jsonl")
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z")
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
        rec.update(extra)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _load_handoff_module():
    try:
        spec = importlib.util.spec_from_file_location("_pcp_handoff_card", os.path.expanduser(HANDOFF_SCRIPT))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def _is_home_carryover_only(transcript_path: str) -> bool:
    try:
        mod = _load_handoff_module()
        fn = getattr(mod, "is_home_carryover_only", None) if mod is not None else None
        return bool(fn(transcript_path)) if callable(fn) else False
    except Exception:
        return False


def _match_skills(prompt: str) -> list[str]:
    low = prompt.lower(); extra = {
        "local-debug-helper": "mps" in low and "numa" in low and "component-a" in low, "serving-performance": "压测" in prompt and any(k in low for k in ("qps", "p99", "吞吐", "nsys", "profiler")),
        "metrics-guide": re.search(r"(?<![A-Za-z0-9_])grafana(?![A-Za-z0-9_])", low) and "模型" in prompt}
    return [n for n, rx in SKILL_RES if (extra.get(n) or rx.search(prompt)) and (n != "perf-platform-cli" or not _perf-platformPERF_RE.search(prompt))]

def _scan_read_line(line: bytes, found: set[str], names: tuple[str, ...] = ALL_SKILLS) -> None:
    if b'"tool_use"' not in line: return
    if not ((b'"Read"' in line and b"skill.md" in line.lower()) or b'"Skill"' in line): return
    try: obj = json.loads(line)
    except Exception: return
    msg = obj.get("message") if isinstance(obj, dict) else None; blocks = (msg.get("content") if isinstance(msg, dict) else None) or (obj.get("content") if isinstance(obj, dict) else None)
    for b in blocks if isinstance(blocks, list) else ():
        if not isinstance(b, dict) or b.get("type") != "tool_use": continue
        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
        if b.get("name") == "Read" and isinstance(fp := inp.get("file_path"), str) and fp:
            rp = os.path.realpath(fp); found.update(n for n in names if rp == SKILL_REAL.get(n) or f"/{n}/skill.md" in fp.lower())
        elif b.get("name") == "Skill" and isinstance(s := inp.get("skill"), str) and (n := s.rsplit(":", 1)[-1].strip()) in names: found.add(n)

def _read_skills(transcript_path: str, names: tuple[str, ...] = ALL_SKILLS, *, any_one: bool = False) -> set[str]:
    found: set[str] = set()
    if not names: return found
    try:
        with open(transcript_path, "rb") as fh:
            for line in fh:
                _scan_read_line(line, found, names)
                if found and (any_one or len(found) >= len(names)): break
    except OSError: pass
    return found

def _orca_root() -> str:
    return os.path.realpath(
        os.path.expanduser(os.environ.get("ORCA_ROOT") or "~/.orca")
    )


def _home_bot_dir() -> str:
    """Return the Orca Bot Home bot dir via agent-session-domain.db PK lookup, or ""."""
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
    if not sid:
        return ""
    db_path = os.environ.get("ORCA_AGENT_SESSION_DB") or os.path.join(
        _orca_root(), "agent-session-domain.db"
    )
    if not db_path or not os.path.isfile(db_path):
        return ""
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
            return ""
        conv_name, launch_dir = str(row[0] or ""), str(row[1] or "")
        if conv_name != "Home" or not launch_dir:
            return ""
        real_dir = os.path.realpath(launch_dir)
        return real_dir if real_dir.startswith(bots_prefix) else ""
    except Exception:
        return ""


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
    is_compact_start: bool = False,
) -> tuple[str | None, str]:
    size_mb = size_bytes / (1024.0 * 1024.0)
    effective_compacts = max(compacts, 1) if is_compact_start else compacts
    jsonl_arg = transcript_path or "<transcript.jsonl>"
    handoff_cmd = f"python3 {HANDOFF_SCRIPT} --jsonl {jsonl_arg} --scene rollover"

    if is_home and (effective_compacts >= HOME_COMPACT_MIN or size_bytes >= HOME_SIZE_BYTES):
        carryover_skip = size_bytes < HOME_SIZE_BYTES and _is_home_carryover_only(transcript_path)
        if carryover_skip:
            _tel("skip", "home_carryover_only")
        else:
            msg = (
                f"⚠️ [Home 换新提醒] Home 已达换新阈值（当前 {size_mb:.2f}MB / 压缩 {effective_compacts} 次，"
                "阈值 >=4MB 或 >=1 次压缩）。本轮请正常完整回复 Owner，**严禁在回复真人对话的同一轮调用 `orca bot new-chat`**"
                "（会当场 SIGKILL 吞掉本轮回复并留下空窗口）；空闲 >=15 分钟后将由 `cron_cleanup_chats.py` 自动安全换新并回显最后 3 句。"
            )
            if event == "SessionStart" and transcript_path:
                msg = f"[post_compact_pointer] Compaction #{effective_compacts} (`{transcript_path}`).\n" + msg
            return msg, f"home_soft:{size_mb:.1f}MB:c{effective_compacts}"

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
        if compacts == 0 and not is_compact_start:
            return None, ""
        parts = [f"[post_compact_pointer] 本会话已完成第 {effective_compacts} 次上下文自动压缩（{size_mb:.2f}MB）。"]
        if transcript_path:
            parts.append(
                f"原始完整历史记录保存在 `{transcript_path}`；"
                "若摘要缺失具体行号/参数/报错细节，请用 `rg -n` 按关键词定点检索该 `.jsonl`，避免整文件重读或凭记忆猜测。"
            )
        return "\n".join(parts), f"compact_pointer:c{effective_compacts}"

    return None, ""


def _strip_prompt_preambles(prompt: str) -> str:
    """Strip leading Orca system preamble blocks and injected system-reminders from a prompt."""
    text = prompt or ""
    mod = _load_handoff_module()
    strip_sr = getattr(mod, "_strip_system_reminders", None) if mod is not None else None
    strip_op = getattr(mod, "_strip_orca_preambles", None) if mod is not None else None
    text = strip_sr(text) if callable(strip_sr) else re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S).strip()
    if callable(strip_op):
        text = strip_op(text)
    return text.strip()


def _consume_home_tail(bot_dir: str, transcript_path: str, prompt: str) -> tuple[str | None, str]:
    """One-shot consume memory/last-home-tail.md for the new Home session."""
    tail_path = os.path.join(bot_dir, "memory", "last-home-tail.md")
    try:
        st = os.lstat(tail_path)
        if not stat.S_ISREG(st.st_mode) or not (0 < st.st_size <= 4096) or time.time() - st.st_mtime >= 86400:
            return None, ""
        with open(tail_path, encoding="utf-8", errors="replace") as fh:
            content = fh.read()
    except OSError:
        return None, ""
    lines = content.splitlines()
    first = lines[0].strip() if lines else ""
    m = re.match(r"<!--\s*old_jsonl:\s*(.*?)\s*\|.*-->", first)
    if not m or not m.group(1).strip():
        return None, ""
    old_jsonl = m.group(1).strip()
    tp_real = os.path.realpath(transcript_path) if transcript_path else ""
    same_real = bool(tp_real) and os.path.realpath(old_jsonl) == tp_real
    same_base = bool(os.path.basename(old_jsonl)) and os.path.basename(old_jsonl) == os.path.basename(transcript_path)
    if same_real or same_base:
        return None, ""
    try:
        os.replace(tail_path, os.path.join(bot_dir, "memory", "last-home-tail.consumed.md"))
    except FileNotFoundError:
        return None, ""
    body = "\n".join(lines[1:]).strip()
    if not body:
        return None, ""
    clean = _strip_prompt_preambles(prompt)
    if "ORCA:SIDE-CHAT" in clean or "[自动换新]" in clean or clean.startswith(("──── From:", "---- From:")):
        if not body.rstrip().endswith(HOME_TAIL_MARKER):
            body = body.rstrip() + "\n" + HOME_TAIL_MARKER
        note = (
            f"以上为上一轮 Home 最后 3 句人机对话。本次为换新自动唤醒，请**把上述最后 3 句连同末尾 `{HOME_TAIL_MARKER}` 标记原样输出（禁止二次压缩、改写或截断，不要 NO_REPLY）**；"
            f"仅当确有需向 Owner 汇报的唤醒事项时才在其后补充，且补充时勿在文末保留该 `{HOME_TAIL_MARKER}` 标记。"
        )
        return f"{body}\n\n{note}", "home_tail:wake"
    body = re.sub(r"(?:\r?\n)?\s*" + re.escape(HOME_TAIL_MARKER) + r"\s*$", "", body).rstrip()
    if not body:
        return None, ""
    note = "以上为上一轮 Home 最后 3 句人机对话。请先在回复开头将上述最后 3 句原样输出（禁止二次压缩、改写或截断）以衔接上一轮上下文，再直接回答 Owner 当前消息。"
    return f"{body}\n\n{note}", "home_tail:owner"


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
        source = str(payload.get("source") or "").strip() if event == "SessionStart" else ""
        if event == "SessionStart" and source and source != "compact":
            print("{}")
            return 0
        is_compact_start = event == "SessionStart" and source == "compact"

        transcript_path = str(payload.get("transcript_path") or "").strip()
        bot_dir = _home_bot_dir()
        is_home = bool(bot_dir)
        skip_above = (0 if is_compact_start else HOME_SIZE_BYTES) if is_home else (WORKER_SIZE_BYTES if event == "UserPromptSubmit" else None)
        size_bytes, compacts = _transcript_stats(transcript_path, skip_scan_above=skip_above)

        msg, detail = _build_message(
            event=event,
            is_home=is_home,
            transcript_path=transcript_path,
            size_bytes=size_bytes,
            compacts=compacts,
            is_compact_start=is_compact_start,
        )
        if event == "UserPromptSubmit" and bot_dir:
            tail_msg, tail_detail = _consume_home_tail(bot_dir, transcript_path, str(payload.get("prompt") or ""))
            if tail_msg:
                msg = f"{msg}\n\n{tail_msg}" if msg else tail_msg
            if tail_detail:
                detail = f"{detail}|{tail_detail}" if detail else tail_detail
        prompt = payload.get("prompt")
        if event == "UserPromptSubmit" and isinstance(prompt, str) and prompt.strip() and (cands := _match_skills(prompt)):
            read = _read_skills(transcript_path, tuple(cands))
            hits = [n for n in cands if n not in read][:3]
            if hits:
                msg = (f"{msg}\n\n" if msg else "") + "[perf-skill-route] 命中压测/服务 Skill，实操前先 Read：\n" + "\n".join(f"- {n}: {SKILL_ROOT}/{n}/SKILL.md" for n in hits)
                _tel("skill_route_inject", ",".join(hits), skills=hits)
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
        action = "inject" if detail else action
        return 0
    except Exception:
        print("{}")
        return 0
    finally:
        if event == "SessionStart" or action == "inject":
            _tel(action, detail)


if __name__ == "__main__":
    sys.exit(main())
