# Structured Handoff Protocol (Redirect)

The canonical, maintained SSOT is now [`shared-rules/handoff-protocol.md`](shared-rules/handoff-protocol.md). This file is kept as a redirect pointer for older links; do not duplicate the protocol here.

Quick orientation:

- **Applies to:** Planner / Lead / Utility and all workers (standalone Coder retired).
- **Triggers:** long-session rollover (any one of: 1 auto-compaction, session file `>5 MB`, Home runtime `24–48h`, context `>100k` idle `>30 min`), cross-bot handoff, worker stall relay.
- **Format:** standard Handoff Card capped at `<=40` lines; extract locally with `ops-scripts/extract_handoff_card.py`.
- **Usage:** review only "key decisions / do-not-regress" and "exact next step"; query raw transcript with `rg -n`, never read the whole `.jsonl`.

See [`shared-rules/handoff-protocol.md`](shared-rules/handoff-protocol.md) for the full card template and commands.
