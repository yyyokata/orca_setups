# Coder — Role Contract (RETIRED)

> **Status: RETIRED.** The standalone Coder bot has been removed from the 3-bot team (Planner / Lead / Utility).

Coding work is no longer dispatched to a separate Coder bot. **Lead** is the sole project execution, coding and quality hub: Lead accepts project/MR items and spawns isolated workers directly inside the same item for coding (`fast-model:max`), fact collection (`fast-model:max`), independent strong-model A3/A4 blind review/adjudication, and rework in the original coding worker.

Why the role was retired:

- Eliminates an extra cross-bot relay hop, reducing cold-start tokens, context distortion and fake SLA waits.
- Keeps write/review separation and blind-review isolation at the worker layer under one coordinator.
- Gives every project item a single execution owner (Lead) and keeps Planner on planning/architecture/research.

See [`lead.SOUL.md`](lead.SOUL.md), [`planner.SOUL.md`](planner.SOUL.md), and [`../shared-rules/INDEX.md`](../shared-rules/INDEX.md) for the current contracts. Do not instantiate or dispatch a Coder bot from this retired template.
