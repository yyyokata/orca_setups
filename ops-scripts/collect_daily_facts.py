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
import datetime as dt
import json
import os
import re
import statistics
import subprocess
import sys
from collections import defaultdict

DEFAULT_USAGE_PATH = "~/.config/magpie/usage.jsonl"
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


def parse_usage(date_str, usage_path):
    """Aggregate one day of Magpie usage.jsonl records.

    Cache hit rate = cache_read / (input + cache_read + cache_write).
    Cost uses per-record ``cost`` / ``cost_usd`` / ``usd`` when present; the
    official Magpie CLI summary remains authoritative for total billing.
    """
    by_me = defaultdict(lambda: {
        "calls": 0, "err": 0, "in": 0, "cw": 0, "cr": 0,
        "out": 0, "reas": 0, "cost": 0.0, "ttft": [], "ms": [], "sessions": set(),
    })
    by_hour = defaultdict(lambda: {"calls": 0, "in": 0, "cw": 0, "cr": 0, "out": 0, "cost": 0.0})
    total = {
        "calls": 0, "err": 0, "in": 0, "cw": 0, "cr": 0,
        "out": 0, "reas": 0, "cost": 0.0, "sessions": set(),
    }

    if not os.path.exists(usage_path):
        return total, by_me, by_hour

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
            sid = d.get("session") or d.get("native_session")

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
                if sid:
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

    return total, by_me, by_hour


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
    parser.add_argument("--skip-orca", action="store_true",
                        help="skip Orca CLI state collection (useful for offline/usage-only runs)")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    usage_path = os.path.expanduser(args.usage_path)
    bots = [b.strip() for b in args.bots.split(",") if b.strip()]

    total, by_me, by_hour = parse_usage(args.date, usage_path)

    if args.skip_orca:
        magpie_today, magpie_quotas = "", ""
        bot_states, wt_txt, work_txt, tags_found = [], "", "", {}
    else:
        _, magpie_today, _ = run_cmd([args.magpie_cli, "usage", "today"], timeout=25)
        _, magpie_quotas, _ = run_cmd([args.magpie_cli, "quota"], timeout=25)
        bot_states, wt_txt, work_txt, tags_found = collect_orca_state(
            args.orca_cli, bots, os.path.expanduser(args.canary_log) if args.canary_log else "",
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
