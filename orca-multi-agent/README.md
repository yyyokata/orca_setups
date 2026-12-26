# Orca Multi-Agent Practices

A reusable, vendor-neutral operating model for a small team of Orca bots (Planner, Lead, Coder, Utility) backed by a shared local model gateway (Magpie) and an optional Session Relay for remote collaboration.

## Directory guide

| Path | Purpose |
| --- | --- |
| [`README.md`](README.md) | Team structure, isolation rules, refresh thresholds, rollover and cross-bot communication |
| [`roles/planner.SOUL.md`](roles/planner.SOUL.md) | Role contract template for the Planner bot |
| [`roles/lead.SOUL.md`](roles/lead.SOUL.md) | Role contract template for the Lead bot |
| [`roles/coder.SOUL.md`](roles/coder.SOUL.md) | Role contract template for the Coder bot |
| [`roles/utility.SOUL.md`](roles/utility.SOUL.md) | Role contract template for the Utility bot |
| [`model-tier-table.md`](model-tier-table.md) | T0–T4 task × stage × model tier × effort routing matrix, gray-release buckets, Home refresh thresholds, rollover and cleanup rules |
| [`handoff-protocol.md`](handoff-protocol.md) | Standard `<= 40`-line Handoff Card format for long-session rollover, cross-bot handoffs, and worker stall relays |

The role files are abstracted templates. Replace bot identifiers, repository names, model routes and any local automation names with your own.

---

## 1. Team structure (four bots)

| Bot | Primary responsibility | Typical outputs |
| --- | --- | --- |
| **Planner** | Project planning, architecture and design, experiment definition, task decomposition and cross-bot coordination | Written specs with scope, constraints, file ownership, review level and verification plan |
| **Lead** | Multi-task orchestration for complex work, design–coding intersection, difficult debugging coordination, code review and adjudication | Dispatch plans, review verdicts, accepted deliveries |
| **Coder** | Bounded implementation work: feature code, batch fixes of adjudicated defects, static tooling/scripts, unit tests | Branches/commits, self-checks, delivery notes |
| **Utility** | Non-core tooling and environment troubleshooting, documentation lookup, daily metrics review, cleanup automation, health calibration | Fact packs, environment fixes, cleanup reports, KPI summaries |

Division principles:

- **Plan before implementation.** Pure architecture/design work, including read-only code investigation, stays with the Planner. Once a plan is approved, bounded coding can be dispatched directly to the Coder to avoid unnecessary hops.
- **Design–coding intersection stays with the Lead.** Complex implementation, ambiguous bugs, multi-file cross-module changes and review adjudication belong to the Lead.
- **The Coder writes code, not plans.** Delivery must be verified by a strong model or by the Lead according to the review level; the Coder does not self-approve.
- **The Utility bot does not own project code.** It serves the team with tools, environment diagnostics, recurring reports and scheduled hygiene.
- **One owner per task.** Every task item has a named coordinator (Planner for project-level items, Lead for complex execution items); other bots report evidence and do not silently take over.

## 2. Conversation isolation: Home chat vs `--chat new`

### Why isolate

A single long-lived chat that mixes unrelated projects loses prompt-cache locality, accumulates stale context, and serializes work that should run in parallel. Each independent project or special task gets its own sub-conversation.

### Rules

1. **Home chat is a lightweight front desk.** It is only for overview, triage, dispatch and handoff; it must not hold multiple heavy projects queued serially.
2. **Every independent project or special task runs in its own sub-conversation.** When dispatching from another bot or opening a new workstream for yourself, explicitly pass `--chat new`.
3. **Workers are cheap and isolated.** For parallel writing work, dispatch multiple workers against independent `new-child` worktrees with disjoint file ownership. Keep 3–4 concurrent writing workers per repository as a starting cap; batch larger work.
4. **Read-only review does not consume a coding worktree slot**, but cap total instantaneous concurrency to avoid upstream rate limits and quota saturation.
5. **Do not hijack or interrupt active workers.** Move work only through structured handoff, never by switching chats mid-run.
6. **Route replies explicitly.** Every dispatch records its return path (which bot, which chat/item, which worker/run) so results are not lost in a shared inbox. Orca orchestration commands typically include `send`, `reply`, and `ask`; use the reply/thread identifier from the incoming message rather than guessing.
7. **Tag the dispatch.** Include the real `[review:L1|L2|L3]` level and `[tier:...|bucket:...|m:...]` routing tag in task titles and item comments so samples can be audited later.

