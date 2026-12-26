# T0–T4 Task × Stage × Model Tier × Effort Routing Matrix

> A vendor-neutral template inspired by a four-bot Orca team's routing v1.0. Public model names below are illustrative examples only; verify the actual models and legal effort values available on your gateway before dispatch.
>
> Routing is fixed per session at dispatch time. **Never switch models mid-session** — it resets prompt-cache locality.

---

## 1. Model tiers and effort levels

Use tier names in specs and tags; map them to real gateway models locally (for example through Magpie providers).

| Tier | Public model examples (illustrative) | Legal effort values (verify per model) | Typical role |
| --- | --- | --- | --- |
| **Tier-Fast** | DeepSeek-V3-series, Gemini Flash-series, GPT-5-mini-series | Often `none` / `low` / `high` / `max` (some omit `medium`) | Mechanical execution, fact collection, evidence packing, incremental screening, hygiene |
| **Tier-Code** | Claude Sonnet 4.5, DeepSeek-V3-series coding routes, GPT-5-Codex-style routes | Often `none` / `low` / `high` / `max` (or model-specific subset) | Routine coding, batch fixes, unit tests, standard L2 review seat |
| **Tier-Reasoning** | Gemini Pro-series, GPT-5-series, Claude Sonnet 4.5 high-effort routes | Often `low` / `medium` / `high` / `xhigh` (some omit `max`) | Long-context architecture reading, multi-file synthesis, L1–L3 review, planning/deep diagnosis |
| **Tier-Frontier** | GPT-5-Pro-style frontier routes, Claude Opus 4.1, Gemini Pro high/xhigh routes | Model-specific; often up to `xhigh` / `max` / `ultra` | Strict contract/edge-case adjudication, complex multi-worker coordination, high-risk final decisions |

Rules:

