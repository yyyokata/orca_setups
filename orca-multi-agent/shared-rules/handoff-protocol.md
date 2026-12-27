# Structured Handoff Protocol (Team Shared SSOT)

> Applies to the 3 bots and all workers. Never copy this file into `SOUL.md` / `MEMORY.md`; keep only a single-line pointer.

## 1. Three scenarios and trigger thresholds

| Scenario | Trigger | Action |
|---|---|---|
| **Long-session rollover** | Any one of the thresholds aligned with `context-noise-rules.md`: **1** automatic compaction; session file `>5 MB`; Home running `24–48h`; context `>100k` and idle `>30 min` | Run the extractor for a draft -> complete "do-not-regress / next step" -> confirm no active workers/in-flight receipts -> open `--chat new` or run `orca bot new-chat` in the bot's own Home (no per-instance Owner approval) |
| **Cross-bot handoff** | Planner <-> Lead/Utility transfers a workstream, review or governance item (the retired Coder relay is gone) | Put the standard handoff card (`<=40` lines) directly in the handoff body; never forward long chat history or full logs |
| **Worker stall relay** | Worker hits the stall gate / stall detector alarm / needs a model or worktree change | Extract the card from the previous worker `.jsonl` and put it in the replacement worker's `--spec`; state verified baseline and ruled-out paths |

## 2. Standard handoff card format (hard cap `<=40` lines)

```markdown
## Handoff Card (<rollover|cross-bot|worker-relay>)
- **Goal**: <one-line objective · linked Item / MR / Branch>
- **Session**: `<session_id>` · `cwd=<dir>` · compactions=`<N>`
- **Modified files / commits**:
  - `<path1>`, `<path2>` ... (more than 8: list core files + total count)
  - Commit/Branch: `<branch>` @ `<sha>` (or `uncommitted`)
- **Verification**:
  - Passed: `<cmd/case> -> <key metric>`
  - Failed/Blocked: `<cmd/case> -> <exact error summary>` (or `none`)
- **Key decisions / do-not-regress**:
  - <agreed constraints, ruled-out paths, explicit Owner requirements>
- **Exact next step**:
  1. <directly executable next action with target file or command>
- **Raw context pointer**: `<abs_path_to_session.jsonl>` (use `rg -n '<keyword>' <jsonl>` on demand; never read the full file)
```

## 3. Zero-token extractor

Before rollover or relay, run the local zero-token extractor to produce a `<=40`-line draft:

```bash
python3 ops-scripts/extract_handoff_card.py \
  --jsonl ~/.claude/projects/<project>/<session>.jsonl \
  [--scene rollover|cross-bot|worker-relay] \
  [--goal 'One-line task goal']
```

### Usage rules
1. Output is strictly `<=40` lines and can be pasted directly into `--chat new` or `orca orchestration send --body-file`.
2. Review and refine only **Key decisions / do-not-regress** and **Exact next step** before sending; do not reread full history.
3. Receivers needing verbatim errors, parameters or line numbers use `rg -n` on the raw `.jsonl`; never `Read` the whole transcript.