## 3. Home chat refresh thresholds (quantitative)

The Home chat of every bot is refreshed when **any** of the following becomes true:

| Trigger | Threshold |
| --- | --- |
| Context auto-compaction | Triggered at least once |
| Continuous runtime | 24–48 hours |
| Session file size | Exceeds 5 MB |

### Refresh procedure

1. Offload every unfinished item to its own sub-conversation with `--chat new`, including scope, authorization, fixed inputs, decisions and unknowns, attachments, worker/run ownership and reply route.
2. Leave a trace in the corresponding task item and confirm the receiving conversation has picked it up.
3. Confirm the Home chat has no active workers and no in-flight receipts.
4. Only the bot itself performs `orca bot new-chat` in its own Home chat (never for another bot), and only within existing authorization.

Refreshing does not widen code changes, external write operations or verification authorization.

## 4. Cross-bot communication

- **Structured handoffs:** include goal, scope, authorization boundary, existing branches/commits, verification expectations, review level and reply route. Avoid burying constraints in prose.
- **Evidence over opinion:** report verified facts, assumptions and unknowns separately. Stage 1 fact packs contain only objective, traceable raw facts (diff, issue context, call-chain references, applicable rules, static-check evidence) with coverage and unknowns — no verdicts or priority labels that could bias blind reviewers.
- **Reply routing:** use the message ID and thread returned by the dispatch; do not send a deep-link-free "done" without the commit/branch/delivery summary.
- **No unsolicited external writes:** comments, PR/MR edits, pushes, merges, labels and posts outside the workspace require explicit authorization. Internal bot-to-bot messages and local commits within the authorized task branch are allowed.
- **Private-first review findings:** present findings to the requester in a locatable table (file, location, evidence, proposed change) before any external comment; post externally only after explicit approval.
- **Owner-facing readability:** lead with the conclusion and options, keep blocker tables short, put process/compliance detail in an appendix, and use plain business language rather than internal jargon.

## 5. Long-running task milestone rollover

For multi-day `Waiting` tasks with no active worker, do not keep dragging an oversized sub-conversation. When a milestone completes, context is too long, or routing/rules are upgraded:

1. Condense the current baseline into a structured handoff card and write it back to the task item comment:
   - branch/commit or MR/PR links, completed milestones, blockers, next step;
   - original authorization, fixed inputs, decisions and unknowns, attachments;
   - worker/run ownership and reply route;
   - actual `[review:L1|L2|L3]` level and `[tier:...|bucket:...|m:...]` tag.
2. If the old conversation has a one-shot reminder or scheduled trigger, rebind or recreate it to the new conversation and verify wake-up location, trigger condition and deadline.
3. Preserve unfinished receipts, then close the old bloated sub-conversation.
4. On the next wake-up, continue with a fresh lightweight `--chat new` under the current rules and model routing, keeping the same task item while updating its linked conversation and reply route.

Do not move or interrupt active workers, do not automatically reopen closed reviews, and do not expand authorization.

## 6. Periodic cleanup and hygiene

- Maintain one shared cleanup automation per team rather than per-bot duplicates.
- Typical safe cleanup targets:
  - stale broadcast/status sub-conversations beyond a short retention window (e.g. keep only the latest entry);
  - closed one-off sync or retrospective threads idle beyond 2 hours;
  - temporary `tmp-*` test conversations with no active references.
- **Strictly protect** conversations linked to unfinished task items, Home sessions, working sessions, and any conversation referenced by an active worker/run.
- Long-running unfinished tasks are closed only through the milestone rollover procedure above, never treated as ordinary idle chats.
- Cleanup must not delete original inputs, uncommitted work, active branches or unique evidence.

## 7. Quick start

1. Read [`model-tier-table.md`](model-tier-table.md) and decide the task level (T0–T4) and review level (L1–L3) before dispatching.
2. Customize the role templates in [`roles/`](roles/) with your bot names and repository conventions.
3. Configure the local gateway (`magpie/`) and optionally the relay (`relay/`) for remote sessions.
4. Keep one coordinator per task, isolate projects with `--chat new`, and check the Home refresh thresholds regularly.
