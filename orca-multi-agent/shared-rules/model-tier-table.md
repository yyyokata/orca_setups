# Model Routing, Action Taxonomy and 3-Bot Boundaries (SSOT)

> Updated 2026-12-27: standalone Coder bot retired; team consolidated into 3 bots; shared team pool concurrency cap 4 with overflow to the personal pool.
> Applies to the 3 bots (**Planner / Lead / Utility**), scheduled automations and dispatched workers. Model IDs are generic placeholders; map them to real gateway models and verify legal effort values locally.

## 1. Dual-pool budget model

- **Primary / personal pool (`provider-primary`)**: monthly base allowance **`$1,500`** (resets on the 1st, unused base does not carry over) plus an optional monthly add-on pack of **`+$750`** (long-lived, carries across months) -> practical target about **`$2,250/month`** (~`$75/day`). Stay clear of higher-cost overage tiers.
- **Secondary / shared team pool (`provider-secondary`)**: hosts the `reasoning-model` and the main `frontier-model`. The gateway enforces a **hard concurrency cap of 4**; requests over the cap automatically overflow to the primary pool. Reserve strong-model capacity for high-leverage A3/A4 judgment; avoid low-value polling and idle retries.

## 2. Model and legal effort table (generic placeholders)

| Shorthand | Orca `--model` base ID (never append an `:effort` suffix) | Legal `--effort` | Positioning |
|---|---|---|---|
| `fast-model` | `<provider-primary>/fast-model[1m]` | **`max` only** (same price/latency as lower settings) | A1 fact collection and packing, A2 spec coding, A5 summaries, T0 mechanical triggers, small-fast slots |
| `reasoning-model` | `<provider-secondary>/reasoning-model[1m]` | **`low` / `medium` / `high` / `xhigh`** (**no `max`**) | Long-context architecture reading, design synthesis, deep retrospection, A3/A4 adversarial review |
| `frontier-model` | `<provider-secondary>/frontier-model[1m]` (cap 4 on secondary, overflow to primary) | **`high` / `max`** (use `max` explicitly for high-risk final adjudication) | Strict contract and concurrency-boundary gates, complex coordination, A3/A4 review and T4 final decisions |

**Configuration red lines**:
1. When passing `--effort`, `--model` must be the base `[1m]` ID; never embed `:max` / `:xhigh` / `:high`.
2. Fix routing per session; **never switch models mid-session** or prompt-cache locality resets to zero.
3. Verify available models and effort sets against your gateway before dispatch; update this table in place when the mapping changes.

## 3. Atomic actions (A0–A5) and model boundaries

Work is divided by **Action**, not by legacy role blocks. Write/review separation and model switching happen at the **worker layer**, not through cross-bot message relays.

| Action | Responsibility | Default executor | Hard boundary |
|---|---|---|---|
| **A0 · Deterministic interception** | `--precheck`, diff capture, static analysis, CI/MR status fetch, mechanical rule enumeration | **Script (0 Token)** | Use a script whenever possible; never wake an LLM |
| **A1 · Fact collection and slicing** | Read code/logs/remote records; produce objective fact packs, repo map, callers/callees index, verbatim rule slices | **`fast-model:max`** | Output objective facts and source pointers only; never paraphrase rules or issue subjective defect/simplification verdicts |
| **A2 · Spec coding and CI** | Feature implementation, adjudicated defect fixes, unit tests/scripts, no-rebase replay alignment, push branch and run native CI | **`fast-model:max`** | Follow the spec/adjudication strictly; never self-approve; rework continues in the original coding worker to preserve cache |
| **A3 · Deep reasoning and discovery** | Design/architecture, pre-work research, hard root-cause diagnosis, **same-subject independent review Find** | **Strong model (`reasoning-model` / `frontier-model`)** | Design, architecture simplification and semantic/performance judgment always use strong models |
| **A4 · Adversarial verification and adjudication** | Three-state source refutation (`CONFIRMED/PLAUSIBLE/REFUTED`), probability check against the online profile, Gap Sweep, hard-disagreement final decision | **Heterogeneous strong models (`frontier-model:high/max` / `reasoning-model:high/xhigh`)** | **`fast-model` never participates in review/adjudication/architecture simplification or single-person sign-off**; missing online-profile dimensions must not erase a confirmed code risk |
| **A5 · Summary and sync** | Merge conclusions, format reports/comments, write back to items/archives, routine patrol broadcasts | **`fast-model:max` / coordinator** | Organize and translate only; never rewrite A4 adjudication wording |

