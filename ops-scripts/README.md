# ops-scripts

Zero-token local operation, review-evidence and reporting scripts for the Orca + Magpie workflow. All scripts use only the Python 3 standard library and never call an LLM by themselves. They follow the **A0-first** principle: do deterministic work locally, stay silent while healthy, and wake a coordinator bot only on a real delta, redline or terminal event.

## Files

| File | Purpose |
| --- | --- |
| `collect_daily_facts.py` | Daily Stage 1 fact pack: parses Magpie `usage.jsonl`, aggregates token / cache / cost KPI by `(served, effort)` and by hour, splits `cache_write` rebuild drops into `TTL_EXPIRED` / `COMPACT_REBUILD` / `PREFIX_MUTATED`, computes Daily Cost Top 10 by Session × Project/Role, reconciles Item/MR primary attribution and unit cost, scans 3-Bot SSOT dumb-pointer drift, and optionally collects Orca bot / worktree state plus gray-release routing tags |
| `calibrate_canary.py` | Periodic canary health calibration for gray-release routing: alerts on low cache-hit rate, high error rate, or expired observation window; stays quiet (`STATUS=OK` + `NO_REPLY`) when healthy. Supports rotated `usage-*.jsonl.gz` archives |
| `cron_cleanup_chats.py` | 6-hour sub-chat cleanup + stalled-loop scan gate: runs the stalled-loop detector, alerts planner when findings exist, protects chats referenced by findings, enforces 5 protection redlines and 3 cleanup rules, and closes stale chats in batches of `<=100` only in `--live` mode |
| `cron_canary_gate.py` | 4-hour canary calibration + stalled-loop scan gate: checks rollback redlines, G1–G4 promotion thresholds, primary-pool 4h spend, observation-window expiry and stalled loops; sends one structured alert to Utility Home only when a redline hits, otherwise logs silently |
| `cron_daily_stage1.py` | Local daily-review Stage 1 replacement: runs `collect_daily_facts.py`, appends stalled-loop, relay-health, review-doc facts and a read-only cron effectiveness status section (failure never blocks Stage 1), then sends one handoff each to planner and lead in parallel; aborts without sending if collection fails or output is empty |
| `cron_sync_setups.py` | Layer-4 zero-token auto-sync watchdog for the public setups repository: default `--dry-run`, cron `--live`; flock, safe `PATH`, parent `ORCA_*` scrub, clean-`main`/`HEAD==origin/main` guard, `--check-drift --json`; silent when clean, handoff on untracked/diff-only/missing, and for known mirror/transform changes runs sync + light tests + py_compile + public-safety audit + git identity check, then commits and pushes `origin main` (never force), verifies local/remote SHA, and rolls back + alerts on any failure; optional `--notify-on-push` (default off) |
| `audit_cron_effectiveness.py` | Hourly zero-token effectiveness auditor and stable-graduation observer: probes managed cron scripts for real hit rate (cleanup recall/miss samples/mis-kill check, CI watch staleness and escaped polling automations, canary freshness and live anomalies, patrol wake/skip/errors/missed slots, Hook >threshold output escapes, Stage 1 facts/receipts, sync drift and rollback/push failures); per-script `observing`/`graduated` state machine with sha256 auto-reopen, consecutive-pass auto-graduation, silent ledger when healthy, and 2h-deduped handoff on WARN/FAIL or new graduation; default `--dry-run`, supports `--status --json`, `--observe`, `--graduate` |
| `ci_watch.py` | Generic 0-Token CI / MR observer replacing high-frequency `--once` LLM polling. Subcommands `add`, `remove`, `list`, `poll`; built-in `github` (via `gh`) and generic `cli` command providers plus external plugin auto-loading from `~/.orca/local-providers/ci_watch_*.py` (override `ORCA_CI_WATCH_PROVIDERS_DIR`); atomic state, non-blocking flock, dry-run poll default, one handoff on terminal state, fail-safe retain on transient errors |
| `prep_review_pack.py` | Read-only zero-LLM `BASE..HEAD` review evidence and pre-entry gate: diff stats, changed files, architecture/neighbor hints, `repomap` and optional static-review evidence packed into `review-pack.md` (`<=12 KB`); `--mode full|incremental`; exit `0` pass, `2` reject, `1` error |
| `extract_handoff_card.py` | Zero-token Handoff Card extractor from a Claude Code `.jsonl` transcript (`<= 40` lines: goal, modified files, commits, passed/failed checks, key decisions, next step, raw transcript pointer) |
| `repomap.py` | Zero-LLM repository symbol map generator (pure stdlib: Python `ast` + lightweight regex for C++/Go/TS/JS/Markdown, strict `--budget-tokens` control) |

