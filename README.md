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
                         │  Planner ──► Lead ──► Coder                 │
                         │      │          │          │                │
                         │      └──────► Utility ◄────┘                │
                         │                                             │
                         │  Home chat (triage)  +  --chat new projects │
                         │  main chat / sub-chats / isolated worktrees │
                         └──────────────────────┬──────────────────────┘
                                                │ model requests
                                                ▼
                         ┌─────────────────────────────────────────────┐
                         │            Magpie local gateway             │
                         │             127.0.0.1:3425 (loopback)       │
                         │                                             │
                         │  Provider routing groups:                   │
                         │    routing=order, stays=auto                │
                         │    caps: primary=12 → overflow to backup    │
                         │                                             │
                         │  Custom provider plugin template            │
                         │  Cache Guard: session hit-rate monitor      │
                         │  Usage log: usage.jsonl                     │
                         └───────────┬───────────────────┬─────────────┘
                                     │                   │
                         ┌───────────▼─────────┐   ┌─────▼──────────────┐
                         │ Quota HUD (Windows) │   │ Ops scripts        │
                         │ tray/monitor        │   │ daily facts +      │
                         │ quota-hud.ps1       │   │ canary calibration │
                         └─────────────────────┘   └────────────────────┘

                         Optional remote collaboration path:

        Remote bot ──► Session Relay Hub (HTTP + SQLite, Bearer auth)
                              ▲                ▲
                              │ SSH tunnel     │ local/remote CLI bridge
                         Orca CLI ◄────────────┘
