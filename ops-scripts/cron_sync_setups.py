#!/usr/bin/env python3
"""Thin cron wrapper for sanitized sync of the public setups repository.
--dry-run: precheck main/clean/ahead, then sync-from-local.py --dry-run.
--live: ahead guard, sync, git add -A, dual audit, rollback, commit with profile identity,
post-commit audit, record pending SHA, push (no force), delete on success; retry only own audited pending; unknown ahead fails closed; paths/identity from ~/.orca/local-profile.json.
"""
from __future__ import annotations
import argparse, datetime as dt, fcntl, json, os, subprocess, sys
from pathlib import Path
from typing import Any
def _load_profile() -> dict[str, Any]:
    path = os.environ.get("ORCA_LOCAL_PROFILE") or os.path.expanduser("~/.orca/local-profile.json")
    if not os.path.exists(path): return {}
    try:
        with open(path, "r", encoding="utf-8") as fh: data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        sys.stderr.write(f"[cron_sync_setups] cannot read profile {path}: {exc}\n"); return {}
_PROFILE = _load_profile()
_CFG = _PROFILE.get("sync_setups") if isinstance(_PROFILE.get("sync_setups"), dict) else {}
_GIT_CFG = _PROFILE.get("git") if isinstance(_PROFILE.get("git"), dict) else {}
HOME = str(_PROFILE.get("home") or os.path.expanduser("~"))
REPO = os.environ.get("ORCA_SYNC_SETUPS_REPO") or str(_CFG.get("repo") or "")
CONFIG_NAME = os.environ.get("ORCA_SYNC_SETUPS_CONFIG") or str(_CFG.get("config") or "sync.config.local.json")
LOCK_FILE = os.environ.get("ORCA_SYNC_SETUPS_LOCK_FILE") or str(_CFG.get("lock_file") or os.path.join(HOME, ".orca", "state", "cron-sync-setups.lock"))
PENDING_SHA_FILE = os.environ.get("ORCA_SYNC_PENDING_SHA_FILE") or os.path.expanduser("~/.orca/state/cron-sync-pending-sha")
GIT_NAME = str(_GIT_CFG.get("name") or "")
GIT_EMAIL = str(_GIT_CFG.get("email") or "")
SAFE_PATH_DIRS = [os.path.join(HOME, ".local", "bin"), "/usr/local/bin", "/usr/bin", "/bin"]
def build_env() -> dict[str, str]:
    env = dict(os.environ); env.setdefault("HOME", HOME); env.setdefault("TZ", "Asia/Shanghai")
    merged: list[str] = []
    for d in SAFE_PATH_DIRS + [p for p in env.get("PATH", "").split(":") if p]:
        if d not in merged: merged.append(d)
    env["PATH"] = ":".join(merged); return env
def run_cmd(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: int = 600) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout, env=env)
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except Exception as exc: return -1, "", str(exc)
def _git(repo: Path, env: dict[str, str], args: list[str], timeout: int = 120) -> tuple[int, str, str]:
    return run_cmd(["git", "-C", str(repo), *args], env=env, timeout=timeout)
def _tel(action: str, code: int = 0) -> None:
    try:
        ts = dt.datetime.now().astimezone().isoformat(timespec="seconds"); p = os.environ.get("OPS_TELEMETRY_PATH") or os.path.expanduser("~/.orca/state/ops_telemetry.jsonl"); os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        with open(p, "a", encoding="utf-8") as f: f.write(json.dumps({"ts": ts, "component": "cron_sync_setups", "action": action, "bytes_saved": 0, "exit": int(code)}, ensure_ascii=False) + "\n")
    except Exception: pass
def _resolve_config(repo: Path, raw: str | None) -> Path:
    if not raw: return repo / CONFIG_NAME
    p = Path(raw).expanduser()
    return repo / p if (not p.is_absolute() and not raw.startswith(".") and "/" not in raw) else p.resolve()
