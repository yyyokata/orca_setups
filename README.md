# Orca Setups — Multi-Agent, Magpie Gateway, and Session Relay Practices

A shareable collection of vendor-neutral practices, sanitized configurations and helper scripts for running a small Orca multi-agent team on top of a local Magpie LLM gateway, with an optional Session Relay for remote collaboration.

Everything here is designed to be copied, parameterized and audited before publication. No credentials, personal identifiers, internal domains, private IPs or private platform names belong in this repository.

> **Disclaimer:** This repository is an independent, sanitized practice collection. It is not an official product distribution and comes with no warranty. Model names, limits, prices and APIs mentioned in examples are illustrative and may change. Verify against your own environment before use.
>
> **No IM bridge plugin is included.** This repository intentionally ships no specific instant-messaging bridge plugin, connector or vendor integration. Session Relay is a generic HTTP/SQLite hub; add only the bridge you need in your own private setup.

---

## 1. Architecture overview

```text
                         ┌─────────────────────────────────────────────┐
                         │              Orca multi-agent team          │
                         │                                             │
                         │  Planner ──► Lead ──► isolated workers       │
                         │      │          │          (A0–A5 Actions)   │
                         │      └──────► Utility ◄────┘                │
                         │                                             │
                         │  Home chat (triage)  +  --chat new projects │
                         │  main chat / sub-chats / isolated worktrees │
                         │  shared-rules/INDEX.md (Pull-on-read SSOT)  │
                         └──────────────────────┬──────────────────────┘
                                                │ model requests
                                                ▼
                         ┌─────────────────────────────────────────────┐
                         │            Magpie local gateway             │
                         │             127.0.0.1:3425 (loopback)       │
                         │                                             │
                         │  Dual-pool routing groups:                  │
                         │    routing=order, stays=auto                │
                         │    team pool cap=4 → overflow personal      │
                         │                                             │
                         │  Custom provider plugin template            │
                         │  Cache Guard: session hit-rate monitor      │
                         │  Usage log: usage.jsonl                     │
                         └───────────┬───────────────────┬─────────────┘
                                     │                   │
                         ┌───────────▼─────────┐   ┌─────▼──────────────┐
                         │ Quota HUD (Windows) │   │ A0 0-Token scripts │
                         │ tray/monitor        │   │ daily facts +      │
                         │ quota-hud.ps1       │   │ cron gates + CI    │
                         └─────────────────────┘   └────────────────────┘

                         Optional remote collaboration path:

        Remote bot ──► Session Relay Hub (HTTP + SQLite, Bearer auth)
                              ▲                ▲
                              │ SSH tunnel     │ local/remote CLI bridge
                         Orca CLI ◄────────────┘
```

Layers:

- **Orca multi-agent:** 3-bot team (Planner, Lead, Utility; the standalone Coder bot is retired), shared-rules SSOT with versionless Pull-on-read pointers, conversation isolation, task-item tracking, review levels and routing tags.
- **Magpie routing/cache/monitor:** local loopback gateway, dual-pool routing groups with infrastructure-layer concurrency caps and overflow, effort slot mapping, provider plugin template, Cache Guard middleware pattern, prompt-cache debugging guide, usage/quota monitoring and Windows Quota HUD.
- **A0 0-Token automation:** deterministic cron/CLI gates, daily fact packs, canary calibration, review evidence packing and a pluggable CI/MR observer that wake an LLM only on a real delta, redline or terminal event.
- **Session Relay:** stdlib Python 3.9+ hub with SQLite WAL, Bearer-token auth, bridge CLI, SSH tunnel supervisor and process leases for remote Orca sessions.
- **Four-layer local-to-public sync:** private-value externalization + provider plugins, controlled-directory manifest with untracked detection, generic-template/local-instance shared-rules layering, and a zero-token auto-sync watchdog.

---

## 2. Cost and efficiency methodology

### 2.1 Model tiers

Use four tier labels rather than hardcoding one vendor's model IDs:

