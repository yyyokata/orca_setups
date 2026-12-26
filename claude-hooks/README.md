# Claude Code Context-Noise Guard Hooks

Three lightweight, pure-Python-stdlib Claude Code hooks (`<30ms` latency, fail-open `{}` on any error) that prevent tool-output flooding, unsliced huge-file reads, and compaction amnesia spirals.

## Hooks

| File | Event & Matcher | Purpose |
| --- | --- | --- |
| `pre_bash_guard.py` | `PreToolUse` (`Bash`) | Rewrites explicit high-noise single commands (`pytest`, `ninja`, `ctest`, `cmake --build`, `cargo test/build`, `go test/build`, `npm/pnpm/yarn test/build`, unbounded `git diff`/`git log`) without pipes/redirects/chaining to spool full output into `/tmp/claude-out/<ts>-<rand>.log`, emit exit code + line count + tail 80 lines + log path, and preserve non-zero exit codes via `(exit "$_rc")`. |
| `pre_read_guard.py` | `PreToolUse` (`Read`) | Blocks unsliced `Read` calls (no `offset`/`limit`/`pages`) on text files `>30 KB` (whitelisting binary/image/PDF/ipynb files and core docs `SKILL.md`, `SOUL.md`, `MEMORY.md`, `AGENTS.md`, `CLAUDE.md`) and guides the model to `rg -n` + `Read(offset, limit)`. |
| `post_compact_pointer.py` | `SessionStart` (`compact`) | Counts `"subtype":"compact_boundary"` entries in `transcript_path` and injects `additionalContext` pointing to the raw `.jsonl` for targeted `rg -n` lookups. On the 2nd+ compaction, emits a strong Rollover warning recommending a structured Handoff Card + `--chat new`. |

## Installation

1. Copy the three scripts into `~/.claude/hooks/` and make them executable:

```bash
mkdir -p ~/.claude/hooks
cp claude-hooks/*.py ~/.claude/hooks/
chmod +x ~/.claude/hooks/*.py
```

2. Merge the `hooks` block (and `CLAUDE_CODE_AUTO_COMPACT_WINDOW: "230000"`) from `magpie/routing-and-cache/claude-settings.example.json` into `~/.claude/settings.json`.

## Quick verification

```bash
# 1. Verify Bash guard rewrites high-noise test commands and passes through ls
echo '{"tool_name":"Bash","tool_input":{"command":"pytest tests/"}}' | python3 ~/.claude/hooks/pre_bash_guard.py
echo '{"tool_name":"Bash","tool_input":{"command":"ls -la"}}' | python3 ~/.claude/hooks/pre_bash_guard.py

# 2. Verify Read guard allows sliced reads and denies unsliced >30KB text files
python3 -c 'open("/tmp/hook_big_test.txt","w").write("line\n"*8000)'
echo '{"tool_name":"Read","tool_input":{"file_path":"/tmp/hook_big_test.txt"}}' | python3 ~/.claude/hooks/pre_read_guard.py
echo '{"tool_name":"Read","tool_input":{"file_path":"/tmp/hook_big_test.txt","offset":1,"limit":50}}' | python3 ~/.claude/hooks/pre_read_guard.py
rm -f /tmp/hook_big_test.txt

# 3. Verify fail-open on malformed JSON
echo 'not-json' | python3 ~/.claude/hooks/pre_bash_guard.py
```
