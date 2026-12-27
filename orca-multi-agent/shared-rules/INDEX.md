# Team Shared-Rules SSOT Index (single directory entry)

> Applies to the 3-bot team (**Planner / Lead / Utility**) and all dispatched workers.
> **Pull-on-read update model**: edit files in this directory in place and the whole team sees the change. Each bot keeps only a single versionless dumb pointer in `SOUL.md` / `MEMORY.md`. Do not copy version numbers or rule summaries into bot files, and do not broadcast "rule sync" messages when a rule changes.

| File | When to read on demand |
|---|---|
| `model-tier-table.md` | Dual-pool budgets, model placeholders and legal `effort` red lines, A0–A5 actions, 3-bot boundaries, T0–T4 and gray-release tags |
| `code-review-protocol.md` | 3 orthogonal Subjects × 4 Actions, L1–L3, P0–P3 and simplification discipline |
| `production-reality-profile.md` | Online-reality profile template: the only reference for A4 probability filtering; ask the Owner one concrete question when a dimension is missing |
| `ops-and-ci-gates.md` | Anti-deadlock hard gates, 0-Token CI observer (`ci_watch.py`), ban on LLM concurrency traffic cops, external-write authorization boundary |
| `context-noise-rules.md` | Conversation noise reduction, rollover thresholds, Home 1-compaction new-chat rule, immediate sub-chat close |
| `handoff-protocol.md` | Standard `<=40`-line handoff card for rollover / cross-bot / stall relay |
| `doc-hygiene-and-ssot.md` | Three-layer fact-source boundaries, `<=8KB` per-file ceiling, versionless dumb pointers and Pull-on-read |

## Companion tools

The four shared tool scripts live in the repository's `ops-scripts/` directory (single source, no duplicate copies):

- `ops-scripts/prep_review_pack.py` — A0 static evidence pack and pre-entry gate
- `ops-scripts/ci_watch.py` — pluggable 0-Token CI / merge-request observer
- `ops-scripts/extract_handoff_card.py` — zero-token handoff card extractor
- `ops-scripts/repomap.py` — compact repository map helper

In a local deployment these are commonly installed under `~/.orca/bots/shared-rules/`.
