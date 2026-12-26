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
DEFAULT_BOTS = "planner,lead,coder,utility"
TAG_RE = re.compile(r"\[tier:[^\]\s]+\|bucket:[^\]\s]+[^\]]*\]")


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
    return total_cost, top10


def fmt_hit(st):
    tot = st["in"] + st["cw"] + st["cr"]
    return f"{(st['cr'] / tot * 100):.2f}%" if tot else "N/A"


def collect_orca_state(orca_cli, bots, canary_log):
    out = []
    tags_found = defaultdict(int)
    for b in bots:
        _, chats_txt, _ = run_cmd([orca_cli, "bot", "chats", "--bot", b, "--json"])
        _, items_txt, _ = run_cmd([orca_cli, "bot", "item", "list", "--bot", b])
        open_chats = 0
        recent_titles = []
        try:
            chats = json.loads(chats_txt)
            if isinstance(chats, dict):
                if isinstance(chats.get("result"), dict):
                    chats = chats["result"].get("chats") or []
                else:
                    chats = chats.get("chats") or chats.get("items") or []
            for c in chats:
                if not c.get("closed"):
                    open_chats += 1
                title = c.get("subject") or c.get("title") or ""
                for m in TAG_RE.findall(title):
                    tags_found[m] += 1
                if len(recent_titles) < 6 and title:
                    recent_titles.append(title[:80])
        except Exception:  # noqa: BLE001 - tolerate missing/partial CLI output
            pass
        for m in TAG_RE.findall(items_txt):
            tags_found[m] += 1
        item_lines = [ln for ln in items_txt.splitlines() if ln.strip()]
        out.append({
            "bot": b,
            "open_chats": open_chats,
            "recent_titles": recent_titles,
            "items_preview": item_lines[:10],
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
                        help="comma-separated bot names to inspect (default: planner,lead,coder,utility)")
    parser.add_argument("--ledger", default=os.environ.get("DAILY_LEDGER_PATH", ""),
                        help="optional Markdown ledger file to append as yesterday's improvements")
    parser.add_argument("--canary-log", default=os.environ.get("CANARY_LOG_PATH", ""),
                        help="optional JSONL file containing gray-release routing tags")
    parser.add_argument("--claude-projects-dir", default=os.environ.get("CLAUDE_PROJECTS_DIR", DEFAULT_CLAUDE_PROJECTS_DIR),
                        help=f"Claude Code projects directory for session/compaction attribution (default: {DEFAULT_CLAUDE_PROJECTS_DIR})")
    parser.add_argument("--skip-orca", action="store_true",
                        help="skip Orca CLI state collection (useful for offline/usage-only runs)")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    usage_path = os.path.expanduser(args.usage_path)
    bots = [b.strip() for b in args.bots.split(",") if b.strip()]

    sid_role_map, compact_ts_map = scan_claude_sessions(args.claude_projects_dir)
    total, by_me, by_hour, cw_split, sess_fallback = parse_usage(
        args.date, usage_path, compact_ts_map=compact_ts_map,
    )

    if args.skip_orca:
        magpie_today, magpie_quotas = "", ""
        bot_states, wt_txt, work_txt, tags_found = [], "", "", {}
    else:
        _, magpie_today, _ = run_cmd([args.magpie_cli, "usage", "today"], timeout=25)
        _, magpie_quotas, _ = run_cmd([args.magpie_cli, "quota"], timeout=25)
        bot_states, wt_txt, work_txt, tags_found = collect_orca_state(
            args.orca_cli, bots, os.path.expanduser(args.canary_log) if args.canary_log else "",
        )
    cost_total_usd, cost_top10 = collect_cost_top10(
        args.date, args.magpie_cli, sid_role_map, sess_fallback, skip_cli=args.skip_orca,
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

    cw_tot = cw_split["turn1"] + cw_split["append"] + cw_split["rebuild"]
    lines.extend(["", "### 3.3 `cache_write` Decomposition & Rebuild Root-Cause Attribution"])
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

    ledger_path = os.path.expanduser(args.ledger) if args.ledger else ""
    if ledger_path and os.path.exists(ledger_path):
        with open(ledger_path, "r", encoding="utf-8", errors="replace") as f:
            ledger = f.read().strip()
        lines.extend(["", "## 6. Previous improvement ledger", ledger])

    hourly = "\n".join(
        f"- {hh}: calls={h['calls']} cache_hit={(h['cr'] / (h['in'] + h['cw'] + h['cr']) * 100):.1f}%"
        if (h["in"] + h["cw"] + h["cr"]) else f"- {hh}: calls={h['calls']} cache_hit=N/A"
        for hh, h in sorted(by_hour.items())
    )
    if hourly:
        lines.extend(["", "## 7. Hourly calls and cache hit", hourly])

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
