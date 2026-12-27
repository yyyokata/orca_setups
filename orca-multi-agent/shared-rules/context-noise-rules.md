# Conversation Noise Governance and Low-Overhead Operations (SSOT)

> Applies to the 3 bots (**Planner / Lead / Utility**) and all workers and scheduled automations.
> Principle: **zero extra model overhead first**. Keep `SOUL.md` and `MEMORY.md` under `<=8 KB`; reference this file through a one-line pointer instead of expanding the always-on system prompt.

## 1. Five dynamic context-noise rules

1. **Large files and intermediate artifacts (dual artifact + slice-first)**
   - When a script or worker produces a large JSON/evidence pack/long report (`>15 KB`), also write a `<=2 KB` `.summary.md` (key-field table + anomalies + original line anchors).
   - Reading a large file (`>15 KB` artifact, report, patch, long log) must **never use an unsliced full-file `Read`**: use `jq` / `rg -n` first for structured files; for unstructured long text, a cheap model may extract **objective facts + verbatim `error/warning` lines + `file:line` anchors** (no subjective verdicts). Strong models read the index and then `Read(offset, limit)` only the relevant parts.
   - High-risk source and final review use two-step targeted reads: `diff --stat` / symbol lookup first, then `Read(offset, limit)`.

2. **High-watermark × cross-TTL proactive rollover and Home refresh (single threshold set, self-execute without approval)**
   - **Trigger if any one hits**: (a) **1** automatic compaction has occurred; (b) session file `>5 MB`; (c) Home has run continuously for `24–48h`; (d) context `>100k` and idle beyond cache TTL (`>30 min`).
   - **Action**: hand off unfinished work to an independent `--chat new` with a standard `<=40`-line handoff card (`extract_handoff_card.py`, see `handoff-protocol.md`); confirm no active workers or in-flight receipts; then each bot runs `orca bot new-chat` in **its own Home** directly (no per-instance Owner approval, never for another bot).

3. **Batch / parallel read-only probes (reduce serial micro-Bash steps)**
   - Combine independent probes (`orca` / generic CLI / `git` / `grep` / `sed`) into parallel tool calls in one turn or one read-only compound script. Avoid splitting facts that fit in 1–2 rounds across 6–10 serial `Bash` calls: every extra round re-pays full-history `cache_read` + TTFT.

4. **Pointer contract for cross-bot mail and worker closure**
   - Cross-bot handoff/question replies and worker closure reports must stay `<=20` lines: conclusions, key metrics, risks and file/artifact pointers only. Put full diffs, full logs and detailed tables on disk instead of pasting them into upstream history.
   - For simple patrol/query tasks with high reasoning share (`reas% >80%`) and very short output, lower `effort` per the tier table or switch to the fast model.

5. **Stall gate + checkpoint handoff (avoid idle loops, don't kill productive strong models, prevent rework)**
   - **Do not impose rigid cost kills on strong models.** Hard stops apply only to 3 clear idle patterns: (a) 3 consecutive hits of the same error signature / failing test; (b) `>=5` consecutive rounds of read-only/polling with no code change and no new evidence; (c) `>=2` automatic compactions with no progress.
   - Cost/round counts are soft checkpoints only (for example evaluate splitting or rollover when a strong-model session exceeds `$5` or 80 rounds; do not kill productive work).
   - **Anti-rework contract**: before a stall stop or rollover, write "verified facts, changed files/SHA, ruled-out hypotheses, exact current blocker, single next action" to a checkpoint file or item comment; the next session starts from that SHA and checkpoint.

## 2. Immediate sub-chat close (reduce `other chats 48h` dynamic noise)

- For **bot-initiated sub-chats in which the Owner never participated** (cross-bot collaboration, fact gathering, rule sync, scheduled patrol, single dispatch): once the task is done, results returned and written to disk/ledger, the initiator or receiver closes the sub-chat immediately instead of waiting for the 6h fallback cleanup.
- **Owner participation boundary**: in principle the Owner participates directly only in Planner and Utility sub-chats. When closing sub-chats, **never close** an in-flight chat where the Owner has spoken.
- The 6h automatic cleanup patrol uses the same rule to sweep missed completed sub-chats with no Owner participation.

## 3. Boundary confirmations (explicitly not low-ROI splits)

- **Fast-model coding stays at `max`**: single-call cost is very low; do not split `high` vs `max` internally and risk rework for a few cents.
- **Keep global test-tool skills**: general-purpose test/environment skills referenced by active workflows stay global; do not move them per project without a concrete need.
- **Focus cost reduction on strong models**: zero-overhead dual artifacts/slicing + R2+ incremental review feeding only `git diff <prev_sha>..<new_sha>`.