## 4. 3-bot boundaries and minimum hops (Coder retired)

Principle: **whoever accepts the task closes the loop internally with isolated workers; the main chain has at most 1 hop**, removing multi-layer relay cold-start tokens, context distortion and fake SLA waits.

| Bot | Single entry positioning | Internal loop | Explicitly does not |
|---|---|---|---|
| **Planner** | Planning, architecture, research, global control | Leads pure design/architecture and read-only research itself (spawns strong read-only workers); builds the online-reality profile with the Owner; decomposes specs with `[review:L1\|L2\|L3]` and hands off **in one hop to Lead**; tracks MR merge to main end-to-end | Does not modify business code; does not dump pure design/research onto Lead |
| **Lead** | **Sole project execution, coding and quality hub** | Accepts project/MR items from Planner, small explicit coding requests directly from Owner, reviews others' MRs and complex debugging; inside one item directly spawns isolated workers by Action (`fast-model:max` coding + independent `fast-model:max` collection + independent strong-model A3/A4 blind review and adjudication + rework in the original coding worker) until closure | Does not message the retired Coder; never self-writes and self-approves; no legacy Role A/B/C review split |
| **Utility** | Non-project daily work and meta-governance | Tool/environment troubleshooting, A0 static scripts and SSOT consistency governance, token/cache/rework metrics and daily light review, sanitized public-repo sync | Does not enter business design or code-review adjudication |

> **Write-seat and blind-review isolation**: write tasks use independent `new-child` worktrees, 3–4 concurrent write seats per repository; read-only review does not consume a write seat and never reuses the implementer's context.

## 5. Task levels (T0–T4) and gray-release matrix (G1–G4)

- **T0 (mechanical trigger/cleanup)**: `--precheck` first -> `fast-model:max` (strong models forbidden).
- **T1 (fact collection/light verification)**: collection uses `fast-model:max`; board/discussion Stage 2 light judgment enters **G1** (`reasoning-model:medium` vs `frontier-model:high`); L1 light review enters **G2** (`reasoning-model:high` vs `frontier-model:high`).
- **T2 (standard coding/routine retro/L2 review)**: coding fixed to `fast-model:max`; daily retro Stage 2 uses `reasoning-model:high`; L2 review follows `code-review-protocol.md` (G3 compares `frontier-model:max` vs `high` vs `reasoning-model:high`).
- **T3 (complex planning/diagnosis/L3 high-risk review)**: planning and multi-file diagnosis enter **G4** (`frontier-model:high/max` vs `reasoning-model:high/xhigh`); L3 review follows `code-review-protocol.md`.
- **T4 (P0 final adjudication/high-risk change)**: `frontier-model:max` or `reasoning-model:xhigh` (excluded from downgrade gray releases).
- **Gray-release tags**: `[review:L1|L2|L3]` and `[tier:T0..T4|bucket:G1..G4|m:fast-max|reasoning-med|reasoning-high|reasoning-xhigh|frontier-high|frontier-max]`. Evaluate only by actual rework and escape rates; any real P1 escape rolls back and upgrades immediately.

## 6. Related SSOT pointers (do not copy clauses here)

- Code review protocol: `code-review-protocol.md`
- Online-reality profile: `production-reality-profile.md`
- Engineering deadlock gates and external-write authorization: `ops-and-ci-gates.md`
- Noise reduction, rollover and Home refresh thresholds: `context-noise-rules.md`
- Document anti-bloat ceilings and three-layer SSOT boundaries: `doc-hygiene-and-ssot.md`
