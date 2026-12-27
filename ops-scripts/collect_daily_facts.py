#!/usr/bin/env python3
"""Zero-token collector for daily token-efficiency and workflow facts (Stage 1).

Reads Magpie ``usage.jsonl`` records, aggregates token/cache/cost KPI by
``(served model, effort)`` and by hour, optionally collects Orca Bot/worktree
state plus gray-release routing tags, and emits a Markdown fact pack.

All machine-specific paths and commands are configurable through CLI flags or
environment variables; defaults are generic and safe for public sharing.

Example:
  python3 collect_daily_facts.py --date 2026-01-15 --skip-orca
  MAGPIE_USAGE_PATH=/path/to/usage.jsonl python3 collect_daily_facts.py --out /tmp/facts.md
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import re
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

DEFAULT_USAGE_PATH = "~/.config/magpie/usage.jsonl"
DEFAULT_CLAUDE_PROJECTS_DIR = "~/.claude/projects"
DEFAULT_MAGPIE_CLI = "magpie"
DEFAULT_ORCA_CLI = "orca"
DEFAULT_BOTS = "planner,lead,utility"
TAG_RE = re.compile(r"\[tier:[^\]\s\"']+\|bucket:[^\]\s\"']+[^\]\"']*\]")

HOME = os.path.expanduser("~")
ORCA_ROOT = os.environ.get("ORCA_ROOT", os.path.join(HOME, ".orca"))
CLAUDE_PROJECTS_DIR = Path(os.path.expanduser(os.environ.get("CLAUDE_PROJECTS_DIR", DEFAULT_CLAUDE_PROJECTS_DIR)))
DOC_WARN_BYTES = 8192


def _encode_claude_project(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _default_bot_dirs():
    out = []
    for label in ("planner", "lead", "utility"):
        env_key = f"ORCA_{label.upper()}_BOT_DIR"
        bdir = Path(os.path.expanduser(os.environ.get(env_key, os.path.join(ORCA_ROOT, "bots", label))))
        out.append((label, bdir, _encode_claude_project(bdir)))
    return out


BOT_DIRS = _default_bot_dirs()


def run_cmd(cmd, timeout=30):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except Exception as e:  # noqa: BLE001 - CLI availability is best-effort
        return -1, "", str(e)


def _float(value):
    try:
        return float(value) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _int(value):
    try:
        return int(float(value)) if value not in (None, "") else 0
    except (TypeError, ValueError):
        return 0


def _parse_iso_epoch(ts_str):
    if not ts_str:
        return 0.0
    s = str(ts_str).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    try:
        return dt.datetime.fromisoformat(s).timestamp()
    except Exception:  # noqa: BLE001
        try:
            return dt.datetime.fromisoformat(s[:19]).timestamp()
        except Exception:  # noqa: BLE001
            return 0.0


def scan_claude_sessions(projects_dir):
    """Map session_id -> project/dir label and compact_boundary UTC epochs."""
    sid_role_map = {}
    compact_ts_map = defaultdict(list)
    root = Path(os.path.expanduser(projects_dir))
    if not root.is_dir():
        return sid_role_map, dict(compact_ts_map)
    for jf in root.rglob("*.jsonl"):
        pk = jf.parent.name
        if pk == "subagents" and jf.parent.parent.parent:
            label = f"{jf.parent.parent.parent.name[:28]}/subagent"
        else:
            label = pk[:32]
        sid_role_map[jf.stem] = label
        try:
            with jf.open("r", encoding="utf-8", errors="ignore") as fp:
                for line in fp:
                    if "compact_boundary" in line and (
                        '"subtype":"compact_boundary"' in line
                        or '"subtype": "compact_boundary"' in line
                    ):
                        try:
                            ep = _parse_iso_epoch(json.loads(line).get("timestamp"))
                            if ep > 0:
                                compact_ts_map[jf.stem].append(ep)
                        except Exception:  # noqa: BLE001
                            pass
        except OSError:
            continue
    return sid_role_map, dict(compact_ts_map)


def parse_usage(date_str, usage_path, compact_ts_map=None):
    """Aggregate one day of Magpie usage.jsonl records + cache_write rebuild root causes.

    Cache hit rate = cache_read / (input + cache_read + cache_write).
    Cost uses per-record ``cost`` / ``cost_usd`` / ``usd`` when present; the
    official Magpie CLI summary remains authoritative for total billing.
    """
    compact_ts_map = compact_ts_map or {}
    by_me = defaultdict(lambda: {
        "calls": 0, "err": 0, "in": 0, "cw": 0, "cr": 0,
        "out": 0, "reas": 0, "cost": 0.0, "ttft": [], "ms": [], "sessions": set(),
    })
    by_hour = defaultdict(lambda: {"calls": 0, "in": 0, "cw": 0, "cr": 0, "out": 0, "cost": 0.0})
    total = {
        "calls": 0, "err": 0, "in": 0, "cw": 0, "cr": 0,
        "out": 0, "reas": 0, "cost": 0.0, "sessions": set(),
    }
    sess_events = defaultdict(list)
    sess_fallback = defaultdict(lambda: {"calls": 0, "cost": 0.0, "models": Counter()})
    cw_split = {
        "turn1": 0, "append": 0, "rebuild": 0,
        "rebuild_cnt": 0, "rebuild_cr_drop": 0, "rebuild_huge_new": 0,
        "rebuild_by_model": Counter(), "max_rebuild": (0, "", 0),
        "drop_causes": Counter(), "drop_cause_tokens": Counter(),
        "drop_cause_models": Counter(), "drop_cause_model_tokens": Counter(),
    }

    if not os.path.exists(usage_path):
        return total, by_me, by_hour, cw_split, sess_fallback

    with open(usage_path, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except Exception:  # noqa: BLE001 - skip corrupted log lines
                continue
            ts = d.get("t") or ""
            if not ts.startswith(date_str):
                continue
            hh = ts[11:13] if len(ts) >= 13 else "??"
            served = d.get("served") or d.get("model") or "unknown"
            eff = d.get("effort") or d.get("asked_effort") or "none"
            st = by_me[(served, eff)]
            h = by_hour[hh]
            is_err = bool(d.get("status") and _int(d.get("status")) >= 400)
            v_in = _int(d.get("in"))
            v_cw = _int(d.get("cache_write"))
            v_cr = _int(d.get("cache_read"))
            v_out = _int(d.get("out"))
            v_reas = _int(d.get("reasoning"))
            v_cost = _float(d.get("cost") or d.get("cost_usd") or d.get("usd"))
            sid = d.get("session") or d.get("native_session") or "(no-session)"

            sess_events[sid].append((ts, v_cw, v_cr, v_in, served))
            sf = sess_fallback[sid]
            sf["calls"] += 1
            sf["cost"] += v_cost
            sf["models"][served] += v_cost if v_cost > 0 else 1e-9

            for target in (st, total):
                target["calls"] += 1
                if is_err:
                    target["err"] += 1
                target["in"] += v_in
                target["cw"] += v_cw
                target["cr"] += v_cr
                target["out"] += v_out
                target["reas"] += v_reas
                target["cost"] += v_cost
                if sid != "(no-session)":
                    target["sessions"].add(sid)

            ttft = d.get("ttft_ms")
            if ttft and _float(ttft) > 0:
                st["ttft"].append(_float(ttft))
            ms = d.get("ms")
            if ms and _float(ms) > 0:
                st["ms"].append(_float(ms))

            h["calls"] += 1
            h["in"] += v_in
            h["cw"] += v_cw
            h["cr"] += v_cr
            h["out"] += v_out
            h["cost"] += v_cost

    for sid, evs in sess_events.items():
        evs.sort(key=lambda x: x[0])
        c_epochs = compact_ts_map.get(sid) or []
        for i, (ts, cw, cr, _vin, mod) in enumerate(evs):
            if i == 0:
                cw_split["turn1"] += cw
            elif cw >= 15000:
                cw_split["rebuild"] += cw
                cw_split["rebuild_cnt"] += 1
                cw_split["rebuild_by_model"][mod] += cw
                p_ts, _, p_cr, _, _ = evs[i - 1]
                ce = _parse_iso_epoch(ts)
                pe = _parse_iso_epoch(p_ts)
                gap_s = max(0, int(ce - pe))
                if cr == 0 or (p_cr > 0 and cr < p_cr * 0.8):
                    cw_split["rebuild_cr_drop"] += 1
                    compact_hit = any((pe - 30.0) <= ct <= (ce + 120.0) for ct in c_epochs)
                    if compact_hit:
                        cause = "COMPACT_REBUILD"
                    elif gap_s > 300:
                        cause = "TTL_EXPIRED"
                    else:
                        cause = "PREFIX_MUTATED"
                    cw_split["drop_causes"][cause] += 1
                    cw_split["drop_cause_tokens"][cause] += cw
                    cw_split["drop_cause_models"][(cause, mod)] += 1
                    cw_split["drop_cause_model_tokens"][(cause, mod)] += cw
                else:
                    cw_split["rebuild_huge_new"] += 1
                if cw > cw_split["max_rebuild"][0]:
                    cw_split["max_rebuild"] = (cw, mod, gap_s)
            else:
                cw_split["append"] += cw

    return total, by_me, by_hour, cw_split, sess_fallback


def collect_cost_top10(date_str, magpie_cli, sid_role_map, sess_fallback, skip_cli=False):
    """Aggregate daily Top 10 sessions by USD via `magpie usage --csv` (or usage.jsonl fallback)."""
    sessions = defaultdict(lambda: {"calls": 0, "cost": 0.0, "models": Counter(), "agent": ""})
    total_cost = 0.0
    used_csv = False

    if not skip_cli:
        today_str = dt.datetime.now().strftime("%Y-%m-%d")
        if date_str == today_str:
            cmd = [magpie_cli, "usage", "--csv", "today"]
        else:
            try:
                delta = (dt.date.fromisoformat(today_str) - dt.date.fromisoformat(date_str)).days
                days_arg = str(max(2, min(30, delta + 1)))
            except Exception:  # noqa: BLE001
                days_arg = "7"
            cmd = [magpie_cli, "usage", "--csv", "--days", days_arg]
        rc, out, _ = run_cmd(cmd, timeout=30)
        if rc == 0 and out:
            for row in csv.DictReader(io.StringIO(out)):
                if not (row.get("time") or "").startswith(date_str):
                    continue
                sid = (row.get("session") or "").strip() or "(no-session)"
                cost = _float(row.get("cost_usd"))
                prov = (row.get("provider") or "").strip()
                mod = (row.get("model") or row.get("served_model") or "unknown").strip()
                m_key = f"{prov}/{mod}" if prov else mod
                s = sessions[sid]
                s["calls"] += 1
                s["cost"] += cost
                s["models"][m_key] += cost if cost > 0 else 1e-9
                if not s["agent"]:
                    s["agent"] = (row.get("agent") or "").strip()
                total_cost += cost
            used_csv = total_cost > 0 or bool(sessions)

    if not used_csv:
        for sid, info in sess_fallback.items():
            sessions[sid] = {
                "calls": info["calls"],
                "cost": info["cost"],
                "models": info["models"],
                "agent": "",
            }
            total_cost += info["cost"]

    ranked = sorted(sessions.items(), key=lambda kv: (-kv[1]["cost"], -kv[1]["calls"]))
    top10 = []
    for sid, info in ranked[:10]:
        role = sid_role_map.get(sid) or (f"{info['agent'] or 'other'}/ephemeral" if sid != "(no-session)" else "(no-session)")
        primary_model = info["models"].most_common(1)[0][0] if info["models"] else "unknown"
        share = (info["cost"] * 100.0 / total_cost) if total_cost > 0 else 0.0
        top10.append({
            "sid": sid[:12] if sid != "(no-session)" else sid,
            "role": role,
            "model": primary_model,
            "calls": info["calls"],
            "cost": info["cost"],
            "share": share,
        })
    return total_cost, top10, sessions


def fmt_hit(st):
    tot = st["in"] + st["cw"] + st["cr"]
    return f"{(st['cr'] / tot * 100):.2f}%" if tot else "N/A"


def _extract_owner_text(raw_text):
    """Strip Orca-injected wrapper blocks and return clean owner text, or '' if non-owner."""
    if not raw_text:
        return ""
    s = raw_text.strip()
    if "[Orca sent this automation run." in s or "You are working inside Orca, a multi-agent IDE." in s:
        return ""
    if s.startswith(("Base directory for this skill:", "This session is being continued", "<command-", "<local-command")):
        return ""

    s = re.sub(r"<system-reminder>.*?</system-reminder>", "", s, flags=re.S).strip()

    for _ in range(16):
        prev = s
        m = re.match(
            r"^\[[^\n\]]+\]\s*\n(?:(?:Added|Removed|Changed):\s*\n)?<<<\n.*?\n>>>\s*",
            s,
            flags=re.S,
        )
        if m:
            s = s[m.end():].strip()
            continue
        m = re.match(r"^(?:Added|Removed|Changed):\s*\n<<<\n.*?\n>>>\s*", s, flags=re.S)
        if m:
            s = s[m.end():].strip()
            continue
        m = re.match(r"^(?:New|Changed|Removed|Deleted):\s*memory/[^\n]+\s*", s)
        if m:
            s = s[m.end():].strip()
            continue
        if s.startswith("[Your SOUL.md was updated"):
            m_next = re.search(r"\n\n(?=\[(?:Orca|Your |The skills|Since your last)|──── From:)", s)
            if m_next:
                s = s[m_next.end():].strip()
                continue
            m_never = re.search(r"\n## Never\s*\n+(?:- [^\n]+\n?)+", s)
            if m_never:
                s = s[m_never.end():].strip()
                continue
            return ""
        m = re.match(
            r"^\[The skills from your linked projects[^\]]*\]\s*(?:\n+## Skills from linked projects)?\s*\n+Skills from [^\n]+(?:\n(?:- [^\n]+|\s*))*\n*",
            s,
            flags=re.S,
        )
        if m:
            s = s[m.end():].strip()
            continue
        m = re.match(
            r"^\[(?:Since your last message:|Orca:|Your (?:MEMORY\.md|memory/))[^\]]*\]\s*",
            s,
            flags=re.S,
        )
        if m:
            s = s[m.end():].strip()
            continue
        if s == prev:
            break

    if not s:
        return ""
    reject_prefixes = (
        "──── From:",
        "[Orca sent this automation run.",
        "You are working inside Orca, a multi-agent IDE.",
        "Base directory for this skill:",
        "This session is being continued",
        "<command-",
        "<local-command",
        "[Orca:",
        "[Orca rules update]",
    )
    if s.startswith(reject_prefixes):
        return ""
    if "[Agent mail." in s or "──── From: ORCA" in s:
        return ""
    return s


# Primary attribution only: Subject/title > first task body > unique non-Home Item chat.
WORK_REF_RE = re.compile(
    r"\bItem(?:\s*#\s*|\s+)(\d+)\b|(?<![\w/])#(\d+)\b|\bMR\s*!(\d+)\b|(?<!\w)!(\d+)\b|merge_requests/(\d+)\b",
    re.I,
)


def primary_work_ref(value):
    match = WORK_REF_RE.search(value or "")
    if not match:
        return None
    groups = match.groups()
    if groups[0] or groups[1]:
        return f"Item #{groups[0] or groups[1]}"
    return f"MR !{groups[2] or groups[3] or groups[4]}"


def first_session_context(path):
    """Read only metadata and the first substantive user turn (bounded to 2MB)."""
    title = body = coordinator = ""
    with path.open(encoding="utf-8", errors="replace") as stream:
        consumed = 0
        for line in stream:
            consumed += len(line)
            if consumed > 2 * 1024 * 1024:
                break
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get("type") == "custom-title" and not title:
                title = row.get("customTitle") or ""
            if row.get("type") != "user" or row.get("isMeta") or row.get("isCompactSummary"):
                continue
            content = (row.get("message") or {}).get("content")
            if isinstance(content, list):
                content = "\n".join(
                    b.get("text", "") for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            if not isinstance(content, str):
                continue
            clean = re.sub(r"<system-reminder>.*?</system-reminder>", "", content, flags=re.S).strip()
            owner = re.search(r"coordinator.*?Orca session ID is:\s*(?:orca_session_id:)?([\w-]+)", clean)
            if owner:
                coordinator = owner.group(1)
            subject = re.search(r"Subject:\s*([^\n]+)", clean)
            if subject:
                body = subject.group(1)
            elif "=== TASK ===" in clean:
                body = clean.split("=== TASK ===", 1)[1].strip()
            else:
                body = _extract_owner_text(clean)
            if body:
                break
    return title, body, coordinator


def collect_cost_context(sessions, bot_states, all_items_by_bot, *, bot_dirs=None, claude_projects_dir=None):
    """Map session ids to primary Item/MR keys using local Orca metadata only."""
    active_bot_dirs = BOT_DIRS if bot_dirs is None else bot_dirs
    projects_dir = CLAUDE_PROJECTS_DIR if claude_projects_dir is None else Path(claude_projects_dir)
    contexts = {}
    chats_by_title = {}
    chats_by_id = {}
    for state in bot_states:
        for chat in state.get("chats", []) or []:
            title = chat.get("subject") or chat.get("title") or ""
            chats_by_title[(state["bot"], title)] = chat
            chats_by_id[chat.get("id")] = (state["bot"], title)
    item_chats = defaultdict(set)
    statuses = {}
    for bot, items in (all_items_by_bot or {}).items():
        for item in items:
            key = f"Item #{item.get('number')}"
            raw_status = (item.get("status") or "").lower()
            status = "Done" if raw_status == "done" else "Active" if raw_status in (
                "in_progress", "waiting", "planned", "needs_you", "active"
            ) else "Unknown"
            statuses[(bot, key)] = statuses[key] = status
            chat = item.get("chat") or {}
            title = chat.get("title") or ""
            if title and title.lower() != "home" and chat.get("kind") != "home":
                item_chats[(bot, title)].add(key)
            for link in item.get("links") or []:
                ref = primary_work_ref(link.get("ref") or "")
                if ref and ref.startswith("MR"):
                    state = (link.get("state") or "").lower()
                    statuses[(bot, ref)] = "Done" if state == "merged" else "Active" if state in ("open", "opened") else "Unknown"
    if projects_dir.exists():
        for path in projects_dir.rglob("*.jsonl"):
            if path.stem not in sessions or path.stem in contexts:
                continue
            bot = next((label for label, _, project in active_bot_dirs if project in path.parts), "Unknown")
            try:
                title, body, coordinator = first_session_context(path)
            except OSError:
                continue
            if bot == "Unknown" and coordinator in chats_by_id:
                bot = chats_by_id[coordinator][0]
            chat = chats_by_title.get((bot, title), {})
            key = primary_work_ref(title) or primary_work_ref(body)
            linked = item_chats.get((bot, title), set())
            if not key and len(linked) == 1:
                key = next(iter(linked))
            contexts[path.stem] = {
                "key": key,
                "bot": bot,
                "status": statuses.get((bot, key), statuses.get(key, "Unknown")),
                "chat_id": chat.get("id"),
            }
    for sid in sessions.keys() - contexts.keys():
        if sid in chats_by_id:
            bot, title = chats_by_id[sid]
            key = primary_work_ref(title)
            linked = item_chats.get((bot, title), set())
            if not key and len(linked) == 1:
                key = next(iter(linked))
            contexts[sid] = {
                "key": key,
                "bot": bot,
                "status": statuses.get((bot, key), statuses.get(key, "Unknown")),
            }
    return contexts


def build_item_mr_costs(csv_data, contexts):
    grouped = {}
    for sid, session in (csv_data.get("sessions") or {}).items():
        ctx = contexts.get(sid, {})
        key = ctx.get("key")
        if not key:
            continue
        row = grouped.setdefault(key, {
            "key": key, "bots": set(), "sessions": 0,
            "calls": 0, "cost": 0.0, "statuses": set(),
        })
        row["bots"].add(ctx.get("bot") or "Unknown")
        row["statuses"].add(ctx.get("status") or "Unknown")
        row["sessions"] += 1
        row["calls"] += session["calls"]
        row["cost"] += session["cost"]
    rows = sorted(grouped.values(), key=lambda r: (-r["cost"], r["key"]))
    for row in rows:
        row["bot"] = "/".join(sorted(row.pop("bots")))
        statuses = row.pop("statuses")
        row["status"] = next(iter(statuses)) if len(statuses) == 1 else "Unknown"
    allocated = sum(r["cost"] for r in rows)
    total = csv_data.get("total_cost", 0.0)
    return {"rows": rows, "allocated": allocated, "unallocated": total - allocated, "total": total}


def render_item_mr_costs(data):
    lines = [
        "",
        "### 3.3 Daily Item / MR unit-cost attribution",
        "- Primary attribution only: Subject/title first, else first reference in the first task body; otherwise reuse a unique non-Home Item chat link. Each session counts once; status comes from local Orca state.",
        "| Item / MR | Bot | Sessions | Calls | Cost USD | Status |",
        "|---|---|---:|---:|---:|---|",
    ]
    for row in data["rows"][:15]:
        lines.append(
            f"| {row['key']} | {row['bot']} | {row['sessions']} | {row['calls']} | ${row['cost']:.4f} | {row['status']} |"
        )
    if not data["rows"]:
        lines.append("| (unattributed) | - | 0 | 0 | $0.0000 | Unknown |")
    if len(data["rows"]) > 15:
        lines.append(f"- {len(data['rows']) - 15} additional keys omitted from the table but included in allocated total.")
    allocated = round(data["allocated"], 4)
    total = round(data["total"], 4)
    lines.extend([
        f"- Allocated: `${allocated:.4f}`",
        f"- Unallocated (general Q&A / unnumbered sessions): `${total - allocated:.4f}`",
        f"- Day total: `${total:.4f}` (same daily total as Magpie CSV; rounding remainder stays unallocated)",
    ])
    return lines


SSOT_NEAR_RE = re.compile(
    r"shared-rules|model-tier-table|code-review-protocol|ops-and-ci-gates|handoff-protocol|SSOT|protocol|gate",
    re.I,
)
VERSION_RE = re.compile(r"\bv\d+\.\d+\b", re.I)
STALE_ROSTER_RE = re.compile(r"\bcoder\b|(?:4|四)\s*Bot\b|\bfour[\s-]*bots?\b", re.I)
RETIRED_NOTE_RE = re.compile(r"retired|removed|撤编|撤除|下线", re.I)


def scan_ssot_drift(bot_dirs=None, warn_bytes=DOC_WARN_BYTES):
    active_bot_dirs = BOT_DIRS if bot_dirs is None else bot_dirs
    rows, findings = [], []
    for bot, directory, _ in active_bot_dirs:
        directory = Path(directory)
        for name in ("SOUL.md", "MEMORY.md"):
            path = directory / name
            content = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
            pointer = "shared-rules/INDEX.md" in content
            versions = outdated = 0
            if not pointer:
                findings.append({
                    "file": str(path), "line": 1, "reason": "missing pointer",
                    "snippet": "missing shared-rules/INDEX.md dumb pointer",
                })
            for number, line in enumerate(content.splitlines(), 1):
                drift = any(
                    abs(v.start() - s.start()) <= 80
                    for v in VERSION_RE.finditer(line)
                    for s in SSOT_NEAR_RE.finditer(line)
                )
                if drift:
                    versions += 1
                    findings.append({
                        "file": str(path), "line": number, "reason": "version",
                        "snippet": line.strip()[:180],
                    })
                clauses = re.split(r"[；;。]", line)
                stale = any(
                    STALE_ROSTER_RE.search(clause) and not (
                        re.search(r"\d{4}-\d{2}-\d{2}", line)
                        and RETIRED_NOTE_RE.search(clause)
                        and not re.search(r"(?:4|四)\s*Bot\b|\bfour[\s-]*bots?\b", clause, re.I)
                    )
                    for clause in clauses
                )
                if stale:
                    outdated += 1
                    findings.append({
                        "file": str(path), "line": number, "reason": "outdated roster",
                        "snippet": line.strip()[:180],
                    })
            size = path.stat().st_size if path.is_file() else 0
            if size > warn_bytes:
                findings.append({
                    "file": str(path), "line": 1, "reason": "size",
                    "snippet": f"{size} B > 8KB ceiling",
                })
            rows.append({
                "bot": bot, "file": name, "pointer": pointer,
                "versions": versions, "outdated": outdated, "bytes": size,
            })
    return {"rows": rows, "findings": findings}


def render_ssot_drift(data):
    lines = [
        "",
        "### 6.1 3-Bot SSOT dumb-pointer / version / roster scan",
        "| Bot / File | INDEX pointer | Version drift lines | Outdated roster lines | Bytes (<=8KB) |",
        "|---|---|---:|---:|---:|",
    ]
    for row in data["rows"]:
        lines.append(
            f"| {row['bot']} / {row['file']} | {'yes' if row['pointer'] else 'missing'} | "
            f"{row['versions']} | {row['outdated']} | {row['bytes']} |"
        )
    if not data["findings"]:
        lines.append("- ✅ 3-Bot SSOT dumb-pointer zero drift")
    else:
        for finding in data["findings"]:
            snippet = finding["snippet"].replace("|", "\\|")
            lines.append(f"- `{finding['file']}:{finding['line']}` [{finding['reason']}] {snippet}")
    return lines


def collect_items_by_bot(orca_cli, bots):
    out = {}
    for b in bots:
        items = []
        seen = set()
        cursor = None
        for _ in range(6):
            cmd = [orca_cli, "bot", "item", "list", "--bot", b, "--all", "--json"]
            if cursor:
                cmd.extend(["--cursor", cursor])
            rc, txt, _ = run_cmd(cmd, timeout=25)
            if rc != 0 or not txt:
                break
            try:
                payload = json.loads(txt) or {}
                res = payload.get("result") if isinstance(payload.get("result"), dict) else payload
            except Exception:  # noqa: BLE001 - tolerate partial CLI output
                break
            batch = res.get("items") or []
            for it in batch:
                if not isinstance(it, dict):
                    continue
                uid = it.get("uid") or f"{b}:{it.get('number')}"
                if uid not in seen:
                    seen.add(uid)
                    items.append(it)
            cursor = res.get("nextCursor")
            if not cursor or not batch:
                break
        out[b] = items
    return out


def collect_orca_state(orca_cli, bots, canary_log, items_by_bot=None):
    out = []
    tags_found = defaultdict(int)
    for b in bots:
        _, chats_txt, _ = run_cmd([orca_cli, "bot", "chats", "--bot", b, "--json"])
        open_chats = 0
        recent_titles = []
        chats = []
        try:
            chats = json.loads(chats_txt)
            if isinstance(chats, dict):
                if isinstance(chats.get("result"), dict):
                    chats = chats["result"].get("chats") or []
                else:
                    chats = chats.get("chats") or chats.get("items") or []
            if not isinstance(chats, list):
                chats = []
            for c in chats:
                if not c.get("closed"):
                    open_chats += 1
                title = c.get("subject") or c.get("title") or ""
                for m in TAG_RE.findall(title):
                    tags_found[m] += 1
                if len(recent_titles) < 6 and title:
                    recent_titles.append(title[:80])
        except Exception:  # noqa: BLE001 - tolerate missing/partial CLI output
            chats = []
        item_lines = []
        if items_by_bot is not None:
            for it in items_by_bot.get(b, []):
                title = it.get("title") or ""
                for m in TAG_RE.findall(title):
                    tags_found[m] += 1
                if (it.get("status") or "").lower() not in ("done", "canceled", "cancelled"):
                    item_lines.append(f"#{it.get('number')} [{it.get('status')}] {title[:90]}")
        else:
            _, items_txt, _ = run_cmd([orca_cli, "bot", "item", "list", "--bot", b])
            for m in TAG_RE.findall(items_txt):
                tags_found[m] += 1
            item_lines = [ln for ln in items_txt.splitlines() if ln.strip()]
        out.append({
            "bot": b,
            "open_chats": open_chats,
            "recent_titles": recent_titles,
            "items_preview": item_lines[:10],
            "chats": chats,
        })
    if canary_log and os.path.exists(canary_log):
        with open(canary_log, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                for m in TAG_RE.findall(line):
                    tags_found[f"canary:{m}"] += 1
    _, wt_txt, _ = run_cmd([orca_cli, "worktree", "ps", "--since", "24h"])
    _, work_txt, _ = run_cmd([orca_cli, "bot", "work", "list"])
    return out, wt_txt, work_txt, dict(tags_found)


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Collect a zero-token daily Stage 1 fact pack from Magpie usage logs and Orca state.",
    )
    parser.add_argument("--date", default=dt.datetime.now().strftime("%Y-%m-%d"),
                        help="UTC/local date prefix to aggregate from usage.jsonl (YYYY-MM-DD)")
    parser.add_argument("--out", default="", help="write Markdown report to this file instead of stdout")
    parser.add_argument("--usage-path", default=os.environ.get("MAGPIE_USAGE_PATH", DEFAULT_USAGE_PATH),
                        help=f"path to usage.jsonl (default: {DEFAULT_USAGE_PATH})")
    parser.add_argument("--magpie-cli", default=os.environ.get("MAGPIE_CLI", DEFAULT_MAGPIE_CLI),
                        help="Magpie CLI executable (default: magpie)")
    parser.add_argument("--orca-cli", default=os.environ.get("ORCA_CLI_COMMAND", DEFAULT_ORCA_CLI),
                        help="Orca CLI executable (default: orca)")
    parser.add_argument("--bots", default=os.environ.get("REVIEW_BOTS", DEFAULT_BOTS),
                        help="comma-separated bot names to inspect (default: planner,lead,utility)")
    parser.add_argument("--ledger", default=os.environ.get("DAILY_LEDGER_PATH", ""),
                        help="optional Markdown ledger file to append as yesterday's improvements")
    parser.add_argument("--canary-log", default=os.environ.get("CANARY_LOG_PATH", ""),
                        help="optional JSONL file containing gray-release routing tags")
    parser.add_argument("--claude-projects-dir", default=os.environ.get("CLAUDE_PROJECTS_DIR", DEFAULT_CLAUDE_PROJECTS_DIR),
                        help=f"Claude Code projects directory for session/compaction attribution (default: {DEFAULT_CLAUDE_PROJECTS_DIR})")
    parser.add_argument("--bot-dir", action="append", default=[], metavar="LABEL=PATH",
                        help="repeatable bot label=home-dir mapping for cost attribution and SSOT scans")
    parser.add_argument("--skip-orca", action="store_true",
                        help="skip Orca CLI state collection (useful for offline/usage-only runs)")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    usage_path = os.path.expanduser(args.usage_path)
    projects_dir = Path(os.path.expanduser(args.claude_projects_dir))
    bots = [b.strip() for b in args.bots.split(",") if b.strip()]
    if args.bot_dir:
        bot_dirs = []
        for entry in args.bot_dir:
            if "=" not in entry:
                raise SystemExit(f"ERROR: --bot-dir must be LABEL=PATH, got {entry!r}")
            label, raw_path = entry.split("=", 1)
            bdir = Path(os.path.expanduser(raw_path))
            bot_dirs.append((label.strip(), bdir, _encode_claude_project(bdir)))
    else:
        bot_dirs = BOT_DIRS

    sid_role_map, compact_ts_map = scan_claude_sessions(args.claude_projects_dir)
    total, by_me, by_hour, cw_split, sess_fallback = parse_usage(
        args.date, usage_path, compact_ts_map=compact_ts_map,
    )

    if args.skip_orca:
        magpie_today, magpie_quotas = "", ""
        bot_states, wt_txt, work_txt, tags_found = [], "", "", {}
        items_by_bot = {}
    else:
        _, magpie_today, _ = run_cmd([args.magpie_cli, "usage", "today"], timeout=25)
        _, magpie_quotas, _ = run_cmd([args.magpie_cli, "quota"], timeout=25)
        items_by_bot = collect_items_by_bot(args.orca_cli, bots)
        bot_states, wt_txt, work_txt, tags_found = collect_orca_state(
            args.orca_cli, bots, os.path.expanduser(args.canary_log) if args.canary_log else "",
            items_by_bot=items_by_bot,
        )
    cost_total_usd, cost_top10, cost_sessions = collect_cost_top10(
        args.date, args.magpie_cli, sid_role_map, sess_fallback, skip_cli=args.skip_orca,
    )
    cost_context = collect_cost_context(
        cost_sessions, bot_states, items_by_bot,
        bot_dirs=bot_dirs, claude_projects_dir=projects_dir,
    )
    item_mr_costs = build_item_mr_costs(
        {"sessions": cost_sessions, "total_cost": cost_total_usd}, cost_context,
    )

    lines = [
        f"# Daily Stage 1 Fact Pack ({args.date})",
        f"- Collected at: {dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        (
            f"- usage.jsonl rows: {total['calls']} calls · {len(total['sessions'])} sessions · "
            f"errors={total['err']} · overall cache hit={fmt_hit(total)} · "
            f"recorded_cost={total['cost']:.4f}"
        ),
        "",
        "## 1. Magpie `usage today` official summary",
        "```text",
        magpie_today or "(empty or skipped)",
        "```",
        "",
        "## 2. Magpie quota status",
        "```text",
        magpie_quotas or "(empty or skipped)",
        "```",
        "",
        "## 3. Per (served model, effort) breakdown from usage.jsonl",
        "| model (served) | effort | calls | err | sessions | cache hit | out/call | reasoning% | TTFT p50 | TTFT p90 | recorded cost |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]

    for (m, e), st in sorted(by_me.items(), key=lambda kv: -kv[1]["calls"]):
        if st["calls"] < 5:
            continue
        p50 = f"{statistics.median(st['ttft']) / 1000:.1f}s" if st["ttft"] else "-"
        p90 = f"{sorted(st['ttft'])[int(len(st['ttft']) * 0.9)] / 1000:.1f}s" if st["ttft"] else "-"
        reas_pct = f"{(st['reas'] / st['out'] * 100):.1f}%" if st["out"] else "0.0%"
        out_c = f"{st['out'] / st['calls']:.0f}"
        lines.append(
            f"| `{m}` | `{e}` | {st['calls']} | {st['err']} | {len(st['sessions'])} | "
            f"{fmt_hit(st)} | {out_c} | {reas_pct} | {p50} | {p90} | {st['cost']:.4f} |"
        )

    lines.extend([
        "",
        f"### 3.2 Daily Cost Top 10 Attribution (Session x Project/Role, total ~ `${cost_total_usd:.2f}`)",
        "| # | Session | Project / Role | Primary model | calls | Est. USD | Share |",
        "|---:|---|---|---|---:|---:|---:|",
    ])
    if cost_top10:
        for idx, row in enumerate(cost_top10, 1):
            lines.append(
                f"| {idx} | `{row['sid']}` | {row['role']} | `{row['model']}` | {row['calls']} | ${row['cost']:.2f} | {row['share']:.1f}% |"
            )
    else:
        lines.append("| - | (none) | - | - | 0 | $0.00 | 0.0% |")

    lines.extend(render_item_mr_costs(item_mr_costs))

    cw_tot = cw_split["turn1"] + cw_split["append"] + cw_split["rebuild"]
    lines.extend(["", "### 3.4 `cache_write` Decomposition & Rebuild Root-Cause Attribution"])
    if cw_tot > 0:
        t1, ap, rb = cw_split["turn1"], cw_split["append"], cw_split["rebuild"]
        drop_tot = cw_split["rebuild_cr_drop"]
        mx_cw, mx_mod, mx_gap = cw_split["max_rebuild"]
        lines.extend([
            f"- Total `cache_write`: **{cw_tot/1e6:.2f}M tok** (Turn-1 cold start `{t1/1e6:.2f}M` / {t1*100/cw_tot:.1f}% · normal append `{ap/1e6:.2f}M` / {ap*100/cw_tot:.1f}% · **mid-session rebuild `{rb/1e6:.2f}M` / {rb*100/cw_tot:.1f}%**)",
            f"- Mid-session rebuilds (`>=15k`): **{cw_split['rebuild_cnt']}** (cache-read drop `{drop_tot}` · huge single-turn append `{cw_split['rebuild_huge_new']}`)",
            f"- Largest single rebuild: **{mx_cw:,} tok** (`{mx_mod}`, gap `{mx_gap}s`)" if mx_cw else "- Largest single rebuild: 0",
        ])
        if drop_tot > 0:
            dc = cw_split["drop_causes"]
            dct = cw_split["drop_cause_tokens"]
            dcm = cw_split["drop_cause_models"]
            dcmt = cw_split["drop_cause_model_tokens"]
            lines.append("- `rebuild_cr_drop` root causes:")
            for cause, desc in (
                ("TTL_EXPIRED", "inter-turn gap >300s"),
                ("COMPACT_REBUILD", "matched session .jsonl compact_boundary"),
                ("PREFIX_MUTATED", "gap <=300s and non-compaction"),
            ):
                cnt = dc.get(cause, 0)
                tok = dct.get(cause, 0)
                pct = cnt * 100.0 / drop_tot
                mods = ", ".join(
                    f"`{m}`x{c}({dcmt[(k, m)]/1e3:.0f}k)"
                    for (k, m), c in dcm.most_common() if k == cause
                ) or "none"
                lines.append(f"  - `{cause}` ({desc}): **{cnt}** ({pct:.1f}%), `{tok/1e6:.2f}M tok`; models: {mods}")
    else:
        lines.append("- No `cache_write` records found.")

    lines.extend(["", "## 4. Bot activity and gray-release routing tag counts"])
    if tags_found:
        lines.append("- Detected routing tags:")
        for k, v in sorted(tags_found.items(), key=lambda kv: -kv[1]):
            lines.append(f"  - `{k}` × {v}")
    else:
        lines.append("- No `[tier:...|bucket:...]` routing tags found yet.")

    if not args.skip_orca:
        for bs in bot_states:
            lines.append(f"\n### Bot: {bs['bot']} (open chats: {bs['open_chats']})")
            if bs["recent_titles"]:
                lines.append("- Recent chats: " + " | ".join(bs["recent_titles"]))
            if bs["items_preview"]:
                lines.append("```text\n" + "\n".join(bs["items_preview"]) + "\n```")

        lines.extend([
            "",
            "## 5. Last 24h worktree / worker status",
            "```text",
            (wt_txt[:2500] if wt_txt else "(none)"),
            "```",
            "```text",
            (work_txt[:2000] if work_txt else "(none)"),
            "```",
        ])

    lines.extend(["", "## 6. Document hygiene and SSOT pointer audit"])
    lines.extend(render_ssot_drift(scan_ssot_drift(bot_dirs)))

    ledger_path = os.path.expanduser(args.ledger) if args.ledger else ""
    if ledger_path and os.path.exists(ledger_path):
        with open(ledger_path, "r", encoding="utf-8", errors="replace") as f:
            ledger = f.read().strip()
        lines.extend(["", "## 7. Previous improvement ledger", ledger])

    hourly = "\n".join(
        f"- {hh}: calls={h['calls']} cache_hit={(h['cr'] / (h['in'] + h['cw'] + h['cr']) * 100):.1f}%"
        if (h["in"] + h["cw"] + h["cr"]) else f"- {hh}: calls={h['calls']} cache_hit=N/A"
        for hh, h in sorted(by_hour.items())
    )
    if hourly:
        lines.extend(["", "## 8. Hourly calls and cache hit", hourly])

    report = "\n".join(lines) + "\n"
    if args.out:
        out_path = os.path.abspath(args.out)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(report)
        print(f"WROTE {args.out} ({len(report)} chars, {total['calls']} calls)")
    else:
        sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