| Tier | Role | Typical work |
| --- | --- | --- |
| **Tier-Fast** | Cheap, fast, stable cache behavior | Background execution workers: fact collection, spec coding, summaries, mechanical triggers, cleanup (A1/A2/A5) |
| **Tier-Reasoning** | Strong long-context reasoning model | Direct-chat bots (Planner, Utility), planning, architecture reading, governance, L1/L2 review, daily-review Stage 2 |
| **Tier-Frontier** | Highest-quality execution/adjudication model | Execution hub (Lead) coordination, strict contracts, high-risk review, L3 three-way blind review, T4 final decisions |

The standalone Coder bot is retired; Lead owns execution and dispatches isolated workers by Action. See [`orca-multi-agent/shared-rules/model-tier-table.md`](orca-multi-agent/shared-rules/model-tier-table.md) for the model role descriptions, pool routing, A0–A5 Actions, T0–T4 matrix, legal effort handling, 3-bot boundaries, gray-release buckets G1–G4 and upgrade/rollback thresholds.

### 2.2 Two-stage and three-stage decomposition

Do not run every task on the most expensive model. Split composite work:

1. **Stage 0 (`--precheck`, zero tokens):** compare local snapshots/state; exit early when nothing changed and wake no model.
2. **Stage 1 (cheap model, e.g. Tier-Fast):** collect objective facts — diffs, call-chain context, applicable rules, static-check evidence, prior discussion — into a compact evidence/fact pack. No subjective verdicts or priority labels.
3. **Stage 2 (strong model):** consume the compact fact pack plus targeted source reads to make judgments, review decisions, diagnoses or plans.

This keeps expensive reasoning focused on real judgment instead of repetitive data gathering. Native CI remains the source of truth for build/test verification.

### 2.3 Prompt cache protection

Long agent sessions rely on stable prompt prefixes. Protect cache locality:

- Fix model and reasoning effort **per session** at dispatch; never switch models mid-session.
- Keep `system` and `tools[]` stable for the session; avoid dynamic tool loading / model catalogs mid-session.
- Use sticky session routing (`stays=auto`) so consecutive turns reach the same healthy upstream member; avoid non-sticky multi-replica routers when cache hit rate matters.
- Verify context/output limits in model metadata so clients do not compact early and wipe the cache.
- Use **Cache Guard** middleware to detect consecutive cache misses per session and pause the session (local `412`) instead of silently burning full-price tokens. Diagnose the prefix cause; do not simply disable the guard.
- Inspect hit rate with the Magpie usage UI/CLI and `usage.jsonl`; see [`magpie/routing-and-cache/prompt-cache-guide.md`](magpie/routing-and-cache/prompt-cache-guide.md).

### 2.4 Dual-pool concurrency governance (infrastructure-layer cap + overflow)

Protect shared team capacity and keep traffic predictable with one ordered, sticky routing group:

```json
{
  "id": "auto-model-a",
  "members": ["provider-secondary/model-a", "provider-primary/model-a"],
  "routing": "order",
  "stays": "auto",
  "caps": { "provider-secondary/model-a": 4 }
}
```

- **Primary pool (`provider-primary`)**: handles high-volume fast coding/collection workloads (`fast-model`: fast, low-cost, coding-focused) and serves as the overflow leg for the shared team pool.
- **Shared / team pool (`provider-secondary`)**: hosts the reasoning and main frontier models, with a **gateway hard cap of `4`** concurrent requests; excess demand automatically overflows to the personal pool.
- `routing=order`: prefer the first member; `stays=auto`: keep a session on its current healthy member, preserving prompt cache; `caps`: enforce the cap atomically at the infrastructure layer.
- **Never use an LLM as a concurrency traffic cop.** Do not ask sub-conversations to exchange slot-grant messages or use LLM-managed `acquire`/`release` locks; use gateway `caps`/overflow or a stateless A0 queue based on real live OS process counts. Keep writing-worker fan-out bounded at 3–4 per repository as a second guardrail.
- Keep model IDs aligned across members so clients never switch models mid-session. See [`magpie/routing-and-cache/README.md`](magpie/routing-and-cache/README.md) for effort slot mapping, direct-chat vs background-execution bot tiering, and Cache Guard state-machine guidance.