## Common configuration

Every machine-specific path or command has a CLI flag with an environment-variable fallback and a generic default:

| Flag | Environment variable | Default | Meaning |
| --- | --- | --- | --- |
| `--usage-path` | `MAGPIE_USAGE_PATH` | `~/.config/magpie/usage.jsonl` | Magpie raw usage log (`JSONL`) |
| `--usage-archive-dir` | `MAGPIE_USAGE_ARCHIVE_DIR` | `<usage-dir>/usage-archive` | Rotated `usage-*.jsonl.gz` directory for `calibrate_canary.py` |
| `--magpie-cli` | `MAGPIE_CLI` | `magpie` | Magpie CLI executable |
| `--orca-cli` | `ORCA_CLI_COMMAND` | `orca` | Orca CLI executable |
| `--bots` | `REVIEW_BOTS` | `planner,lead,utility` | Comma-separated bot names to inspect |
| `--bot-dir LABEL=PATH` | — | — | Repeatable bot home directory mapping for cost attribution and SSOT scans (`collect_daily_facts.py`) |
| `--claude-projects-dir` | `CLAUDE_PROJECTS_DIR` | `~/.claude/projects` | Claude Code projects directory for session/compaction attribution |
| `--canary-log` | `CANARY_LOG_PATH` | empty | Optional JSONL file that stores gray-release routing tags |
| `--ledger` | `DAILY_LEDGER_PATH` | empty | Optional previous-day improvement ledger for the daily report |
| `--obs-end` | `CANARY_OBS_END` | empty | Optional canary observation deadline (`YYYY-MM-DD HH:MM:SS`) |

Pass `--skip-orca` when only Magpie usage aggregation is needed (offline or CI-friendly). The scripts still run if the Magpie or Orca CLI is missing; those sections simply show `(empty or skipped)`.

Machine-specific defaults for the shared scripts are loaded from `~/.orca/local-profile.json` (override `ORCA_LOCAL_PROFILE`); environment variables and CLI flags still take precedence where supported. `ci_watch.py` loads private provider plugins from `~/.orca/local-providers/ci_watch_*.py` (override `ORCA_CI_WATCH_PROVIDERS_DIR`); plugins expose a `PROVIDERS` mapping and normalize CI data into the public schema, so no internal CI adapter is committed here. `cron_sync_setups.py` reads its repository/config/lock path, utility-bot target and expected git identity from the same local profile. `audit_cron_effectiveness.py` reads its state/log/lock paths, managed script paths, log locations, patrol schedules, thresholds and alert target from the `effectiveness_audit` section of the same profile; public defaults are generic and contain no machine-specific paths or bot names.

Cron scripts also honor `ORCA_ROOT`, `ORCA_UTILITY_BOT_DIR`, `ORCA_PLANNER_BOT_DIR`, `ORCA_LEAD_BOT_DIR`, `ORCA_ARCHIVE_DIR`, `STALL_DETECTOR_SCRIPT`, `ORCA_CLEANUP_LOG`, `ORCA_CANARY_GATE_LOG`, `ORCA_STAGE1_LOG`, `CANARY_OBS_END`, `CI_WATCH_STATE_FILE`, `CI_WATCH_LOG_FILE` and `CI_WATCH_PROVIDER_CONFIG`. Each cron script accepts `--dry-run` (default) / `--live`, and `--live` is required for external side effects; the cleanup/canary/stage1 gates also accept `--log-file`, `--lock-file` and `--json`.

## KPI definitions

Read from Magpie `usage.jsonl` records:

- **Cache hit rate** = `cache_read / (in + cache_read + cache_write)`
- **Recorded cost** = sum of per-record `cost` / `cost_usd` / `usd` when present. The official Magpie CLI summary (`magpie usage today`) remains authoritative for billing; `usage.jsonl` alone may not include price fields.
- **Error rate** = records with HTTP `status >= 400` divided by total calls
- **TTFT P50 / P90** = percentiles of `ttft_ms`
- **Reasoning share** = `reasoning / out`
- **Routing tags** = strings matching `[tier:...|bucket:...]` found in Orca chat/item titles or the optional canary log
- **Unit cost reconciliation** = primary Item/MR attribution without double counting; unallocated remainder is reported explicitly so totals reconcile
- **SSOT drift** = missing `shared-rules/INDEX.md` dumb pointer, version numbers in rules, retired roster names or oversized rule files

## Examples

Collect a daily fact pack for today from a custom log path without touching Orca:

```bash
python3 ops-scripts/collect_daily_facts.py \
  --date 2026-01-15 \
  --usage-path /path/to/usage.jsonl \
  --skip-orca \
  --out /tmp/daily-facts.md
```

Collect the full pack including Orca state and bot-home attribution:

```bash
MAGPIE_USAGE_PATH=/path/to/usage.jsonl \
REVIEW_BOTS=planner,lead,utility \
python3 ops-scripts/collect_daily_facts.py \
  --date 2026-01-15 \
  --bot-dir planner=/path/to/bots/planner \
  --bot-dir lead=/path/to/bots/lead \
  --bot-dir utility=/path/to/bots/utility \
  --out /tmp/daily-facts.md
```

Check the last 4 hours of canary routing health (including rotated archives):

```bash
python3 ops-scripts/calibrate_canary.py \
  --hours 4 \
  --usage-path /path/to/usage.jsonl \
  --usage-archive-dir /path/to/usage-archive \
  --archive-days 3 \
  --obs-end "2026-01-18 22:00:00"
```

- Healthy run: prints `STATUS=OK` and `NO_REPLY`, exit code `0`.
- Alert run: prints `STATUS=ALERT`, the alert reasons, per-model breakdown, routing tag counts, and Magpie summary excerpts.
- Add `--verbose` to print the full report even when status is `OK` (the cron gate relies on this).
- Tune thresholds with `--hit-threshold` (default `90`), `--error-threshold` (default `3.0`), `--min-calls-total` (default `50`), and `--min-calls-model` (default `20`).

Preview a cron gate before enabling side effects:

```bash
python3 ops-scripts/cron_cleanup_chats.py --dry-run --json
python3 ops-scripts/cron_canary_gate.py --dry-run --json
python3 ops-scripts/cron_daily_stage1.py --dry-run --date 2026-01-15 --json
python3 ops-scripts/audit_cron_effectiveness.py --dry-run --verbose
python3 ops-scripts/audit_cron_effectiveness.py --status --json
```

Build a review evidence pack and extract a handoff card:

```bash
python3 ops-scripts/prep_review_pack.py \
  --repo /path/to/repo --base origin/main --head HEAD \
  --mode full --out /tmp/review-pack.md --json

python3 ops-scripts/extract_handoff_card.py \
  --jsonl /path/to/session.jsonl --scene rollover
```

### CI watcher providers

`ci_watch.py` normalizes any CI provider into one schema and one event set. Register a watch after an authorized push, then let cron poll it:

```bash
python3 ops-scripts/ci_watch.py add \
  --repo owner/repo --mr 123 --sha <commit-sha> \
  --item 42 --bot lead --provider github

python3 ops-scripts/ci_watch.py poll --dry-run --json
python3 ops-scripts/ci_watch.py poll --live --json
```

For a non-GitHub CI system, pass a JSON provider config (path or inline JSON) via `--provider-config` or `CI_WATCH_PROVIDER_CONFIG`:

```json
{
  "provider": "cli",
  "status_command": ["ci-cli", "mr", "status", "{repo}", "{mr}", "--json"],
  "status_path": "data",
  "probe_command": ["ci-cli", "check", "get", "{repo}", "{check_id}", "--json"],
  "probe_path": "data",
  "log_command": ["ci-cli", "check", "log", "{repo}", "{check_id}"],
  "timeout_seconds": 60
}
```

Placeholders: `{repo}`, `{mr}`, `{sha}`, `{check_id}`, `{check_name}`, `{details_url}`. The CLI must print JSON matching the normalized schema documented at the top of `ci_watch.py` (`merge_request`, `conflict`, `checks[]`, `truncated`). No internal CI platform command or field is required.

