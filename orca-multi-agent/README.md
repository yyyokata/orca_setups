# Orca Multi-Agent Practices

A reusable, vendor-neutral operating model for a 3-bot Orca team (**Planner, Lead, Utility**) backed by a shared local model gateway (Magpie) and an optional Session Relay for remote collaboration. The standalone Coder bot is retired; Lead owns all project execution and dispatches isolated workers uniformly by Action.

## Directory guide

| Path | Purpose |
| --- | --- |
| [`README.md`](README.md) | Team structure, isolation rules, refresh thresholds, rollover and cross-bot communication |
| [`shared-rules/INDEX.md`](shared-rules/INDEX.md) | **Single entry point** for the 8 shared-rules SSOT documents (Pull-on-read) |
| [`shared-rules/model-tier-table.md`](shared-rules/model-tier-table.md) | Model role descriptions, pool routing, generic model placeholders, A0–A5 actions, 3-bot boundaries, T0–T4 and gray-release tags |
| [`shared-rules/code-review-protocol.md`](shared-rules/code-review-protocol.md) | 3 orthogonal Subjects × 4 Actions, L1–L3, P0–P3 and simplification discipline |
| [`shared-rules/production-reality-profile.md`](shared-rules/production-reality-profile.md) | Generic online-reality profile template for A4 probability filtering |
| [`shared-rules/ops-and-ci-gates.md`](shared-rules/ops-and-ci-gates.md) | Anti-deadlock gates, 0-Token CI observer, no LLM concurrency traffic cop, external-write boundaries |
| [`shared-rules/context-noise-rules.md`](shared-rules/context-noise-rules.md) | Noise reduction, rollover thresholds, Home 1-compaction new-chat, sub-chat cleanup |
| [`shared-rules/handoff-protocol.md`](shared-rules/handoff-protocol.md) | Standard `<=40`-line Handoff Card protocol |
| [`shared-rules/doc-hygiene-and-ssot.md`](shared-rules/doc-hygiene-and-ssot.md) | Three-layer fact-source boundaries, `<=8KB` ceilings, versionless dumb pointers |
| [`roles/planner.SOUL.md`](roles/planner.SOUL.md) | Role contract template for Planner |
| [`roles/lead.SOUL.md`](roles/lead.SOUL.md) | Role contract template for Lead (sole execution hub) |
| [`roles/utility.SOUL.md`](roles/utility.SOUL.md) | Role contract template for Utility |

The role files are abstracted templates. Replace bot identifiers, repository names, model routes and local automation names with your own. The canonical shared rules live only under `shared-rules/`; do not duplicate them in bot files.

---

## 1. Team structure (three bots)

| Bot | Primary responsibility | Typical outputs |
| --- | --- | --- |
| **Planner** | Project planning, architecture and design, research, online-reality profile, task decomposition and global control | Written specs with scope, constraints, file ownership, review level and verification plan; one-hop handoff to Lead |
| **Lead** | **Sole project execution, coding and quality hub**: accepts project/MR items, small explicit Owner coding requests, reviews others' MRs and handles complex debugging; dispatches isolated workers uniformly by Action | Worker dispatches, branches/commits, review verdicts, adjudication summaries, accepted deliveries |
| **Utility** | Non-project daily work and meta-governance: tools/environment troubleshooting, A0 scripts and SSOT consistency, token/cache/rework metrics, daily light review, canary calibration, sanitized public-repo sync | Fact packs, environment fixes, cleanup reports, KPI summaries, canary alerts |

### Why the Coder bot was retired

- **One execution hub, one hop.** An independent Coder layer added an extra cross-bot relay for every coding task, increasing cold-start tokens, context distortion and fake SLA waits. Lead now accepts execution items and spawns isolated workers directly inside the same item.
- **Uniform worker dispatch.** Coding (`fast-model:max`), fact collection (`fast-model:max`), blind strong-model review (A3/A4) and rework (original coding worker) are all isolated workers under Lead. This keeps write/review separation and blind-review isolation at the worker layer without a separate bot.
- **Clear ownership.** Planner owns pure design/architecture/research and hands one hop to Lead; Lead owns end-to-end execution and quality; Utility owns meta-governance. Legacy Role A/B/C review splits and Coder relays are retired.

Division principles:

- **Plan before implementation.** Pure architecture/design work, including read-only code investigation, stays with Planner. After the plan is approved, Lead dispatches bounded coding workers; Planner hands the spec to Lead in one hop.
- **Design–coding intersection stays with Lead.** Complex implementation, ambiguous bugs, multi-file changes, review adjudication and worker orchestration belong to Lead.
- **Writers never self-approve.** Coding workers deliver and are verified by an independent strong-model reviewer or Lead according to the review level. Never reuse the implementer's context as blind reviewer.
- **Utility does not own project code or adjudication.** It serves the team with tools, environment diagnostics, recurring reports, A0 automation and scheduled hygiene.
- **One owner per task.** Every task item has a named coordinator (Planner for project-level items, Lead for execution items); other bots report evidence and do not silently take over.

## 2. Conversation isolation: Home chat vs `--chat new`

### Why isolate

A single long-lived chat that mixes unrelated projects loses prompt-cache locality, accumulates stale context, and serializes work that should run in parallel. Each independent project or special task gets its own sub-conversation.

### Rules

1. **Home chat is a lightweight front desk.** It is only for overview, triage, dispatch and handoff; it must not hold multiple heavy projects queued serially.
2. **Every independent project or special task runs in its own sub-conversation.** When dispatching from another bot or opening a new workstream for yourself, explicitly pass `--chat new`.
3. **Workers are cheap and isolated.** For parallel writing work, dispatch multiple workers against independent `new-child` worktrees with disjoint file ownership. Keep 3–4 concurrent writing workers per repository as a starting cap; batch larger work.
4. **Read-only review does not consume a coding worktree slot**, and never reuses the implementer's context. Reviewers read a fixed-HEAD snapshot or immutable checkout.
5. **Do not hijack or interrupt active workers.** Move work only through structured handoff, never by switching chats mid-run.
6. **Route replies explicitly.** Every dispatch records its return path (which bot, which chat/item, which worker/run) so results are not lost in a shared inbox. Orca orchestration commands typically include `send`, `reply`, and `ask`; use the reply/thread identifier from the incoming message rather than guessing.
7. **Tag the dispatch.** Include the real `[review:L1|L2|L3]` level and `[tier:...|bucket:...|m:...]` routing tag in task titles and item comments so samples can be audited later.

## 3. Home chat refresh thresholds (quantitative)

Refresh a bot's Home chat when **any** of the following becomes true:

| Trigger | Threshold |
| --- | --- |
| Context auto-compaction | Triggered at least once |
| Continuous runtime | 24–48 hours |
| Session file size | Exceeds 5 MB |
| Context size and idleness | Context `>100k` and idle `>30 min` (past cache TTL) |

### Refresh procedure

1. Offload every unfinished item to its own sub-conversation with `--chat new`, including scope, authorization, fixed inputs, decisions and unknowns, attachments, worker/run ownership and reply route.
2. Leave a trace in the corresponding task item and confirm the receiving conversation has picked it up.
3. Confirm the Home chat has no active workers and no in-flight receipts.
4. Only the bot itself performs `orca bot new-chat` in its own Home chat (never for another bot), and only within existing authorization.

Refreshing does not widen code changes, external write operations or verification authorization.

## 4. Cross-bot communication

- **Structured handoffs:** include goal, scope, authorization boundary, existing branches/commits, verification expectations, review level and reply route. Use the `<=40`-line Handoff Card from `shared-rules/handoff-protocol.md`; avoid burying constraints in prose.
- **Evidence over opinion:** report verified facts, assumptions and unknowns separately. Stage 1 fact packs contain only objective, traceable raw facts (diff, issue context, call-chain references, applicable rules, static-check evidence) with coverage and unknowns — no verdicts or priority labels that could bias blind reviewers.
- **Reply routing:** use the message ID and thread returned by the dispatch; do not send a deep-link-free "done" without the commit/branch/delivery summary.
- **No unsolicited external writes:** comments, PR/MR edits, pushes, merges, labels and posts outside the workspace require explicit authorization. Internal bot-to-bot messages and local commits within the authorized task branch are allowed.
- **Private-first review findings:** present findings to the requester in a locatable table (file, location, evidence, proposed change) before any external comment; post externally only after explicit approval.
- **Owner-facing readability:** lead with the conclusion and options, keep blocker tables short, put process/compliance detail in an appendix, and use plain business language rather than internal jargon.

