# Claude Code Context-Noise Guard Hooks

Four lightweight, pure-Python-stdlib Claude Code hooks (`<30ms` latency, fail-open `{}` on any error) that prevent tool-output flooding, unsliced huge-file reads, duplicate large reads, direct bot code edits, and compaction amnesia spirals, plus an A1/A2 worker-routing gate in the Bash guard.

## Hooks

| File | Event & Matcher | Purpose |
| --- | --- | --- |
| `pre_bash_guard.py` | `PreToolUse` (`Bash`) | Rewrites explicit high-noise single commands without pipes/redirects/chaining to spool full output into `/tmp/claude-out/<ts>-<rand>.log`, emit exit code + line count + tail 80 lines + log path, and preserve non-zero exit codes via `(exit "$_rc")`. Covers `pytest`/`py.test`, `python -m pytest|unittest`, `python -m pip install`, `pip`/`pip3 install`, `ninja`, `ctest`, `make`/`gmake`, `cmake --build`, `cargo test/build`, `go test/build`, `npm`/`pnpm`/`yarn` test/build/`install`/`ci`, and unbounded `git diff`/`git log`. Commands that are already bounded (`--help`, `--version`, `--stat`, `--oneline`, `make -n`, etc.) pass through unchanged. Also enforces A1/A2 worker launch routing: commands declaring `action:A1`/`action:A2` (including multiline continuations) must pass an explicit approved fast-tier `--model` and `--effort max`; `ORCA_A1A2_GUARD_MODE=shadow` logs only, and `ORCA_OWNER_OVERRIDE=1` allows an owner-authorized launch. |
| `pre_read_guard.py` | `PreToolUse` (`Read`) | Blocks unsliced `Read` calls (no `offset`/`limit`/`pages`) on text files `>16 KB` (whitelisting binary/image/PDF/ipynb files and core docs `SKILL.md`, `SOUL.md`, `MEMORY.md`, `AGENTS.md`, `CLAUDE.md`) and guides the model to `rg -n` + `Read(offset, limit)`. Also blocks same-session duplicate reads of unchanged slices `>6 KB` using state file `/tmp/claude-read-guard-<session_id>.json` (keyed by resolved path + offset + limit + mtime/size, `0600`, non-blocking `flock`, atomic write, max 200 entries, corrupt/missing state fails open). |
| `pre_edit_guard.py` | `PreToolUse` (`Edit|Write`) | Blocks direct code-file edits from a bot workspace unless the transcript identifies a dispatched worker, returning guidance to delegate the edit; markdown and non-code files pass through, `ORCA_ALLOW_BOT_EDIT=1` bypasses, and `ORCA_EDIT_GUARD_MODE=shadow` logs only. Telemetry can be isolated with `OPS_TELEMETRY_PATH`. |
| `post_compact_pointer.py` | `SessionStart` (`compact`) | Counts `"subtype":"compact_boundary"` entries in `transcript_path` and injects `additionalContext` pointing to the raw `.jsonl` for targeted `rg -n` lookups. On the 2nd+ compaction, emits a strong Rollover warning recommending a structured Handoff Card + `--chat new`. |

## Installation

1. Copy the scripts into `~/.claude/hooks/` and make them executable:

```bash
mkdir -p ~/.claude/hooks
cp claude-hooks/*.py ~/.claude/hooks/
chmod +x ~/.claude/hooks/*.py
```

2. Merge the `hooks` block (and `CLAUDE_CODE_AUTO_COMPACT_WINDOW: "230000"`) from `magpie/routing-and-cache/claude-settings.example.json` into `~/.claude/settings.json`.

## Tests

```bash
python3 -B -m unittest discover -s claude-hooks/tests -v
```

## Quick verification

```bash
# 1. Verify Bash guard rewrites high-noise test/build commands and passes through ls
echo '{"tool_name":"Bash","tool_input":{"command":"pytest tests/"}}' | python3 ~/.claude/hooks/pre_bash_guard.py
echo '{"tool_name":"Bash","tool_input":{"command":"make test"}}' | python3 ~/.claude/hooks/pre_bash_guard.py
echo '{"tool_name":"Bash","tool_input":{"command":"ls -la"}}' | python3 ~/.claude/hooks/pre_bash_guard.py

# 2. Verify Read guard allows sliced reads and denies unsliced >16KB text files
python3 -c 'open("/tmp/hook_big_test.txt","w").write("line\n"*5000)'
echo '{"tool_name":"Read","tool_input":{"file_path":"/tmp/hook_big_test.txt"}}' | python3 ~/.claude/hooks/pre_read_guard.py
echo '{"tool_name":"Read","tool_input":{"file_path":"/tmp/hook_big_test.txt","offset":1,"limit":50}}' | python3 ~/.claude/hooks/pre_read_guard.py

# 3. Verify same-session duplicate read of an unchanged >6KB slice is denied
python3 -c 'open("/tmp/hook_dup_test.txt","w").write("line\n"*1500)'
python3 - <<'PY'
import json, os, subprocess
hook = os.path.expanduser("~/.claude/hooks/pre_read_guard.py")
payload = {
    "session_id": "demo-session",
    "tool_name": "Read",
    "tool_input": {"file_path": "/tmp/hook_dup_test.txt", "offset": 1, "limit": 1400},
}
for _ in range(2):
    print(subprocess.run(["python3", hook], input=json.dumps(payload), text=True, capture_output=True).stdout)
PY
rm -f /tmp/hook_big_test.txt /tmp/hook_dup_test.txt /tmp/claude-read-guard-demo-session.json

# 4. Verify fail-open on malformed JSON
echo 'not-json' | python3 ~/.claude/hooks/pre_bash_guard.py
```