---

## 3. Repository layout and module guide

```text
orca_setups/
├── README.md                          # This overview
├── .gitignore                         # Ignores local configs, runtime state, caches
├── .githooks/pre-commit               # Staged-files public-safety audit
├── safety-rules.example.json          # Example two-layer rule file (generic placeholders)
├── sync.config.example.json           # Example local-sync mappings (generic placeholders)
├── scripts/
│   ├── audit-public-safety.py         # Built-in generic rules + local private rules + git identity checks
│   ├── sync-from-local.py             # Mirror/transform/ignore/diff-only sync + drift/untracked check + audit
│   └── tests/                         # stdlib unittest coverage for the sync helper
├── claude-hooks/                      # Claude Code context-noise hooks (Bash spooler, Read >16KB + duplicate guard, post-compact pointer) + tests
├── magpie/
│   ├── quota-hud/                     # Windows quota HUD (PowerShell + VBS + icon + config example)
│   ├── provider-plugin-template/      # Generic Magpie custom provider plugin template
│   └── routing-and-cache/             # Dual-pool cap/overflow, slot mapping, bot tiering, Cache Guard, prompt-cache guide
├── orca-multi-agent/
│   ├── README.md                      # 3-bot team, isolation, refresh thresholds, rollover, comms, A0-first automation
│   ├── roles/                         # Planner / Lead / Utility role contracts
│   └── shared-rules/                  # 8 canonical SSOT docs + INDEX.md versionless Pull-on-read pointer
├── relay/                             # Sanitized Session Relay hub/bridge/tunnel + tests + examples
├── wsl/                               # Windows Startup hidden VBS template for the WSL offline DB prune hook
└── ops-scripts/
    ├── collect_daily_facts.py         # Daily usage/cost Top 10/Item-MR attribution/SSOT drift fact pack
    ├── calibrate_canary.py            # Periodic health/cache calibration (silent when healthy, archive-aware)
    ├── cron_cleanup_chats.py          # 6h sub-chat cleanup + stalled-loop scan cron gate
    ├── cron_canary_gate.py            # 4h canary calibration + stalled-loop cron gate
    ├── cron_daily_stage1.py           # Daily review Stage 1 local collection + parallel handoffs
    ├── cron_sync_setups.py            # Layer-4 zero-token auto-sync watchdog (default dry-run; cron --live)
    ├── ci_watch.py                    # Generic 0-Token CI/MR observer (github + cli providers + plugin dir)
    ├── prep_review_pack.py            # Read-only BASE..HEAD review evidence + pre-entry gate
    ├── extract_handoff_card.py        # Zero-token <=40-line Handoff Card extractor from .jsonl
    ├── repomap.py                     # Zero-LLM pure-stdlib repository symbol map (--budget-tokens)
    ├── tests/                         # stdlib unittest coverage for ops scripts
    └── README.md                      # Usage, A0 cron/CLI gate pattern, crontab example
```

### 3.1 `magpie/quota-hud/`

Windows WPF tray HUD for Magpie quota/provider status.

- Files: `quota-hud.ps1`, `start-quota-hud.vbs`, `quota-hud.ico`, `quota-hud.config.example.json`, `README.md`.
- Reads `quota-hud.config.json` from the same directory (gitignored), with generic fallback defaults and loopback-only base URL validation (`http://127.0.0.1:3425`).
- No hardcoded Windows user paths: uses `$PSScriptRoot` and `$env:USERPROFILE`.
- Quick start: copy `quota-hud.config.example.json` to `quota-hud.config.json`, edit provider names/labels/poll interval, then run `wscript start-quota-hud.vbs`. See the module README for Startup shortcut/Task Scheduler auto-start and troubleshooting.

### 3.2 `magpie/provider-plugin-template/magpie-custom-provider-template/`

Generic Magpie custom provider plugin skeleton.