def _fail(msg: str, code: int) -> int:
    sys.stderr.write(msg.rstrip() + "\n"); _tel("error", code); return code if code else 1
def _audit(script: Path, repo: Path, env: dict[str, str], staged: bool = False) -> tuple[int, str, str]:
    args = [sys.executable, str(script)] + (["--staged", "--require-local-rules"] if staged else ["--require-local-rules"])
    return run_cmd(args, cwd=repo, env=env, timeout=300)
def _rollback(repo: Path, env: dict[str, str]) -> str:
    notes = []
    for args in (["reset", "--mixed", "HEAD"], ["checkout", "--", "."], ["clean", "-fd"]):
        rc, out, err = _git(repo, env, args)
        if rc != 0: notes.append(f"rollback `git {' '.join(args)}` rc={rc}: {(err or out).strip()[:300]}")
    return ("\n" + "\n".join(notes)) if notes else ""
def _pending_sha() -> str:
    try:
        with open(PENDING_SHA_FILE, "r", encoding="utf-8") as fh: return fh.read().strip()
    except Exception: return ""
def _write_pending(sha: str) -> bool:
    try:
        p = Path(PENDING_SHA_FILE); p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh: fh.write(sha + "\n")
        return True
    except Exception: return False
def _clear_pending() -> None:
    try: os.unlink(PENDING_SHA_FILE)
    except FileNotFoundError: pass
    except Exception as exc: sys.stderr.write(f"[cron_sync_setups] warning: cannot remove pending state {PENDING_SHA_FILE}: {exc}\n")
def _ahead_state(repo: Path, env: dict[str, str]) -> tuple[int | None, str, str]:
    rc, out, err = _git(repo, env, ["rev-list", "--count", "@{u}..HEAD"], timeout=60)
    if rc != 0: return None, "", f"cannot check pending commits: {(err or out).strip()[:500]}"
    try: n = int(out.strip() or "0")
    except ValueError: return None, "", f"invalid pending commit count: {out.strip()!r}"
    rc, out, err = _git(repo, env, ["rev-parse", "HEAD"], timeout=60)
    if rc != 0: return None, "", f"cannot resolve HEAD: {(err or out).strip()[:500]}"
    return n, out.strip(), ""
def _guard_ahead(repo: Path, env: dict[str, str]) -> tuple[bool, int, str, str]:
    n, head, err = _ahead_state(repo, env)
    if err: return False, 0, "", f"[cron_sync_setups] {err}"
    if n == 0: return True, 0, head, ""
    pending = _pending_sha()
    if n == 1 and pending and head == pending: return True, 1, head, ""
    return False, n, head, f"[cron_sync_setups] unknown ahead commit(s) ahead={n} HEAD={head[:12]} pending={pending[:12] or '-'}; refusing to push or commit atop unknown local history"
def _precheck(repo: Path, env: dict[str, str]) -> tuple[bool, int, str]:
    rc, out, err = _git(repo, env, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=60)
    if rc != 0 or out.strip() != "main":
        return False, rc if rc != 0 else 1, f"[cron_sync_setups] repo is not on main (rc={rc}, branch={out.strip()!r}): {err.strip()[:300]}"
    rc, out, err = _git(repo, env, ["status", "--porcelain"])
    if rc != 0: return False, rc, f"[cron_sync_setups] git status failed rc={rc}: {(err or out).strip()[:500]}"
    if out.strip(): return False, 1, f"[cron_sync_setups] working tree is dirty before sync; refusing to run:\n{out.strip()[:1000]}"
    return True, 0, ""
