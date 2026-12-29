#!/usr/bin/env python3
"""PreToolUse(Read) hook: block unsliced full-file reads of large text files (>16KB)
and same-session re-reads of unchanged smaller files (>1KB), including subrange
re-reads already covered by a same-window full-text read.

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
  duplicate-read detection for unchanged files > 1KB.
- Full-text coverage: a same-window full read (unsliced or covering all lines)
  stores (mtime_ns, size, lines); later sub-ranges deny only if mtime/size unchanged.
- Compact awareness: transcript_path is tracked incrementally (bounded <=2MB/call
  reads); a new top-level type=system/subtype=compact_boundary clears the read table.
- Allows binary/media/PDF/ipynb files and core agent doc filenames
  (SKILL.md, SOUL.md, MEMORY.md, AGENTS.md, CLAUDE.md).
- Duplicate-read state: /tmp/claude-read-guard-<session_id>.json (override dir via
  ORCA_READ_GUARD_STATE_DIR) keyed by (resolved_path, offset, limit) -> (mtime_ns,
  size) plus reserved full/meta records, capped at 200 read entries, atomic under
  flock with 0600 permissions; invalid session_id or corrupt state skips only dedup.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import sys
import time

def _tel(action, saved=0, code=0, tier="", file_bytes=0, extra=0):
    try:
        if os.environ.get("ORCA_TELEMETRY_DISABLE") == "1": return
        p = os.environ.get("OPS_TELEMETRY_PATH")
        if not p:
            if os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("UNITTEST") or os.environ.get("ORCA_TEST_MODE") or "pytest" in sys.modules or "unittest" in sys.modules: return
            p = os.path.expanduser("~/.orca/state/ops_telemetry.jsonl")
        ts = time.strftime("%Y-%m-%dT%H:%M:%S%z"); os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        rec = {"ts": ts[:-2] + ":" + ts[-2:], "component": "pre_read_guard", "action": action, "bytes_saved": int(saved), "exit": int(code), "tier": tier, "file_bytes": int(file_bytes)}
        if extra: rec["extra_bytes"] = int(extra)
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception: pass

SIZE_LIMIT_BYTES = 16384  # 16 KB (logdata & legacy mode)
REGULAR_LIMIT_BYTES = 32768  # 32 KB (regular source/config/docs)
ARTIFACT_LIMIT_BYTES = 98304  # 96 KB (review artifacts & shared rules)
SHARED_RULES_DIR = os.path.realpath(os.path.expanduser("~/.orca/bots/shared-rules"))
LOGDATA_BASENAMES = {"evidence.json", "fact-card.json", "evidence-bundle.json", "syntax-inventory.json"}
LOGDATA_EXTS = {".log", ".jsonl", ".ndjson", ".csv", ".tsv", ".txt", ".xml", ".sql", ".har"}
JSON_KEEP = {"verdict.json", "manifest.json", "artifact-index.json"}
ARTIFACT_BASENAMES = {
    "verdict.json", "manifest.json", "diff.patch", "architecture.md", "topology.md",
    "neighborhood.md", "call-chain.md", "fact-card.md", "facts.md", "a1-brief.md",
}
ARTIFACT_PREFIXES = ("review-pack", "review_bundle", "findings-", "a3_findings", "a4-verdict")


def _classify_budget(file_path: str, resolved_path: str) -> tuple[str, int]:
    if os.environ.get("ORCA_READ_GUARD_MODE") == "legacy":
        return ("legacy", SIZE_LIMIT_BYTES)
    bases = (os.path.basename(file_path), os.path.basename(resolved_path))
    paths = (file_path, resolved_path)
    ext = os.path.splitext(bases[1])[1].lower()
    if (any("/tmp/claude-out/" in p or "/static-evidence/" in p for p in paths)
            or any(b in LOGDATA_BASENAMES for b in bases)
            or ext in LOGDATA_EXTS
            or (ext == ".json" and not any(b in JSON_KEEP for b in bases))):
        return ("logdata", SIZE_LIMIT_BYTES)
    if (any(b in ARTIFACT_BASENAMES for b in bases)
            or any(b.startswith(p) and b.endswith(".md") for b in bases for p in ARTIFACT_PREFIXES)
            or any(b.endswith((".diff", ".patch")) for b in bases)
            or (resolved_path.startswith(SHARED_RULES_DIR + os.sep) and ext == ".md")):
        return ("artifact", ARTIFACT_LIMIT_BYTES)
    return ("regular", REGULAR_LIMIT_BYTES)
DUP_MIN_BYTES = 1024  # 1 KB
FAST_LINECOUNT_CAP = 10 * 1024 * 1024  # 10 MB
STATE_MAX_ENTRIES = 200
STATE_MAX_BYTES = 512 * 1024  # guard against pathological state files
STATE_DIR = "/tmp"
META_KEY = "__meta__"
FULL_KEY_PREFIX = "__full__:"
COMPACT_SCAN_CAP = 2 * 1024 * 1024  # bounded incremental transcript scan per call
COMPACT_RESCAN_CAP = 2 * 1024 * 1024  # bounded one-time rescan after truncation/replacement
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
DUP_DENY_HINT = (
    "本会话已读取该未变更区间，请直接复用已有上下文或改用 rg/局部 offset+limit"
)
DUP_DENY_CORE = "文件未改且同窗已读过，请直接复用上下文内容"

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


def _suggest_slice_limit(path: str, limit_bytes: int = SIZE_LIMIT_BYTES) -> int:
    """Return a limit (<=200) guaranteed to fit the rendered byte budget."""
    status, _lines_read, _total, max_fit = measure_slice(path, 1, READ_DEFAULT_LIMIT, limit_bytes)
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


def measure_slice(path: str, start_line: int, max_lines: int, limit_bytes: int = SIZE_LIMIT_BYTES):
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

            first = f.readline(limit_bytes + 1)
            if not first:
                return ("allow", 0, 0, 0)  # offset past EOF
            total = len(first) + _line_prefix_len(start_line)
            if total > limit_bytes:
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
                budget = limit_bytes - total + 1
                line = f.readline(budget)
                if not line:
                    break
                lines += 1
                total += len(line) + _line_prefix_len(start_line + lines - 1)
                if total > limit_bytes:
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
    state_dir = os.environ.get("ORCA_READ_GUARD_STATE_DIR") or STATE_DIR
    return os.path.join(state_dir, f"claude-read-guard-{session_id}.json")


def _trim_state(state: dict) -> dict:
    """Keep reserved meta out of the 200-entry read-table cap."""
    meta = state.get(META_KEY)
    out = dict([(k, v) for k, v in state.items() if k != META_KEY][-STATE_MAX_ENTRIES:])
    if meta is not None:
        out[META_KEY] = meta
    return out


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
        # Keep insertion order and cap silently to the newest 200 read entries.
        return _trim_state(data)
    except Exception:
        return {}


def _write_state_fd(fd: int, state: dict) -> None:
    state = _trim_state(state)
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


def _count_compact_markers(data: bytes) -> int:
    """Count real top-level transcript compact_boundary markers in complete lines."""
    count = 0
    for line in data.split(b"\n"):
        if b"compact_boundary" not in line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("type") == "system" and obj.get("subtype") == "compact_boundary":
            count += 1
    return count


def _clear_reads(state: dict) -> None:
    for k in list(state):
        if k != META_KEY:
            state.pop(k, None)


def _scan_compact_range(path: str, off: int, end: int) -> tuple[int, int]:
    """Scan [off,end) in bounded chunks; return (markers, safe_end before incomplete tail)."""
    found, carry, remaining = 0, b"", end - off
    with open(path, "rb") as f:
        f.seek(off)
        while remaining > 0:
            chunk = f.read(min(remaining, COMPACT_SCAN_CAP))
            if not chunk:
                break
            remaining -= len(chunk)
            data = carry + chunk
            if b"compact_boundary" in data:
                parts = data.split(b"\n")
                carry = parts.pop()
                for line in parts:
                    found += _count_compact_markers(line)
            else:
                nl = data.rfind(b"\n")
                carry = data[nl + 1:] if nl >= 0 else data
    return found, end - remaining - len(carry)


def _sync_compact_state(state: dict, transcript_path):
    """Track compact boundaries incrementally in bounded chunks; clear reads on a new one."""
    if not isinstance(transcript_path, str) or not transcript_path:
        return (False, False)
    try:
        st = os.stat(transcript_path)
        if not stat.S_ISREG(st.st_mode):
            return (False, False)
        meta = state.get(META_KEY) if isinstance(state.get(META_KEY), dict) else {}
        tx = meta.get("tx") if isinstance(meta.get("tx"), dict) else {}
        same = tx.get("p") == transcript_path and tx.get("d") == st.st_dev and tx.get("i") == st.st_ino
        off = tx.get("o") if same and type(tx.get("o")) is int and tx.get("o") >= 0 else None
        cnt = tx.get("c") if same and type(tx.get("c")) is int and tx.get("c") >= 0 else 0
        cleared, new_off, new_cnt = False, off, cnt
        if off is None:
            new_off = st.st_size
            if tx and st.st_size <= COMPACT_RESCAN_CAP:
                found, _ = _scan_compact_range(transcript_path, 0, st.st_size)
                if found:
                    _clear_reads(state); cleared = True
                new_cnt = found
        elif st.st_size < off:
            new_off = st.st_size
            if st.st_size <= COMPACT_RESCAN_CAP:
                found, _ = _scan_compact_range(transcript_path, 0, st.st_size)
                if found > cnt:
                    _clear_reads(state); cleared = True
                new_cnt = max(cnt, found)
        elif st.st_size > off:
            found, new_off = _scan_compact_range(transcript_path, off, st.st_size)
            if found:
                _clear_reads(state); cleared = True
            new_cnt = cnt + found
        new_tx = {"p": transcript_path, "d": st.st_dev, "i": st.st_ino, "o": new_off, "c": new_cnt}
        meta["tx"] = new_tx; state[META_KEY] = meta
        return (cleared, new_tx != tx)
    except Exception:
        return None


def _same_stat(rec, mtime_ns: int, size: int) -> bool:
    return isinstance(rec, (list, tuple)) and len(rec) >= 2 and type(rec[0]) is int and rec[0] == mtime_ns and type(rec[1]) is int and rec[1] == size


def check_duplicate_read(
    session_id: str | None,
    resolved_path: str,
    offset,
    limit,
    mtime_ns: int,
    size: int,
    transcript_path=None,
    full_read: bool = False,
    full_lines=None,
    slice_start=None,
) -> bool:
    """Return True iff this session already read this unchanged slice/full coverage."""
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
            return False
        state = _read_state_fd(fd)
        sync = _sync_compact_state(state, transcript_path)
        if sync is None:
            return False
        _, meta_changed = sync
        key = _dup_key(resolved_path, offset, limit)
        rec = state.get(key)
        unchanged = isinstance(rec, (list, tuple)) and len(rec) == 2 and _same_stat(rec, mtime_ns, size)
        full_key = FULL_KEY_PREFIX + resolved_path
        full_rec = state.get(full_key)
        full_ok = _same_stat(full_rec, mtime_ns, size) and len(full_rec) >= 3
        covered = full_ok
        if full_ok and (offset is not None or limit is not None):
            fl = full_rec[2]
            start = slice_start if type(slice_start) is int else (offset if type(offset) is int else 1)
            covered = type(fl) is not int or fl <= 0 or max(1, start) <= fl
        if unchanged or covered:
            if meta_changed:
                try:
                    _write_state_fd(fd, state)
                except Exception:
                    pass
            return True
        state.pop(key, None)
        state[key] = [mtime_ns, size]
        if full_read:
            fl = full_lines if type(full_lines) is int and full_lines >= 0 else 0
            state[full_key] = [mtime_ns, size, fl]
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
    action, saved, tier, file_bytes, extra, limit_bytes = "pass", 0, "", 0, 0, SIZE_LIMIT_BYTES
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
        tier, limit_bytes = _classify_budget(file_path, resolved_path); file_bytes = st_size

        offset = tool_input.get("offset")
        limit = tool_input.get("limit")
        pages = tool_input.get("pages")
        has_slice = offset is not None or limit is not None or pages is not None
        slice_total_bytes = None
        effective = 0
        full_read = False
        full_lines = None
        slice_start = None

        # Size rule: unsliced full reads whose raw size or rendered cat -n
        # estimate exceeds the tier budget are denied and must never be recorded as read
        # in the duplicate-read state.
        if not has_slice:
            if st_size > limit_bytes:
                if is_binary_file(resolved_path):
                    print("{}")
                    return 0
                lines, is_est = count_lines_fast(resolved_path, st_size)
                line_str = f"约 {lines:,} 行" if is_est else f"{lines:,} 行"
                suggested = _suggest_slice_limit(resolved_path, limit_bytes)
                reason = (
                    f"[pre_read_guard] 拦截无切片整读：`{base}` 大小 {st_size:,} B（{line_str}，超过 {limit_bytes:,} B 阈值）。"
                    f"请先用 `rg -n` / `Grep` 定位目标行号，再使用 `Read(file_path=..., offset=<行号>, limit={suggested})` 分段读取"
                    f"（例如查看文件头：`offset=1, limit={suggested}`）。"
                )
                action, saved = "block", max(0, st_size - limit_bytes)
                return _deny(reason)
            if st_size > 0 and not is_binary_file(resolved_path):
                lines, is_est = count_lines_fast(resolved_path, st_size)
                rendered_est = st_size + _prefix_overhead_upto(lines); effective = rendered_est
                if rendered_est > limit_bytes:
                    line_str = f"约 {lines:,} 行" if is_est else f"{lines:,} 行"
                    suggested = _suggest_slice_limit(resolved_path, limit_bytes)
                    reason = (
                        f"[pre_read_guard] 拦截无切片整读：`{base}` 大小 {st_size:,} B（{line_str}，"
                        f"叠加 `cat -n` 行号前缀后约 {rendered_est:,} B，超过 {limit_bytes:,} B 预算）。"
                        f"请先用 `rg -n` / `Grep` 定位目标行号，再使用 `Read(file_path=..., offset=<行号>, limit={suggested})` 分段读取"
                        f"（例如查看文件头：`offset=1, limit={suggested}`）。"
                    )
                    action, saved = "block", max(0, rendered_est - limit_bytes)
                    return _deny(reason)
                if not is_est and lines <= READ_DEFAULT_LIMIT:
                    full_read = True
                    full_lines = lines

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
                slice_start = off_val if off_val is not None and off_val > 1 else 1
                if max_lines > 1:
                    start_line = slice_start
                    status, lines_read, total_bytes, max_fit = measure_slice(
                        resolved_path, start_line, max_lines, limit_bytes
                    )
                    slice_total_bytes = total_bytes; effective = total_bytes
                    if status == "allow" and start_line == 1 and not is_binary_file(resolved_path):
                        if lines_read < max_lines:
                            full_read, full_lines = True, lines_read
                        elif st_size <= 256 * 1024:
                            tl, tl_est = count_lines_fast(resolved_path, st_size)
                            full_read, full_lines = not tl_est and tl <= lines_read, tl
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
                            f"累计渲染后至少 {total_bytes:,} B（含 cat -n 行号前缀，超过 {limit_bytes:,} B 预算，"
                            f"平均约 {avg_width:,} B/行）。请缩小切片，例如 "
                            f"`Read(file_path=..., offset={start_line}, limit={suggested})`。"
                        )
                        est_slice_bytes = min(st_size, avg_width * max_lines)
                        action, saved = "bound", max(0, est_slice_bytes - limit_bytes)
                        return _deny(reason)

        # Duplicate-read rule: unchanged files > 1KB read again in the same
        # window/session (same slice key, or any subrange already covered by a
        # full-text read) are denied while mtime/size stay unchanged.
        if st_size > DUP_MIN_BYTES and pages is None:
            session_id = _safe_session_id(payload)
            if session_id and not is_binary_file(resolved_path):
                ok = check_duplicate_read(
                    session_id, resolved_path, offset, limit, mtime_ns, st_size,
                    transcript_path=payload.get("transcript_path") or None,
                    full_read=full_read, full_lines=full_lines, slice_start=slice_start,
                )
                if ok:
                    reason = (
                        f"[pre_read_guard] 拦截同会话重复读取：`{base}` 大小 {st_size:,} B，"
                        f"{DUP_DENY_CORE}（{DUP_DENY_HINT}）。"
                    )
                    action, saved = "block", (slice_total_bytes if has_slice and slice_total_bytes is not None else st_size)
                    return _deny(reason)

        if effective > SIZE_LIMIT_BYTES and limit_bytes > SIZE_LIMIT_BYTES:
            action, saved, extra = "pass_raised", 0, effective - SIZE_LIMIT_BYTES
        print("{}")
        return 0
    except Exception:
        print("{}")
        return 0
    finally:
        _tel(action, saved, tier=tier, file_bytes=file_bytes, extra=extra)


if __name__ == "__main__":
    sys.exit(main())