- Files: `package.json`, `index.mjs`, `src/catalog.mjs`, `src/models.mjs`, `src/plugin.mjs`, `config.example.json`, `README.md`.
- Uses generic config fields: `apiBaseUrl`, `messagesBaseUrl`, `apiKeyEnv`, `accountId`, `projectId`, `headerNames`, `extraHeaders`, `models`.
- Example base URL is `https://api.example.com/v1`; supports OpenAI-compatible (`/chat/completions`, `/responses`) and Anthropic-compatible (`/messages`) providers.
- Quick start: copy the directory, copy `config.example.json` to `config.json` (gitignored), set your base URL and API-key environment variable, and register the plugin with Magpie. Never commit a real `config.json` or key.

### 3.3 `magpie/routing-and-cache/`

- `README.md`: dual-pool concurrency governance (team-pool cap `4` + overflow to personal pool, infrastructure-layer enforcement instead of LLM concurrency traffic cops), WSL-style effort slot mapping, direct-chat vs background-execution bot tiering, and Cache Guard detection/state machine/operational rules.
- `prompt-cache-guide.md`: where to view usage, hit-rate formula, per-session analysis snippet, four-item troubleshooting checklist, common failure modes and fixes.
- `claude-settings.example.json`: sanitized Claude Code settings template with generic tier/provider placeholders, loopback base URL and placeholder auth token (`YOUR_MAGPIE_TOKEN`).

### 3.4 `orca-multi-agent/`

- `README.md`: 3-bot division (Planner / Lead / Utility), why the standalone Coder bot was retired, Home vs `--chat new` isolation, quantitative Home refresh thresholds, cross-bot communication, milestone rollover, cleanup and A0-first automation.
- `shared-rules/INDEX.md`: versionless dumb-pointer entry point for the 8 canonical SSOT documents (Pull-on-read; edit in place, never mass-sync rules by chat/email):
  - `model-tier-table.md`, `code-review-protocol.md`, `production-reality-profile.md`, `ops-and-ci-gates.md`, `context-noise-rules.md`, `handoff-protocol.md`, `doc-hygiene-and-ssot.md`.
  - `production-reality-profile.md` is a generic public framework template; keep the concrete local instance private and mark it `ignore` in `sync.config.local.json` so local edits neither leak nor report false drift.
- `roles/*.SOUL.md`: reusable role contracts for Planner, Lead and Utility.
- Quick start: read [`shared-rules/INDEX.md`](orca-multi-agent/shared-rules/INDEX.md), then copy role files into your Orca bot configuration and replace placeholders.

### 3.5 `relay/`

Sanitized Session Relay implementation and tests.

- Runtime: `orca_relay.py` (bridge CLI), `relay_hub.py` (HTTP/SQLite hub), `relay_runtime.py`, `relay_tunnel.py` (SSH tunnel supervisor).
- Templates: `config.example.json`, `.env.example`.
- Tests: `tests/test_*.py` via Python `unittest` (stdlib only).
- Quick start:

```bash
cd relay
cp config.example.json config.json   # edit hosts/ports/tokens
cp .env.example .env                 # or export variables directly
python3 -B -m unittest discover -s tests -p 'test_*.py' -v
```

### 3.6 `ops-scripts/`

Zero-token stdlib scripts following the A0-first pattern (deterministic gate first, silent when healthy, wake a bot only on delta/redline/terminal state):

