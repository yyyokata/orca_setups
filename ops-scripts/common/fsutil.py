"""Neutral filesystem helpers shared by DevBox tooling; stdlib only."""
import os, tempfile


def path_within(child: str, parent: str) -> bool:
    try: c, p = os.path.realpath(child), os.path.realpath(parent); return os.path.commonpath([c, p]) == p
    except ValueError: return False


def atomic_write_bytes(path: str, data: bytes) -> None:
    d = os.path.dirname(path) or "."; os.makedirs(d, exist_ok=True); fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".", dir=d)
    try: f = os.fdopen(fd, "wb"); f.write(data); f.flush(); os.fsync(f.fileno()); f.close(); os.replace(tmp, path)
    finally: os.path.exists(tmp) and os.unlink(tmp)