def _retry_pending(repo: Path, audit_script: Path, env: dict[str, str]) -> int:
    ok, pending, head, msg = _guard_ahead(repo, env)
    if not ok: return _fail(msg, 1)
    if pending == 0: _tel("ok", 0); return 0
    if not audit_script.is_file(): return _fail(f"[cron_sync_setups] audit script not found: {audit_script}", 1)
    audit_rc, audit_out, audit_err = _audit(audit_script, repo, env, staged=False)
    if audit_rc != 0:
        _clear_pending(); return _fail(f"[cron_sync_setups] audit-public-safety.py --require-local-rules failed before retry push rc={audit_rc}\n{(audit_err or audit_out).strip()[:2000]}", audit_rc)
    ok, pending2, head2, msg = _guard_ahead(repo, env)
    if not ok: return _fail(msg, 1)
    if pending2 != 1 or head2 != head: return _fail(f"[cron_sync_setups] ahead state changed before retry push (ahead={pending2}, HEAD={head2[:12]}); refusing push", 1)
    push_rc, push_out, push_err = _git(repo, env, ["push", "origin", "main"], timeout=180)
    if push_rc != 0: return _fail(f"[cron_sync_setups] retry push failed rc={push_rc}: {(push_err or push_out).strip()[:1000]}", push_rc)
    _clear_pending(); sys.stdout.write(f"[cron_sync_setups] pushed pending {head[:12]} to origin/main\n"); _tel("ok", 0); return 0