- `collect_daily_facts.py`: parses Magpie `usage.jsonl`, aggregates calls/errors/tokens/cache/cost/TTFT/sessions/hourly breakdown, reconciles Item/MR primary attribution and unit cost, scans 3-Bot SSOT dumb-pointer drift, optionally reads Orca bot state/tags, writes a Markdown fact pack. Configure via CLI flags or env vars (`MAGPIE_USAGE_PATH`, `MAGPIE_CLI`, `ORCA_CLI`, `REVIEW_BOTS`, `--bot-dir`, etc.).
- `calibrate_canary.py`: periodic read-only health check on observation-window end, overall cache hit rate and model error rate, with rotated archive support; prints `STATUS=OK` + `NO_REPLY` when healthy, details when alerting.
- `cron_cleanup_chats.py`, `cron_canary_gate.py`, `cron_daily_stage1.py`: 0-Token cron gates with cron-safe env scrubbing, non-blocking `flock`, dry-run default, `--live` opt-in, stalled-loop alerting and dedupe.
- `win_boot_prune_session_db.sh`: Windows-boot offline prune wrapper (default live, `--dry-run` smoke) for the session DB; fail-closed gates, non-blocking `flock`, reuses `offline_prune_session_db.py`, keeps the latest 2 cold backups only after a verified `integrityCheckAfterVacuum == "ok"` execute. See [`wsl/README.md`](wsl/README.md) for the hidden Startup VBS template and deployment steps.
- `ci_watch.py`: generic CI/MR observer with built-in `github` and `cli` providers plus external plugin auto-loading (`~/.orca/local-providers/ci_watch_*.py`, override `ORCA_CI_WATCH_PROVIDERS_DIR`), replacing `--once` LLM polling; `add`/`remove`/`list`/`poll`.
- `cron_sync_setups.py`: Layer-4 zero-token auto-sync watchdog; default `--dry-run`, cron `--live`, flock, clean-`main` guard, drift check, light tests + audit + git identity gate, rollback and utility-bot handoff on anomalies, optional `--notify-on-push` (default off).
- `prep_review_pack.py`: read-only `BASE..HEAD` review evidence pack (`<=12 KB`) and pre-entry gate; `extract_handoff_card.py`: `<=40`-line handoff card from `.jsonl`; `repomap.py`: budgeted symbol map.
- Quick start:

```bash
python3 ops-scripts/collect_daily_facts.py --usage-path ~/.config/magpie/usage.jsonl --out /tmp/daily-facts.md
python3 ops-scripts/calibrate_canary.py --usage-path ~/.config/magpie/usage.jsonl
python3 ops-scripts/cron_cleanup_chats.py --dry-run --json
python3 -B -m unittest discover -s ops-scripts/tests -p 'test_*.py' -v
```

See [`ops-scripts/README.md`](ops-scripts/README.md) for the full script table, CI provider config and the A0 0-Token cron/CLI gate pattern with an example crontab.

---

## 4. Sync workflow and security gates

Local working copies may contain real usernames, internal paths, platform names, personal identifiers or bridge-specific integration code that must not be published. This repository uses a **four-layer local-to-public sync architecture** plus a two-layer audit.

### 4.0 Four-layer sync architecture

1. **Layer 1 — private-value externalization and provider plugin decoupling.**
   Machine-specific values live in `~/.orca/local-profile.json` (override with `ORCA_LOCAL_PROFILE`); generic scripts read it with safe defaults equivalent to production. `ci_watch.py` keeps a generic core (byte-identical local/public via `mirror`) with built-in `github`/`cli` providers and auto-loads external plugins from `~/.orca/local-providers/ci_watch_*.py` (override `ORCA_CI_WATCH_PROVIDERS_DIR`). Internal CI adapters stay in the private plugin directory and register through the plugin interface; public docs only describe the interface. Hand-maintained files that cannot be safely regenerated (currently only the Windows runtime `magpie/quota-hud/quota-hud.ps1`) use `diff-only` with an explicit `reason`; an optional `acceptedSourceSha256` records an acknowledged baseline so known differences do not alert forever while new local changes still surface.
2. **Layer 2 — controlled-directory manifest and `UNTRACKED` detection.**
   `scripts/sync-from-local.py` supports `mirror` (byte-exact copy), `transform` (deterministic literal/regex rules, global plus per-file override), `ignore` (explicit private/temp files) and legacy `diff-only`. `watched_dirs` declares local directories to scan; `default_ignore` plus per-dir/top-level `ignore` suppress caches, logs, local configs and private tests. Any regular file under a watched directory that is not registered in `files`/`mappings` or ignored is reported as `untracked`. `--check-drift --json` reports `changed` by mode, `diff_only_changed`, `untracked`, `missing` and `ok`; `--strict-untracked` returns exit `2` when untracked files exist.
3. **Layer 3 — shared-rules generic-template / local-instance layering.**
   The seven pure methodology docs under `shared-rules/` are mapped with `mirror` or deterministic `transform` so in-place edits to the local shared rules auto-sync. `production-reality-profile.md` is deliberately split: the public repo keeps a generic framework template, while the concrete local business instance stays in the private local directory and is registered as `ignore`. This prevents private business facts from leaking and prevents false drift reports.
