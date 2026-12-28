#!/usr/bin/env python3
"""PreToolUse(Read) hook: block unsliced full-file reads of large text files (>16KB)
and same-session re-reads of unchanged large files (>6KB).

Design constraints:
- Pure Python stdlib, target full-process latency < 30ms.
- Fail-open: any parse/runtime/state error returns `{}` with exit 0.
- Byte accounting models the rendered `cat -n` output: each line costs its raw
  bytes plus `len(str(lineno)) + 1` for the `lineno\t` prefix. Sliced reads
  (`offset`/`limit`) are streamed against the 16KB rendered budget and denied
  with a suggested smaller `limit` that is derived from the exact last fitting
  line, so a retry with that suggestion always passes; `limit <= 1` or an
  offset past EOF is exempt (anti-deadlock / fail-open). A multi-line request
  whose first line alone exceeds 16KB is denied with a `limit=1` suggestion
  instead of exempting the whole slice. Unsliced full reads are denied when
  raw size or rendered estimate exceeds 16KB. Still subject to same-session
  duplicate-read detection for unchanged files > 6KB.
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
import time

def _tel(action, saved=0, code=0):
    try:
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z"); p = os.environ.get("OPS_TELEMETRY_PATH") or os.path.expanduser("~/.orca/state/ops_telemetry.jsonl"); os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps({"ts": ts[:-2] + ":" + ts[-2:], "component": "pre_read_guard", "action": action, "bytes_saved": int(saved), "exit": int(code)}, ensure_ascii=False) + "\n")
    except Exception: pass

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


READ_DEFAULT_LIMIT = 2000  # Claude Code Read default when limit is omitted
SLICE_SKIP_CHUNK = 64 * 1024


def _as_int(value):
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _line_prefix_len(lineno: int) -> int:
    """Rendered `cat -n` prefix size: digits of lineno plus the tab."""
    return len(str(lineno)) + 1


def _suggest_slice_limit(path: str) -> int:
    """Return a limit (<=200) guaranteed to fit the rendered 16KB budget."""
    status, _lines_read, _total, max_fit = measure_slice(path, 1, READ_DEFAULT_LIMIT)
    return 200 if status == "allow" else max(1, min(max_fit, 200))


def _prefix_overhead_upto(lines: int) -> int:
    """Sum of _line_prefix_len(1..lines) for an unsliced render estimate."""
    total = 0
    start = 1
    digits = 1
    while start <= lines:
        end = min(lines, start * 10 - 1)
        total += (end - start + 1) * (digits + 1)
        start *= 10
        digits += 1
    return total


def measure_slice(path: str, start_line: int, max_lines: int):
    """Stream the requested line range and account rendered `cat -n` bytes.

    Returns (status, lines_read, total_bytes, max_fit_lines), where status is
    "allow" or "deny" and total_bytes includes each line's rendered
    `lineno\\t` prefix. max_fit_lines is the largest line count observed whose
    cumulative rendered bytes stay within SIZE_LIMIT_BYTES (0 when the first
    line alone overflows). Reads are bounded to SIZE_LIMIT_BYTES + 1 per step
    and stop immediately once the threshold is exceeded, so huge files or
    huge single lines never get loaded into memory.
    """
    try:
        with open(path, "rb") as f:
            remaining_skip = start_line - 1
            while remaining_skip > 0:
                buf = f.read(SLICE_SKIP_CHUNK)
                if not buf:
                    return ("allow", 0, 0, 0)  # offset past EOF
                parts = buf.split(b"\n", remaining_skip)
                if len(parts) <= remaining_skip:
                    remaining_skip -= len(parts) - 1
                    continue
                f.seek(-len(parts[remaining_skip]), os.SEEK_CUR)
                remaining_skip = 0

            first = f.readline(SIZE_LIMIT_BYTES + 1)
            if not first:
                return ("allow", 0, 0, 0)  # offset past EOF
            total = len(first) + _line_prefix_len(start_line)
            if total > SIZE_LIMIT_BYTES:
                # Huge first line (or prefix tips it over budget): do not
                # exempt a multi-line request. The caller handles limit<=1
                # without measuring; a multi-line request is denied with a
                # limit=1 suggestion without scanning the rest of the file.
                if max_lines <= 1:
                    return ("allow", 1, total, 0)
                return ("deny", 1, total, 0)
            lines = 1
            max_fit = 1
            while lines < max_lines:
                budget = SIZE_LIMIT_BYTES - total + 1
                line = f.readline(budget)
                if not line:
                    break
                lines += 1
                total += len(line) + _line_prefix_len(start_line + lines - 1)
                if total > SIZE_LIMIT_BYTES:
                    return ("deny", lines, total, max_fit)
                max_fit = lines
                if not line.endswith(b"\n"):
                    break  # EOF on final line without newline
            return ("allow", lines, total, max_fit)
    except OSError:
        return ("allow", 0, 0, 0)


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
    action, saved = "pass", 0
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
        slice_total_bytes = None

        # Size rule: unsliced full reads whose raw size or rendered cat -n
        # estimate exceeds 16KB are denied and must never be recorded as read
        # in the duplicate-read state.
        if not has_slice:
            if st_size > SIZE_LIMIT_BYTES:
                if is_binary_file(resolved_path):
                    print("{}")
                    return 0
                lines, is_est = count_lines_fast(resolved_path, st_size)
                line_str = f"约 {lines:,} 行" if is_est else f"{lines:,} 行"
                suggested = _suggest_slice_limit(resolved_path)
                reason = (
                    f"[pre_read_guard] 拦截无切片整读：`{base}` 大小 {st_size:,} B（{line_str}，超过 {SIZE_LIMIT_BYTES:,} B 阈值）。"
                    f"请先用 `rg -n` / `Grep` 定位目标行号，再使用 `Read(file_path=..., offset=<行号>, limit={suggested})` 分段读取"
                    f"（例如查看文件头：`offset=1, limit={suggested}`）。"
                )
                action, saved = "block", max(0, st_size - SIZE_LIMIT_BYTES)
                return _deny(reason)
            if st_size > 0 and not is_binary_file(resolved_path):
                lines, is_est = count_lines_fast(resolved_path, st_size)
                rendered_est = st_size + _prefix_overhead_upto(lines)
                if rendered_est > SIZE_LIMIT_BYTES:
                    line_str = f"约 {lines:,} 行" if is_est else f"{lines:,} 行"
                    suggested = _suggest_slice_limit(resolved_path)
                    reason = (
                        f"[pre_read_guard] 拦截无切片整读：`{base}` 大小 {st_size:,} B（{line_str}，"
                        f"叠加 `cat -n` 行号前缀后约 {rendered_est:,} B，超过 {SIZE_LIMIT_BYTES:,} B 预算）。"
                        f"请先用 `rg -n` / `Grep` 定位目标行号，再使用 `Read(file_path=..., offset=<行号>, limit={suggested})` 分段读取"
                        f"（例如查看文件头：`offset=1, limit={suggested}`）。"
                    )
                    action, saved = "block", max(0, rendered_est - SIZE_LIMIT_BYTES)
                    return _deny(reason)

        # Slice rule: stream the target line range and deny only when the real
        # byte size exceeds the threshold and a smaller limit can make progress.
        if has_slice and pages is None:
            off_val = offset if offset is None else _as_int(offset)
            lim_val = limit if limit is None else _as_int(limit)
            valid_slice = (offset is None or off_val is not None) and (
                limit is None or lim_val is not None
            )
            if valid_slice:
                max_lines = READ_DEFAULT_LIMIT if lim_val is None else lim_val
                if max_lines > 1:
                    start_line = off_val if off_val is not None and off_val > 1 else 1
                    status, lines_read, total_bytes, max_fit = measure_slice(
                        resolved_path, start_line, max_lines
                    )
                    slice_total_bytes = total_bytes
                    if status == "deny" and not is_binary_file(resolved_path):
                        avg_width = max(1, total_bytes // max(1, lines_read))
                        suggested = max(1, min(max_fit, max_lines - 1))
                        req = (
                            f"offset={start_line} 起 {max_lines} 行"
                            if limit is not None
                            else f"offset={start_line} 起默认 {READ_DEFAULT_LIMIT} 行"
                        )
                        reason = (
                            f"[pre_read_guard] 拦截大切片读取：`{base}` 的 {req} 在 {lines_read} 行内"
                            f"累计渲染后至少 {total_bytes:,} B（含 cat -n 行号前缀，超过 {SIZE_LIMIT_BYTES:,} B 预算，"
                            f"平均约 {avg_width:,} B/行）。请缩小切片，例如 "
                            f"`Read(file_path=..., offset={start_line}, limit={suggested})`。"
                        )
                        est_slice_bytes = min(st_size, avg_width * max_lines)
                        action, saved = "bound", max(0, est_slice_bytes - SIZE_LIMIT_BYTES)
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
                        action, saved = "block", (slice_total_bytes if has_slice and slice_total_bytes is not None else st_size)
                        return _deny(reason)

        print("{}")
        return 0
    except Exception:
        print("{}")
        return 0
    finally:
        _tel(action, saved)


if __name__ == "__main__":
    sys.exit(main())