1. **Always query actual availability** (`orca agent models` or your gateway's model list) before dispatch; model names and effort sets change.
2. **Do not double-specify effort.** When passing `--effort`, use the base model ID without a `:effort` suffix (for example `<provider>/<model>[1m] --effort high`, not `<provider>/<model>[1m]:xhigh[1m] --effort high`). A suffix locks effort and overrides the flag.
3. **Same-session stability.** Fix model and effort per session; new routing rules only apply to new dispatches or the next round of existing tasks.
4. **Cost discipline.** Cheap tiers handle information collection; strong tiers are reserved for judgment, review and adjudication. Do not downgrade routine coding if the expected rework cost exceeds the savings.
5. **No implicit fan-out on cache-sensitive workers.** Avoid skills/tools that spawn sub-agents inside cheap-tier or cache-sensitive runs; this can trip cache-protection pause.

---

## 2. Three-stage decomposition for composite tasks

Composite tasks that combine information gathering/summarizing with deep judgment/review/design must not run end-to-end on an expensive model. Split them:

| Stage | Trigger | Typical tier × effort | Output |
| --- | --- | --- | --- |
| **Stage 0 — `--precheck`** | Lightweight local snapshot/diff/state comparison | Zero tokens, no LLM | Exit non-zero (`skipped_precheck`) when there is no increment/state change/new discussion; otherwise wake Stage 1 |
| **Stage 1 — Fact collection** | Only when precheck finds an increment | Tier-Fast (`low` or `high`) | Structured **Fact Pack / Evidence Pack**: objective facts, code references, diffs, applicable norms and static-check evidence; no subjective defect verdicts or priority labels |
| **Stage 2 — Judgment/decision** | Only when an increment or evidence pack is ready | Tier-Reasoning or Tier-Frontier (`medium` / `high` / `xhigh` / `max`) | Review verdict, root-cause diagnosis, priority decision, plan or remediation |

Target outcomes:

- Keep Stage 1 single-run cost low (for example under a few cents) and first-token latency around or below one second on cheap routes.
- Give strong reviewers a compact evidence pack plus targeted source reads; aim to cut strong-model tool-call rounds substantially (60–80% is a common target, not a guaranteed outcome).
- Stage 1 collectors do not take an independent review seat, and evidence packs never replace semantic review or native CI.

---

## 3. T0–T4 task-level matrix

| Level | Typical task scenarios | Stage decomposition and default tier × effort | Notes and red lines |
| --- | --- | --- | --- |
| **T0 Mechanical / trigger** | Stale conversation cleanup, hourly broadcast outer trigger, pure status fetch/snapshot comparison, scheduled collection script driver | Single stage: Tier-Fast `low`; use Stage 0 `--precheck` to intercept zero-token no-ops whenever possible | No complex reasoning; do not use strong tiers |
| **T1 Information collection / incremental triage / light review** | ① Daily review Stage 1 (run stats scripts, emit short fact card, collect bot replies); ② Routine MR/PR review Stage 1 (diff, linked issue, prior comments, call chain, static checks, evidence pack); ③ Board reconciliation or discussion-list screening Stage 1 (`low` incremental scan; wake Stage 2 only on changes); ④ L1 single-point review / direct-dispatch L1 verification | Collection: Tier-Fast `low` or `high`; light judgment or L1 verification: Tier-Reasoning `medium`/`high` vs Tier-Frontier `medium` (G1/G2 gray buckets) | Small direct Coder tasks still require strong-model verification (see Path A/B below) |
| **T2 Routine coding / normal L2 review / daily review Stage 2** | ① Routine implementation, bug fix, unit-test completion (Coder); ② Routine L2 two-seat review / ready-MR patrol Stage 2 / R2+ incremental review; ③ Daily review Stage 2 (root-cause diagnosis, routing tuning, meta-review plan based on Stage 1 fact pack) | Routine coding: fixed Tier-Code `max` (do not downgrade; a strong-model rework review often costs more than the saved coding tokens); L2 Stage 2 and R2+ review: G3 gray bucket (`max` baseline vs `high` vs Tier-Reasoning `high`); daily review Stage 2: Tier-Reasoning `high` (may alternate with frontier `high`) | Coding must not skip strong-model acceptance; R2 only checks the new fix diff and related regressions |
| **T3 Complex planning / architecture diagnosis / L3 three-way blind review** | ① Cross-module spec decomposition, complex root-cause investigation, long-document/multi-file architecture design; ② Standard L3 three-way blind review (core paths, public contracts, high-risk changes) | Planning and diagnosis: G4 gray bucket (`max` vs Tier-Reasoning `xhigh` vs `high`); L3 three-way review: fixed heterogeneous `1 × Tier-Frontier + 1 × Tier-Reasoning + 1 × Tier-Code`, e.g. frontier `high/max` + reasoning `high/xhigh` + code `max` | Never collapse L3 three-way review into a single model; reviewers may share the Stage 1 objective fact pack but not subjective conclusions |
| **T4 P0 final adjudication / high-risk change** | Production incident accountability, security/permission/destructive data changes, L3 hard P0/P1 disagreement adjudication, core framework/platform design | Tier-Frontier `max` or Tier-Reasoning `xhigh` (each model's highest safe setting); cross-check with a second strong model if needed | Excluded from cost-reduction gray releases; quality first |

---

## 4. Review levels and direct-dispatch verification

The Planner marks the review level explicitly in the spec: `[review:L1|L2|L3]`.

| Level | Scope | Required process |
| --- | --- | --- |
| **L1** | Low-risk single point: docs/config/isolated fix/unit-test addition; no public interface or core-path change | Stage 1 Tier-Fast evidence pack + one strong-model review (G2 gray bucket: Tier-Reasoning `high` vs Tier-Frontier `medium`). A Tier-Fast/Code model must not approve alone |
| **L2** | Routine feature/bugfix: bounded module logic, normal ready MR/PR, R2+ incremental review | Stage 1 Tier-Fast `high` evidence pack + strong-model primary review (G3: baseline `max` vs `high` vs Tier-Reasoning `high`); when useful, add one independent reviewer seat from a different model family. State-machine/locking/data-isolation risk does not downgrade to L1 because of line count |
| **L3** | Core high risk: public contracts, multi-module changes, concurrency/lifecycle/performance critical paths, complex architecture | Fixed heterogeneous three-way blind review: one reasoning/long-context seat (production defaults, main-path semantics, regression), one frontier/contract seat (state machines, isolation, locks, error recovery), one code-fast seat (public contracts, test validity, norms, reuse). Each writes an independent conclusion |

### Direct dispatch to the Coder

- **Path A (L1 in-place verification):** after coding and self-check, the Coder requests a strong-model read-only review of the diff and results (G2: Tier-Reasoning `high` or Tier-Frontier `medium`); deliver after it passes.
- **Path B (L2 handoff to Lead):** if the change touches multiple files, has boundary risk or exceeds the expected scope, the Coder hands off in one hop to the Lead for L2 strong-model review and closure.

### Convergence and review-round guardrails

- First round covers all changed files for small/medium changes (reference: ≤15 files or ≤1,000 net lines). Large changes may split peripheral/test domains, but the core 2–3 state-machine/ledger/lock/scheduling files must be overlapped by at least two heterogeneous reviewers.
- Round 2 onward reviews only the new fix diff, adjudicated items and related regressions. Do not reopen full-file three-way blind review or hunt for new low-probability P2 findings.
- Normally ≤2 rounds, hard cap 3. High-probability P0/P1 cleared and native CI green means convergence. If round 2 still yields high-probability P0/P1 rework, stop mechanical continuation and run a root-cause retrospective.
- Filter findings by real-service occurrence probability before reporting, publishing or triggering fixes. Drop low-probability theoretical edge cases and unsupported extreme concurrency/exception combinations; do not list them as remarks.
- Consensus items are adjudicated directly against code; only 1–2 genuine P0/P1 disagreements get a targeted short counter-argument round.
- Coding specs must state the anti-scope-creep and convergence guardrails: follow real-service occurrence probability; do not expand architecture/tests for low-probability edges; deliver immediately when core acceptance is green.
- Emergency stabilization ships the minimum viable fix first; enhanced observability or follow-ups go into a separate task instead of being attached mid-flight.

---

## 5. Two-dimensional gray-release matrix (G1–G4)

Gray releases compare both **same-model effort lowering** and **cross-model substitution**. All participating tasks, specs, item comments and worker dispatches carry a searchable tag:

```text
[review:L2] [tier:T2|bucket:G3|m:tier-reasoning-high]
```

Use model-tier shorthand plus effort (`tier-fast-low`, `tier-fast-high`, `tier-code-max`, `tier-reasoning-med`, `tier-reasoning-high`, `tier-reasoning-xhigh`, `tier-frontier-med`, `tier-frontier-high`, `tier-frontier-max`).

| Bucket | Tasks | Comparison (fixed per session) | Metrics | Promotion/consolidation gate | Immediate rollback/upgrade red line |
| --- | --- | --- | --- | --- | --- |
| **G1** | Board reconciliation Stage 2, discussion screening Stage 2, daily review Stage 2 | Tier-Reasoning `medium`/`high` vs Tier-Frontier `medium`/`high` | Cost per session, TTFT, missed/wrong judgments, requester adoption | ≥6 consecutive runs with zero misses and either ≥25% lower cost or ≥35% lower TTFT | Any missed important blocker/false priority judgment, or ≥1 requester rejection |
| **G2** | L1 lightweight review, direct-dispatch L1 verification | Tier-Reasoning `high` vs Tier-Frontier `medium` | Miss rate, TTFT, cost per session, false-positive noise | ≥10 samples with zero escaped defects; faster TTFT wins | Any real P1/P2 bug or false-green test escapes (≥1) |
| **G3 (core)** | Routine L2 review Stage 2, ready-MR patrol Stage 2, R2+ incremental review | Tier-Frontier `max` (baseline) vs `high` vs Tier-Reasoning `high` | Real P1/P2 detection rate, false-positive rate, TTFT, cost/session, R2 rework rate, rejection rate | ≥8–10 samples per arm; a lower-cost arm with detection parity and ≥25% lower cost or ≥35% lower TTFT becomes the L2 default | Missed real P1 (≥1), or false-positive/rework rate >15 pp above baseline, or 4xx/5xx failure rate >3% |
| **G4** | Spec decomposition, cross-module architecture reading, complex multi-file diagnosis | Tier-Frontier `max` vs Tier-Reasoning `xhigh` vs `high` | First-pass plan acceptance, contract omissions, TTFT, cost/session | ≥6 comparisons; establish a clear boundary such as long-context architecture prefers Tier-Reasoning `high/xhigh`, strict contracts prefer Tier-Frontier `max` | Any plan omission of a key constraint causing downstream coding rework (≥1) |

Gray-release hygiene:

- Do not invent samples from rule-sync or purely mechanical runs that are not real comparisons.
- Do not run extra reviews purely to fill samples, and do not replace or interrupt running sessions.
- L3 three-way independence and T4 no-downgrade rules are never relaxed for gray releases.
- Before a bucket reaches its sample/quality gate, do not change defaults based on impressions; report and return to baseline and baseline model routing for subsequent new sessions if a circuit-breaker trips.

---

## 6. Home refresh, rollover, observation and periodic cleanup

### Home chat refresh thresholds

Any one of the following triggers a Home refresh for every bot:

1. Context auto-compaction has occurred at least once.
2. Continuous runtime reaches 24–48 hours.
3. Session file exceeds 5 MB.

Procedure: offload unfinished items to independent sub-conversations (`--chat new`), leave a trace in the task item, confirm no active workers or in-flight receipts, then run `orca bot new-chat` only in the bot's own Home chat. Home refresh does not expand authorization.

### Milestone rollover for long-running tasks

For multi-day `Waiting` tasks with no active worker, when a milestone closes, context grows too long, or routing/rules upgrade:

1. Write a structured handoff card to the task item comment with branch/commit/MR, completed milestones, blockers, next step, original authorization, fixed inputs, decisions/unknowns, attachments, worker/run ownership, reply route, `[review:L1|L2|L3]` and `[tier:...|bucket:...|m:...]`.
2. If the old conversation has a one-shot fallback reminder, rebind or recreate it to the new conversation and verify wake-up location, trigger condition and deadline.
3. Preserve unfinished receipts, then close the old bloated sub-conversation.
4. Resume with a fresh lightweight `--chat new` under current rules and model routing, reusing the same task item and updating its linked conversation and reply route.

Do not move/interrupt active workers, reopen closed reviews, or expand authorization during rollover.

### Observation window and silence policy

- Run a time-boxed observation window (for example 72 hours) with read-only calibration every 4 hours during active hours.
- Stay silent (`NO_REPLY`) when there is no anomaly and no bucket has reached its promotion sample gate.
- Report only on circuit-breaker red lines, promotion-ready buckets, observation-window completion or fixed daily KPI summary time.
- Include a periodic cleanup routine maintained by one utility automation (for example every 6 hours) rather than per-bot duplicates:
  - keep only the latest broadcast/status sub-conversation;
  - close closed one-off sync/retrospective and `tmp-*` conversations idle >2 hours;
  - protect conversations linked to unfinished task items, Home/working sessions and active workers/runs;
  - never treat long-running unfinished tasks as ordinary idle conversations.

### Periodic reset and baseline hygiene

- At observation milestones, re-verify available models, legal effort sets, provider caps and gateway cache behavior; record measured evidence rather than historical assumptions.
- Return to baseline routing for new sessions when a gray arm trips a red line or when measured evidence conflicts with prior assumptions.
- Keep routing tables in one authoritative document per team; update it in place rather than copying divergent tier tables across role files.
