#!/usr/bin/env python3
"""SessionStart(compact) + UserPromptSubmit hook for transcript rollover enforcement.

Injects additionalContext:
  - Home Chat (compacts >= 1 or .jsonl >= 4MB): gentle reminder to finish the current
    turn and answer Owner normally; never run `orca bot new-chat` in the same turn as
    an Owner reply (idle >= 15m cron auto-rollover handles it safely, showing last 3 lines).
  - Sub-chat / Worker (compacts >= 2 or .jsonl >= 5MB; Bot sub-chat also >= 80 assistant calls):
    role-specific convergence directive with an isolated handoff card written directly;
    Repo Worker converges to a fresh Worker.
  - Otherwise on SessionStart(compact): lightweight compact pointer to the .jsonl path.

Pure Python stdlib, fail-open (exit 0 with `{}`).
"""

from __future__ import annotations

import json
import os
import sys
import time


HOME_SIZE_BYTES = 4 * 1024 * 1024
WORKER_SIZE_BYTES = 5 * 1024 * 1024
try:
    WORKER_SIZE_BYTES = int(os.environ.get("ORCA_SUBCHAT_SIZE_BYTES") or WORKER_SIZE_BYTES)
except ValueError:
    pass
HOME_COMPACT_MIN = 1
WORKER_COMPACT_MIN = 2
SUBCHAT_CALLS_MIN = 80
try:
    _calls_min = int(os.environ.get("ORCA_SUBCHAT_CALLS_MIN") or SUBCHAT_CALLS_MIN)
    if _calls_min > 0:
        SUBCHAT_CALLS_MIN = _calls_min
except ValueError:
    pass
WORKER_CARD_DIR = "/tmp/claude-out"
HOME_TAIL_MARKER = "<!-- home-tail-carryover -->"
HANDOFF_SCRIPT = "~/.orca/bots/shared-rules/extract_handoff_card.py"
COMPACT_NEEDLE = b'"compact_boundary"'
SKILL_ROOT = "~/Workspace/performance/.claude/skills"
_BENCH_RUNNER_PATH = "~/Workspace/performance/common/tools/bench_runner.py"
_PROTOCOLS_MOD = None
_PROTOCOLS_LOADED = False


