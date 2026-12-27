#!/usr/bin/env python3
"""PreToolUse(Read) hook: block unsliced full-file reads of large text files (>16KB)
and same-session re-reads of unchanged large files (>6KB).

Design constraints:
- Pure Python stdlib, target full-process latency < 30ms.
- Fail-open: any parse/runtime/state error returns `{}` with exit 0.
- Allows reads when `offset`, `limit`, or `pages` is specified (still subject
  to same-session duplicate-read detection for unchanged files > 6KB).
- Allows binary/media/PDF/ipynb files and core agent doc filenames
  (SKILL.md, SOUL.md, MEMORY.md, AGENTS.md, CLAUDE.md).
- Duplicate-read state: /tmp/claude-read-guard-<session_id>.json keyed by
  (resolved_path, offset, limit) -> (mtime_ns, size), capped at 200 entries,
  written atomically under flock with 0600 permissions; missing/invalid
  session_id or corrupt/unreadable state skips only the duplicate check.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import sys

SIZE_LIMIT_BYTES = 16384  # 16 KB
DUP_MIN_BYTES = 6144  # 6 KB
FAST_LINECOUNT_CAP = 10 * 1024 * 1024  # 10 MB
STATE_MAX_ENTRIES = 200
STATE_MAX_BYTES = 512 * 1024  # guard against pathological state files
STATE_DIR = "/tmp"
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
DUP_DENY_HINT = (
    "本会话已读取该未变更区间，请直接复用已有上下文或改用 rg/局部 offset+limit"
)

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


def _safe_session_id(payload: dict) -> str | None:
    sid = payload.get("session_id")
    if not isinstance(sid, str) or not sid:
        return None
    if not SESSION_ID_RE.match(sid):
        return None
    return sid


def _state_path(session_id: str) -> str:
    return os.path.join(STATE_DIR, f"claude-read-guard-{session_id}.json")


def _read_state_fd(fd: int) -> dict:
    """Read state JSON from an already-opened, locked fd; corrupt -> {}."""
    try:
        size = os.fstat(fd).st_size
        if size <= 0 or size > STATE_MAX_BYTES:
            return {}
        os.lseek(fd, 0, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            buf = os.read(fd, min(65536, remaining))
            if not buf:
                break
            chunks.append(buf)
            remaining -= len(buf)
        raw = b"".join(chunks)
        data = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(data, dict):
            return {}
        # Keep insertion order and cap silently to the newest 200 entries.
        if len(data) > STATE_MAX_ENTRIES:
            items = list(data.items())[-STATE_MAX_ENTRIES:]
            data = dict(items)
        return data
    except Exception:
        return {}


def _write_state_fd(fd: int, state: dict) -> None:
    if len(state) > STATE_MAX_ENTRIES:
        items = list(state.items())[-STATE_MAX_ENTRIES:]
        state = dict(items)
    raw = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    view = memoryview(raw)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def _dup_key(resolved_path: str, offset, limit) -> str:
    def norm(v):
        if v is None:
            return None
        if isinstance(v, bool):
            return int(v)
        if isinstance(v, int):
            return v
        return str(v)

    return json.dumps([resolved_path, norm(offset), norm(limit)], ensure_ascii=False)


def check_duplicate_read(
    session_id: str | None,
    resolved_path: str,
    offset,
    limit,
    mtime_ns: int,
    size: int,
) -> bool:
    """Return True iff this session already read this unchanged (path, slice).

    Fail-open: any state/lock/IO error returns False (allow) and never raises.
    """
    if not session_id:
        return False
    path = _state_path(session_id)
    fd = -1
    try:
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return False
        if (st.st_mode & 0o777) != 0o600:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, OSError):
            # Concurrent writer: fail-open rather than stall the hook.
            return False
        state = _read_state_fd(fd)
        key = _dup_key(resolved_path, offset, limit)
        rec = state.get(key)
        unchanged = (
            isinstance(rec, (list, tuple))
            and len(rec) == 2
            and isinstance(rec[0], int)
            and not isinstance(rec[0], bool)
            and rec[0] == mtime_ns
            and isinstance(rec[1], int)
            and not isinstance(rec[1], bool)
            and rec[1] == size
        )
        if unchanged:
            return True
        # Refresh insertion order and persist the new stat snapshot.
        if key in state:
            state.pop(key, None)
        state[key] = [mtime_ns, size]
        _write_state_fd(fd, state)
        return False
    except Exception:
        return False
    finally:
        if fd >= 0:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def _deny(reason: str) -> int:
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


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

        file_path = tool_input.get("file_path")
        if not isinstance(file_path, str) or not file_path:
            print("{}")
            return 0

        resolved_path = os.path.realpath(file_path)
        if not os.path.isfile(resolved_path):
            print("{}")
            return 0

        base = os.path.basename(file_path)
        resolved_base = os.path.basename(resolved_path)
        whitelisted = (
            base in WHITELIST_BASENAMES
            or resolved_base in WHITELIST_BASENAMES
            or os.path.splitext(base)[1].lower() in WHITELIST_EXTENSIONS
            or os.path.splitext(resolved_base)[1].lower() in WHITELIST_EXTENSIONS
        )
        if whitelisted:
            print("{}")
            return 0

        try:
            st = os.stat(resolved_path)
        except OSError:
            print("{}")
            return 0
        st_size = st.st_size
        mtime_ns = st.st_mtime_ns

        offset = tool_input.get("offset")
        limit = tool_input.get("limit")
        pages = tool_input.get("pages")
        has_slice = offset is not None or limit is not None or pages is not None

        # Size rule: unsliced full reads of files > 16KB are denied and must
        # never be recorded as read in the duplicate-read state.
        if not has_slice and st_size > SIZE_LIMIT_BYTES:
            if is_binary_file(resolved_path):
                print("{}")
                return 0
            lines, is_est = count_lines_fast(resolved_path, st_size)
            line_str = f"约 {lines:,} 行" if is_est else f"{lines:,} 行"
            reason = (
                f"[pre_read_guard] 拦截无切片整读：`{base}` 大小 {st_size:,} B（{line_str}，超过 {SIZE_LIMIT_BYTES:,} B 阈值）。"
                f"请先用 `rg -n` / `Grep` 定位目标行号，再使用 `Read(file_path=..., offset=<行号>, limit=200)` 分段读取"
                f"（例如查看文件头：`offset=1, limit=200`）。"
            )
            return _deny(reason)

        # Duplicate-read rule: unchanged files > 6KB read again in the same
        # session with the same (path, offset, limit) are denied.
        if st_size > DUP_MIN_BYTES and pages is None:
            session_id = _safe_session_id(payload)
            if session_id:
                if not is_binary_file(resolved_path):
                    if check_duplicate_read(
                        session_id, resolved_path, offset, limit, mtime_ns, st_size
                    ):
                        reason = (
                            f"[pre_read_guard] 拦截同会话重复读取：`{base}` 大小 {st_size:,} B，"
                            f"{DUP_DENY_HINT}。"
                        )
                        return _deny(reason)

        print("{}")
        return 0
    except Exception:
        print("{}")
        return 0


if __name__ == "__main__":
    sys.exit(main())
