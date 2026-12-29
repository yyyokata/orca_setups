#!/usr/bin/env python3
"""Fail-closed single-file deploy: syntax check -> backup -> atomic replace -> sync."""
import argparse, datetime as dt, hashlib, json, os, shutil, stat, subprocess, sys, tempfile
def main():
    p = argparse.ArgumentParser(); p.add_argument("--tag", default="deploy"); p.add_argument("--no-sync", action="store_true")
    p.add_argument("src"); p.add_argument("dst")
    a = p.parse_args(); src, dst = a.src, a.dst
    if not os.path.isfile(src):
        sys.stderr.write(f"error: src not a regular file: {src}\n"); return 1
    ext, node = os.path.splitext(src)[1], shutil.which("node") or os.path.expanduser("~/.local/bin/node")
    cmd = [sys.executable, "-m", "py_compile", src] if ext == ".py" else ([node, "--check", src] if ext in (".js", ".mjs") else None)
    if cmd and subprocess.run(cmd).returncode != 0:
        sys.stderr.write(f"error: syntax check failed: {src}\n"); return 1
    data = open(src, "rb").read()
    mode = stat.S_IMODE(os.stat(dst if os.path.isfile(dst) else src).st_mode)
    backup, sync_rc, now = None, None, dt.datetime.now()
    if os.path.exists(dst):
        old = open(dst, "rb").read(); sha8 = hashlib.sha256(old).hexdigest()[:8]
        bdir = os.path.join(os.environ.get("ORCA_BACKUPS_DIR") or os.path.expanduser("~/.orca/backups"), f"{a.tag}-{now.strftime('%Y%m%d')}")
        os.makedirs(bdir, exist_ok=True)
        backup = os.path.join(bdir, f"{os.path.basename(dst)}.{sha8}.{now.strftime('%H%M%S')}.bak")
        with open(backup, "wb") as fh: fh.write(old)
    parent = os.path.dirname(os.path.abspath(dst)) or "."; os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".deploy_", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data); fh.flush(); os.fsync(fh.fileno())
        os.chmod(tmp, mode); os.replace(tmp, dst)
    except BaseException:
        if os.path.exists(tmp): os.unlink(tmp)
        raise
    if not a.no_sync:
        script = os.environ.get("ORCA_SYNC_SETUPS_SCRIPT") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "cron_sync_setups.py")
        r = subprocess.run([sys.executable, script, "--live"], capture_output=True, text=True)
        sync_rc = r.returncode
        if sync_rc != 0: sys.stderr.write(f"error: sync failed rc={sync_rc}: {(r.stderr or r.stdout).strip()[:400]}\n"); return sync_rc
    print(json.dumps({"ok": True, "dst": dst, "backup": backup, "sha256": hashlib.sha256(data).hexdigest(), "sync_rc": sync_rc}, ensure_ascii=False))
    return 0
if __name__ == "__main__":
    sys.exit(main())
