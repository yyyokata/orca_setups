# Team Document Anti-Bloat and Single Source of Truth (SSOT) Rules

> Updated 2026-12-27: 3-bot team, versionless dumb pointers and Pull-on-read; mass "rule sync" broadcasts are retired.
> Applies to the 3 bots (**Planner / Lead / Utility**).

## 1. Three-layer fact-source boundaries (no mixing, no cross-layer copies)

1. **Project repository `AGENTS.md` (engineering layer)**
   - **Only** code repository rules, build/CI gates, Git branch and directory conventions — the engineering contract every coding worker must follow.
   - **Never** put bot-team scheduling, model-gateway routing, Orca session/retro/cleanup policy or personal operations into project `AGENTS.md` (pollutes coding-worker context and mixes operational policy into code repos).
2. **`~/.orca/bots/shared-rules/` (team shared-operations SSOT layer)**
   - Holds the single authoritative cross-bot rules; the complete directory is maintained only in `shared-rules/INDEX.md`.
   - **Versionless, summary-free one-line dumb-pointer red line**: each bot keeps only a versionless path pointer in its own `SOUL.md` / `MEMORY.md` (and scheduled-task prompts) pointing to `~/.orca/bots/shared-rules/INDEX.md`. **Never write `v1.x` version numbers, clause counts or summary copies**; this eliminates version drift and prefix-cache invalidation at the source.
   - **Pull-on-read replaces Push broadcasts**: editing `shared-rules/*.md` in place takes effect for the whole team immediately. **Never broadcast "rule sync" handoff messages** to other bots. The only allowed direct-notification exception is when the change **directly affects an in-flight task, introduces a CLI tool others must call, or requires editing another bot's private scheduled task/script**.
3. **Each bot's private `SOUL.md` / `MEMORY.md` / `memory/` (role-private layer)**
   - Only that bot's unique role responsibilities, private project context, contacts and private operational details.

## 2. Hard ceilings and in-place rewrite principle

| Dimension | Red-line threshold | Action when exceeded |
|---|---:|---|
| Always-on `SOUL.md` | **<=8 KB** | Index and move detail to `memory/`; keep only high-frequency hard red lines and pointers |
| Always-on `MEMORY.md` | **<=8 KB** | Prune old entries via the bot memory cleanup command; move topics into `memory/` |
| Topic files in `memory/` (excluding `archive/`, `journal/`) | **<=10 files** | Merge overlapping/single-patch files; never create a new `.md` per patch |
| Single topic file size | **<=8 KB** | Condense/dedupe or move stale history to `archive/` |
| Total topic size in `memory/` (excluding `archive/`, `journal/`) | **<=50 KB** | Trigger full dedupe cleanup (daily review flags it in red) |

- **In-place rewrite instead of append-only**: when updating a rule, locate the corresponding section and overwrite/merge in place; delete superseded clauses. Never append to the end and leave contradictions or bloat.

## 3. Physical isolation of log/stream files (`memory/archive/`)

- Per-day/per-stage logs and archives (for example `daily-facts-YYYY-MM-DD.md`, `rollover-milestone-archive-*.md`) go into `memory/archive/`; **never pile them in the `memory/` root** and pollute daily retrieval.
- Keep `daily-facts-*.md` for the latest **14 days**; the collection script cleans older files automatically.
