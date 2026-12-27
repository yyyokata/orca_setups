#!/usr/bin/env python3
"""Claude Code SessionStart(compact) hook: post-compaction raw-transcript pointer & rollover guard.

On `SessionStart` with `source == "compact"`:
  - Counts `"subtype":"compact_boundary"` occurrences in `transcript_path`.
  - Injects `additionalContext` pointing to the raw `.jsonl` for targeted `rg -n` lookup
    (avoiding full-file rereads or memory guesses).
  - When compaction count >= 2, injects a strong warning to immediately generate a
    structured Handoff Card (`extract_handoff_card.py`) and roll over to a fresh chat.

Pure Python stdlib, <30ms, fail-open `{}` on any error.
"""
import json
import os
import sys


def count_compactions(path: str) -> int:
    if not path or not os.path.isfile(path):
        return 0
    cnt = 0
    with open(path, "rb") as f:
        for line in f:
            if b"compact_boundary" in line and (
                b'"subtype":"compact_boundary"' in line
                or b'"subtype": "compact_boundary"' in line
            ):
                cnt += 1
    return cnt


def main() -> None:
    try:
        raw = sys.stdin.read()
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            print("{}")
            return

        source = data.get("source")
        if source and source != "compact":
            print("{}")
            return

        transcript_path = data.get("transcript_path") or ""
        compactions = count_compactions(transcript_path)
        effective_count = max(compactions, 1)

        parts = [
            f"[post_compact_pointer] Compaction #{effective_count} completed for this session."
        ]
        if transcript_path:
            parts.append(
                f"Full raw history is preserved at `{transcript_path}`. "
                "If the summary omits exact line numbers, flags, or error strings, "
                "use `rg -n` on that `.jsonl` instead of rereading whole files or guessing."
            )
        if effective_count >= 2:
            parts.append(
                f"[ROLLOVER WARNING] This session has auto-compacted {effective_count} times "
                "(high risk of compaction-amnesia loops and cache rebuild storms). "
                "Immediately generate a <=40-line Handoff Card "
                "(`python3 ops-scripts/extract_handoff_card.py --jsonl <transcript_path>`) "
                "following `orca-multi-agent/shared-rules/handoff-protocol.md` and roll over to a fresh chat (`--chat new`)."
            )

        out = {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": "\n".join(parts),
            }
        }
        print(json.dumps(out, ensure_ascii=False))
    except Exception:
        print("{}")


if __name__ == "__main__":
    main()