def _protocols_candidate_path():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("ORCA_PROTOCOLS_PATH"),
        os.path.join(os.path.dirname(here), "shared-rules", "common", "protocols.py"),
        os.path.expanduser("~/.orca/bots/shared-rules/common/protocols.py"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return ""


def _load_protocols_module():
    """Load shared-rules/common/protocols.py read-only; fail closed when unavailable."""
    global _PROTOCOLS_MOD, _PROTOCOLS_LOADED
    if _PROTOCOLS_LOADED:
        return _PROTOCOLS_MOD
    _PROTOCOLS_LOADED = True
    for path in (_protocols_candidate_path(),):
        if not path:
            continue
        try:
            import importlib.util
            spec = importlib.util.spec_from_file_location("_pcp_protocols", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            if hasattr(mod, "parse_headers") and hasattr(mod, "SKILL_KINDS"):
                _PROTOCOLS_MOD = mod
                return mod
        except Exception:
            continue
    return None


def _load_skill_kinds():
    """Read exact SKILL_KINDS from protocols SSOT, with a tiny mtime-keyed cache for hook latency."""
    if _PROTOCOLS_LOADED and _PROTOCOLS_MOD is None:
        return None
    if _PROTOCOLS_MOD is not None:
        vals = getattr(_PROTOCOLS_MOD, "SKILL_KINDS", None)
        return tuple(vals) if vals else None
    path = _protocols_candidate_path()
    if not path:
        return None
    try:
        st = os.stat(path)
        cache_path = os.path.join(_cache_dir(), ".pcp_skill_kinds.json")
        with open(cache_path, encoding="utf-8") as fh:
            c = json.loads(fh.read())
        if (isinstance(c, dict) and c.get("path") == path and c.get("mtime_ns") == st.st_mtime_ns
                and c.get("size") == st.st_size and isinstance(c.get("skills"), list)):
            skills = tuple(x for x in c["skills"] if isinstance(x, str))
            if skills:
                return skills
    except Exception:
        pass
    mod = _load_protocols_module()
    vals = getattr(mod, "SKILL_KINDS", None) if mod is not None else None
    if not vals:
        return None
    skills = tuple(sorted(vals))
    try:
        os.makedirs(_cache_dir(), exist_ok=True)
        with open(os.path.join(_cache_dir(), ".pcp_skill_kinds.json"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"path": path, "mtime_ns": st.st_mtime_ns, "size": st.st_size, "skills": list(skills)}, ensure_ascii=False))
    except Exception:
        pass
    return skills


def _all_skills() -> tuple[str, ...]:
    mod = _load_protocols_module()
    vals = getattr(mod, "SKILL_KINDS", ()) if mod is not None else ()
    return tuple(sorted(vals))


def _skill_real_map() -> dict[str, str]:
    return {n: os.path.realpath(f"{SKILL_ROOT}/{n}/SKILL.md") for n in _all_skills()}


ALL_SKILLS = ()
SKILL_REAL = {}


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
        import importlib.util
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


_META_PREFIXES = (
    "Base directory for this skill:",
    "Reload of /",
    "Skill /",
    "# Update Config Skill",
    "[Orca sent this automation run",
    "[Orca rules update:",
    "<task-notification>",
)
_WORKER_PREAMBLE = "You are working inside Orca, a multi-agent IDE. You are a dispatched worker."


def _is_from_header_line(line: str) -> bool:
    return (line or "").lstrip().startswith(("──── From:", "---- From:"))


def _is_chat_bridge_header(line: str) -> bool:
    s = (line or "").strip().lower()
    for dash in ("────", "----"):
        prefix = f"{dash} from: chat-bridge (chat-bridge) (handoff)"
        if s.startswith(prefix) and s[len(prefix):].strip() in ("────", "----"):
            return True
    return False


def _strip_system_reminders(text: str) -> str:
    out: list[str] = []
    pos = 0
    open_tag, close_tag = "<system-reminder>", "</system-reminder>"
    while True:
        start = text.find(open_tag, pos)
        if start < 0:
            out.append(text[pos:])
            break
        end = text.find(close_tag, start + len(open_tag))
        if end < 0:
            out.append(text[pos:])
            break
        out.append(text[pos:start])
        pos = end + len(close_tag)
    return "".join(out)


def _is_more_changed_line(line: str) -> bool:
    if not line.startswith("("):
        return False
    digits = ""
    for ch in line[1:]:
        if ch.isdigit():
            digits += ch
        else:
            break
    return bool(digits) and line[1 + len(digits):].startswith(" more changed")


def _skill_header_zone(prompt: str) -> str:
    """Extract only the explicit protocol header zone (never free-text body)."""
    if not isinstance(prompt, str):
        return ""
    text = prompt.strip()
    if not text:
        return ""
    stripped = _strip_prompt_preambles(text)
    marker = "=== TASK ==="
    midx = text.find(marker)
    if midx >= 0 and _WORKER_PREAMBLE in text[:midx]:
        text = text[midx + len(marker):].strip()
    elif stripped.startswith(marker):
        text = stripped[len(marker):].strip()
    else:
        text = stripped
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return ""
    zone: list[str] = []
    start = 0
    if lines[0].startswith(("──── From:", "---- From:")):
        zone.append(lines[0])
        start = 1
        if start < len(lines) and lines[start].startswith("Subject:"):
            zone.append(lines[start])
            start += 1
    for line in lines[start:]:
        if not line.startswith("[") or line.startswith(("[Agent mail", "[Payload:")):
            break
        is_tag_only = line.endswith("]")
        zone.append(line)
        if not is_tag_only:
            break
    return "\n".join(zone)


def _explicit_skills(zone: str, allowed) -> list[str]:
    """Extract explicit [skill:<name>] tags in header zone; payload must be exact SKILL_KINDS."""
    hits: list[str] = []
    i, n = 0, len(zone)
    while i < n:
        j = zone.find("[", i)
        if j < 0:
            break
        if j > 0 and zone[j - 1] == "[":
            i = j + 1
            continue
        k = j + 1
        if k >= n or not (("a" <= zone[k] <= "z") or ("A" <= zone[k] <= "Z")):
            i = j + 1
            continue
        k += 1
        while k < n and (("a" <= zone[k] <= "z") or ("A" <= zone[k] <= "Z") or ("0" <= zone[k] <= "9") or zone[k] in "_-"):
            k += 1
        kind = zone[j + 1:k]
        if k >= n or zone[k] != ":":
            i = j + 1
            continue
        end = zone.find("]", k + 1)
        nl = zone.find("\n", k + 1)
        if end < 0 or (nl >= 0 and nl < end):
            i = j + 1
            continue
        payload = zone[k + 1:end]
        if kind == "skill" and "[" not in payload and payload in allowed and payload not in hits:
            hits.append(payload)
        i = end + 1
    return hits


def _match_skills(prompt: str) -> list[str]:
    """Match only explicit [skill:<name>] protocol headers validated by protocols.SKILL_KINDS."""
    if not isinstance(prompt, str) or "[skill:" not in prompt.lower():
        return []
    zone = _skill_header_zone(prompt)
    if not zone:
        return []
    kinds = _load_skill_kinds()
    if not kinds:
        return []
    return _explicit_skills(zone, set(kinds))


def _perf_hint(hits: list[str]) -> str:
    lines = [f"- {n}: {SKILL_ROOT}/{n}/SKILL.md" for n in hits]
    if "serving-performance" in hits and os.path.isfile(_BENCH_RUNNER_PATH):
        lines.append(f"- 本地压测入口（参考）: {_BENCH_RUNNER_PATH}")
    return "[perf-skill-route] 命中压测/服务 Skill，实操前先 Read：\n" + "\n".join(lines)


def _scan_read_line(line: bytes, found: set[str], names: tuple[str, ...] | None = None) -> None:
    if names is None:
        names = _all_skills()
    if b'"tool_use"' not in line: return
    if not ((b'"Read"' in line and b"skill.md" in line.lower()) or b'"Skill"' in line): return
    try: obj = json.loads(line)
    except Exception: return
    msg = obj.get("message") if isinstance(obj, dict) else None; blocks = (msg.get("content") if isinstance(msg, dict) else None) or (obj.get("content") if isinstance(obj, dict) else None)
    skill_real = _skill_real_map()
    for b in blocks if isinstance(blocks, list) else ():
        if not isinstance(b, dict) or b.get("type") != "tool_use": continue
        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
        if b.get("name") == "Read" and isinstance(fp := inp.get("file_path"), str) and fp:
            rp = os.path.realpath(fp); found.update(n for n in names if rp == skill_real.get(n) or f"/{n}/skill.md" in fp.lower())
        elif b.get("name") == "Skill" and isinstance(s := inp.get("skill"), str) and (n := s.rsplit(":", 1)[-1].strip()) in names: found.add(n)

def _read_skills(transcript_path: str, names: tuple[str, ...] | None = None, *, any_one: bool = False) -> set[str]:
    found: set[str] = set()
    if names is None:
        names = _all_skills()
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


def _cache_dir() -> str:
    return os.environ.get("ORCA_PCP_CACHE_DIR") or WORKER_CARD_DIR


def _relay_db_timeout() -> float:
    try:
        return max(0.05, min(2.0, float(os.environ.get("ORCA_PCP_RELAY_TIMEOUT") or 0.5)))
    except ValueError:
        return 0.5


def _relay_title_open(adb: str, cand: str) -> str | None:
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{adb}?mode=ro", uri=True, timeout=0.5)
        try:
            conn.execute("PRAGMA query_only=ON")
            q = "SELECT 1 FROM agent_session_tabs WHERE lower(session_id)=? UNION ALL SELECT 1 FROM agent_session_background WHERE lower(session_id)=? LIMIT 1"
            if not conn.execute(q, (cand, cand)).fetchone(): return None
            row = conn.execute("SELECT json_extract(record_json, '$.conversationName') FROM agent_session_records WHERE lower(session_id)=? LIMIT 1", (cand,)).fetchone()
            return str(row[0]).strip() if row and row[0] else ""
        finally: conn.close()
    except Exception: return None


def _relay_cache_read(sid: str, adb: str) -> tuple[str, str] | None:
    path = os.path.join(_cache_dir(), f".pcp_relay_{sid[:8]}.json")
    try:
        with open(path, encoding="utf-8") as fh: c = json.loads(fh.read())
        ns = str(c.get("new_sid") or "").strip().lower()
        title = _relay_title_open(adb, ns) if ns and ns != sid else None
        if title is not None: return ns, title or str(c.get("subject") or "").strip() or "新子对话"
        if ns: os.remove(path)
    except Exception: pass
    return None


def _relay_detect_native(odb: str, sid: str) -> dict | None:
    """Read-only native SQLite lookup of an explicit protocols rollover-relay handoff."""
    mod = _load_protocols_module()
    if mod is None or not odb or not os.path.isfile(odb): return None
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{odb}?mode=ro", uri=True, timeout=_relay_db_timeout())
        try:
            conn.execute("PRAGMA query_only=ON")
            runs = {}
            for rid, csid in conn.execute("SELECT id, coordinator_orca_session_id FROM runs"):
                if rid is not None and csid:
                    runs[str(rid).strip().lower()] = str(csid).strip().lower()
            rows = conn.execute(
                "SELECT m.from_handle, m.to_handle, m.subject, m.body FROM messages m "
                "JOIN bot_requests br ON br.message_id=m.id "
                "WHERE br.from_bot_id=br.to_bot_id AND br.from_bot_id IS NOT NULL AND br.from_bot_id!='' "
                "AND br.purpose='handoff' AND (m.body LIKE '%[rollover-relay%' OR m.subject LIKE '%[rollover-relay%') "
                "ORDER BY m.created_at DESC, m.sequence DESC"
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return None
    def sid_of(handle) -> str:
        h = str(handle or "").strip().lower()
        if h.startswith("orca_session_id:"): return h[16:].strip()
        if h.startswith("run:"): return runs.get(h[4:].strip(), "")
        return ""
    def is_relay(text) -> bool:
        try:
            return bool(mod.parse_headers(str(text or "")).get("rollover_relays"))
        except Exception:
            return False
    for fh, th, subject, body in rows:
        subj = str(subject or "")
        if not (is_relay(subj) or is_relay(body)):
            continue
        old, new = sid_of(fh), sid_of(th)
        if old == sid and new and new != old:
            return {"new_sid": new, "subject": subj}
    return None


def _relay_detect_open() -> tuple[str, str] | None:
    """Cold-path only: detect an open rollover-relay target for the current session (fail-open)."""
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip().lower()
    if not sid: return None
    root = _orca_root()
    adb = os.environ.get("ORCA_AGENT_SESSION_DB") or os.path.join(root, "agent-session-domain.db")
    odb = os.environ.get("ORCA_ORCHESTRATION_DB") or os.path.join(root, "orchestration.db")
    cached = _relay_cache_read(sid, adb)
    if cached: return cached
    found = _relay_detect_native(odb, sid)
    new_sid = str(found.get("new_sid") or "").strip().lower() if isinstance(found, dict) else ""
    if not new_sid or new_sid == sid: return None
    title = _relay_title_open(adb, new_sid)
    if title is None: return None
    res = (new_sid, title or str(found.get("subject") or "").strip() or "新子对话")
    try:
        cache_dir = _cache_dir()
        os.makedirs(cache_dir, exist_ok=True)
        with open(os.path.join(cache_dir, f".pcp_relay_{sid[:8]}.json"), "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"new_sid": new_sid, "subject": str(found.get("subject") or "")}, ensure_ascii=False))
    except Exception: pass
    return res

_IDENTITY_CACHE: dict = {}
_IDENTITY_FILE_TTL = 3600.0


def _identity_cache_path(sid: str) -> str:
    key = "".join(ch for ch in sid if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "_-")[:64] or "x"
    return os.path.join(_cache_dir(), f".pcp_identity_{key}.json")


def _identity_cache_read(sid: str, db: str):
    try:
        with open(_identity_cache_path(sid), encoding="utf-8") as fh:
            c = json.loads(fh.read())
        if (isinstance(c, dict) and c.get("sid") == sid and c.get("db") == db
                and time.time() - float(c.get("ts") or 0) < _IDENTITY_FILE_TTL):
            role = c.get("role")
            bot_dir = str(c.get("bot_dir") or "")
            if role in ("home", "bot_subchat", "repo_worker"):
                if role == "repo_worker":
                    return (False, "", "repo_worker")
                if bot_dir and os.path.isdir(bot_dir):
                    return (role == "home", bot_dir, role)
    except Exception:
        pass
    return None


def _session_identity() -> tuple[bool, str, str]:
    """Return (is_home, bot_dir, role) via one agent_session_records PK lookup (cached)."""
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
    db = os.environ.get("ORCA_AGENT_SESSION_DB") or os.path.join(_orca_root(), "agent-session-domain.db")
    if not sid or not os.path.isfile(db): return False, "", "repo_worker"
    key = (sid, db)
    if key in _IDENTITY_CACHE: return _IDENTITY_CACHE[key]
    cached = _identity_cache_read(sid, db)
    if cached is not None:
        _IDENTITY_CACHE[key] = cached
        return cached
    result: tuple[bool, str, str] = (False, "", "repo_worker")
    found_row = False
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
        try:
            conn.execute("PRAGMA query_only=ON")
            row = conn.execute(
                "SELECT json_extract(record_json, '$.conversationName'), json_extract(record_json, '$.launchDirectory') "
                "FROM agent_session_records WHERE session_id IN (?, ?) LIMIT 1", (sid, sid.lower()),
            ).fetchone()
        finally: conn.close()
        found_row = row is not None
        real_dir = os.path.realpath(str(row[1])) if row and row[1] else ""
        if real_dir.startswith(os.path.join(_orca_root(), "bots") + os.sep):
            if str(row[0] or "") == "Home": result = (True, real_dir, "home")
            elif os.path.isfile(os.path.join(real_dir, "bot.json")): result = (False, real_dir, "bot_subchat")
    except Exception: pass
    _IDENTITY_CACHE[key] = result
    if found_row:
        try:
            os.makedirs(_cache_dir(), exist_ok=True)
            with open(_identity_cache_path(sid), "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"sid": sid, "db": db, "ts": int(time.time()),
                                     "is_home": result[0], "bot_dir": result[1], "role": result[2]}, ensure_ascii=False))
        except Exception:
            pass
    return result


def _home_bot_dir() -> str:
    is_home, bot_dir, _ = _session_identity()
    return bot_dir if is_home else ""


def _ensure_subchat_card(bot_dir: str, transcript_path: str, event: str) -> str:
    """Write an isolated rollover card directly via parse_transcript/render_card (throttled), or reuse it."""
    sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
    stem = (sid or os.path.splitext(os.path.basename(transcript_path))[0])[:8].lower()
    card_path = os.path.join(bot_dir, "memory", "handoff-cards", f"subchat-{stem}.md") if bot_dir else os.path.join(_cache_dir(), f"handoff-worker-{stem}.md")
    try: st = os.stat(transcript_path)
    except OSError: return card_path
    if event != "SessionStart":
        try:
            import re
            with open(card_path, encoding="utf-8", errors="replace") as fh:
                m = re.match(r"^<!--\s*jsonl:(.*?)\s*\|\s*sz:(\d+)\s*\|\s*mt:(\d+)\s*-->$", fh.readline().strip())
            if m and os.path.realpath(m.group(1)) == os.path.realpath(transcript_path) and time.time() - os.path.getmtime(card_path) < 600 and st.st_size - int(m.group(2)) < 1048576: return card_path
        except OSError: pass
    try:
        import hashlib
        from pathlib import Path
        mod = _load_handoff_module()
        body = mod.render_card(mod.parse_transcript(Path(transcript_path)), Path(transcript_path), scene="rollover", goal_override="", max_lines=40)
        lines = [f"<!-- jsonl:{transcript_path} | sz:{st.st_size} | mt:{st.st_mtime_ns} -->", body.rstrip("\n")]
        if bot_dir and sid:
            scratch = os.path.join(_orca_root(), "chat-scratch", hashlib.sha256(sid.encode()).hexdigest()[:32])
            if os.path.isdir(scratch): lines.append(f"- **Scratch 目录**：{scratch}")
        os.makedirs(os.path.dirname(card_path), exist_ok=True)
        mod._atomic_write(card_path, ("\n".join(lines) + "\n").encode("utf-8"))
    except Exception: pass
    return card_path


def _transcript_stats(transcript_path: str, *, skip_scan_above: int | None = None) -> tuple[int, int, int]:
    """Return (size_bytes, compact_count, assistant_calls) using a lightweight stat cache to avoid hot-path rescans."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return 0, 0, 0
    try:
        st = os.stat(transcript_path)
    except OSError:
        return 0, 0, 0
    size_bytes = st.st_size
    cache_dir = _cache_dir()
    key = "".join(
        ch for ch in os.path.basename(transcript_path)
        if ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9") or ch in "_-"
    )[:48] or "x"
    cache_path = os.path.join(cache_dir, f".pcp_compact_{key}.json")
    try:
        with open(cache_path, encoding="utf-8") as cf:
            c = json.loads(cf.read())
        if c.get("p") == transcript_path and c.get("sz") == size_bytes and c.get("mt") == st.st_mtime_ns and "c" in c:
            return size_bytes, int(c.get("n") or 0), int(c.get("c") or 0)
    except Exception:
        pass
    if skip_scan_above is not None and size_bytes >= skip_scan_above:
        return size_bytes, 0, 0
    compacts = 0
    calls = 0
    try:
        seen_ids: set = set()
        no_id = 0
        with open(transcript_path, "rb") as fh:
            for line in fh:
                wants_compact = COMPACT_NEEDLE in line and b'"subtype"' in line
                wants_call = b'"assistant"' in line and b'"type"' in line
                if not (wants_compact or wants_call):
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if wants_compact and obj.get("subtype") == "compact_boundary":
                    compacts += 1
                if obj.get("type") == "assistant":
                    msg = obj.get("message")
                    mid = msg.get("id") if isinstance(msg, dict) else None
                    if mid:
                        try:
                            seen_ids.add(mid)
                        except TypeError:
                            no_id += 1
                    else:
                        no_id += 1
        calls = len(seen_ids) + no_id
        os.makedirs(cache_dir, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as cf:
            cf.write(json.dumps({"p": transcript_path, "sz": size_bytes, "mt": st.st_mtime_ns, "n": compacts, "c": calls}, ensure_ascii=False))
    except OSError:
        pass
    return size_bytes, compacts, calls


def _build_message(
    *,
    event: str,
    is_home: bool,
    transcript_path: str,
    size_bytes: int,
    compacts: int,
    calls: int = 0,
    is_compact_start: bool = False,
    bot_dir: str = "",
) -> tuple[str | None, str]:
    size_mb = size_bytes / (1024.0 * 1024.0)
    effective_compacts = max(compacts, 1) if is_compact_start else compacts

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

    limit_bytes = WORKER_SIZE_BYTES
    calls_trigger = bool(bot_dir) and not is_home and calls >= SUBCHAT_CALLS_MIN
    if (not is_home) and (effective_compacts >= WORKER_COMPACT_MIN or size_bytes >= limit_bytes or calls_trigger):
        card_path = _ensure_subchat_card(bot_dir, transcript_path, event)
        limit_mb = limit_bytes / (1024.0 * 1024.0)
        if bot_dir:
            relay = _relay_detect_open()
            if relay is not None:
                new_sid, new_title = relay
                new_sid8 = new_sid[:8]
                msg = (
                    f"ℹ️ [已拉起接力新子对话 · 防重入] 本子对话已交接至「{new_title}」（chat:{new_sid8}），**严禁重复拉起第二个接力新子对话**，严禁自关旧对话。若本轮仅是接力新子对话的销账回执（Re:）且无 Owner 新提问，请直接回复 NO_REPLY 静默收口；若有 Owner 新提问，正常答复后在文末 1 行提醒 Owner 点进「{new_title}」续聊即可。"
                )
                if event == "SessionStart" and transcript_path:
                    msg = f"[post_compact_pointer] Compaction #{effective_compacts} (`{transcript_path}`).\n" + msg
                return msg, f"relay_already_open:{new_sid8}"
            bot_name = "<你的Bot名>"
            try:
                with open(os.path.join(bot_dir, "bot.json"), encoding="utf-8") as fh: bdata = json.loads(fh.read())
                if isinstance(bdata, dict) and str(bdata.get("name") or "").strip(): bot_name = str(bdata["name"]).strip()
            except Exception: pass
            sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip().lower()
            sid8 = sid[:8] if sid else "<sid8>"
            msg = (
                f"⚠️ [子对话轻量换新指令] 当前 Bot 子对话上下文已达换新阈值（{size_mb:.2f}MB / 压缩 {effective_compacts} 次 / 实测 {calls} 轮，阈值 >={limit_mb:g}MB 或 >={WORKER_COMPACT_MIN} 次压缩或 >={SUBCHAT_CALLS_MIN} 轮）。交接卡已落盘：`{card_path}`。请严格遵守 3 条硬规则：\n"
                f"1. 先执行 `orca bot item comment <n> --file {card_path}`，固化卡片与 Scratch 路径（如存在）。\n"
                f"2. **入站先销再交割 + 两步握手防 `open_bot_requests` 锁死**：先执行 `orca orchestration reply --id <msg>` 销账全部入站请求；若为 Bot 自主子对话向自己发 `--chat new --type handoff` 接力，顺手建议在自交接正文首行带 `[rollover-relay:from={sid8}]`（仅换新接力场景；普通平行拆子话题不带），并要求新会话先 `orca orchestration reply --id <msg>` 销账再续做，旧会话本轮不自关（待接棒回执后再静默关闭）；仅当无活跃 Worker 且无绑定该 `chat_id` 的启用中 `--once` wait/automation 时才可自关。\n"
                "3. **Owner 参与子对话（自动预拉接力新对话，严禁自关）**：先正常答完 Owner 本轮问题，并在**同一轮内**直接自动发起接力新子对话（零额外追问）：\n"
                f"   `orca orchestration send --to bot:{bot_name} --chat new --type handoff --subject '<延续原题的清晰标题>' --body-file <file>`\n"
                f"   要求 `--body-file` 首行含 `[rollover-relay:from={sid8}]` 且明确要求新会话先 `orca orchestration reply --id <msg>` 销账再承接，附交接卡 `{card_path}` 核心要点、关联 Item、Scratch/文件路径与下一步动作。\n"
                "   严禁本轮自关旧对话；回复 Owner 文末附 1 行清晰标出新子对话标题：`已自动为您拉起接力新子对话「<新标题>」，点过去即可接着聊；本旧对话将在确认交接就绪且空闲几分钟后自动关闭。`"
            )
        else:
            msg = (
                f"⚠️ [Worker 强收敛交割指令] 当前 Repo Worker 上下文已膨胀（{size_mb:.2f}MB / 压缩 {effective_compacts} 次，阈值 >={limit_mb:g}MB 或 >={WORKER_COMPACT_MIN} 次压缩）。交接卡已落盘：`{card_path}`。"
                "请在本轮收敛当前子步骤，基于该交接卡交割至新 Worker，禁止继续在超长历史中追加探索！"
            )
        if event == "SessionStart" and transcript_path:
            msg = f"[post_compact_pointer] Compaction #{effective_compacts} (`{transcript_path}`).\n" + msg
        return msg, f"worker_converge:{size_mb:.1f}MB:c{effective_compacts}:m{calls}"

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


_PREAMBLE_PREFIXES = (
    "[Orca:", "[Orca rules update]", "[Your memory/", "[Your MEMORY.md", "[Your SOUL.md",
    "[The skills from your linked projects", "[Since your last message:",
)
_PREAMBLE_NOISE_PREFIXES = (
    "──── From:", "---- From:", "[Orca:", "[Orca sent ", "This session is being continued",
    "You are working inside Orca",
)


def _strip_orca_preambles(text: str) -> str:
    lines = text.splitlines()
    n, i = len(lines), 0

    def skip_fence(k: int) -> int:
        while k < n and not lines[k].strip():
            k += 1
        if k < n and lines[k].strip().startswith("<<<"):
            k += 1
            while k < n and lines[k].strip() != ">>>":
                k += 1
            if k < n:
                k += 1
        return k

    while i < n:
        while i < n and not lines[i].strip():
            i += 1
        if i >= n:
            return ""
        head = lines[i].strip()
        if not head.startswith(_PREAMBLE_PREFIXES):
            break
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
            while i < n and not lines[i].strip():
                i += 1
            if i < n and lines[i].strip() == "## Skills from linked projects":
                i += 1
            while i < n and not lines[i].strip():
                i += 1
            while i < n and lines[i].strip().startswith("Skills from "):
                i += 1
                while i < n and (not lines[i].strip() or lines[i].strip().startswith("- ")):
                    i += 1
                while i < n and not lines[i].strip():
                    i += 1
        elif soul:
            while i < n:
                cur = lines[i].strip()
                if cur.startswith(_PREAMBLE_PREFIXES + _PREAMBLE_NOISE_PREFIXES) or _is_from_header_line(cur):
                    break
                if cur.startswith("<<<"):
                    i = skip_fence(i)
                    break
                if cur == "## Never":
                    i += 1
                    while i < n and (not lines[i].strip() or lines[i].strip().startswith("- ")):
                        i += 1
                    break
                i += 1
        elif mem:
            while i < n:
                cur = lines[i].strip()
                if (not cur or cur.startswith(("Changed:", "Added:", "Removed:", "New:", "Deleted:"))
                        or _is_more_changed_line(cur)):
                    i += 1
                elif cur.startswith("<<<"):
                    i = skip_fence(i)
                else:
                    break
        else:
            depth = head.count("[") - head.count("]")
            if depth > 0:
                block_start = i - 1
                in_fence = False
                while i < n and depth > 0:
                    cur = lines[i].strip()
                    if in_fence:
                        if cur == ">>>":
                            in_fence = False
                    elif cur.startswith("<<<"):
                        in_fence = True
                    else:
                        depth += cur.count("[") - cur.count("]")
                    i += 1
                if depth > 0:
                    i = block_start
                    break
            else:
                while True:
                    j = i
                    while j < n and not lines[j].strip():
                        j += 1
                    if j < n and lines[j].strip().startswith("<<<"):
                        i = skip_fence(j)
                    else:
                        break
    return "\n".join(lines[i:]).strip()


def _strip_prompt_preambles(prompt: str) -> str:
    """Strip leading Orca system preamble blocks and injected system-reminders from a prompt."""
    text = _strip_system_reminders(prompt or "").strip()
    return _strip_orca_preambles(text)


_NEEDS_YOU_MAX_ITEMS = 5
_NEEDS_YOU_TITLE_MAX = 36


def _is_owner_direct_prompt(prompt: str) -> bool:
    raw = (prompt or "").strip()
    if (not raw
            or raw.lower().startswith("this session is being continued from a previous conversation")
            or raw.startswith(_META_PREFIXES) or _WORKER_PREAMBLE in raw):
        return False
    stripped = _strip_prompt_preambles(raw)
    if not stripped or stripped.startswith(_META_PREFIXES) or _WORKER_PREAMBLE in stripped:
        return False
    if _is_from_header_line(stripped):
        return False
    if _is_chat_bridge_header(stripped) or "<<<chat_MESSAGE_BEGIN" in stripped:
        return False
    if "ORCA:SIDE-CHAT" in stripped or "[自动换新]" in stripped:
        return False
    if stripped.startswith(("[Orca", "<task-notification>")):
        return False
    return True


def _owner_bot_id(bot_dir: str) -> str:
    if not bot_dir:
        return ""
    key = ("owner_bot_id", bot_dir)
    if key in _IDENTITY_CACHE:
        return _IDENTITY_CACHE[key]
    bot_id = ""
    try:
        with open(os.path.join(bot_dir, "bot.json"), encoding="utf-8") as fh:
            data = json.loads(fh.read())
        if isinstance(data, dict):
            bot_id = str(data.get("id") or "").strip()
    except Exception:
        bot_id = ""
    _IDENTITY_CACHE[key] = bot_id
    return bot_id


def _needs_you_items_for_session(sid: str, bot_dir: str) -> list[tuple[object, object]]:
    db = os.environ.get("ORCA_BOT_ITEMS_DB") or os.path.join(_orca_root(), "bot-items.sqlite")
    if not db or not os.path.isfile(db):
        return []
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
        conn.execute("PRAGMA query_only=ON")
        try:
            owner_id = _owner_bot_id(bot_dir)
            if owner_id:
                rows = conn.execute(
                    "SELECT uid, number, title, chat_id FROM items "
                    "WHERE owner_bot_id = ? AND status = 'needs_you' "
                    "ORDER BY last_activity_at DESC LIMIT 20",
                    (owner_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT uid, number, title, chat_id FROM items "
                    "WHERE status = 'needs_you' ORDER BY last_activity_at DESC LIMIT 20"
                ).fetchall()
            if not rows:
                return []
            sid_l = sid.lower()
            matched: list[tuple[object, object]] = []
            for uid, number, title, chat_id in rows:
                if str(chat_id or "").strip().lower() == sid_l:
                    matched.append((number, title))
                    continue
                hit = conn.execute(
                    "SELECT json_extract(actor, '$.chatId') FROM item_events "
                    "WHERE item_uid = ? AND kind = 'status' AND json_extract(data, '$.to') = 'needs_you' "
                    "ORDER BY id DESC LIMIT 1",
                    (uid,),
                ).fetchone()
                if hit and str(hit[0] or "").strip().lower() == sid_l:
                    matched.append((number, title))
            return matched
        finally:
            conn.close()
    except Exception:
        return []


def _needs_you_guard_message(items: list[tuple[object, object]]) -> tuple[str, str]:
    shown: list[str] = []
    ids: list[str] = []
    for number, title in items[:_NEEDS_YOU_MAX_ITEMS]:
        text = " ".join(str(title or "").split())
        if len(text) > _NEEDS_YOU_TITLE_MAX:
            text = text[:_NEEDS_YOU_TITLE_MAX]
        shown.append(f"#{number} {text}" if text else f"#{number}")
        ids.append(str(number))
    msg = (
        "[needs-you-guard] 当前对话存在未销账 Needs you 事项（" + "；".join(shown) + "）："
        "若 Owner 本轮已在聊天框拍板，严禁只写评论不销卡；因 CLI 禁 `needs-you` 直跳 `waiting`，"
        "须先 `orca bot item set <id> --status in-progress` 销卡再切 `waiting`/`done`。"
    )
    return msg, "needs_you:" + ",".join(ids)


def _consume_home_tail(bot_dir: str, transcript_path: str, prompt: str) -> tuple[str | None, str]:
    """One-shot consume memory/last-home-tail.md for the new Home session."""
    import re
    tail_path = os.path.join(bot_dir, "memory", "last-home-tail.md")
    try:
        import stat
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
        is_home, bot_dir, role = _session_identity()
        skip_above = (0 if is_compact_start else HOME_SIZE_BYTES) if is_home else (WORKER_SIZE_BYTES if event == "UserPromptSubmit" else None)
        size_bytes, compacts, calls = _transcript_stats(transcript_path, skip_scan_above=skip_above)

        msg, detail = _build_message(
            event=event,
            is_home=is_home,
            transcript_path=transcript_path,
            size_bytes=size_bytes,
            compacts=compacts,
            calls=calls,
            is_compact_start=is_compact_start,
            bot_dir=bot_dir,
        )
        if event == "UserPromptSubmit" and is_home and bot_dir:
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
                msg = (f"{msg}\n\n" if msg else "") + _perf_hint(hits)
                _tel("skill_route_inject", ",".join(hits), skills=hits)
        sid = str(os.environ.get("ORCA_AGENT_SESSION_ID") or "").strip()
        if (
            event == "UserPromptSubmit"
            and role in ("home", "bot_subchat")
            and sid
            and _is_owner_direct_prompt(prompt if isinstance(prompt, str) else "")
        ):
            ny_items = _needs_you_items_for_session(sid, bot_dir)
            if ny_items:
                ny_msg, ny_detail = _needs_you_guard_message(ny_items)
                msg = f"{msg}\n\n{ny_msg}" if msg else ny_msg
                detail = f"{detail}|{ny_detail}" if detail else ny_detail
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