```

Layers:

- **Orca multi-agent:** four bot roles (Planner, Lead, Coder, Utility), conversation isolation, task-item tracking, review levels and routing tags.
- **Magpie routing/cache/monitor:** local loopback gateway, ordered routing groups with concurrency caps and overflow, provider plugin template, Cache Guard middleware pattern, prompt-cache debugging guide, usage/quota monitoring and Windows Quota HUD.
- **Session Relay:** stdlib Python 3.9+ hub with SQLite WAL, Bearer-token auth, bridge CLI, SSH tunnel supervisor and process leases for remote Orca sessions.

---

## 2. Cost and efficiency methodology

### 2.1 Model tiers

Use four tier labels rather than hardcoding one vendor's model IDs:

| Tier | Role | Typical work |
| --- | --- | --- |
| **Tier-Fast** | Cheap, fast, stable cache behavior | Mechanical triggers, incremental scanning, fact collection, evidence packing, cleanup |
| **Tier-Code** | Cost-effective coding specialist | Routine implementation, bug fixes, batch remediation, unit tests |
| **Tier-Reasoning** | Strong long-context and review model | Planning, architecture reading, L1/L2 review, daily-review Stage 2 |
| **Tier-Frontier** | Highest-quality adjudication model | Strict contracts, high-risk review, L3 three-way blind review, T4 final decisions |

See [`orca-multi-agent/model-tier-table.md`](orca-multi-agent/model-tier-table.md) for the full T0–T4 matrix, legal effort handling, gray-release buckets G1–G4 and upgrade/rollback thresholds.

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

### 2.4 Concurrency cap + primary/backup overflow

Protect high-value quota pools with routing groups:

```json
{
  "id": "auto-model-a",
  "members": ["provider-primary/model-a", "provider-secondary/model-a"],
  "routing": "order",
  "stays": "auto",
  "caps": { "provider-primary/model-a": 12 }
}
```

- `routing=order`: prefer the first member.
- `stickiness=auto`: keep a session on its current healthy member, preserving prompt cache.
- `caps`: cap concurrent in-flight requests on the high-value primary pool (e.g. 12); when the cap is reached or upstream returns 429/5xx, overflow immediately to the backup pool.
- Keep model IDs aligned across members so clients never switch models mid-session.

Details and Cache Guard state-machine guidance: [`magpie/routing-and-cache/README.md`](magpie/routing-and-cache/README.md).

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
│   └── sync-from-local.py             # Copy/sanitize local sources into this repo, then audit
├── claude-hooks/                      # Claude Code context-noise hooks (Bash spooler, Read >30KB guard, post-compact pointer)
├── magpie/
│   ├── quota-hud/                     # Windows quota HUD (PowerShell + VBS + icon + config example)
│   ├── provider-plugin-template/      # Generic Magpie custom provider plugin template
│   └── routing-and-cache/             # Routing/overflow, Cache Guard, prompt-cache guide, Claude settings template
├── orca-multi-agent/
│   ├── README.md                      # Team structure, isolation, refresh thresholds, rollover, comms
│   ├── roles/                         # Planner / Lead / Coder / Utility role contracts
│   ├── handoff-protocol.md            # Standard <=40-line Handoff Card protocol (rollover / cross-bot / worker relay)
│   └── model-tier-table.md            # T0–T4 matrix, gray releases, cleanup, rollover
├── relay/                             # Sanitized Session Relay hub/bridge/tunnel + tests + examples
└── ops-scripts/
    ├── collect_daily_facts.py         # Daily usage/cost Top 10/cache-rebuild attribution fact pack
    ├── calibrate_canary.py            # Periodic health/cache calibration (silent when healthy)
    ├── extract_handoff_card.py        # Zero-token <=40-line Handoff Card extractor from .jsonl
    ├── repomap.py                     # Zero-LLM pure-stdlib repository symbol map (--budget-tokens)
    └── README.md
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

- `README.md`: ordered routing + sticky sessions + concurrency cap overflow pattern; Cache Guard detection/state machine/operational rules.
- `prompt-cache-guide.md`: where to view usage, hit-rate formula, per-session analysis snippet, four-item troubleshooting checklist, common failure modes and fixes.
- `claude-settings.example.json`: sanitized Claude Code settings template with slot-to-model mapping, loopback base URL and placeholder auth token (`YOUR_MAGPIE_TOKEN`).

### 3.4 `orca-multi-agent/`

- `README.md`: four-bot division, Home vs `--chat new` isolation, quantitative Home refresh thresholds, cross-bot communication, milestone rollover, cleanup.
- `roles/*.SOUL.md`: reusable role contracts for Planner, Lead, Coder and Utility.
- `model-tier-table.md`: T0–T4 × stage × tier × effort matrix, L1–L3 review levels, gray-release buckets, observation/silence rules.
- Quick start: read the tier table, copy role files into your Orca bot configuration and replace placeholders.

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

- `collect_daily_facts.py`: parses Magpie `usage.jsonl`, aggregates calls/errors/tokens/cache/cost/TTFT/sessions/hourly breakdown, optionally reads Orca bot state/tags, writes a Markdown fact pack. Configure via CLI flags or env vars (`MAGPIE_USAGE_PATH`, `MAGPIE_CLI`, `ORCA_CLI`, `ORCA_BOTS`, etc.).
- `calibrate_canary.py`: periodic read-only health check on observation-window end, overall cache hit rate and model error rate; prints `STATUS=OK` + `NO_REPLY` when healthy, details when alerting.
- Quick start:

```bash
python3 ops-scripts/collect_daily_facts.py --usage-path ~/.config/magpie/usage.jsonl --out /tmp/daily-facts.md
python3 ops-scripts/calibrate_canary.py --usage-path ~/.config/magpie/usage.jsonl
```

---

## 4. Sync workflow and security gates

Local working copies may contain real usernames, internal paths, platform names, personal identifiers or bridge-specific integration code that must not be published. This repository uses a **sync-from-local + two-layer audit** workflow.

### 4.1 One-time setup

```bash
git config core.hooksPath .githooks
chmod +x .githooks/pre-commit scripts/audit-public-safety.py scripts/sync-from-local.py
```

Local-only files (all gitignored):

| File | Purpose |
| --- | --- |
| `sync.config.local.json` | Real source-to-repo mappings and sanitization replacements for this machine |
| `.safety-rules.local.json` | Private literals/regexes + allowed git identities for this machine |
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

`sync.config.example.json` shows the mapping schema:

- `mappings[]` with `source`, `target`, `kind` (`file` or `dir`), optional `mode` (`sync` default, or `diff-only`), optional `include` / `exclude` globs, optional per-mapping `replacements` and `extraReplacements`.
  - `mode: "sync"` redacts and writes matching files into the repository (use for directly mirrorable sources such as code or binary assets that only need redaction).
  - `mode: "diff-only"` (alias `compare-only`) redacts and reports differences for comparison only; it never writes to the worktree. Use it for hand-abstracted or template-parameterized files (for example `quota-hud.ps1` or `ops-scripts/*.py`) so a raw local mirror cannot overwrite repository-side generalizations.
- `replacements[]`: `{ "mode": "literal" | "regex", "find": "...", "replace": "...", "flags": "..." }` applied to copied text; replacement statistics are reported.
- `audit.rules`: path to local rules file (default `.safety-rules.local.json`).

Commands:

```bash
# Dry run: copy sync-mode mappings to a temporary directory, apply redactions,
# audit, and show diff previews (including diff-only mappings); does not touch
# the worktree or git index.
python3 scripts/sync-from-local.py --config sync.config.local.json --dry-run

# Real sync: write only mode="sync" mappings, skip diff-only mappings with a
# report, then force the public-safety audit. Non-zero audit blocks; then prints
# git status/diff stats.
python3 scripts/sync-from-local.py --config sync.config.local.json
```

Safety properties:

- Dry run never modifies the repository worktree; its temporary audit covers the repository plus only mappings that would actually be written (diff-only mappings are skipped).
- Real sync writes only `mode: "sync"` mappings; `mode: "diff-only"` mappings are reported and skipped so hand-maintained files cannot regress.
- Real sync audits the resulting files and refuses to leave unsafe content silently; it never creates commits and never pushes.
- Always review `git diff` and the audit output before committing.
- `.safety-rules.local.json`, `sync.config.local.json`, runtime state, logs, databases, `.env` files, local plugin/HUD configs and Python caches are ignored by `.gitignore` and must never be force-added.

### 4.4 Publication gates

Before any push (only after explicit confirmation from the repository maintainer):

1. `python3 scripts/audit-public-safety.py` exits `0` with local rules and git identity checks enabled.
2. `git log --all -p` contains no sensitive terms, internal domains, company emails or real identifiers.
3. `git ls-files` contains none of the local-only configs.
4. `python3 scripts/sync-from-local.py --config sync.config.local.json --dry-run` exits `0` and leaves `git status` unchanged.
5. No secrets or credentials were ever committed; if one was, rotate it and rewrite history before pushing.
6. Remote `origin` points to the intended public repository, and pushing is performed only when explicitly authorized.

---

## 5. Quick start checklist

1. Clone/copy this repository and read [`orca-multi-agent/README.md`](orca-multi-agent/README.md) and [`orca-multi-agent/model-tier-table.md`](orca-multi-agent/model-tier-table.md).
2. Set up local gateway practices from [`magpie/routing-and-cache/README.md`](magpie/routing-and-cache/README.md); optionally install [`magpie/quota-hud/`](magpie/quota-hud/README.md) on Windows and scaffold your provider plugin from [`magpie/provider-plugin-template/magpie-custom-provider-template/`](magpie/provider-plugin-template/magpie-custom-provider-template/README.md).
3. Configure local identity and hooks (`git config core.hooksPath .githooks`), create gitignored local configs from the examples.
4. Run the audit and dry-run sync before committing; commit locally; do not push until the maintainer confirms.
5. For remote sessions, set up [`relay/`](relay/README.md) with your own hub/tunnel environment and secrets.
6. Schedule `ops-scripts/` jobs for daily KPI facts and canary calibration.

---

## 6. Disclaimer and scope

- **Independent practices:** this is a sanitized collection of patterns, not an official release of any upstream project. Product names are used only for identification.
- **No warranty:** scripts and configurations are provided as-is; review and adapt them before production use.
- **No IM bridge plugin:** no specific instant-messaging bridge plugin, connector or vendor adapter is included here. Any such integration should live in your own private repository.
- **No credentials:** all tokens, keys, webhook URLs and account IDs in examples are placeholders. Never commit real values.
- **Local-only until confirmed:** builds, commits and audits are local operations; publication requires explicit maintainer approval.