4. **Layer 4 — zero-token auto-sync watchdog.**
   `ops-scripts/cron_sync_setups.py` (mirrored from the utility bot's scripts) runs from cron with `--live` (default `--dry-run`). It acquires a non-blocking `flock`, uses a safe `PATH`, scrubs parent `ORCA_*` session variables and verifies a clean worktree on `main` with `HEAD == origin/main`. It runs `sync-from-local.py --check-drift --json`:
   - no changes -> silent `rc=0`;
   - `untracked`, `diff_only_changed` or `missing` -> no auto-push; wake the utility bot with a manual-review handoff;
   - only known `mirror`/`transform` changes -> run sync; require a real git diff; run the light suites (`claude-hooks/tests`, `ops-scripts/tests`, `scripts/tests`, `relay/tests` + `py_compile`), `scripts/audit-public-safety.py`, and git identity check; any failure rolls back (`git checkout -- .` + `git clean -fd`, preserving gitignored local config) and wakes the utility bot; success commits `chore(sync): auto-sync sanitized local setups (...)` and pushes `origin main` (never force-push), then verifies local and remote SHA match. Post-push notification is opt-in via `--notify-on-push` (default off).

### 4.1 One-time setup

```bash
git config core.hooksPath .githooks
chmod +x .githooks/pre-commit scripts/audit-public-safety.py scripts/sync-from-local.py
```

Local-only files (all gitignored, plus private runtime locations):

| File / location | Purpose |
| --- | --- |
| `sync.config.local.json` | Real source-to-repo manifest (`files`, `watched_dirs`, `ignore`, replacements, diff-only reasons) for this machine |
| `.safety-rules.local.json` | Private literals/regexes + allowed git identities for this machine |
| `~/.orca/local-profile.json` | Machine-specific profile consumed by generic scripts (env `ORCA_LOCAL_PROFILE` override) |
| `~/.orca/local-providers/ci_watch_*.py` | Private `ci_watch.py` provider plugins (env `ORCA_CI_WATCH_PROVIDERS_DIR` override) |
| `magpie/quota-hud/quota-hud.config.json` | Local HUD provider config |
| `magpie/provider-plugin-template/magpie-custom-provider-template/config.json` | Local plugin config |

Copy the tracked examples to create local configs:

```bash
cp sync.config.example.json sync.config.local.json
cp safety-rules.example.json .safety-rules.local.json
```

### 4.2 Two-layer audit rules

`scripts/audit-public-safety.py` combines:

1. **Built-in generic rules** (safe to publish): private-key headers, secret/API-key/token/Bearer/webhook/secret assignments with placeholder allowances, common key formats, private IPv4 ranges (loopback/documentation ranges allowed), personal home paths (`/home/<name>/`, `/Users/<name>/`, `C:\Users\<name>\`, `/mnt/c/Users/<name>/`, with placeholder users allowed), IM chat IDs (`oc_`/`om_`/`cli_` + suffix), internal domain suffixes (`.internal`, `.corp`, `.intranet`, `.lan`, `.local`, `.localdomain`).
2. **Local private rules** loaded from `.safety-rules.local.json` (gitignored) or a path passed with `--rules`: literals, regexes and git identity rules.

Git identity checks:

- All commit identities in `git log --all` (author and committer) and the effective `git config user.name` / `user.email` are verified.
- If local rules define `git_identity_rules` (`allowed_names`, `allowed_emails`, blocked patterns), exactly allowed personal identities pass while company email domains/internal account formats remain blocked.
- Never hardcode personal emails in tracked scripts; keep identity allow/deny rules in the gitignored local file.

Run manually:

```bash
# Full tracked-repository audit (uses .safety-rules.local.json when present)
python3 scripts/audit-public-safety.py

# Scan the staged index (what pre-commit runs)
python3 scripts/audit-public-safety.py --staged

# Scan an arbitrary directory/file with explicit rules
python3 scripts/audit-public-safety.py --path /tmp/sample --rules /path/to/.safety-rules.local.json
```

Exit codes: `0` clean (prints scanned file count, commit count and rule count), non-zero when findings exist (`file:line: [rule] snippet` or `git-identity: ...`).

The pre-commit hook runs the staged audit automatically. Do not bypass it with `--no-verify` for content that has not been audited.

### 4.3 Sync from local sources

`sync.config.example.json` shows the version-2 manifest schema:

- `files[]` (preferred; legacy `mappings[]` is still accepted and defaults to `transform`): `source`, optional `target`, `kind` (`file`/`dir`/`auto`), `mode` (`mirror` / `transform` / `ignore` / `diff-only`; legacy `sync` maps to `transform`), optional `include` / `exclude`, optional per-file `replacements` (`true`/`false`/rule list) and `extraReplacements`, optional `reason` and `acceptedSourceSha256`.
  - `mirror`: byte-exact copy, no replacement rules.
  - `transform`: deterministic literal/regex replacements from global `replacements[]` plus per-file overrides.
  - `ignore`: explicitly registers a private/temp source so it is neither copied nor reported as untracked.
  - `diff-only` (alias `compare-only`): compares the transformed copy with the tracked target and reports drift, but never writes. Use it only for hand-maintained files (currently `quota-hud.ps1`), with a `reason`; `acceptedSourceSha256` can acknowledge a known baseline.
- `watched_dirs[]`: local directories scanned for `untracked` files (`path`, optional `name`, optional `ignore` globs). Top-level `ignore[]` accepts globs, paths or objects with `reason`; `default_ignore[]` adds default cache/log/local-config globs.
- Global `replacements[]`: `{ "mode": "literal" | "regex", "from"/"pattern": "...", "to": "...", "flags": "..." }`; replacement statistics are reported.
- `audit.rules`: path to local rules file (default `.safety-rules.local.json`).

Commands:

```bash
# Read-only drift + untracked check; --strict-untracked returns exit 2 if any untracked file exists.
python3 scripts/sync-from-local.py --config sync.config.local.json --check-drift --json
python3 scripts/sync-from-local.py --config sync.config.local.json --check-drift --strict-untracked

# Dry run: plan and audit on a temporary copy; does not touch the worktree or git index.
python3 scripts/sync-from-local.py --config sync.config.local.json --dry-run

# Real sync: write mirror/transform changes, skip diff-only, pre-audit temp copy,
# post-audit repository, roll back written files on audit failure, then print git summary.
python3 scripts/sync-from-local.py --config sync.config.local.json
```

Safety properties:

- Dry run never modifies the repository worktree; its temporary audit covers the repository plus only mappings that would actually be written (diff-only mappings are skipped).
- Real sync audits the planned result on a temporary copy before writing, then audits the repository and any new targets after writing; failures roll back written files and block commit/push.
- Real sync never creates commits and never pushes.
- `--check-drift` is read-only; `--strict-untracked` makes new unregistered files a distinct exit code (`2`) for automation.
- Always review `git diff` and the audit output before committing.
- `.safety-rules.local.json`, `sync.config.local.json`, runtime state, logs, databases, `.env` files, local plugin/HUD configs and Python caches are ignored by `.gitignore` and must never be force-added.

### 4.4 Publication gates

Before any push (only after explicit confirmation from the repository maintainer):

1. `python3 scripts/audit-public-safety.py` exits `0` with local rules and git identity checks enabled.
2. `git log --all -p` contains no sensitive terms, internal domains, company emails or real identifiers.
3. `git ls-files` contains none of the local-only configs.
4. `python3 scripts/sync-from-local.py --config sync.config.local.json --check-drift --strict-untracked` exits `0` (`changed=0`, `untracked=0`), and `--dry-run` exits `0` leaving `git status` unchanged.
5. No secrets or credentials were ever committed; if one was, rotate it and rewrite history before pushing.
6. Remote `origin` points to the intended public repository, and pushing is performed only when explicitly authorized.

---

## 5. Quick start checklist

1. Clone/copy this repository and read [`orca-multi-agent/README.md`](orca-multi-agent/README.md) and [`orca-multi-agent/shared-rules/INDEX.md`](orca-multi-agent/shared-rules/INDEX.md).
2. Set up local gateway practices from [`magpie/routing-and-cache/README.md`](magpie/routing-and-cache/README.md); optionally install [`magpie/quota-hud/`](magpie/quota-hud/README.md) on Windows and scaffold your provider plugin from [`magpie/provider-plugin-template/magpie-custom-provider-template/`](magpie/provider-plugin-template/magpie-custom-provider-template/README.md).
3. Configure local identity and hooks (`git config core.hooksPath .githooks`), copy `claude-hooks/*.py` into `~/.claude/hooks/`, and create gitignored local configs from `sync.config.example.json` and `safety-rules.example.json`. Merge only the keys you need from [`claude-hooks/settings.example.json`](claude-hooks/settings.example.json) (or the gateway variant in [`magpie/routing-and-cache/claude-settings.example.json`](magpie/routing-and-cache/claude-settings.example.json)) into your existing `~/.claude/settings.json` — never overwrite an existing settings file; first replace generic placeholders such as `provider-*/*`, `auto-model-a` and `YOUR_MAGPIE_TOKEN` with routes exposed by your own gateway.
4. Apply the runtime baseline with [`orca-multi-agent/apply-bot-baseline.sh`](orca-multi-agent/apply-bot-baseline.sh): run it with no arguments (default `--dry-run`) to preview disabling Look around on every local bot and to print enabled-automation warnings (missing model/effort, deprecated deepseek high/low effort, once-verification automations still set to results-to/runs-in chat); review the bot list and warnings, then rerun with `--live` to disable Look around. Automation warnings are read-only; the script never modifies user automations.
5. The remaining runtime templates are reference baselines, not out-of-the-box full overwrites: enable only what you need, replace placeholders/paths/hosts first, and merge rather than overwrite existing local configs — [`claude-hooks/guard_enforce.example.json`](claude-hooks/guard_enforce.example.json) (`~/.orca/state/guard_enforce.json` gate modes), [`ops-scripts/crontab.example`](ops-scripts/crontab.example) (0-Token jobs; do not install blindly — dry-run each script and adjust `/opt/orca`, schedules and TZ before enabling `--live`), [`ops-scripts/orca-daemons-ensure.example.sh`](ops-scripts/orca-daemons-ensure.example.sh) (generic daemon liveness supervisor; set your own relay paths/host/peer env), [`wsl/wslconfig.example`](wsl/wslconfig.example) (32 GB host WSL2 reference; merge into `%UserProfile%\.wslconfig`), and [`magpie/cache-guard.example.json`](magpie/cache-guard.example.json) (generic Cache Guard state structure).
6. Run the audit and dry-run sync before committing; commit locally; do not push until the maintainer confirms:
   `python3 scripts/audit-public-safety.py` and `python3 scripts/sync-from-local.py --config sync.config.local.json --dry-run`.
7. For remote sessions, set up [`relay/`](relay/README.md) with your own hub/tunnel environment and secrets.
8. Schedule the A0 0-Token jobs from [`ops-scripts/`](ops-scripts/README.md) for daily KPI facts, sub-chat cleanup, canary calibration, CI observation and the Layer-4 sync watchdog; run all unit tests before publishing, including the mock-CLI baseline tests: `python3 -B -m unittest discover -s orca-multi-agent/tests -p 'test_*.py' -v`.

---

## 6. Disclaimer and scope

- **Independent practices:** this is a sanitized collection of patterns, not an official release of any upstream project. Product names are used only for identification.
- **No warranty:** scripts and configurations are provided as-is; review and adapt them before production use.
- **No IM bridge plugin:** no specific instant-messaging bridge plugin, connector or vendor adapter is included here. Any such integration should live in your own private repository.
- **No credentials:** all tokens, keys, webhook URLs and account IDs in examples are placeholders. Never commit real values.
- **Local-only until confirmed:** builds, commits and audits are local operations; publication requires explicit maintainer approval.
