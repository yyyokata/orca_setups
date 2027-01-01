#!/usr/bin/env python3
"""Zero-token structured Handoff Card extractor from a Claude Code .jsonl transcript.

Usage:
  python3 extract_handoff_card.py --jsonl <path> [--goal '...'] [--scene rollover] [--max-lines 40]

Pure Python stdlib. Streams line-by-line so large transcripts (>30MB) finish in <1s.
Guaranteed output <= --max-lines (default 40).
"""
import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
from collections import OrderedDict
from pathlib import Path

VERIFY_CMD_RE = re.compile(
    r"\b(pytest|py\.test|unittest|ctest|ninja|cargo\s+(?:test|check|clippy|build)|"
    r"go\s+test|npm\s+(?:test|run\s+(?:test|build))|audit-public-safety|"
    r"collect_daily_facts|pre_bash_guard|pre_read_guard|post_compact_pointer|"
    r"repomap|extract_handoff_card|git\s+diff\s+--exit-code|gh\s+pr\s+checks)\b",
    re.I,
)
COMMIT_SHA_RE = re.compile(r"\[([A-Za-z0-9_./-]+)\s+([0-9a-f]{7,40})\]")
EXIT_LINE_RE = re.compile(r"^exit=(-?\d+)\s*$")
NOISE_PREFIXES = ("──── From:", "---- From:", "[Orca:", "[Orca sent ", "This session is being continued", "You are working inside Orca")
PREAMBLE_PREFIXES = ("[Orca:", "[Orca rules update]", "[Your memory/", "[Your MEMORY.md", "[Your SOUL.md",
                     "[The skills from your linked projects", "[Since your last message:")


def _first_line_exit_code(text: str) -> int | None:
    """Parse the structured first-line ``exit=<int>`` contract only."""
    lines = (text or "").splitlines()
    if not lines:
        return None
    m = EXIT_LINE_RE.match(lines[0].strip())
    if not m:
        return None
    return int(m.group(1))


def _clean_one_line(text: str, limit: int = 110) -> str:
    s = re.sub(r"\s+", " ", (text or "")).strip()
    if len(s) > limit:
        return s[: limit - 1].rstrip() + "…"
    return s


def _extract_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for blk in content:
            if isinstance(blk, dict):
                if blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    parts.append(blk["text"])
                elif isinstance(blk.get("content"), str):
                    parts.append(blk["content"])
        return "\n".join(parts)
    return ""


def _strip_system_tags(text: str) -> str:
    t = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S)
    t = re.sub(r"<[^>]+>", "", t)
    return t.strip()


def _strip_system_reminders(text: str) -> str:
    return re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S).strip()


def _strip_orca_preambles(text: str) -> str:
    lines = text.splitlines()
    n, i = len(lines), 0

    def skip_fence(k: int) -> int:
        while True:
            while k < n and not lines[k].strip(): k += 1
            if k < n and lines[k].strip().startswith("<<<"):
                k += 1
                while k < n and lines[k].strip() != ">>>": k += 1
                if k < n: k += 1
            else:
                return k

    while i < n:
        while i < n and not lines[i].strip(): i += 1
        if i >= n: return ""
        head = lines[i].strip()
        if not head.startswith(PREAMBLE_PREFIXES): break
        skills = head.startswith("[The skills from your linked projects")
        soul = head.startswith("[Your SOUL.md")
        mem = head.startswith(("[Your memory/", "[Your MEMORY.md"))
        since = head.startswith("[Since your last message:")
        i += 1
        if since:
            depth = head.count("[") - head.count("]")
            j = i
            while depth > 0 and j < n:
                depth += lines[j].count("[") - lines[j].count("]")
                j += 1
            if depth > 0:
                i -= 1
                break
            i = j
        elif skills:
            while i < n and not lines[i].strip(): i += 1
            if i < n and lines[i].strip() == "## Skills from linked projects": i += 1
            while i < n and not lines[i].strip(): i += 1
            while i < n and lines[i].strip().startswith("Skills from "):
                i += 1
                while i < n and (not lines[i].strip() or lines[i].strip().startswith("- ")): i += 1
                while i < n and not lines[i].strip(): i += 1
        elif soul:
            while i < n:
                cur = lines[i].strip()
                if cur.startswith(PREAMBLE_PREFIXES + NOISE_PREFIXES): break
                if cur.startswith("<<<"):
                    i = skip_fence(i); break
                if cur == "## Never":
                    i += 1
                    while i < n and (not lines[i].strip() or lines[i].strip().startswith("- ")): i += 1
                    break
                i += 1
        elif mem:
            while i < n:
                cur = lines[i].strip()
                if not cur or cur.startswith(("Changed:", "Added:", "Removed:", "New:", "Deleted:")):
                    i += 1
                elif cur.startswith("<<<"):
                    i = skip_fence(i)
                else:
                    break
        else:
            while True:
                j = i
                while j < n and not lines[j].strip(): j += 1
                if j < n and lines[j].strip().startswith("<<<"):
                    i = skip_fence(j)
                else:
                    break
    return "\n".join(lines[i:]).strip()


