# ops-scripts

Zero-token local operation and reporting scripts for the Orca + Magpie workflow. Both scripts use only the Python 3 standard library and never call an LLM by themselves.

## Files

| File | Purpose |
| --- | --- |
| `collect_daily_facts.py` | Daily Stage 1 fact pack: parses Magpie `usage.jsonl`, aggregates token / cache / cost KPI by `(served, effort)` and by hour, splits `cache_write` rebuild drops into `TTL_EXPIRED` / `COMPACT_REBUILD` / `PREFIX_MUTATED`, computes Daily Cost Top 10 by Session × Project/Role, and optionally collects Orca bot / worktree state plus gray-release routing tags |
| `calibrate_canary.py` | Periodic canary health calibration for gray-release routing: alerts on low cache-hit rate, high error rate, or expired observation window; stays quiet (`STATUS=OK` + `NO_REPLY`) when healthy |
| `extract_handoff_card.py` | Zero-token Handoff Card extractor from a Claude Code `.jsonl` transcript (`<= 40` lines: goal, modified files, commits, passed/failed checks, key decisions, next step, raw transcript pointer) |
| `repomap.py` | Zero-LLM repository symbol map generator (pure stdlib: Python `ast` + lightweight regex for C++/Go/TS/JS/Markdown, strict `--budget-tokens` control) |

## Common configuration

Every machine-specific path or command has a CLI flag with an environment-variable fallback and a generic default:

| Flag | Environment variable | Default | Meaning |
| --- | --- | --- | --- |
| `--usage-path` | `MAGPIE_USAGE_PATH` | `~/.config/magpie/usage.jsonl` | Magpie raw usage log (`JSONL`) |
| `--magpie-cli` | `MAGPIE_CLI` | `magpie` | Magpie CLI executable |
| `--orca-cli` | `ORCA_CLI_COMMAND` | `orca` | Orca CLI executable |
| `--bots` | `REVIEW_BOTS` | `planner,lead,coder,utility` | Comma-separated bot names to inspect |
| `--canary-log` | `CANARY_LOG_PATH` | empty | Optional JSONL file that stores gray-release routing tags |
| `--ledger` | `DAILY_LEDGER_PATH` | empty | Optional previous-day improvement ledger for the daily report |
| `--obs-end` | `CANARY_OBS_END` | empty | Optional canary observation deadline (`YYYY-MM-DD HH:MM:SS`) |

Pass `--skip-orca` when only Magpie usage aggregation is needed (offline or CI-friendly). The scripts still run if the Magpie or Orca CLI is missing; those sections simply show `(empty or skipped)`.

## KPI definitions

Read from Magpie `usage.jsonl` records:

- **Cache hit rate** = `cache_read / (in + cache_read + cache_write)`
- **Recorded cost** = sum of per-record `cost` / `cost_usd` / `usd` when present. The official Magpie CLI summary (`magpie usage today`) remains authoritative for billing; `usage.jsonl` alone may not include price fields.
- **Error rate** = records with HTTP `status >= 400` divided by total calls
- **TTFT P50 / P90** = percentiles of `ttft_ms`
- **Reasoning share** = `reasoning / out`
- **Routing tags** = strings matching `[tier:...|bucket:...]` found in Orca chat/item titles or the optional canary log

## Examples

Collect a daily fact pack for today from a custom log path without touching Orca:

```bash
python3 ops-scripts/collect_daily_facts.py \
  --date 2026-01-15 \
  --usage-path /path/to/usage.jsonl \
  --skip-orca \
  --out /tmp/daily-facts.md
```

Collect the full pack including Orca state:

```bash
MAGPIE_USAGE_PATH=/path/to/usage.jsonl \
REVIEW_BOTS=planner,lead,coder,utility \
python3 ops-scripts/collect_daily_facts.py --date 2026-01-15 --out /tmp/daily-facts.md
```

Check the last 4 hours of canary routing health:

```bash
python3 ops-scripts/calibrate_canary.py \
  --hours 4 \
  --usage-path /path/to/usage.jsonl \
  --obs-end "2026-01-18 22:00:00"
```

- Healthy run: prints `STATUS=OK` and `NO_REPLY`, exit code `0`.
- Alert run: prints `STATUS=ALERT`, the alert reasons, per-model breakdown, routing tag counts, and Magpie summary excerpts.
- Add `--verbose` to print the full report even when status is `OK`.

Tune thresholds with `--hit-threshold` (default `90`), `--error-threshold` (default `3.0`), `--min-calls-total` (default `50`), and `--min-calls-model` (default `20`).

## Scheduling notes

Give the canary job a fixed interval (for example every 4 hours) and let it stay silent until an alert fires. Set `--obs-end` when the observation window ends so the automation reminds you to retire the high-frequency job and fold checks into the daily report. Keep logs and reports outside the repository; do not commit real usage data.
