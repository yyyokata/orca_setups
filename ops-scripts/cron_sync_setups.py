#!/usr/bin/env python3
"""Zero-token auto-sync watchdog for the public setups repository.

Layer 4 of the four-layer sync architecture. Pure standard library.

Default mode is --dry-run (read-only simulation). Cron invokes --live.

Flow:
  1. Acquire an exclusive flock; verify the worktree is clean on main and that
     local HEAD matches origin/main.
  2. Run scripts/sync-from-local.py --config <config> --check-drift --json.
  3. No changes: exit silently with rc=0.
  4. Untracked files, diff-only changes or missing sources: do not auto-push;
     wake the utility bot via an Orca handoff for manual review.
  5. Only known mirror/transform updates: run the sync, require an actual git
     diff, run the light test suites plus py_compile, run the public-safety
     audit and verify git identity. Any failure rolls the worktree back
     (preserving gitignored local config) and wakes the utility bot.
     On success commit and push to origin main (never force-push), then verify
     local and remote SHA match. --notify-on-push is optional and off by default.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

DEFAULT_CONFIG_NAME = "sync.config.local.json"
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
SOURCE_TAG = "cron-sync-setups"
ALERT_SUBJECT_UNTRACKED = "orca_setups 发现未登记新文件/需手工核对变更"
ALERT_SUBJECT_FAILURE = "orca_setups 自动同步失败已回滚"
ALERT_SUBJECT_PUSH_MISMATCH = "orca_setups 自动同步推送校验失败"
ALERT_SUBJECT_DRIFT_FAILURE = "orca_setups drift 检查异常"
ALERT_SUBJECT_NOT_READY = "orca_setups 仓库未就绪跳过同步"
FETCH_TIMEOUT = 30
ALERT_DEDUPE_SECONDS = 24 * 3600
PUSH_SUBJECT = "orca_setups 自动同步已推送"
TEST_DIRS = (
    "claude-hooks/tests",
    "ops-scripts/tests",
    "scripts/tests",
    "relay/tests",
)


def _log(message: str, *, dry_run: bool = False) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    prefix = "[dry-run] " if dry_run else ""
    print(f"[{stamp}] [{SOURCE_TAG}] {prefix}{message}", flush=True)


def _profile_path() -> Path:
    raw = os.environ.get("ORCA_LOCAL_PROFILE")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".orca" / "local-profile.json"


def load_profile() -> dict:
    path = _profile_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _orca_root(profile: dict) -> Path:
    raw = profile.get("orca_root")
    if raw:
        return Path(str(raw)).expanduser()
    return Path.home() / ".orca"


def _sync_cfg(profile: dict) -> dict:
    raw = profile.get("sync_setups")
    return raw if isinstance(raw, dict) else {}


def _utility_bot(profile: dict) -> str:
    cfg = _sync_cfg(profile)
    bots = profile.get("bots") if isinstance(profile.get("bots"), dict) else {}
    value = cfg.get("utility_bot") or bots.get("utility") or "utility"
    return str(value)


def _expected_identity(profile: dict) -> tuple[str, str]:
    cfg = _sync_cfg(profile)
    git_cfg = profile.get("git") if isinstance(profile.get("git"), dict) else {}
    name = cfg.get("git_name") or git_cfg.get("name") or ""
    email = cfg.get("git_email") or git_cfg.get("email") or ""
    return str(name), str(email)


def _safe_path(profile: dict) -> str:
    parts = [SAFE_PATH]
    cli_dir = _orca_root(profile) / "cli" / "bin"
    if cli_dir.is_dir():
        parts.insert(0, str(cli_dir))
    return ":".join(parts)


def build_clean_env(profile: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ORCA_")}
    env["PATH"] = _safe_path(profile)
    env.setdefault("HOME", str(Path.home()))
    env.setdefault("LANG", "C.UTF-8")
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _python_cmd() -> str:
    return sys.executable or "python3"


def run_cmd(args, cwd=None, env=None, timeout=300):
    cmd = [str(a) for a in args]
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - fail safe with a structured result
        return subprocess.CompletedProcess(cmd, 127, "", f"command failed: {exc}")


def _resolve_repo(args, profile: dict) -> Path:
    raw = (
        args.repo
        or os.environ.get("ORCA_SYNC_REPO")
        or _sync_cfg(profile).get("repo")
        or (Path.home() / "Workspace" / "orca_setups")
    )
    return Path(str(raw)).expanduser().resolve()


def _resolve_config(repo: Path, args, profile: dict) -> Path:
    raw = (
        args.config
        or os.environ.get("ORCA_SYNC_CONFIG")
        or _sync_cfg(profile).get("config")
        or DEFAULT_CONFIG_NAME
    )
    path = Path(str(raw)).expanduser()
    if not path.is_absolute():
        path = repo / path
    return path.resolve()


def _resolve_lock(profile: dict, args) -> Path:
    raw = (
        args.lock_file
        or os.environ.get("ORCA_CRON_SYNC_LOCK")
        or _sync_cfg(profile).get("lock_file")
    )
    if raw:
        return Path(str(raw)).expanduser().resolve()
    return (_orca_root(profile) / "state" / "cron-sync-setups.lock").resolve()


def _resolve_orca_bin(profile: dict, env: dict) -> str:
    raw = _sync_cfg(profile).get("orca_bin")
    if raw:
        return str(Path(str(raw)).expanduser())
    candidate = _orca_root(profile) / "cli" / "bin" / "orca"
    if candidate.exists():
        return str(candidate)
    found = shutil.which("orca", path=env.get("PATH", SAFE_PATH))
    return found or str(candidate)


def acquire_lock(lock_path: Path, dry_run: bool = False):
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "a+", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        _log(f"cannot open lock file {lock_path}: {exc}", dry_run=dry_run)
        return None
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return False
    except Exception as exc:  # noqa: BLE001
        _log(f"cannot acquire lock {lock_path}: {exc}", dry_run=dry_run)
        handle.close()
        return None
    try:
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
    except Exception:
        pass
    return handle


def release_lock(handle) -> None:
    if not handle:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass


def _git(repo: Path, env: dict, git_args, timeout=120):
    return run_cmd(["git", *git_args], cwd=repo, env=env, timeout=timeout)


def _git_out(repo: Path, env: dict, git_args, timeout=120):
    res = _git(repo, env, git_args, timeout=timeout)
    if res.returncode != 0:
        return None
    return (res.stdout or "").strip()


def _alert_state_path(profile: dict) -> Path:
    raw = _sync_cfg(profile).get("alert_state_file")
    if raw:
        return Path(str(raw)).expanduser().resolve()
    return (_orca_root(profile) / "state" / "cron-sync-setups-alert.json").resolve()


def _load_alert_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_alert_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001
        _log(f"warning: cannot persist alert state {path}: {exc}")


def _should_send_alert(path: Path, fingerprint: str, now_ts: float | None = None) -> bool:
    now = time.time() if now_ts is None else now_ts
    state = _load_alert_state(path)
    last_ts = state.get("ts")
    last_fp = state.get("fingerprint")
    try:
        last_ts = float(last_ts)
    except (TypeError, ValueError):
        last_ts = 0.0
    if last_fp == fingerprint and 0 <= now - last_ts < ALERT_DEDUPE_SECONDS:
        return False
    return True


def _mark_alert_sent(path: Path, fingerprint: str, now_ts: float | None = None) -> None:
    now = time.time() if now_ts is None else now_ts
    _save_alert_state(path, {"fingerprint": fingerprint, "ts": now})


def fetch_origin_main(repo: Path, env: dict, timeout: int = FETCH_TIMEOUT) -> tuple[bool, str]:
    if not repo.is_dir():
        return False, f"repository directory not found: {repo}"
    res = _git(repo, env, ["fetch", "origin", "main"], timeout=timeout)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        return False, f"git fetch origin main failed rc={res.returncode}: {detail[:500]}"
    return True, "ok"


def check_repo_ready(repo: Path, env: dict) -> tuple[bool, str]:
    if not repo.is_dir():
        return False, f"repository directory not found: {repo}"
    branch = _git_out(repo, env, ["rev-parse", "--abbrev-ref", "HEAD"])
    if branch != "main":
        return False, f"current branch is {branch!r}, expected 'main'"
    status = _git(repo, env, ["status", "--porcelain"])
    if status.returncode != 0:
        return False, f"git status failed: {(status.stderr or '').strip()}"
    if (status.stdout or "").strip():
        return False, "worktree is not clean; skipping"
    head = _git_out(repo, env, ["rev-parse", "HEAD"])
    origin = _git_out(repo, env, ["rev-parse", "origin/main"])
    if not head or not origin:
        return False, "cannot resolve HEAD or origin/main; skipping"
    if head != origin:
        return False, (
            f"local HEAD {head[:12]} differs from origin/main {origin[:12]} "
            "(ahead/diverged); skipping"
        )
    return True, "ok"


def run_drift_check(repo: Path, config_path: Path, env: dict):
    script = repo / "scripts" / "sync-from-local.py"
    if not script.is_file():
        return None, f"sync script not found: {script}"
    res = run_cmd(
        [
            _python_cmd(),
            str(script),
            "--config",
            str(config_path),
            "--check-drift",
            "--json",
        ],
        cwd=repo,
        env=env,
        timeout=180,
    )
    if res.returncode not in (0, 1):
        return None, (
            f"sync-from-local.py --check-drift exited {res.returncode}: "
            f"{(res.stderr or res.stdout or '').strip()[:2000]}"
        )
    try:
        report = json.loads(res.stdout or "")
    except Exception as exc:  # noqa: BLE001
        return None, f"cannot parse drift JSON: {exc}: {(res.stdout or '')[:500]}"
    if not isinstance(report, dict):
        return None, "drift JSON is not an object"
    return report, ""


def send_handoff(
    orca_bin: str,
    utility_bot: str,
    repo: Path,
    env: dict,
    subject: str,
    body: str,
) -> tuple[bool, str]:
    if not orca_bin or not Path(orca_bin).exists():
        return False, f"orca CLI not found: {orca_bin}"
    body_path = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", suffix=".txt", delete=False
        ) as handle:
            handle.write(body)
            body_path = Path(handle.name)
        res = run_cmd(
            [
                orca_bin,
                "orchestration",
                "send",
                "--to",
                f"bot:{utility_bot}",
                "--chat",
                "new",
                "--type",
                "handoff",
                "--from",
                SOURCE_TAG,
                "--subject",
                subject,
                "--body-file",
                str(body_path),
            ],
            cwd=repo,
            env=env,
            timeout=120,
        )
        detail = (res.stderr or res.stdout or "").strip()
        return res.returncode == 0, detail
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    finally:
        if body_path is not None:
            try:
                body_path.unlink()
            except Exception:
                pass


def build_manual_review_body(repo: Path, report: dict) -> str:
    changed = report.get("changed") or {}
    lines = [
        "orca_setups automatic sync needs manual review; no files were committed or pushed.",
        f"repo: {repo}",
        "",
        f"untracked ({len(report.get('untracked') or [])}):",
    ]
    for item in report.get("untracked") or []:
        lines.append(f"  - {item}")
    lines.append(f"diff_only_changed ({len(report.get('diff_only_changed') or [])}):")
    for item in report.get("diff_only_changed") or []:
        lines.append(f"  - {item}")
    lines.append(f"missing ({len(report.get('missing') or [])}):")
    for item in report.get("missing") or []:
        lines.append(f"  - {item}")
    lines.append(
        f"known changed (not auto-applied): mirror={len(changed.get('mirror') or [])}, "
        f"transform={len(changed.get('transform') or [])}"
    )
    lines.append("")
    lines.append(
        "Run: python3 scripts/sync-from-local.py --config sync.config.local.json --check-drift"
    )
    return "\n".join(lines) + "\n"


def rollback(repo: Path, env: dict, committed: bool = False) -> None:
    if committed:
        res = _git(repo, env, ["reset", "--hard", "origin/main"], timeout=120)
        if res.returncode != 0:
            _log(f"rollback reset failed: {(res.stderr or '').strip()}")
    else:
        res = _git(repo, env, ["checkout", "--", "."], timeout=120)
        if res.returncode != 0:
            _log(f"rollback checkout failed: {(res.stderr or '').strip()}")
    clean = _git(repo, env, ["clean", "-fd"], timeout=120)
    if clean.returncode != 0:
        _log(f"rollback clean failed: {(clean.stderr or '').strip()}")


def run_light_tests(repo: Path, env: dict) -> tuple[bool, str]:
    for rel_dir in TEST_DIRS:
        res = run_cmd(
            [
                _python_cmd(),
                "-m",
                "unittest",
                "discover",
                "-s",
                rel_dir,
                "-p",
                "test_*.py",
            ],
            cwd=repo,
            env=env,
            timeout=600,
        )
        if res.returncode != 0:
            return False, (
                f"{rel_dir} tests failed rc={res.returncode}\n"
                f"{(res.stdout or '')[-2000:]}\n{(res.stderr or '')[-2000:]}"
            )
    py_files = set()
    tracked = _git(repo, env, ["ls-files", "--", "*.py"], timeout=120)
    if tracked.returncode == 0:
        py_files.update(line.strip() for line in (tracked.stdout or "").splitlines() if line.strip())
    untracked = _git(
        repo,
        env,
        ["ls-files", "--others", "--exclude-standard", "--", "*.py"],
        timeout=120,
    )
    if untracked.returncode == 0:
        py_files.update(line.strip() for line in (untracked.stdout or "").splitlines() if line.strip())
    if not py_files:
        py_files = {"scripts/sync-from-local.py", "scripts/audit-public-safety.py"}
    res = run_cmd(
        [_python_cmd(), "-m", "py_compile", *sorted(py_files)],
        cwd=repo,
        env=env,
        timeout=300,
    )
    if res.returncode != 0:
        return False, (
            f"py_compile failed rc={res.returncode}\n"
            f"{(res.stdout or '')[-2000:]}\n{(res.stderr or '')[-2000:]}"
        )
    return True, "ok"


def run_public_audit(repo: Path, env: dict) -> tuple[bool, str]:
    script = repo / "scripts" / "audit-public-safety.py"
    if not script.is_file():
        return False, f"audit script not found: {script}"
    res = run_cmd(
        [_python_cmd(), str(script)],
        cwd=repo,
        env=env,
        timeout=300,
    )
    if res.returncode != 0:
        return False, (
            f"public-safety audit failed rc={res.returncode}\n"
            f"{(res.stdout or '')[-2000:]}\n{(res.stderr or '')[-2000:]}"
        )
    return True, (res.stdout or "").strip()


def verify_git_identity(
    repo: Path, env: dict, expected_name: str, expected_email: str
) -> tuple[bool, str]:
    if not expected_name or not expected_email:
        return False, "expected git identity is not configured in local profile"
    name = _git_out(repo, env, ["config", "--get", "user.name"])
    email = _git_out(repo, env, ["config", "--get", "user.email"])
    if name != expected_name or email != expected_email:
        return False, (
            f"git identity mismatch: got name={name!r} email={email!r}, "
            f"expected name={expected_name!r} email={expected_email!r}"
        )
    return True, "ok"


def _remote_main_sha(repo: Path, env: dict):
    res = _git(repo, env, ["ls-remote", "origin", "refs/heads/main"], timeout=120)
    if res.returncode != 0:
        return None
    for line in (res.stdout or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "refs/heads/main":
            return parts[0]
    return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Zero-token auto-sync watchdog for orca_setups."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="read-only simulation (default when --live is not given)",
    )
    mode.add_argument(
        "--live",
        action="store_true",
        help="perform sync, tests, audit, commit and push when safe",
    )
    parser.add_argument(
        "--notify-on-push",
        action="store_true",
        help="send a handoff notification after a successful push (default off)",
    )
    parser.add_argument("--repo", default=None, help="path to the setups repository")
    parser.add_argument("--config", default=None, help="sync config path or name")
    parser.add_argument("--lock-file", default=None, help="flock file path")
    args = parser.parse_args(argv)
    dry_run = not args.live

    profile = load_profile()
    env = build_clean_env(profile)
    repo = _resolve_repo(args, profile)
    config_path = _resolve_config(repo, args, profile)
    lock_path = _resolve_lock(profile, args)
    utility_bot = _utility_bot(profile)
    orca_bin = _resolve_orca_bin(profile, env)
    expected_name, expected_email = _expected_identity(profile)
    notify_on_push = bool(
        args.notify_on_push or _sync_cfg(profile).get("notify_on_push", False)
    )

    lock_handle = acquire_lock(lock_path, dry_run=dry_run)
    if lock_handle is False:
        _log(f"another instance holds lock {lock_path}; skipping", dry_run=dry_run)
        return 0
    if lock_handle is None:
        return 1

    try:
        fetch_ok, fetch_reason = fetch_origin_main(repo, env)
        if not fetch_ok:
            ready, reason = False, fetch_reason
        else:
            ready, reason = check_repo_ready(repo, env)
        if not ready:
            _log(f"ok=False reason=repo_not_ready detail={reason}", dry_run=dry_run)
            fingerprint = f"repo_not_ready:{reason}"
            if dry_run:
                _log(
                    f"[dry-run] would wake bot:{utility_bot} with repo-not-ready alert "
                    f"({reason})"
                )
                return 0
            state_path = _alert_state_path(profile)
            if not _should_send_alert(state_path, fingerprint):
                _log("repo-not-ready alert suppressed by 24h dedupe")
                return 0
            body = (
                "orca_setups 自动同步已跳过：仓库未就绪，未执行任何同步或推送。\n"
                f"repo: {repo}\n"
                f"reason: {reason}\n"
                "actions: 请检查分支（必须 main）、工作树是否干净、本地是否与 origin/main 分叉，或 git fetch 是否失败。\n"
            )
            ok, detail = send_handoff(
                orca_bin,
                utility_bot,
                repo,
                env,
                ALERT_SUBJECT_NOT_READY,
                body,
            )
            if ok:
                _mark_alert_sent(state_path, fingerprint)
                _log(f"repo-not-ready alert sent to bot:{utility_bot} ({reason})")
            else:
                _log(f"failed to send repo-not-ready alert: {detail}")
            return 0

        report, error = run_drift_check(repo, config_path, env)
        if report is None:
            _log(f"ok=False reason=drift_check_failed detail={error}", dry_run=dry_run)
            if not dry_run:
                body = (
                    "orca_setups --check-drift 非预期失败，未执行同步或推送。\n"
                    f"repo: {repo}\n"
                    f"error: {error}\n"
                )
                ok, detail = send_handoff(
                    orca_bin,
                    utility_bot,
                    repo,
                    env,
                    ALERT_SUBJECT_DRIFT_FAILURE,
                    body,
                )
                if not ok:
                    _log(f"failed to send drift-failure alert: {detail}")
            return 1

        changed = report.get("changed") or {}
        mirror_changed = list(changed.get("mirror") or [])
        transform_changed = list(changed.get("transform") or [])
        untracked = list(report.get("untracked") or [])
        diff_only_changed = list(report.get("diff_only_changed") or [])
        missing = list(report.get("missing") or [])
        changed_count = len(mirror_changed) + len(transform_changed)

        if untracked or diff_only_changed or missing:
            summary = (
                f"untracked={len(untracked)} "
                f"diff_only_changed={len(diff_only_changed)} "
                f"missing={len(missing)}"
            )
            if dry_run:
                _log(
                    f"[dry-run] would wake bot:{utility_bot} with handoff for manual review ({summary})"
                )
                return 0
            body = build_manual_review_body(repo, report)
            ok, detail = send_handoff(
                orca_bin,
                utility_bot,
                repo,
                env,
                ALERT_SUBJECT_UNTRACKED,
                body,
            )
            if not ok:
                _log(f"failed to send manual-review handoff: {detail}")
                return 1
            _log(f"manual-review handoff sent to bot:{utility_bot} ({summary})")
            return 0

        if changed_count == 0:
            _log("no changes detected; exiting silently", dry_run=dry_run)
            return 0

        if dry_run:
            _log(
                "[dry-run] would sync known changes "
                f"(mirror={len(mirror_changed)}, transform={len(transform_changed)})"
            )
            return 0

        def fail_and_rollback(stage: str, details: str, committed: bool = False) -> int:
            _log(f"FAILED at {stage}: {details}")
            rollback(repo, env, committed=committed)
            body = (
                "orca_setups automatic sync failed and was rolled back; "
                "nothing was committed or pushed.\n"
                f"stage: {stage}\n"
                f"repo: {repo}\n\n"
                f"{details}\n"
            )
            ok, detail = send_handoff(
                orca_bin,
                utility_bot,
                repo,
                env,
                ALERT_SUBJECT_FAILURE,
                body,
            )
            if not ok:
                _log(f"failed to send failure alert: {detail}")
            return 1

        sync_res = run_cmd(
            [
                _python_cmd(),
                str(repo / "scripts" / "sync-from-local.py"),
                "--config",
                str(config_path),
            ],
            cwd=repo,
            env=env,
            timeout=600,
        )
        if sync_res.returncode != 0:
            return fail_and_rollback(
                "sync",
                f"sync-from-local.py rc={sync_res.returncode}\n"
                f"{(sync_res.stdout or '')[-2000:]}\n{(sync_res.stderr or '')[-2000:]}",
            )

        status = _git(repo, env, ["status", "--porcelain"])
        if status.returncode != 0:
            return fail_and_rollback(
                "git-status", (status.stderr or status.stdout or "").strip()
            )
        if not (status.stdout or "").strip():
            _log("sync produced no actual git diff; exiting silently")
            return 0

        ok, detail = run_light_tests(repo, env)
        if not ok:
            return fail_and_rollback("tests", detail)

        ok, detail = run_public_audit(repo, env)
        if not ok:
            return fail_and_rollback("audit", detail)

        ok, detail = verify_git_identity(
            repo, env, expected_name, expected_email
        )
        if not ok:
            return fail_and_rollback("git-identity", detail)

        add_res = _git(repo, env, ["add", "-A"])
        if add_res.returncode != 0:
            return fail_and_rollback(
                "git-add", (add_res.stderr or add_res.stdout or "").strip()
            )
        message = (
            "chore(sync): auto-sync sanitized local setups "
            f"({len(mirror_changed)} mirror, {len(transform_changed)} transform)"
        )
        commit_res = _git(repo, env, ["commit", "-m", message])
        if commit_res.returncode != 0:
            return fail_and_rollback(
                "git-commit", (commit_res.stderr or commit_res.stdout or "").strip()
            )

        push_res = _git(repo, env, ["push", "origin", "main"], timeout=180)
        if push_res.returncode != 0:
            local_sha = _git_out(repo, env, ["rev-parse", "HEAD"])
            remote_sha = _remote_main_sha(repo, env)
            if not (local_sha and remote_sha and local_sha == remote_sha):
                return fail_and_rollback(
                    "git-push",
                    (push_res.stderr or push_res.stdout or "").strip(),
                    committed=True,
                )

        local_sha = _git_out(repo, env, ["rev-parse", "HEAD"])
        remote_sha = _remote_main_sha(repo, env)
        if not local_sha or not remote_sha or local_sha != remote_sha:
            _log(
                "push verification failed: "
                f"local={local_sha!r} remote={remote_sha!r}"
            )
            body = (
                "orca_setups automatic sync pushed but local/remote SHA verification failed.\n"
                f"repo: {repo}\nlocal: {local_sha}\nremote: {remote_sha}\n"
            )
            ok, detail = send_handoff(
                orca_bin,
                utility_bot,
                repo,
                env,
                ALERT_SUBJECT_PUSH_MISMATCH,
                body,
            )
            if not ok:
                _log(f"failed to send push-mismatch alert: {detail}")
            return 1

        _log(f"pushed {local_sha} to origin/main")
        if notify_on_push:
            body = (
                "orca_setups automatic sync pushed successfully.\n"
                f"commit: {local_sha}\n"
                f"changes: {len(mirror_changed)} mirror, {len(transform_changed)} transform\n"
            )
            ok, detail = send_handoff(
                orca_bin,
                utility_bot,
                repo,
                env,
                PUSH_SUBJECT,
                body,
            )
            if not ok:
                _log(f"warning: push notification failed: {detail}")
        return 0
    finally:
        release_lock(lock_handle)


if __name__ == "__main__":
    raise SystemExit(main())