HOME_TAIL_MARKER = "<!-- home-tail-carryover -->"
HOME_ECHO_HEAD_RE = re.compile(r"^\s*(?:#{1,6}\s*|\*\*)上一轮\s*Home\s*最后\s*3\s*句(?:\*\*)?\s*$")
TAIL_TURN_LINE_RE = re.compile(r"^\s*-\s*\[(?:\d{2}:\d{2}|--:--)\]\s*\*\*[^*\n]+\*\*[：:]")
TAIL_TURN_PARSE_RE = re.compile(r"^\s*-\s*\[(\d{2}:\d{2}|--:--)\]\s*\*\*([^*\n]+)\*\*[：:]\s*(.*)$")
OLD_JSONL_RE = re.compile(r"<!--\s*old_jsonl:\s*(.*?)\s*\|.*-->")


def _same_jsonl_ref(ref: str, current_jsonl) -> bool:
    if not ref: return False
    cur = str(current_jsonl)
    return os.path.realpath(ref) == os.path.realpath(cur) or (bool(os.path.basename(ref)) and os.path.basename(ref) == os.path.basename(cur))


def _drop_marker_lines(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if ln.strip() != HOME_TAIL_MARKER).strip()


def _strip_home_tail_echo(text: str) -> str:
    if text.rstrip().endswith(HOME_TAIL_MARKER):
        return ""
    lines = text.splitlines()
    n, i = len(lines), 0
    while i < n and not lines[i].strip(): i += 1
    if i >= n: return text
    if HOME_ECHO_HEAD_RE.match(lines[i]):
        j, tail, marker = i + 1, 0, False
        while j < n:
            s = lines[j].strip()
            if TAIL_TURN_LINE_RE.match(lines[j]): tail += 1; j += 1
            elif s == HOME_TAIL_MARKER: marker = True; j += 1
            elif not s or s == "---": j += 1
            else: break
        if tail or marker:
            return _drop_marker_lines("\n".join(lines[j:]))
        return _drop_marker_lines(text) if any(ln.strip() == HOME_TAIL_MARKER for ln in lines) else text
    j, tail, has_owner = i, 0, False
    while j < n and TAIL_TURN_LINE_RE.match(lines[j]):
        tail += 1
        if "**Owner**" in lines[j]: has_owner = True
        j += 1
    if tail >= 2 or (tail >= 1 and has_owner):
        while j < n and (not lines[j].strip() or lines[j].strip() in ("---", HOME_TAIL_MARKER)): j += 1
        return _drop_marker_lines("\n".join(lines[j:]))
    return _drop_marker_lines(text) if any(ln.strip() == HOME_TAIL_MARKER for ln in lines) else text


def _turn_hhmm(ts) -> str:
    try: return dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone().strftime("%H:%M")
    except Exception: return "--:--"