For an internal CI system, drop a private plugin into `~/.orca/local-providers/ci_watch_<name>.py` (or set `ORCA_CI_WATCH_PROVIDERS_DIR`). The plugin defines `PROVIDERS = {"<provider-name>": ProviderClass}` where the class implements the generic provider interface (`fetch_status`, `probe_check`, `fetch_log`) and returns the normalized schema; the core discovers it at import time. Private plugins and local profile values are gitignored/kept outside this repository.

## A0-first: 0-Token cron / CLI gates instead of LLM polling

The scripts above implement a reusable pattern for replacing periodic LLM automations:

1. **Cron-safe environment.** Set an explicit `PATH` and CLI executable; strip session variables (`ORCA_*`, `CLAUDE_CODE_*`, relay session IDs) so cron jobs never attach to a live interactive session.
2. **Non-blocking re-entrancy guard.** Acquire a non-blocking `flock` on a `/tmp` lock file; if another run holds it, log `skipped` and exit `0`.
3. **Dry-run by default.** All mutating scripts default to `--dry-run`; only an explicit `--live` may close chats, send handoffs or update state.
4. **Deterministic gate first.** Run local checks (stalled loops, diff/snapshot, usage aggregation, CI status) in pure Python. If nothing changed or everything is healthy, write a compact snapshot/log and exit `0` without waking any model.
5. **Wake only on delta or redline.** When a real finding appears, send one concise structured handoff (with `--from <gate-name> --chat new`) and apply dedupe windows (for example 20 minutes for stalled findings, 2 hours for repeated CLI errors) so a persistent condition does not spam the coordinator.
6. **Fail safe, never disguise errors.** Missing, empty, timed-out or malformed inputs are recorded explicitly and block unsafe actions; after `>=2` consecutive CLI failures (or `>=5` for CI polling), alert once. State writes are atomic; logs stay outside the repository.
7. **No chat/IM bridge or intranet platform dependency.** Use Orca CLI commands and generic HTTP/CLI providers only. Concurrency protection belongs to the gateway or OS-level queues, never an LLM traffic cop.

A generic pre-gate patrol job can follow the same shape: read-only health snapshot + stalled-loop scan + open MR conflict/terminal-CI check; unchanged/healthy -> write `latest_health_snapshot.json` and exit `0`; anomaly -> wake the coordinator once with dedupe.

Example crontab (adjust paths, timezone and `--live` enablement; keep logs outside the repository):

```cron
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
TZ=Asia/Shanghai
ORCA_CLI_COMMAND=/opt/orca/cli/bin/orca

# 6h sub-chat cleanup + stalled-loop scan
0 */6 * * * /usr/bin/python3 /opt/orca/ops-scripts/cron_cleanup_chats.py --live >> /tmp/orca-cron-cleanup.log 2>&1

# 4h canary calibration + stalled-loop scan
15 */4 * * * /usr/bin/python3 /opt/orca/ops-scripts/cron_canary_gate.py --live >> /tmp/orca-cron-canary.log 2>&1

# Daily review Stage 1 local fact collection (23:20 local time)
20 23 * * * /usr/bin/python3 /opt/orca/ops-scripts/cron_daily_stage1.py --live >> /tmp/orca-cron-stage1.log 2>&1

# Generic CI observer poll (register watches with `ci_watch.py add` after an authorized push)
*/8 * * * * /usr/bin/python3 /opt/orca/ops-scripts/ci_watch.py poll --live >> /tmp/orca-cron-ci-watch.log 2>&1

# Layer-4 auto-sync watchdog (23:25 local time; default dry-run, --live enables sync)
25 23 * * * /usr/bin/python3 /opt/orca/ops-scripts/cron_sync_setups.py --live >> /tmp/orca-cron-sync-setups.log 2>&1

# Hourly effectiveness audit + stable-graduation observer (silent ledger when healthy)
30 * * * * /usr/bin/python3 /opt/orca/ops-scripts/audit_cron_effectiveness.py --live >> /tmp/orca-cron-effectiveness.log 2>&1
```

## Tests

```bash
python3 -B -m unittest discover -s ops-scripts/tests -p 'test_*.py' -v
python3 -B -m unittest discover -s scripts/tests -p 'test_*.py' -v
```

Keep logs, state files and reports outside the repository; do not commit real usage data.
