#!/usr/bin/env python3
"""Zero-token canary health checker for gray-release model x effort routing.

Reads recent Magpie ``usage.jsonl`` records (including rotated gzip archives)
and emits alerts when a routing bucket crosses cache-hit, error-rate or
observation-window thresholds. Healthy runs stay silent (``STATUS=OK`` +
``NO_REPLY``) unless ``--verbose`` is passed; abnormal runs emit
``STATUS=ALERT`` with actionable details.

All machine-specific paths, bot names and observation deadlines are
configurable through CLI flags or environment variables.

Example:
  python3 calibrate_canary.py --hours 4 --obs-end "2026-12-29 22:00:00"
  MAGPIE_USAGE_PATH=/path/to/usage.jsonl python3 calibrate_canary.py --verbose
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import json
import os
import re
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

def _load_local_profile():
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
_CFG = _PROFILE.get("calibrate") if isinstance(_PROFILE.get("calibrate"), dict) else {}
DEFAULT_USAGE_PATH = str(_CFG.get("usage_path") or "~/.config/magpie/usage.jsonl")
DEFAULT_USAGE_ARCHIVE_DIR = str(_CFG.get("usage_archive_dir") or "")
DEFAULT_MAGPIE_CLI = str(_CFG.get("magpie") or "magpie")
DEFAULT_ORCA_CLI = "orca"
DEFAULT_BOTS = ",".join(str(x) for x in (_CFG.get("bots") or ["planner", "lead", "utility"]))
DEFAULT_CANARY_LOG = str(_CFG.get("canary_log_path") or "")
DEFAULT_OBS_END = str(_CFG.get("obs_end") or "")
DEFAULT_VERBOSE = bool(_CFG.get("default_verbose", False))
TAG_RE = re.compile(r"\[tier:[^\]\s\"']+\|bucket:[^\]\s\"']+[^\]\"']*\]")


def run_cmd(cmd, timeout=25):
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


def parse_ts_naive(ts):
    """Strip fractional seconds and timezone offset for local naive comparison."""
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})", ts or "")
    if not m:
        return None
    try:
        return dt.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def parse_obs_end(value):
    if not value:
        return None
    text = value.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
    try:
        return dt.datetime.fromisoformat(text).replace(tzinfo=None)
    except ValueError:
        raise SystemExit(f"ERROR: invalid --obs-end value: {value!r} (expected YYYY-MM-DD[ HH:MM:SS])")


def iter_usage_lines(usage_path: str | None = None, archive_dir: str = "", max_archive_days: int = 3):
    """Yield lines from rotated ``usage-*.jsonl.gz`` archives plus live usage."""
    if usage_path is None:
        usage_path = os.path.expanduser(DEFAULT_USAGE_PATH)
    if not archive_dir:
        archive_dir = os.path.expanduser(DEFAULT_USAGE_ARCHIVE_DIR or os.path.join(os.path.dirname(usage_path), "usage-archive"))
    cutoff = time.time() - max(0, max_archive_days) * 86400
    if archive_dir:
        archive_root = Path(os.path.expanduser(archive_dir))
        if archive_root.is_dir():
            for gz in sorted(archive_root.glob("usage-*.jsonl.gz")):
                try:
                    if gz.stat().st_mtime < cutoff:
                        continue
                    with gzip.open(gz, "rt", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            yield line
                except Exception:  # noqa: BLE001 - skip unreadable rotated archives
                    continue
    if os.path.exists(usage_path):
        with open(usage_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                yield line


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Check recent gray-release routing health from Magpie usage.jsonl; silent when healthy.",
    )
    parser.add_argument("--hours", type=float, default=4.0, help="lookback window in hours (default: 4)")
    parser.add_argument("--usage-path", default=os.environ.get("MAGPIE_USAGE_PATH", DEFAULT_USAGE_PATH),
                        help=f"path to usage.jsonl (default: {DEFAULT_USAGE_PATH})")
    parser.add_argument("--usage-archive-dir",
                        default=os.environ.get("MAGPIE_USAGE_ARCHIVE_DIR", DEFAULT_USAGE_ARCHIVE_DIR),
                        help="optional rotated usage-*.jsonl.gz directory (default: <usage-dir>/usage-archive)")
    parser.add_argument("--archive-days", type=int, default=3,
                        help="only scan rotated archives newer than this many days (default: 3)")
    parser.add_argument("--magpie-cli", default=os.environ.get("MAGPIE_CLI", DEFAULT_MAGPIE_CLI),
                        help="Magpie CLI executable (default: magpie)")
    parser.add_argument("--orca-cli", default=os.environ.get("ORCA_CLI_COMMAND", DEFAULT_ORCA_CLI),
                        help="Orca CLI executable (default: orca)")
    parser.add_argument("--bots", default=os.environ.get("REVIEW_BOTS", DEFAULT_BOTS),
                        help="comma-separated bot names for routing-tag scans (default: planner,lead,utility)")
    parser.add_argument("--canary-log", default=os.environ.get("CANARY_LOG_PATH", DEFAULT_CANARY_LOG),
                        help="optional JSONL file containing gray-release routing tags")
    parser.add_argument("--obs-end", default=os.environ.get("CANARY_OBS_END", DEFAULT_OBS_END),
                        help="optional observation-window deadline, e.g. '2026-12-29 22:00:00'")
    parser.add_argument("--hit-threshold", type=float, default=90.0,
                        help="overall cache-hit-rate alert threshold in percent (default: 90)")
    parser.add_argument("--error-threshold", type=float, default=3.0,
                        help="per-model/effort error-rate alert threshold in percent (default: 3)")
    parser.add_argument("--min-calls-total", type=int, default=50,
                        help="minimum total calls before overall cache-hit alerting (default: 50)")
    parser.add_argument("--min-calls-model", type=int, default=20,
                        help="minimum per-model/effort calls before error-rate alerting (default: 20)")
    parser.add_argument("--skip-orca", action="store_true",
                        help="skip Orca CLI tag scans and Magpie CLI summaries (useful for offline runs)")
    parser.add_argument("--verbose", action="store_true", default=DEFAULT_VERBOSE,
                        help="print the full report even when status is OK")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    usage_path = os.path.expanduser(args.usage_path)
    archive_dir = args.usage_archive_dir
    if not archive_dir:
        archive_dir = os.path.join(os.path.dirname(usage_path), "usage-archive")
    archive_dir = os.path.expanduser(archive_dir)
    now = dt.datetime.now()
    cutoff = now - dt.timedelta(hours=args.hours)
    obs_end = parse_obs_end(args.obs_end)

    by_me = defaultdict(lambda: {
        "calls": 0, "err": 0, "c499": 0, "in": 0, "cw": 0, "cr": 0, "out": 0,
        "cost": 0.0, "ttft": [], "sessions": set(),
    })

    for line in iter_usage_lines(usage_path, archive_dir, args.archive_days):
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except Exception:  # noqa: BLE001 - skip corrupted log lines
            continue
        t = parse_ts_naive(d.get("t") or "")
        if not t or t < cutoff:
            continue
        model = d.get("model") or d.get("served") or "unknown"
        eff = d.get("effort") or d.get("asked_effort") or "none"
        st = by_me[(model, eff)]
        st["calls"] += 1
        status_code = _int(d.get("status"))
        if status_code == 499:
            st["c499"] += 1
        elif (status_code >= 400 and status_code != 499) or (
            status_code == 0 and bool(d.get("error"))
        ):
            st["err"] += 1
        st["in"] += _int(d.get("in"))
        st["cw"] += _int(d.get("cache_write"))
        st["cr"] += _int(d.get("cache_read"))
        st["out"] += _int(d.get("out"))
        st["cost"] += _float(d.get("cost") or d.get("cost_usd") or d.get("usd"))
        ttft = d.get("ttft_ms")
        if ttft and _float(ttft) > 0:
            st["ttft"].append(_float(ttft))
        sid = d.get("session") or d.get("native_session")
        if sid:
            st["sessions"].add(sid)

    alerts = []
    if obs_end and now >= obs_end:
        alerts.append(
            f"Observation window ended at {obs_end.strftime('%Y-%m-%d %H:%M:%S')}; "
            "retire the high-frequency canary job and fold checks into the daily report."
        )

    total_calls = sum(st["calls"] for st in by_me.values())
    total_in = sum(st["in"] + st["cw"] + st["cr"] for st in by_me.values())
    total_cr = sum(st["cr"] for st in by_me.values())
    overall_hit = (total_cr / total_in * 100) if total_in else 100.0
    if total_calls >= args.min_calls_total and overall_hit < args.hit_threshold:
        alerts.append(
            f"Overall cache hit rate too low: {overall_hit:.1f}% "
            f"(threshold <{args.hit_threshold:.0f}%, calls={total_calls})"
        )

    for (m, e), st in sorted(by_me.items(), key=lambda kv: -kv[1]["calls"]):
        if st["calls"] >= args.min_calls_model:
            err_rate = st["err"] / st["calls"] * 100
            if err_rate > args.error_threshold:
                alerts.append(
                    f"{m} [{e}] error rate over threshold: {err_rate:.1f}% "
                    f"({st['err']}/{st['calls']}, threshold >{args.error_threshold:.1f}%)"
                )

    tags = defaultdict(int)
    if not args.skip_orca:
        bots = [b.strip() for b in args.bots.split(",") if b.strip()]
        for b in bots:
            _, chats_txt, _ = run_cmd([args.orca_cli, "bot", "chats", "--bot", b, "--json"])
            _, items_txt, _ = run_cmd([args.orca_cli, "bot", "item", "list", "--bot", b])
            for m in TAG_RE.findall(chats_txt + "\n" + items_txt):
                tags[m] += 1
        canary_log = os.path.expanduser(args.canary_log) if args.canary_log else ""
        if canary_log and os.path.exists(canary_log):
            with open(canary_log, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    for m in TAG_RE.findall(line):
                        tags[f"patrol:{m}"] += 1
        _, magpie_window, _ = run_cmd([args.magpie_cli, "usage", "--last", f"{args.hours:g}h"], timeout=20)
        _, magpie_quotas, _ = run_cmd([args.magpie_cli, "quota"], timeout=20)
    else:
        magpie_window, magpie_quotas = "", ""

    status = "ALERT" if alerts else "OK"
    if status == "OK" and not args.verbose:
        print("STATUS=OK")
        print("NO_REPLY")
        return 0

    window_tag = f"{args.hours:g}H"
    print(f"STATUS={status}")
    print(
        f"NOW={now.strftime('%Y-%m-%d %H:%M:%S')} WINDOW_{window_tag}_CALLS={total_calls} "
        f"HIT={overall_hit:.2f}%"
    )
    if alerts:
        print("ALERTS:")
        for a in alerts:
            print(f"- {a}")
    print(f"\nBY_MODEL_EFFORT_{window_tag}:")
    for (m, e), st in sorted(by_me.items(), key=lambda kv: -kv[1]["calls"]):
        tot = st["in"] + st["cw"] + st["cr"]
        hit = (st["cr"] / tot * 100) if tot else 0.0
        p50 = statistics.median(st["ttft"]) / 1000 if st["ttft"] else 0.0
        print(
            f"- {m} [{e}]: calls={st['calls']} err={st['err']} sess={len(st['sessions'])} "
            f"hit={hit:.1f}% ttft_p50={p50:.1f}s cost={st['cost']:.4f} c499={st['c499']}"
        )
    print("\nCANARY_TAGS:")
    if tags:
        for k, v in sorted(tags.items(), key=lambda kv: -kv[1]):
            print(f"- {k}: {v}")
    else:
        print("- (none yet)")
    if not args.skip_orca:
        print(f"\nMAGPIE_{window_tag}:\n" + (magpie_window[:1200] if magpie_window else "(empty)"))
        print("\nMAGPIE_QUOTAS:\n" + (magpie_quotas[:800] if magpie_quotas else "(empty)"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