def _text_blocks(content) -> list:
    if isinstance(content, str): return [content]
    return [b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text"] if isinstance(content, list) else []


def is_home_carryover_only(jsonl_path, max_bytes: int = 4 * 1024 * 1024) -> bool:
    try:
        if os.path.getsize(jsonl_path) >= max_bytes:
            return False
        saw_carryover = False
        user_msgs = 0
        with Path(jsonl_path).open("r", encoding="utf-8", errors="ignore") as fp:
            for raw_line in fp:
                if not raw_line.strip():
                    continue
                if '"type"' not in raw_line or ('"user"' not in raw_line and '"assistant"' not in raw_line):
                    continue
                try:
                    obj = json.loads(raw_line)
                except Exception:
                    continue
                if not isinstance(obj, dict) or obj.get("isSidechain") or obj.get("type") not in ("user", "assistant"):
                    continue
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                role, content = msg.get("role"), msg.get("content")
                has_tools = isinstance(content, list) and any(
                    isinstance(b, dict) and b.get("type") in ("tool_use", "tool_result")
                    for b in content
                )
                if role == "user":
                    if obj.get("isCompactSummary") or obj.get("isMeta"):
                        continue
                    if has_tools:
                        return False
                    cleaned = []
                    for t in _text_blocks(content):
                        if not t.strip():
                            continue
                        c = _strip_system_reminders(t)
                        if not c:
                            continue
                        c = _strip_orca_preambles(c)
                        if not c or c.startswith("This session is being continued"):
                            continue
                        cleaned.append(c)
                    if not cleaned:
                        continue
                    if any(not c.startswith(NOISE_PREFIXES) for c in cleaned):
                        return False
                    user_msgs += 1
                    if user_msgs > 1:
                        return False
                elif role == "assistant":
                    if has_tools:
                        return False
                    text = "\n".join(t.strip() for t in _text_blocks(content) if t.strip())
                    if not text or re.sub(r"[`\s]+", "", text) == "NO_REPLY":
                        continue
                    if text.rstrip().endswith(HOME_TAIL_MARKER) or _strip_home_tail_echo(text) == "":
                        saw_carryover = True
                    else:
                        return False
        return saw_carryover
    except Exception:
        return False


def parse_transcript(jsonl_path: Path) -> dict:
    session_id = jsonl_path.stem
    cwd = ""
    git_branch = ""
    compacts = 0
    user_turns = 0
    first_user_goal = ""
    edited_files = OrderedDict()  # path -> count
    seen_tool_ids = set()
    commits = []  # (branch, sha)
    pending_bash = {}  # tool_use_id -> cmd
    passed_checks = []  # (seq, cmd_short, hint)
    failed_checks = []  # (seq, cmd_short, hint)
    seq = 0
    last_assistant_texts = []
    last_turns = []
    first_raw_user = ""

    with jsonl_path.open("r", encoding="utf-8", errors="ignore") as fp:
        for raw_line in fp:
            if not raw_line.strip():
                continue
            if '"compact_boundary"' in raw_line:
                try:
                    obj = json.loads(raw_line)
                    if obj.get("subtype") == "compact_boundary":
                        compacts += 1
                        continue
                except Exception:
                    pass
            try:
                obj = json.loads(raw_line)
            except Exception:
                continue

            if not cwd and isinstance(obj.get("cwd"), str) and obj["cwd"]:
                cwd = obj["cwd"]
            if isinstance(obj.get("gitBranch"), str) and obj["gitBranch"]:
                git_branch = obj["gitBranch"]

            msg = obj.get("message")
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            content = msg.get("content")

            if not obj.get("isSidechain") and obj.get("type") in ("user", "assistant"):
                hhmm = _turn_hhmm(obj.get("timestamp"))
                if role == "user" and not (obj.get("isCompactSummary") or obj.get("isMeta")):
                    keep = []
                    for t in _text_blocks(content):
                        c = _strip_system_reminders(t)
                        if not c: continue
                        c = _strip_orca_preambles(c)
                        if not c: continue
                        first_raw_user = first_raw_user or c[:120]
                        if not c.startswith(NOISE_PREFIXES): keep.append(c)
                    if keep: last_turns[:] = (last_turns + [(hhmm, "Owner", "\n".join(keep))])[-3:]
                elif role == "assistant":
                    text = _strip_home_tail_echo("\n".join(t.strip() for t in _text_blocks(content) if t.strip()))
                    if text and re.sub(r"[`\s]+", "", text) != "NO_REPLY": last_turns[:] = (last_turns + [(hhmm, "__BOT__", text)])[-3:]
            if role == "user":
                has_human_text = False
                if isinstance(content, str) and _strip_system_tags(content):
                    has_human_text = True
                elif isinstance(content, list):
                    for blk in content:
                        if not isinstance(blk, dict):
                            continue
                        if blk.get("type") == "text" and _strip_system_tags(blk.get("text") or ""):
                            has_human_text = True
                        elif blk.get("type") == "tool_result":
                            tid = blk.get("tool_use_id")
                            res_txt = _extract_text(blk.get("content"))
                            is_err = bool(blk.get("is_error"))
                            if tid and tid in pending_bash:
                                cmd = pending_bash.pop(tid)
                                for m in COMMIT_SHA_RE.finditer(res_txt):
                                    commits.append((m.group(1), m.group(2)[:10]))
                                if VERIFY_CMD_RE.search(cmd):
                                    seq += 1
                                    short_cmd = _clean_one_line(cmd, 68)
                                    exit_code = _first_line_exit_code(res_txt)
                                    bad = is_err or (exit_code is not None and exit_code != 0)
                                    snippet = _clean_one_line(
                                        (res_txt.strip().splitlines()[-1] if res_txt.strip() else ""),
                                        60,
                                    )
                                    if bad:
                                        failed_checks.append((seq, short_cmd, snippet or "failed"))
                                    else:
                                        passed_checks.append((seq, short_cmd, snippet or "ok"))
                if has_human_text:
                    txt = _strip_system_tags(_extract_text(content))
                    if txt and not txt.startswith("This session is being continued"):
                        user_turns += 1
                        if not first_user_goal:
                            for ln in txt.splitlines():
                                ln = ln.strip().lstrip("#>-* ")
                                if len(ln) >= 6:
                                    first_user_goal = _clean_one_line(ln, 110)
                                    break

            elif role == "assistant" and isinstance(content, list):
                turn_txt = []
                for blk in content:
                    if not isinstance(blk, dict):
                        continue
                    btype = blk.get("type")
                    if btype == "text" and isinstance(blk.get("text"), str):
                        t = blk["text"].strip()
                        if t:
                            turn_txt.append(t)
                    elif btype == "tool_use":
                        tid = blk.get("id")
                        if tid:
                            if tid in seen_tool_ids:
                                continue
                            seen_tool_ids.add(tid)
                        name = blk.get("name", "")
                        inp = blk.get("input") or {}
                        if name in ("Edit", "Write", "NotebookEdit"):
                            fp_val = inp.get("file_path") or inp.get("notebook_path")
                            if isinstance(fp_val, str) and fp_val:
                                edited_files[fp_val] = edited_files.get(fp_val, 0) + 1
                        elif name == "Bash":
                            cmd = inp.get("command")
                            if isinstance(cmd, str) and tid:
                                pending_bash[tid] = cmd
                if turn_txt:
                    last_assistant_texts.append("\n".join(turn_txt))
                    if len(last_assistant_texts) > 3:
                        last_assistant_texts.pop(0)

    return {
        "session_id": session_id,
        "cwd": cwd or "(unknown)",
        "git_branch": git_branch,
        "compacts": compacts,
        "user_turns": user_turns,
        "first_user_goal": first_user_goal or "(请补充一句话任务目标)",
        "edited_files": list(edited_files.items()),
        "commits": commits[-5:],
        "passed_checks": passed_checks[-5:],
        "failed_checks": failed_checks[-5:],
        "last_assistant_texts": last_assistant_texts,
        "last_turns": last_turns,
        "first_raw_user": first_raw_user,
    }


def _shorten_path(p: str, cwd: str) -> str:
    home = str(Path.home())
    if cwd and cwd != "(unknown)" and p.startswith(cwd.rstrip("/") + "/"):
        return p[len(cwd.rstrip("/")) + 1 :]
    if p.startswith(home + "/"):
        return "~/" + p[len(home) + 1 :]
    return p


def _extract_bullets(texts: list, limit: int = 3) -> list:
    bullets = []
    for txt in reversed(texts):
        for ln in txt.splitlines():
            s = ln.strip()
            if not s or s.startswith("```") or s.startswith("|"):
                continue
            if s.startswith(("- ", "* ", "1. ", "2. ", "3. ")) or "结论" in s or "禁止" in s or "保留" in s:
                cleaned = _clean_one_line(s.lstrip("-*0123456789. "), 105)
                if len(cleaned) >= 8 and cleaned not in bullets:
                    bullets.append(cleaned)
                    if len(bullets) >= limit:
                        return bullets
    if not bullets and texts:
        last_ln = _clean_one_line(texts[-1].splitlines()[-1], 105)
        if last_ln:
            bullets.append(last_ln)
    return bullets


def _trunc_utf8(s: str, n: int) -> str:
    b = s.encode("utf-8")
    return s if len(b) <= n else (b[: n - 3].decode("utf-8", "ignore").rstrip() + "…" if n > 3 else "")
def render_home_tail(data: dict, jsonl_path: Path, bot_dir: str, limit_bytes: int = 1800) -> str:
    turns = data.get("last_turns") or []
    if not turns: return ""
    try: bot_name = str(json.loads(Path(os.path.join(bot_dir, "bot.json")).read_text(encoding="utf-8")).get("name") or "").strip() or "Bot"
    except Exception: bot_name = "Bot"
    stamp = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    head = f"<!-- old_jsonl: {jsonl_path} | generated_at: {stamp} -->\n## 上一轮 Home 最后 3 句\n"
    foot = HOME_TAIL_MARKER + "\n"
    rows = [(f"- [{h}] **{bot_name if w == '__BOT__' else w}**：", re.sub(r"\s+", " ", t).strip()) for h, w, t in turns]
    lens = [len(t.encode("utf-8")) for _, t in rows]
    rem = max(0, limit_bytes - len(head.encode("utf-8")) - len(foot.encode("utf-8")) - sum(len(p.encode("utf-8")) + 1 for p, _ in rows))
    alloc, left = [0] * len(rows), len(rows)
    for idx in sorted(range(len(rows)), key=lambda k: lens[k]):
        take = min(lens[idx], rem // left)
        alloc[idx] = take; rem -= take; left -= 1
    out = head + "".join(p + _trunc_utf8(t, alloc[k]) + "\n" for k, (p, t) in enumerate(rows)) + foot
    assert len(out.encode("utf-8")) <= limit_bytes
    return out
def _db_home_identity(stem: str, db_path: str):
    if not db_path or not os.path.isfile(db_path): return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
        try:
            conn.execute("PRAGMA query_only=ON")
            sql = ("SELECT json_extract(record_json, '$.conversationName'), json_extract(record_json, '$.providerHandleChain') "
                   "FROM agent_session_records WHERE adopted_native_id = ? OR session_id = ?")
            try: rows = conn.execute(sql, (stem, stem)).fetchall()
            except sqlite3.OperationalError:
                rows = conn.execute("SELECT json_extract(record_json, '$.conversationName'), json_extract(record_json, '$.providerHandleChain') "
                                    "FROM agent_session_records WHERE session_id = ? OR record_json LIKE ?", (stem, f"%{stem}%")).fetchall()
            if not rows:
                sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
                if sid:
                    srows = conn.execute("SELECT json_extract(record_json, '$.conversationName'), json_extract(record_json, '$.providerHandleChain') "
                                         "FROM agent_session_records WHERE session_id IN (?, ?)", (sid, sid.lower())).fetchall()
                    rows = [r for r in srows if not r[1] or stem in str(r[1])]
            if not rows and os.path.getsize(db_path) <= 64 * 1024 * 1024:
                rows = conn.execute("SELECT json_extract(record_json, '$.conversationName'), json_extract(record_json, '$.providerHandleChain') "
                                    "FROM agent_session_records WHERE record_json LIKE ?", (f'%"{stem}"%',)).fetchall()
        finally: conn.close()
    except Exception:
        return None
    return any(str(conv or "").strip() == "Home" for conv, _ in rows) if rows else None
def _load_prev_home_tail(mem_dir: str, current_jsonl: Path) -> str:
    cands = []
    for name in ("last-home-tail.md", "last-home-tail.consumed.md"):
        p = os.path.join(mem_dir, name)
        try: st = os.lstat(p)
        except OSError: continue
        if stat.S_ISREG(st.st_mode) and 0 < st.st_size <= 4096:
            cands.append((st.st_mtime_ns, p))
    for _, p in sorted(cands, reverse=True):
        try:
            with open(p, encoding="utf-8", errors="replace") as fh: lines = fh.read().splitlines()
        except OSError:
            continue
        if not lines or not lines[0].strip().startswith("<!--"): continue
        m = OLD_JSONL_RE.match(lines[0].strip())
        if m and _same_jsonl_ref(m.group(1).strip(), current_jsonl): continue
        body = "\n".join(lines[1:]).strip("\n")
        if body.strip(): return body
    return ""


def _atomic_write(path: str, content: bytes) -> None:
    fd, tmp_path = tempfile.mkstemp(prefix=".last_home_tail_", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try: os.unlink(tmp_path)
        except OSError: pass
        raise


def _archive_unconsumed_tail(mem_dir: str, current_jsonl: Path) -> None:
    tail_path = os.path.join(mem_dir, "last-home-tail.md")
    try: st = os.lstat(tail_path)
    except OSError: return
    if not stat.S_ISREG(st.st_mode) or not (0 < st.st_size <= 4096): return
    try:
        with open(tail_path, "rb") as fh: raw = fh.read()
    except OSError: return
    lines = raw.decode("utf-8", errors="replace").splitlines()
    m = OLD_JSONL_RE.match(lines[0].strip()) if lines else None
    ref = m.group(1).strip() if m else ""
    if not ref or _same_jsonl_ref(ref, current_jsonl): return
    consumed_path = os.path.join(mem_dir, "last-home-tail.consumed.md")
    try:
        with open(consumed_path, "rb") as fh:
            if fh.read() == raw: return
    except OSError:
        pass
    _atomic_write(consumed_path, raw)


def _maybe_write_home_tail(data: dict, jsonl_path: Path, scene: str, explicit_bot_dir: str) -> None:
    if scene != "rollover": return
    try:
        bot_dir = os.path.expanduser((explicit_bot_dir or "").strip())
        if not bot_dir:
            cwd, root = str(data.get("cwd") or ""), os.path.realpath(os.path.expanduser(os.environ.get("ORCA_ROOT") or "~/.orca"))
            rc = os.path.realpath(cwd) if cwd and cwd != "(unknown)" else ""
            if not (rc.startswith(os.path.join(root, "bots") + os.sep) and os.path.isfile(os.path.join(rc, "bot.json"))): return
            db_path = os.environ.get("ORCA_AGENT_SESSION_DB") or os.path.join(root, "agent-session-domain.db")
            verdict = _db_home_identity(jsonl_path.stem, db_path)
            if verdict is None:
                fu = str(data.get("first_raw_user") or "").lstrip()
                if fu.startswith("You are working inside Orca") or (
                    fu.startswith(("──── From:", "---- From:")) and "ORCA:SIDE-CHAT" not in fu and "[自动换新]" not in fu
                ): return
            elif not verdict: return
            bot_dir = rc
        mem_dir = os.path.join(bot_dir, "memory")
        new_turns = data.get("last_turns") or []
        if not new_turns:
            prev_body = _load_prev_home_tail(mem_dir, jsonl_path)
            if not prev_body: return
            stamp = dt.datetime.now().astimezone().isoformat(timespec="seconds")
            if not prev_body.rstrip().endswith(HOME_TAIL_MARKER):
                prev_body = prev_body.rstrip() + "\n" + HOME_TAIL_MARKER
            content = f"<!-- old_jsonl: {jsonl_path} | generated_at: {stamp} -->\n{prev_body}\n".encode("utf-8")
        else:
            turns = list(new_turns)[-3:]
            if len(turns) < 3:
                prev_body = _load_prev_home_tail(mem_dir, jsonl_path)
                if prev_body:
                    prev_turns = []
                    for ln in prev_body.splitlines():
                        m = TAIL_TURN_PARSE_RE.match(ln)
                        if m: prev_turns.append((m.group(1), m.group(2), m.group(3)))
                    need = 3 - len(turns)
                    if need > 0: turns = (prev_turns[-need:] + turns)[-3:]
            content = render_home_tail({**data, "last_turns": turns}, jsonl_path, bot_dir).encode("utf-8")
        os.makedirs(mem_dir, exist_ok=True)
        _archive_unconsumed_tail(mem_dir, jsonl_path)
        _atomic_write(os.path.join(mem_dir, "last-home-tail.md"), content)
    except Exception as exc:
        print(f"WARN: last-home-tail write skipped: {exc}", file=sys.stderr)


def render_card(data: dict, jsonl_path: Path, scene: str, goal_override: str, max_lines: int) -> str:
    goal = _clean_one_line(goal_override, 115) if goal_override else data["first_user_goal"]
    cwd = data["cwd"]
    lines = [
        f"## Handoff Card ({scene})",
        f"- **目标**：{goal}",
        f"- **会话概况**：`{data['session_id'][:16]}` · `cwd={_shorten_path(cwd, '')}` · 压缩=`{data['compacts']}次` · 用户轮次=`{data['user_turns']}`",
    ]

    # Edited files & commits
    files = data["edited_files"]
    if files:
        shown = [f"`{_shorten_path(p, cwd)}`" + (f"(×{c})" if c > 1 else "") for p, c in files[-8:]]
        extra = f"（共 {len(files)} 个，示最近 8 个）" if len(files) > 8 else ""
        lines.append(f"- **已改文件**{extra}：{', '.join(shown)}")
    else:
        lines.append("- **已改文件**：无（纯只读/探测会话）")

    if data["commits"]:
        c_str = ", ".join(f"`{br}@{sha}`" for br, sha in data["commits"][-3:])
        lines.append(f"- **Commit / 分支**：{c_str}")
    elif data["git_branch"]:
        lines.append(f"- **Commit / 分支**：`{data['git_branch']}`（本次对话未见新 commit）")
    else:
        lines.append("- **Commit / 分支**：`uncommitted / non-git`")

    # Verification status
    lines.append("- **验证状态**：")
    if data["passed_checks"]:
        for _, cmd, hint in data["passed_checks"][-3:]:
            lines.append(f"  - 已通过：`{cmd}` → {hint}")
    else:
        lines.append("  - 已通过：（未在 Bash 历史中自动识别到标准测试命令，请按需补充）")

    last_pass_seq = data["passed_checks"][-1][0] if data["passed_checks"] else 0
    unresolved_fails = [(s, c, h) for s, c, h in data["failed_checks"] if s > last_pass_seq]
    if unresolved_fails:
        for _, cmd, hint in unresolved_fails[-3:]:
            lines.append(f"  - 失败/阻塞：`{cmd}` → {hint}")
    elif data["failed_checks"]:
        _, cmd, hint = data["failed_checks"][-1]
        lines.append(f"  - 失败/阻塞：当前无未决失败（历史曾失败 1 条 `{cmd[:45]}`，后续已有更新验证通过）")
    else:
        lines.append("  - 失败/阻塞：无")

    # Key decisions / do-not-regress points
    bullets = _extract_bullets(data["last_assistant_texts"], limit=3)
    lines.append("- **关键决策 / 禁止回退点**（交接前请人工核对）：")
    if bullets:
        for b in bullets:
            lines.append(f"  - {b}")
    else:
        lines.append("  - （请补充关键约束、已排除方案与禁止回退点）")

    # Exact next step
    lines.append("- **精确下一步动作**：")
    if unresolved_fails:
        _, last_cmd, last_err = unresolved_fails[-1]
        lines.append(f"  1. 先定位并修复失败验证 `{last_cmd}`（{last_err}），再推进后续项。")
    else:
        lines.append("  1. （请填写接棒后首条可执行动作：目标文件 / 命令 / 验收标准）")

    # Raw context pointer
    lines.append(
        f"- **原始上下文指针**：`{jsonl_path}`（缺细节用 `rg -n '<关键词>' '{jsonl_path}'` 定点查，禁整读）"
    )

    if len(lines) > max_lines:
        keep_tail = lines[-1]
        lines = lines[: max_lines - 2] + ["- …（已按上限截断，详见原始 .jsonl）", keep_tail]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Zero-token Handoff Card extractor from Claude Code .jsonl")
    ap.add_argument("--jsonl", required=True, help="Path to Claude Code session .jsonl transcript")
    ap.add_argument("--goal", default="", help="Optional explicit one-line goal override")
    ap.add_argument(
        "--scene",
        default="rollover",
        choices=["rollover", "cross-bot", "worker-relay"],
        help="Handoff scenario tag",
    )
    ap.add_argument("--max-lines", type=int, default=40, help="Hard line cap (default 40)")
    ap.add_argument("--bot-dir", default="", help="Optional Orca bot dir for memory/last-home-tail.md")
    args = ap.parse_args()

    jp = Path(args.jsonl).expanduser().resolve()
    if not jp.is_file():
        print(f"ERROR: jsonl not found: {jp}", file=sys.stderr)
        return 2

    data = parse_transcript(jp)
    card = render_card(data, jp, args.scene, args.goal, max(12, args.max_lines))
    print(card)
    _maybe_write_home_tail(data, jp, args.scene, args.bot_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
