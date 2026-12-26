#!/usr/bin/env python3
"""PreToolUse(Read) hook: block unsliced full-file reads of large text files (>30KB).

Design constraints:
- Pure Python stdlib, latency < 30ms.
- Fail-open: any parse/runtime error returns `{}` with exit 0.
- Allows reads when `offset`, `limit`, or `pages` is specified.
- Allows binary/media/PDF/ipynb files and core agent doc filenames
  (SKILL.md, SOUL.md, MEMORY.md, AGENTS.md, CLAUDE.md).
"""

from __future__ import annotations

import json
import os
import sys

SIZE_LIMIT_BYTES = 30720  # 30 KB
FAST_LINECOUNT_CAP = 10 * 1024 * 1024  # 10 MB

WHITELIST_BASENAMES = {
    "SKILL.md",
    "SOUL.md",
    "MEMORY.md",
    "AGENTS.md",
    "CLAUDE.md",
}

WHITELIST_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".tif", ".tiff",
    ".pdf", ".ipynb",
    ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".whl", ".jar",
    ".so", ".o", ".a", ".bin", ".exe", ".dll", ".dylib", ".pyc", ".pyo",
    ".parquet", ".pt", ".pth", ".onnx", ".safetensors", ".npy", ".npz",
    ".sqlite", ".sqlite3", ".db",
    ".mp3", ".mp4", ".wav", ".ogg", ".webm", ".mov",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
}


def is_binary_file(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            chunk = f.read(4096)
        return b"\x00" in chunk
    except OSError:
        return True


def count_lines_fast(path: str, file_size: int) -> tuple[int, bool]:
    """Return (line_count, is_estimate). Keeps latency <30ms even for huge files."""
    try:
        if file_size <= FAST_LINECOUNT_CAP:
            newlines = 0
            last_byte = b""
            with open(path, "rb") as f:
                while True:
                    buf = f.read(1024 * 1024)
                    if not buf:
                        break
                    newlines += buf.count(b"\n")
                    last_byte = buf[-1:]
            lines = newlines + (1 if file_size > 0 and last_byte != b"\n" else 0)
            return lines, False
        # For >10MB files, sample first 1MB to estimate line count in <5ms
        sample_size = 1024 * 1024
        with open(path, "rb") as f:
            buf = f.read(sample_size)
        sample_lines = max(1, buf.count(b"\n"))
        est = int(sample_lines * (file_size / max(1, len(buf))))
        return est, True
    except OSError:
        return 0, True


def main() -> int:
    try:
        raw = sys.stdin.read()
        if not raw.strip():
            print("{}")
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            print("{}")
            return 0

        if payload.get("tool_name") not in (None, "Read"):
            print("{}")
            return 0

        tool_input = payload.get("tool_input")
        if not isinstance(tool_input, dict):
            print("{}")
            return 0

        # Allow sliced reads or PDF page reads
        if (
            tool_input.get("offset") is not None
            or tool_input.get("limit") is not None
            or tool_input.get("pages") is not None
        ):
            print("{}")
            return 0

        file_path = tool_input.get("file_path")
        if not isinstance(file_path, str) or not file_path:
            print("{}")
            return 0

        if not os.path.isfile(file_path):
            print("{}")
            return 0

        base = os.path.basename(file_path)
        if base in WHITELIST_BASENAMES:
            print("{}")
            return 0

        _, ext = os.path.splitext(base)
        if ext.lower() in WHITELIST_EXTENSIONS:
            print("{}")
            return 0

        st_size = os.path.getsize(file_path)
        if st_size <= SIZE_LIMIT_BYTES:
            print("{}")
            return 0

        if is_binary_file(file_path):
            print("{}")
            return 0

        lines, is_est = count_lines_fast(file_path, st_size)
        line_str = f"约 {lines:,} 行" if is_est else f"{lines:,} 行"
        reason = (
            f"[pre_read_guard] 拦截无切片整读：`{base}` 大小 {st_size:,} B（{line_str}，超过 {SIZE_LIMIT_BYTES:,} B 阈值）。"
            f"请先用 `rg -n` / `Grep` 定位目标行号，再使用 `Read(file_path=..., offset=<行号>, limit=200)` 分段读取"
            f"（例如查看文件头：`offset=1, limit=200`）。"
        )
        out = {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
        print(json.dumps(out, ensure_ascii=False))
        return 0
    except Exception:
        print("{}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