def _run(*, live: bool, repo: Path, config_path: Path, sync_script: Path, audit_script: Path, env: dict[str, str]) -> int:
    ok, rc, msg = _precheck(repo, env)
    if not ok: return _fail(msg, rc)
    ok, ahead, _, msg = _guard_ahead(repo, env)
    if not ok: return _fail(msg, 1)
    if live and ahead > 0: return _retry_pending(repo, audit_script, env)
    sync_cmd = [sys.executable, str(sync_script), "--config", str(config_path)] + ([] if live else ["--dry-run"])
    rc, out, err = run_cmd(sync_cmd, cwd=repo, env=env)
    if rc != 0: return _fail(f"[cron_sync_setups] sync-from-local.py failed rc={rc}\n{(err or out).strip()[:2000]}", rc)
    if not live:
        if out: sys.stdout.write(out)
        if err: sys.stderr.write(err)
        _tel("dry_run", 0); return 0
    status_rc, status_out, status_err = _git(repo, env, ["status", "--porcelain"])
    if status_rc != 0: return _fail(f"[cron_sync_setups] git status failed rc={status_rc}: {(status_err or status_out).strip()[:500]}", status_rc)
    if not status_out.strip(): return _retry_pending(repo, audit_script, env)
    if not audit_script.is_file(): return _fail(f"[cron_sync_setups] audit script not found: {audit_script}", 1)
    add_rc, add_out, add_err = _git(repo, env, ["add", "-A"])
    if add_rc != 0: return _fail(f"[cron_sync_setups] git add failed rc={add_rc}; rolled back\n{(add_err or add_out).strip()[:500]}{_rollback(repo, env)}", add_rc)
    for staged in (True, False):
        audit_rc, audit_out, audit_err = _audit(audit_script, repo, env, staged=staged)
        if audit_rc != 0:
            label = "--staged --require-local-rules" if staged else "--require-local-rules"
            return _fail(f"[cron_sync_setups] audit-public-safety.py {label} failed rc={audit_rc}; rolled back\n{(audit_err or audit_out).strip()[:2000]}{_rollback(repo, env)}", audit_rc)
    ok, ahead_now, _, msg = _guard_ahead(repo, env)
    if not ok or ahead_now != 0: return _fail(msg or f"[cron_sync_setups] ahead={ahead_now} before commit; refusing new commit", 1)
    commit_env = dict(env)
    commit_env.update({"GIT_AUTHOR_NAME": GIT_NAME, "GIT_AUTHOR_EMAIL": GIT_EMAIL, "GIT_COMMITTER_NAME": GIT_NAME, "GIT_COMMITTER_EMAIL": GIT_EMAIL})
    commit_rc, commit_out, commit_err = _git(repo, commit_env, ["-c", f"user.name={GIT_NAME}", "-c", f"user.email={GIT_EMAIL}", "commit", "-m", "chore(sync): auto-sync sanitized local setups"])
    if commit_rc != 0: return _fail(f"[cron_sync_setups] git commit failed rc={commit_rc}: {(commit_err or commit_out).strip()[:1000]}", commit_rc)
    head_rc, head_out, head_err = _git(repo, env, ["rev-parse", "HEAD"], timeout=60)
    if head_rc != 0 or not head_out.strip(): return _fail(f"[cron_sync_setups] cannot resolve new commit HEAD rc={head_rc}: {(head_err or head_out).strip()[:500]}", head_rc or 1)
    new_head = head_out.strip()
    if not _write_pending(new_head): return _fail(f"[cron_sync_setups] cannot write pending SHA state {PENDING_SHA_FILE}; new commit {new_head[:12]} not pushed", 1)
    audit_rc, audit_out, audit_err = _audit(audit_script, repo, env, staged=False)
    if audit_rc != 0:
        _clear_pending()
        return _fail(f"[cron_sync_setups] post-commit audit-public-safety.py --require-local-rules failed rc={audit_rc}; commit {new_head[:12]} blocked and not pushed\n{(audit_err or audit_out).strip()[:2000]}", audit_rc)
    ok, ahead2, head2, msg = _guard_ahead(repo, env)
    if not ok: return _fail(msg, 1)
    if ahead2 != 1 or head2 != new_head: return _fail(f"[cron_sync_setups] ahead state changed before push (ahead={ahead2}, HEAD={head2[:12]}, expected={new_head[:12]}); refusing push", 1)
    push_rc, push_out, push_err = _git(repo, env, ["push", "origin", "main"], timeout=180)
    if push_rc != 0: return _fail(f"[cron_sync_setups] git push failed rc={push_rc}: {(push_err or push_out).strip()[:1000]}", push_rc)
    _clear_pending(); sys.stdout.write(f"[cron_sync_setups] pushed {new_head[:12]} to origin/main\n"); _tel("ok", 0); return 0
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Read-only plan + audit (default)")
    mode.add_argument("--live", action="store_true", help="Sync, audit gate, commit and push when changed")
    parser.add_argument("--repo", default=None); parser.add_argument("--config", default=None); parser.add_argument("--lock-file", default=LOCK_FILE)
    args = parser.parse_args(argv); live = bool(args.live); repo_raw = args.repo or REPO
    if not repo_raw: return _fail("[cron_sync_setups] missing repo path (set sync_setups.repo in local-profile.json or ORCA_SYNC_SETUPS_REPO)", 1)
    if not GIT_NAME or not GIT_EMAIL: return _fail("[cron_sync_setups] missing git author identity (set git.name/git.email in local-profile.json)", 1)
    env = build_env(); repo = Path(repo_raw).expanduser().resolve(); config_path = _resolve_config(repo, args.config)
    sync_script = repo / "scripts" / "sync-from-local.py"; audit_script = repo / "scripts" / "audit-public-safety.py"
    if not sync_script.is_file(): return _fail(f"[cron_sync_setups] sync script not found: {sync_script}", 1)
    lock_path = Path(args.lock_file).expanduser()
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True); lock_fp = open(lock_path, "a+", encoding="utf-8")
    except Exception as exc: return _fail(f"[cron_sync_setups] cannot open lock {lock_path}: {exc}", 1)
    try:
        try: fcntl.flock(lock_fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if live: sys.stdout.write(f"[cron_sync_setups] another instance holds lock {lock_path}; skipping\n")
            _tel("skip", 0); return 0
        try: return _run(live=live, repo=repo, config_path=config_path, sync_script=sync_script, audit_script=audit_script, env=env)
        except Exception as exc: return _fail(f"[cron_sync_setups] fatal: {exc}", 1)
    finally:
        try: fcntl.flock(lock_fp.fileno(), fcntl.LOCK_UN)
        finally: lock_fp.close()
if __name__ == "__main__":
    sys.exit(main())