## 5. A0-first 0-Token automation and concurrency governance

- **Intercept deterministically first (A0).** Use `--precheck`, local snapshots, static cards and cron/CLI gates before waking an LLM. Healthy runs stay silent (`NO_REPLY`); wake a bot only on a red line.
- **Use the 0-Token CI observer instead of LLM polling.** Register `ops-scripts/ci_watch.py` after an authorized push; it supports pluggable `github` and generic `cli` providers and exits silently while CI is running. See `shared-rules/ops-and-ci-gates.md`.
- **Concurrency belongs to the infrastructure layer.** Do not use an LLM as a concurrency traffic cop or make sub-conversations exchange slot-grant messages. Configure gateway `caps` with overflow and worker-count caps (see `magpie/routing-and-cache/README.md`).
- **Keep shared rules pull-based.** Edit `shared-rules/*.md` in place; bots keep only a versionless pointer to `shared-rules/INDEX.md`; never broadcast rule-sync messages.

## 6. Long-running task milestone rollover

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

## 7. Periodic cleanup and hygiene

- Maintain one shared cleanup automation per team rather than per-bot duplicates.
- Typical safe cleanup targets:
  - stale broadcast/status sub-conversations beyond a short retention window (e.g. keep only the latest entry);
  - closed one-off sync or retrospective threads idle beyond 2 hours;
  - temporary `tmp-*` test conversations with no active references.
- **Strictly protect** conversations linked to unfinished task items, Home sessions, working sessions, and any conversation referenced by an active worker/run.
- Long-running unfinished tasks are closed only through the milestone rollover procedure above, never treated as ordinary idle chats.
- Cleanup must not delete original inputs, uncommitted work, active branches or unique evidence.

## 8. Quick start

1. Read [`shared-rules/INDEX.md`](shared-rules/INDEX.md) and [`shared-rules/model-tier-table.md`](shared-rules/model-tier-table.md); decide the task level (T0–T4) and review level (L1–L3) before dispatching.
2. Customize the role templates in [`roles/`](roles/) with your bot names and repository conventions.
3. Configure the local gateway from [`../magpie/routing-and-cache/README.md`](../magpie/routing-and-cache/README.md) and optionally the relay from [`../relay/README.md`](../relay/README.md) for remote sessions. Start from the example configs, replace generic placeholders (`provider-*/*`, `auto-model-a`, `YOUR_MAGPIE_TOKEN`, `<ssh-user>@<relay-ssh-host>`) with your own values, and merge into existing files rather than overwriting them.
4. Apply the bot Look-around baseline with [`apply-bot-baseline.sh`](apply-bot-baseline.sh): run `./orca-multi-agent/apply-bot-baseline.sh` first (default `--dry-run`) to preview disabling Look around across all local bots and to list enabled-automation warnings (missing model/effort, deprecated deepseek high/low effort, once-verification automations still set to results-to/runs-in chat); review the output, then rerun with `--live` to apply Look-around disablement. Automation checks are read-only and never modify user tasks.
5. Enable the runtime baseline templates on demand — they are not drop-in full overwrites, so replace placeholders/paths/hosts and merge with your existing configs: [`claude-hooks/settings.example.json`](../claude-hooks/settings.example.json) (merge the `env`/`hooks` keys you need into `~/.claude/settings.json`; replace `provider-*/*`, `auto-model-a`, `YOUR_MAGPIE_TOKEN`), [`claude-hooks/guard_enforce.example.json`](../claude-hooks/guard_enforce.example.json), [`ops-scripts/crontab.example`](../ops-scripts/crontab.example) (do not install blindly; dry-run each script first and adjust `/opt/orca`, schedules and TZ), [`ops-scripts/orca-daemons-ensure.example.sh`](../ops-scripts/orca-daemons-ensure.example.sh), [`wsl/wslconfig.example`](../wsl/wslconfig.example), and [`magpie/cache-guard.example.json`](../magpie/cache-guard.example.json).
6. Keep one coordinator per task, isolate projects with `--chat new`, and check the Home refresh thresholds regularly.
7. Install the context-noise hooks (`claude-hooks/`) and schedule `ops-scripts/` gates for zero-token daily facts, canary health and CI observation; run the mock baseline tests with `python3 -B -m unittest discover -s orca-multi-agent/tests -p 'test_*.py' -v`.
