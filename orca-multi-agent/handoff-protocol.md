# Structured Handoff Protocol (Multi-Agent SSOT)

> Shared across Planner, Lead, Coder, Utility bots and all dispatched workers. Keep only a single-line pointer in each bot's `SOUL.md` / `MEMORY.md` — never copy this file into every bot.

## 1. Scenarios and Triggers

| Scenario | Trigger | Action |
| --- | --- | --- |
| **Long-session rollover** | `post_compact_pointer` reports **2nd+ auto-compaction**; or transcript `> 5 MB`; or context `> 100k` idle `> 30 min` | Extract a `<=40`-line Handoff Card draft, verify key decisions and next step, open `--chat new` with the card, and retire the bloated chat. |
| **Cross-bot handoff** | Planner / Lead / Coder / Utility transfers a workstream, review, or fix request | Send the structured Handoff Card (`<=40` lines) in the handoff body instead of pasting long chat history or raw logs. |
| **Worker stall relay** | Stall detector triggers, or a long worker needs model/worktree handoff | Extract the Handoff Card from the previous worker's `.jsonl`, pass it in the replacement worker's `--spec`, and state verified baselines and ruled-out paths. |

## 2. Standard Handoff Card Format (Hard Cap `<= 40` Lines)

```markdown
## Handoff Card (<rollover|cross-bot|worker-relay>)
- **Goal**: <one-line objective · linked Item / PR / Branch>
- **Session**: `<session_id>` · `cwd=<dir>` · compactions=`<N>`
- **Modified files / commits**:
  - `<path1>`, `<path2>` ... (cap to recent 8 + total count)
  - Commit/Branch: `<branch>` @ `<sha>` (or `uncommitted`)
- **Verification**:
  - Passed: `<cmd/check> -> <key result>`
  - Failed/Blocked: `<cmd/check> -> <exact error summary>` (or `none`)
- **Key decisions / do-not-regress**:
  - <agreed constraints, ruled-out approaches, explicit owner rules>
- **Exact next step**:
  1. <concrete command or file edit with acceptance check>
- **Raw transcript pointer**: `<abs_path_to_session.jsonl>` (use `rg -n '<keyword>' <jsonl>` on demand; never read the full file)
```

## 3. Zero-Token Extractor

Generate a `<=40`-line draft locally with zero LLM tokens:

```bash
python3 ops-scripts/extract_handoff_card.py \
  --jsonl ~/.claude/projects/<project>/<session>.jsonl \
  [--scene rollover|cross-bot|worker-relay] \
  [--goal 'One-line task goal']
```

### Usage rules
1. Output is strictly capped at `<= 40` lines so it can be pasted directly into `--chat new` or an orchestration handoff.
2. Review and refine only **Key decisions / do-not-regress** and **Exact next step** before sending; do not reread full history.
3. Receivers needing verbatim errors, line numbers, or flags query the raw `.jsonl` via `rg -n`.
